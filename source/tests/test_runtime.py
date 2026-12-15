"""Tests for phonecam.runtime: PhoneCam.exe ("frozen") versus running from source.

Modes are switched with monkeypatch on sys.frozen / sys.executable; nothing runs.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from phonecam import config, runtime


@pytest.fixture
def source(tmp_path, monkeypatch):
    """Running from source with a venv whose base Python lives in tmp."""
    monkeypatch.delattr(sys, "frozen", raising=False)
    base = tmp_path / "base"
    venv = tmp_path / "venv"
    project = tmp_path / "project"
    for folder in (base, venv / "Scripts", project):
        folder.mkdir(parents=True)
    (base / "python.exe").write_bytes(b"")
    (venv / "Scripts" / "python.exe").write_bytes(b"")
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(sys, "executable", str(venv / "Scripts" / "python.exe"))
    monkeypatch.setattr(sys, "_base_executable", str(base / "python.exe"), raising=False)
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(sys, "base_prefix", str(base))
    return base, venv, project


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    folder = tmp_path / "Phone Cam's folder"
    folder.mkdir()
    exe = folder / "PhoneCam.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return exe


def test_is_frozen(source, monkeypatch):
    assert runtime.is_frozen() is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert runtime.is_frozen() is True


def test_frozen_paths(frozen):
    assert runtime.app_dir() == frozen.parent
    assert runtime.executable() == frozen
    assert runtime.program_identity() == str(frozen)
    assert runtime.listening_programs() == [str(frozen)]
    assert runtime.program_label() == "PhoneCam"
    assert runtime.setup_hint() == "Click Finish setup in the PhoneCam window"


def test_frozen_launch_command(frozen):
    assert runtime.launch_command() == (str(frozen), "", runtime.SW_SHOWNORMAL)
    assert runtime.launch_command(minimized=True) == (str(frozen), "--minimized",
                                                      runtime.SW_SHOWNORMAL)


def test_source_paths(source):
    base, _venv, project = source
    assert runtime.app_dir() == project
    assert runtime.program_identity() == str(project / "PhoneCam.pyw")
    assert runtime.program_label() == "Python"
    assert "Setup.cmd" in runtime.setup_hint()
    # The venv's python.exe only starts the base interpreter: rules name the base one.
    assert runtime.listening_programs() == [str(base / "python.exe")]
    (base / "pythonw.exe").write_bytes(b"")
    assert runtime.listening_programs() == [str(base / "python.exe"), str(base / "pythonw.exe")]


def test_source_launch_command_prefers_working_pythonw(source):
    base, venv, project = source
    (base / "pythonw.exe").write_bytes(b"")
    (venv / "Scripts" / "pythonw.exe").write_bytes(b"")
    target, args, style = runtime.launch_command(minimized=True)
    assert target == str(venv / "Scripts" / "pythonw.exe")
    assert args == f'"{project / "PhoneCam.pyw"}" --minimized'
    assert style == runtime.SW_SHOWNORMAL


def test_source_launch_command_without_base_pythonw(source):
    """Cloud SDK Python: no pythonw.exe in the base (the venv's copy would fail)."""
    _base, venv, project = source
    (venv / "Scripts" / "pythonw.exe").write_bytes(b"")
    target, args, style = runtime.launch_command()
    assert target == str(venv / "Scripts" / "python.exe")
    assert args == f'"{project / "PhoneCam.pyw"}"'
    assert style == runtime.SW_SHOWMINNOACTIVE


def test_child_env(monkeypatch, frozen):
    """PhoneCam.exe never hands PyInstaller's variables to programs it starts."""
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\Temp\_MEI99")
    monkeypatch.setenv("_pyi_lower_case_too", "x")
    monkeypatch.setenv("PHONECAM_DATA_DIR", r"C:\data")
    env = runtime.child_env()
    assert env is not None and env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert not [k for k in env if k.upper().startswith("_PYI_")]
    assert env["PHONECAM_DATA_DIR"] == r"C:\data"
    monkeypatch.delattr(sys, "frozen")
    assert runtime.child_env() is None                  # from source: inherit as is


def test_source_setup_hint_names_the_source_folder(source):
    assert runtime.setup_hint() == "Double-click Setup.cmd in PhoneCam's source folder again"


def test_base_interpreter_falls_back_to_executable(source, monkeypatch):
    monkeypatch.setattr(sys, "_base_executable", "", raising=False)
    assert runtime.base_interpreter() == Path(sys.executable)


def test_config_setup_fields_round_trip_and_validate(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path))
    cfg = config.Config()
    assert (cfg.setup_program, cfg.setup_version, cfg.camera_original_name) == ("", 0, "")
    cfg.setup_program, cfg.setup_version = r"C:\Apps\PhoneCam.exe", 1
    cfg.camera_original_name = "OBS Virtual Camera"
    config.save_config(cfg)
    again = config.load_config()
    assert (again.setup_program, again.setup_version, again.camera_original_name) == (
        r"C:\Apps\PhoneCam.exe", 1, "OBS Virtual Camera")
    path = tmp_path / "config.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(setup_program=5, setup_version="x", camera_original_name=["no"])
    path.write_text(json.dumps(data), encoding="utf-8")
    bad = config.load_config()
    assert (bad.setup_program, bad.setup_version, bad.camera_original_name) == ("", 0, "")
    data.update(setup_version=-3, camera_original_name="  " + "n" * 300)
    path.write_text(json.dumps(data), encoding="utf-8")
    odd = config.load_config()
    assert odd.setup_version == 0 and odd.camera_original_name == "n" * 128
