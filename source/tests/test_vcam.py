"""Tests for phonecam.vcam (OBS virtual camera shared-memory queue and output thread).

These use the real ``OBSVirtualCamVideo`` mapping name, because that is what the
OBS DirectShow filter reads. If something else (OBS Studio's own virtual camera,
or a running PhoneCam) holds the queue, the queue tests are skipped.

The end-to-end test through the real DirectShow filter is opt-in:
    set PHONECAM_DSHOW_TEST=1 and run with -s to see the measurements.
It briefly opens camera devices 0..4 with OpenCV (index 0 is usually the
built-in webcam) and releases each one right away.
"""

from __future__ import annotations

import io
import mmap
import os
import struct
import sys
import threading
import time

import numpy as np
import pytest
from PIL import Image

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

from phonecam import frames, vcam  # noqa: E402
from phonecam.frames import FrameError, black_nv12, image_to_nv12  # noqa: E402
from phonecam.state import AppState  # noqa: E402
from phonecam.vcam import (HEADER_FORMAT, MSG_IN_USE, MSG_RELEASING, QUEUE_NAME,  # noqa: E402
                           STATE_READY, STATE_STARTING, STATE_STOPPING, ObsSharedQueue,
                           VCamError, VCamOutput, VideoSink, queue_layout)

# Opt-in marker for the test that drives the real OBS DirectShow filter
# (registered without a conftest: it is just a named skipif).
dshow = pytest.mark.skipif(os.environ.get("PHONECAM_DSHOW_TEST") != "1",
                           reason="set PHONECAM_DSHOW_TEST=1 to test through the OBS DirectShow filter")


# ------------------------------------------------------------------ fixtures
@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path))


@pytest.fixture
def queue_free():
    """Wait (briefly) until nobody holds OBSVirtualCamVideo, else skip."""
    deadline = time.monotonic() + 5.0
    while vcam._existing_queue_state() is not None:
        if time.monotonic() > deadline:
            pytest.skip("The OBSVirtualCamVideo queue is in use by another program "
                        "(OBS Studio's virtual camera or a running PhoneCam).")
        time.sleep(0.1)


@pytest.fixture
def installed(monkeypatch, queue_free):
    """Queue tests exercise the shared memory, not the OBS install check."""
    monkeypatch.setattr(vcam, "obs_virtualcam_installed", lambda: True)


def open_reader(width: int, height: int) -> mmap.mmap:
    _, size = queue_layout(width, height)
    return mmap.mmap(-1, size, tagname=QUEUE_NAME, access=mmap.ACCESS_READ)


def read_header(reader: mmap.mmap) -> dict:
    v = struct.unpack_from(HEADER_FORMAT, reader, 0)
    return {"write_idx": v[0], "read_idx": v[1], "state": v[2], "offsets": v[3:6],
            "type": v[6], "cx": v[7], "cy": v[8], "interval": v[9], "reserved": v[10:18]}


def current_frame(reader: mmap.mmap, width: int, height: int) -> np.ndarray:
    """The frame a reader would show right now (slot read_idx % 3)."""
    hdr = read_header(reader)
    start = hdr["offsets"][hdr["read_idx"] % 3] + 32
    size = width * height * 3 // 2
    return np.frombuffer(reader[start:start + size], np.uint8).reshape(height * 3 // 2, width)


def wait_for(predicate, timeout: float = 3.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def flat(width: int, height: int, y: int) -> np.ndarray:
    frame = black_nv12(width, height)
    frame[:height] = y
    return frame


# ------------------------------------------------------------- registry / layout
def test_obs_install_detection_and_name():
    installed = vcam.obs_virtualcam_installed()
    assert isinstance(installed, bool)
    name = vcam.virtual_camera_name()
    assert isinstance(name, str) and name
    if installed:   # true on the target laptop (OBS 32.1.2)
        assert name == "OBS Virtual Camera"


def test_queue_layout_matches_obs():
    # Values computed by hand from video_queue_create() for 1280x720:
    # frame = 1382400; 96 + 1382400 + 32 = 1382528 (already 32-aligned), etc.
    assert queue_layout(1280, 720) == ((96, 1382528, 2764960), 4147392)
    offsets, size = queue_layout(1920, 1080)
    assert offsets[0] == 96 and all(o % 32 == 0 for o in offsets) and size % 32 == 0
    assert struct.calcsize(HEADER_FORMAT) == 80


def test_constructor_validates_arguments():
    for bad in [(1281, 720, 30), (1280, 0, 30), (1280, 720, 0), (1280, 720, 1000)]:
        with pytest.raises(ValueError):
            ObsSharedQueue(*bad)


def test_not_installed_message(monkeypatch):
    monkeypatch.setattr(vcam, "obs_virtualcam_installed", lambda: False)
    with pytest.raises(VCamError) as info:
        ObsSharedQueue(1280, 720, 30).open()
    # PhoneCam retries by itself, in PhoneCam.exe and from source alike: nothing to run.
    assert "https://obsproject.com" in str(info.value) and "by itself" in str(info.value)
    assert "Setup.cmd" not in str(info.value)


# ------------------------------------------------------------- shared queue
def test_header_writes_and_state_transitions(installed):
    w, h, fps = 320, 180, 30
    q = ObsSharedQueue(w, h, fps)
    q.open()
    reader = open_reader(w, h)
    try:
        hdr = read_header(reader)
        offsets, size = queue_layout(w, h)
        assert len(reader) == size
        assert hdr == {"write_idx": 0, "read_idx": 0, "state": STATE_STARTING, "offsets": offsets,
                       "type": 0, "cx": w, "cy": h, "interval": 333333, "reserved": (0,) * 8}

        rng = np.random.default_rng(1)
        for n in range(1, 8):
            frame = rng.integers(0, 256, (h * 3 // 2, w), dtype=np.uint8)
            before = time.perf_counter_ns() // 100
            q.write(frame)
            hdr = read_header(reader)
            assert hdr["write_idx"] == hdr["read_idx"] == n
            assert hdr["state"] == STATE_READY
            slot = offsets[n % 3]
            ts = struct.unpack_from("<Q", reader, slot)[0]
            assert before <= ts <= time.perf_counter_ns() // 100
            assert reader[slot + 32:slot + 32 + frame.size] == frame.tobytes()
        assert q.frames_written == 7

        # bytes are accepted as well as arrays
        q.write(bytes(w * h * 3 // 2))
        assert read_header(reader)["read_idx"] == 8

        q.close()
        assert read_header(reader)["state"] == STATE_STOPPING   # our view keeps it alive
        q.close()                                              # idempotent
        with pytest.raises(VCamError):
            q.write(black_nv12(w, h))
    finally:
        q.close()
        reader.close()


def test_write_rejects_wrong_size(installed):
    with ObsSharedQueue(320, 180, 30) as q:
        with pytest.raises(ValueError):
            q.write(np.zeros((180, 320), np.uint8))
        with pytest.raises(ValueError):
            q.write(b"\0" * 10)
        with pytest.raises(ValueError):
            q.write(np.zeros((270, 320), np.uint16))


def test_second_open_fails_while_first_is_open(installed):
    first = ObsSharedQueue(320, 180, 30)
    first.open()
    try:
        with pytest.raises(VCamError) as info:
            ObsSharedQueue(1280, 720, 30).open()
        assert str(info.value) == MSG_IN_USE
        first.write(black_nv12(320, 180))   # first queue untouched and still usable
    finally:
        first.close()
    # Free again once closed (no reader holds it).
    second = ObsSharedQueue(320, 180, 30)
    second.open()
    second.close()


def test_stopping_queue_still_held_by_a_reader_gets_a_specific_message(installed):
    first = ObsSharedQueue(320, 180, 30)
    first.open()
    reader = open_reader(320, 180)          # plays the part of a camera app's filter
    first.close()
    try:
        with pytest.raises(VCamError) as info:
            ObsSharedQueue(320, 180, 30).open()
        assert str(info.value) == MSG_RELEASING
    finally:
        reader.close()
    q = ObsSharedQueue(320, 180, 30)
    q.open()                                # released -> works again
    q.close()


def test_close_works_after_many_writes_no_exported_buffers(installed):
    q = ObsSharedQueue(64, 36, 30)
    q.open()
    for _ in range(50):
        q.write(black_nv12(64, 36))
    q.close()                               # would raise BufferError if a view leaked
    assert not q.is_open


# ------------------------------------------------------------- VCamOutput
@pytest.mark.parametrize("fps", [15, 30])
def test_output_writes_fps_frames_per_second(installed, fps):
    w, h = 1280, 720
    state = AppState()
    out = VCamOutput(w, h, fps, state)
    out.start()
    try:
        assert wait_for(lambda: state.vcam.ok, 5.0), state.vcam
        assert (state.vcam.width, state.vcam.height, state.vcam.fps) == (w, h, fps)
        reader = open_reader(w, h)
        try:
            time.sleep(0.2)
            i0, t0 = read_header(reader)["read_idx"], time.perf_counter()
            time.sleep(1.0)
            i1, t1 = read_header(reader)["read_idx"], time.perf_counter()
        finally:
            reader.close()
        rate = (i1 - i0) / (t1 - t0)
        print(f"\nmeasured {rate:.1f} frames/s for fps={fps}")
        assert abs(rate - fps) <= 0.2 * fps
    finally:
        out.stop()
    assert state.vcam.ok is False


def test_output_switches_modes_with_phone_state(installed):
    w, h = 320, 180
    state = AppState()
    out = VCamOutput(w, h, 30, state)
    out.set_card("waiting", flat(w, h, 50))
    out.set_card("paused", flat(w, h, 100))
    out.start()
    reader = None
    try:
        assert wait_for(lambda: state.vcam.ok, 5.0), state.vcam
        reader = open_reader(w, h)

        def showing(mode: str, y: int) -> bool:
            return state.vcam.mode == mode and int(current_frame(reader, w, h)[0, 0]) == y

        assert wait_for(lambda: showing("waiting", 50))

        state.phone_connected("dev1", "Test phone", "10.0.0.2")
        assert wait_for(lambda: showing("paused", 100))      # connected, no video yet

        out.submit(flat(w, h, 200))
        state.frame_received(b"\xff\xd8fake", 1280, 720)
        assert wait_for(lambda: showing("live", 200))

        out.submit(flat(w, h, 201))                          # latest frame wins
        state.frame_received(b"\xff\xd8fake", 1280, 720)
        assert wait_for(lambda: showing("live", 201))

        state.phone_update(paused=True)
        assert wait_for(lambda: showing("paused", 100))

        state.phone_update(paused=False)
        state.frame_received(b"\xff\xd8fake", 1280, 720)
        assert wait_for(lambda: showing("live", 201))

        state.phone_disconnected()
        assert wait_for(lambda: showing("waiting", 50))

        out.set_card("waiting", flat(w, h, 60))              # cards can change while running
        assert wait_for(lambda: showing("waiting", 60))
    finally:
        out.stop()
        if reader is not None:
            assert read_header(reader)["state"] == STATE_STOPPING
            reader.close()


def test_stale_frames_fall_back_to_paused_card(installed, monkeypatch):
    import phonecam.state as state_mod
    monkeypatch.setattr(state_mod, "STALE_AFTER_S", 0.3)
    w, h = 64, 36
    state = AppState()
    out = VCamOutput(w, h, 30, state)
    out.set_card("paused", flat(w, h, 100))
    out.start()
    try:
        assert wait_for(lambda: state.vcam.ok, 5.0)
        state.phone_connected("dev1", "Test phone", "10.0.0.2")
        out.submit(flat(w, h, 200))
        state.frame_received(b"\xff\xd8fake", w, h)
        assert wait_for(lambda: state.vcam.mode == "live")
        assert wait_for(lambda: state.vcam.mode == "paused", 2.0)   # phone stopped sending
    finally:
        out.stop()


def test_default_cards_are_rendered_at_start(installed):
    w, h = 640, 360
    state = AppState()
    out = VCamOutput(w, h, 30, state)
    out.start()
    reader = None
    try:
        assert wait_for(lambda: state.vcam.ok, 5.0)
        reader = open_reader(w, h)
        assert wait_for(lambda: read_header(reader)["read_idx"] > 0)
        frame = current_frame(reader, w, h)
        assert frame[:h].max() > 200          # the card's white title, not a black frame
        assert state.vcam.mode == "waiting"
    finally:
        out.stop()
        if reader is not None:
            reader.close()


def test_open_failure_is_reported_and_retried(installed, monkeypatch):
    monkeypatch.setattr(vcam, "RETRY_OPEN_S", 0.2)
    w, h = 64, 36
    blocker = ObsSharedQueue(w, h, 30)       # pretend OBS Studio owns the camera
    blocker.open()
    state = AppState()
    out = VCamOutput(w, h, 30, state)
    try:
        out.start()
        assert wait_for(lambda: state.vcam.error == MSG_IN_USE, 3.0), state.vcam
        assert state.vcam.ok is False
        blocker.close()                      # OBS stops its virtual camera...
        assert wait_for(lambda: state.vcam.ok, 3.0), state.vcam   # ...and PhoneCam takes over
        assert state.vcam.error is None
    finally:
        out.stop()
        blocker.close()


def test_stop_is_safe_without_start_and_twice(installed):
    out = VCamOutput(64, 36, 30, AppState())
    out.stop()
    out.start()
    out.stop()
    out.stop()


def test_submit_and_set_card_validate(installed):
    out = VCamOutput(64, 36, 30, AppState())
    with pytest.raises(ValueError):
        out.submit(np.zeros((36, 64), np.uint8))
    with pytest.raises(ValueError):
        out.set_card("live", black_nv12(64, 36))
    with pytest.raises(ValueError):
        out.set_card("waiting", black_nv12(32, 18))


# ------------------------------------------------------------- VideoSink
def test_video_sink_processes_and_counts_frames():
    w, h = 320, 180
    state = AppState()
    state.phone_connected("dev1", "Test phone", "10.0.0.2")
    out = VCamOutput(w, h, 30, state)        # never started: no shared memory needed
    sink = VideoSink(out, state, w, h)

    buf = io.BytesIO()
    Image.new("RGB", (640, 360), (255, 0, 0)).save(buf, "JPEG", quality=90)
    jpeg = buf.getvalue()
    assert sink.process_jpeg(jpeg) == (640, 360)
    assert state.phone.frames == 1 and state.phone.dropped == 0
    assert (state.phone.source_width, state.phone.source_height) == (640, 360)
    assert state.latest_jpeg()[0] == jpeg
    assert out._latest is not None and out._latest.shape == (270, 320)
    assert abs(int(out._latest[h:, 1::2].mean()) - 240) <= 3      # red -> V high

    with pytest.raises(FrameError):
        sink.process_jpeg(b"not a jpeg")
    assert state.phone.dropped == 1 and state.phone.frames == 1

    assert sink.process_jpeg(bytearray(jpeg)) == (640, 360)       # bytearray input
    assert isinstance(state.latest_jpeg()[0], bytes)


# ------------------------------------------------------------- end to end
@dshow
def test_end_to_end_through_obs_directshow_filter(queue_free):
    """Write a magenta|green pattern and find it on a DirectShow camera via OpenCV."""
    cv2 = pytest.importorskip("cv2")
    if not vcam.obs_virtualcam_installed():
        pytest.skip("OBS Virtual Camera is not installed")
    w, h = 1280, 720
    img = Image.new("RGB", (w, h), (255, 0, 255))
    img.paste((0, 255, 0), (w // 2, 0, w, h))
    pattern = image_to_nv12(img, w, h)

    def halves(frame: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        fh, fw = frame.shape[:2]
        left = np.median(frame[fh // 4: 3 * fh // 4, fw // 16: 7 * fw // 16].reshape(-1, 3), axis=0)
        right = np.median(frame[fh // 4: 3 * fh // 4, 9 * fw // 16: 15 * fw // 16].reshape(-1, 3), axis=0)
        return left, right   # BGR

    def is_pattern(frame: np.ndarray) -> bool:
        (lb, lg, lr), (rb, rg, rr) = halves(frame)
        return lb > 180 and lr > 180 and lg < 70 and rg > 180 and rb < 70 and rr < 70

    state = AppState()
    out = VCamOutput(w, h, 30, state)
    out.set_card("waiting", pattern)
    out.set_card("paused", pattern)
    out.start()
    found = None
    tried = []
    try:
        assert wait_for(lambda: state.vcam.ok, 5.0), state.vcam
        time.sleep(0.3)
        for index in range(5):
            cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            try:
                if not cap.isOpened():
                    tried.append((index, "not available"))
                    continue
                frame = None
                deadline = time.monotonic() + 2.0
                reads = 0
                while time.monotonic() < deadline and reads < 30:
                    ok, f = cap.read()
                    reads += 1
                    if ok and f is not None and is_pattern(f):
                        frame = f
                        break
                tried.append((index, "pattern" if frame is not None else f"other video ({reads} reads)"))
                if frame is not None:
                    found = (index, frame)
                    break
            finally:
                cap.release()

        # Ask the device we found for our native size: the filter should then
        # pass frames through unscaled.
        native = None
        if found is not None:
            cap = cv2.VideoCapture(found[0], cv2.CAP_DSHOW)
            try:
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
                for _ in range(30):
                    ok, f = cap.read()
                    if ok and f is not None and is_pattern(f):
                        native = f
                        break
            finally:
                cap.release()
    finally:
        out.stop()

    print(f"\n[dshow] devices tried: {tried}")
    assert found is not None, f"pattern not seen on DirectShow devices 0..4: {tried}"
    for label, frame in (("default format", found[1]), ("requested 1280x720", native)):
        assert frame is not None, f"no pattern frame with {label}"
        left, right = halves(frame)
        print(f"[dshow] index {found[0]}, {label}: frame {frame.shape[1]}x{frame.shape[0]}, "
              f"left half BGR {tuple(int(v) for v in left)} (magenta = 255,0,255), "
              f"right half BGR {tuple(int(v) for v in right)} (green = 0,255,0)")
    assert native.shape[:2] == (h, w)
