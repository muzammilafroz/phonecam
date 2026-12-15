"""Tests for phonecam.security: devices, pairing, certificate, network checks."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import socket
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from phonecam import security
from phonecam.security import (
    CertInfo, DeviceStore, PairingManager, PeerFilter, RateLimited, ensure_certificate,
    list_local_ipv4, make_ssl_context, primary_ipv4, sanitize_device_name,
)


REAL_SCAN_GATEWAYS = security._scan_default_gateways


# ----------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """Never touch real user data; never let one test's interface list leak."""
    monkeypatch.setenv("PHONECAM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(security, "_scan_default_gateways", lambda: [])   # no real routing table
    security.clear_interface_cache()
    yield
    security.clear_interface_cache()


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def addr(family, address, netmask=None):
    return SimpleNamespace(family=family, address=address, netmask=netmask,
                           broadcast=None, ptp=None)


V4, V6 = socket.AF_INET, socket.AF_INET6

DEFAULT_IFACES = {
    "Wi-Fi": (True, [addr(V4, "192.168.43.10", "255.255.255.0"),
                     addr(V6, "fe80::1234:5678:9abc:def0"),
                     addr(V6, "fd12:3456:789a:1::10"),
                     addr(V6, "2001:db8::10"),
                     addr(-1, "AA-BB-CC-DD-EE-FF")]),
    "vEthernet (WSL)": (True, [addr(V4, "172.20.16.1", "255.255.240.0")]),
    "Ethernet": (False, [addr(V4, "10.0.0.5", "255.255.255.0")]),
    "Loopback Pseudo-Interface 1": (True, [addr(V4, "127.0.0.1", "255.0.0.0"), addr(V6, "::1")]),
    "Local Area Connection* 1": (True, [addr(V4, "169.254.21.153", "255.255.0.0")]),
    "Public NIC": (True, [addr(V4, "203.0.113.5", "255.255.255.0")]),
    "Hotspot CGNAT": (True, [addr(V4, "100.64.1.2", "255.255.255.0")]),
}


DEFAULT_GATEWAYS = ["192.168.43.1"]        # the phone whose hotspot the laptop is on


@pytest.fixture
def fake_ifaces(monkeypatch):
    """Replace psutil's interface data and the default gateways. Returns a mutable
    dict, a mutable gateway list and a scan counter."""
    data = dict(DEFAULT_IFACES)
    gateways = list(DEFAULT_GATEWAYS)
    calls = {"scans": 0}

    def net_if_addrs():
        calls["scans"] += 1
        return {name: list(entries) for name, (_up, entries) in data.items()}

    def net_if_stats():
        return {name: SimpleNamespace(isup=up) for name, (up, _entries) in data.items()}

    monkeypatch.setattr(security.psutil, "net_if_addrs", net_if_addrs)
    monkeypatch.setattr(security.psutil, "net_if_stats", net_if_stats)
    monkeypatch.setattr(security, "_scan_default_gateways",
                        lambda: [ipaddress.ip_address(g) for g in gateways])
    security.clear_interface_cache()
    return SimpleNamespace(data=data, calls=calls, gateways=gateways)


# ------------------------------------------------------------ device names
@pytest.mark.parametrize("raw, expected", [
    ("Pixel 8", "Pixel 8"),
    ("  My\tPhone\n ", "My Phone"),
    ("a‮evil​", "aevil"),                 # bidi override + zero-width removed
    ("Line Break", "Line Break"),
    ("x" * 100, "x" * 60),
    ("", "Phone"),
    ("   \t\n", "Phone"),
    (None, "Phone"),
    (42, "Phone"),
    ("Café 📷", "Café 📷"),
    ("A" * 59 + " B", "A" * 59),                     # no trailing space after truncation
])
def test_sanitize_device_name(raw, expected):
    assert sanitize_device_name(raw) == expected


# ------------------------------------------------------------- DeviceStore
def test_device_store_add_verify_and_persist(tmp_path):
    path = tmp_path / "devices.json"
    store = DeviceStore(path)
    device, token = store.add("Pixel 8")
    assert len(token) >= 43                                   # 32 random bytes, base64url
    assert device.name == "Pixel 8" and device.last_seen is None
    assert device.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert store.verify(token).id == device.id
    assert store.verify(token + "x") is None
    assert store.verify("") is None
    assert store.verify(None) is None                          # type: ignore[arg-type]
    assert store.verify("a" * 10_000) is None

    reloaded = DeviceStore(path)
    assert [d.id for d in reloaded.list()] == [device.id]
    assert reloaded.verify(token).name == "Pixel 8"


def test_device_file_contains_no_raw_tokens(tmp_path):
    path = tmp_path / "devices.json"
    store = DeviceStore(path)
    tokens = [store.add(f"Phone {i}")[1] for i in range(3)]
    text = path.read_text(encoding="utf-8")
    for token in tokens:
        assert token not in text
        assert hashlib.sha256(token.encode()).hexdigest() in text
    data = json.loads(text)
    assert data["version"] == 1
    assert {"id", "name", "created", "last_seen", "token_hash"} == set(data["devices"][0])


def test_device_store_revoke(tmp_path):
    path = tmp_path / "devices.json"
    store = DeviceStore(path)
    keep, keep_token = store.add("Keep")
    gone, gone_token = store.add("Gone")
    assert store.revoke(gone.id) is True
    assert store.revoke(gone.id) is False
    assert store.revoke("no-such-id") is False
    assert store.verify(gone_token) is None
    assert store.verify(keep_token).id == keep.id
    reloaded = DeviceStore(path)
    assert reloaded.verify(gone_token) is None
    assert [d.id for d in reloaded.list()] == [keep.id]


def test_device_store_list_returns_copies(tmp_path):
    store = DeviceStore(tmp_path / "devices.json")
    device, token = store.add("Original")
    store.list()[0].name = "Hacked"
    store.verify(token).name = "Hacked"
    assert store.list()[0].name == "Original"
    assert store.get(device.id).name == "Original"
    assert store.get("nope") is None


def test_device_store_touch_is_throttled(tmp_path, monkeypatch):
    clock = FakeClock()
    path = tmp_path / "devices.json"
    store = DeviceStore(path, clock=clock)
    device, _ = store.add("Phone")
    saves = []
    real_write = security.write_json_atomic
    monkeypatch.setattr(security, "write_json_atomic",
                        lambda p, data: (saves.append(data), real_write(p, data)))

    store.touch(device.id)                       # first touch: saved
    assert len(saves) == 1
    first_seen = store.get(device.id).last_seen
    assert first_seen is not None
    assert json.loads(path.read_text())["devices"][0]["last_seen"] == first_seen

    clock.advance(30)
    store.touch(device.id)                       # within 60 s: memory only
    assert len(saves) == 1
    assert store.get(device.id).last_seen is not None

    clock.advance(31)
    store.touch(device.id)                       # 61 s after the save: saved again
    assert len(saves) == 2

    store.touch("unknown-device")                # ignored
    assert len(saves) == 2


def test_device_store_touch_never_raises(tmp_path, monkeypatch):
    store = DeviceStore(tmp_path / "devices.json")
    device, _ = store.add("Phone")

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(security, "write_json_atomic", boom)
    store.touch(device.id)                       # logged, not raised
    assert store.get(device.id).last_seen is not None


def test_device_store_add_failure_rolls_back(tmp_path, monkeypatch):
    store = DeviceStore(tmp_path / "devices.json")

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(security, "write_json_atomic", boom)
    with pytest.raises(OSError):
        store.add("Phone")
    assert store.list() == []


def test_device_store_revoke_failure_still_revokes(tmp_path, monkeypatch, caplog):
    store = DeviceStore(tmp_path / "devices.json")
    device, token = store.add("Phone")

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(security, "write_json_atomic", boom)
    with caplog.at_level(logging.ERROR, logger="phonecam.security"):
        assert store.revoke(device.id) is True
    assert store.verify(token) is None
    assert "could not be saved" in caplog.text


@pytest.mark.parametrize("content", ["{not json", "[]", '{"devices": "x"}', "null"])
def test_device_store_tolerates_bad_files(tmp_path, content):
    path = tmp_path / "devices.json"
    path.write_text(content, encoding="utf-8")
    store = DeviceStore(path)
    assert store.list() == []
    store.add("Phone")                           # and can recover by rewriting the file
    assert len(DeviceStore(path).list()) == 1


def test_device_store_skips_invalid_entries(tmp_path):
    path = tmp_path / "devices.json"
    good = {"id": "a1", "name": "Good\n", "created": "2026-01-01T00:00:00+00:00",
            "last_seen": None, "token_hash": "ab" * 32}
    bad_hash = dict(good, id="b2", token_hash="not-a-hash")
    missing = {"id": "c3", "name": "x"}
    path.write_text(json.dumps({"version": 1, "devices": [good, bad_hash, missing, 5]}))
    devices = DeviceStore(path).list()
    assert [(d.id, d.name) for d in devices] == [("a1", "Good")]


# ---------------------------------------------------------- PairingManager
@pytest.fixture
def pairing(tmp_path):
    clock = FakeClock()
    store = DeviceStore(tmp_path / "devices.json")
    return SimpleNamespace(clock=clock, store=store,
                           mgr=PairingManager(store, ttl=600, clock=clock))


def test_pairing_code_shape_and_rotation(pairing):
    code, expires = pairing.mgr.current()
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", code)          # token_urlsafe(16)
    assert expires == pairing.clock.now + 600
    assert pairing.mgr.current() == (code, expires)            # stable until used/expired
    new_code, _ = pairing.mgr.rotate()
    assert new_code != code
    assert pairing.mgr.redeem(code, "Old", "10.0.0.2") is None  # rotated-out code is dead


def test_pairing_success(pairing):
    code, _ = pairing.mgr.current()
    result = pairing.mgr.redeem(code, "  Pixel\t8‮ ", "192.168.43.20")
    assert result is not None
    device, token = result
    assert device.name == "Pixel 8"
    assert pairing.store.verify(token).id == device.id


def test_pairing_code_is_single_use(pairing):
    code, _ = pairing.mgr.current()
    assert pairing.mgr.redeem(code, "First", "192.168.43.20") is not None
    assert pairing.mgr.redeem(code, "Second", "192.168.43.21") is None
    assert len(pairing.store.list()) == 1
    assert pairing.mgr.current()[0] != code                     # auto-rotated after use


def test_pairing_code_expires(pairing):
    code, _ = pairing.mgr.current()
    pairing.clock.advance(599)
    assert pairing.mgr.current()[0] == code
    pairing.clock.advance(1)                                    # exactly at expiry
    assert pairing.mgr.redeem(code, "Late", "192.168.43.20") is None
    new_code, new_expiry = pairing.mgr.current()
    assert new_code != code and new_expiry == pairing.clock.now + 600
    assert pairing.mgr.redeem(new_code, "On time", "192.168.43.20") is not None


@pytest.mark.parametrize("bad", ["", "wrong", None, 123, "x" * 1000])
def test_pairing_wrong_codes(pairing, bad):
    pairing.mgr.current()
    assert pairing.mgr.redeem(bad, "Phone", "192.168.43.20") is None
    assert pairing.store.list() == []


def test_pairing_rate_limit_per_ip(pairing):
    code, _ = pairing.mgr.current()
    for i in range(5):
        assert pairing.mgr.redeem("wrong", "x", "192.168.43.66") is None
        pairing.clock.advance(10)
    # Now at t0+50: further wrong codes from this IP are refused.
    with pytest.raises(RateLimited) as info:
        pairing.mgr.redeem("wrong again", "x", "192.168.43.66")
    assert info.value.retry_after == 250                         # first failure at t0 + 300 s
    assert isinstance(info.value.retry_after, int)
    # A different phone is unaffected and can still pair with the code.
    assert pairing.mgr.redeem(code, "Good", "192.168.43.20") is not None
    # Once the oldest failure ages out, the blocked IP may try again.
    pairing.clock.advance(250)
    assert pairing.mgr.redeem("wrong", "x", "192.168.43.66") is None


def test_right_code_works_even_from_a_rate_limited_ip(pairing):
    # The real phone (often the only peer that can reach the laptop) must never be
    # locked out by wrong guesses, its own typos included.
    code, _ = pairing.mgr.current()
    for _ in range(5):
        pairing.mgr.redeem("wrong", "x", "192.168.43.66")
    with pytest.raises(RateLimited):
        pairing.mgr.redeem("wrong", "x", "192.168.43.66")
    assert pairing.mgr.redeem(code, "Phone", "192.168.43.66") is not None


def test_many_ips_cannot_lock_out_the_right_code(pairing):
    # There is no global failure limit: hosts flooding wrong codes don't block pairing.
    code, _ = pairing.mgr.current()
    for i in range(200):
        assert pairing.mgr.redeem("wrong", "x", f"192.168.{43 + i // 250}.{i % 250}") is None
    assert not hasattr(security, "MAX_FAILURES_TOTAL")
    assert pairing.mgr.redeem(code, "Phone", "192.168.43.5") is not None


def test_pairing_peek_never_creates_a_code(pairing):
    assert pairing.mgr.peek() is None                             # nothing made yet
    code, expires = pairing.mgr.rotate(ttl=180)
    assert expires == pairing.clock.now + 180
    assert pairing.mgr.peek() == (code, expires)
    assert pairing.mgr.redeem(code, "Phone", "192.168.43.20") is not None
    assert pairing.mgr.peek() is None                             # used: gone, no new one
    code2, _ = pairing.mgr.rotate(ttl=180)
    pairing.clock.advance(180)
    assert pairing.mgr.peek() is None                             # expired
    assert pairing.mgr.redeem(code2, "Late", "192.168.43.20") is None
    new_code, new_expires = pairing.mgr.current()                 # current() still auto-rotates
    assert new_code not in (code, code2) and new_expires == pairing.clock.now + 600


def test_rate_limited_attempts_do_not_extend_the_block(pairing):
    pairing.mgr.current()
    for _ in range(5):
        pairing.mgr.redeem("wrong", "x", "192.168.43.66")
    for _ in range(10):
        pairing.clock.advance(20)
        with pytest.raises(RateLimited):
            pairing.mgr.redeem("wrong", "x", "192.168.43.66")
    pairing.clock.advance(101)                                    # 301 s after the failures
    assert pairing.mgr.redeem("wrong", "x", "192.168.43.66") is None


def test_pairing_keeps_code_if_saving_fails(pairing, monkeypatch):
    code, _ = pairing.mgr.current()

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(security, "write_json_atomic", boom)
    with pytest.raises(OSError):
        pairing.mgr.redeem(code, "Phone", "192.168.43.20")
    monkeypatch.undo()
    assert pairing.mgr.redeem(code, "Phone", "192.168.43.20") is not None


# ------------------------------------------------------------- certificate
FINGERPRINT_RE = re.compile(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}")


@pytest.fixture
def fixed_ips(monkeypatch):
    ips = [{"ip": "192.168.43.10", "netmask": "255.255.255.0", "interface": "Wi-Fi"},
           {"ip": "172.20.16.1", "netmask": "255.255.240.0", "interface": "vEthernet (WSL)"}]
    monkeypatch.setattr(security, "list_local_ipv4", lambda: [dict(i) for i in ips])
    return ips


def load_cert(info: CertInfo) -> x509.Certificate:
    return x509.load_pem_x509_certificate(info.cert_path.read_bytes())


def test_certificate_generation(tmp_path, fixed_ips):
    before = datetime.now(timezone.utc)
    info = ensure_certificate(tmp_path / "tls", "My-Laptop")
    assert info.cert_path.parent == tmp_path / "tls" == info.key_path.parent
    cert = load_cert(info)

    key = serialization.load_pem_private_key(info.key_path.read_bytes(), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1"
    assert b"ENCRYPTED" not in info.key_path.read_bytes()
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA256)
    # Generic name: the certificate (sent to anyone who connects) must not identify the laptop.
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "PhoneCam"
    assert cert.issuer == cert.subject

    bc = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    assert bc.critical and bc.value.ca is False
    ku = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert ku.digital_signature and not ku.key_cert_sign and not ku.key_encipherment
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]

    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["localhost"]
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("127.0.0.1")]
    pem = info.cert_path.read_bytes()
    assert b"My-Laptop" not in pem and b"my-laptop" not in pem.lower()
    der_text = cert.public_bytes(serialization.Encoding.DER)
    assert b"my-laptop" not in der_text.lower()
    assert ipaddress.ip_address("192.168.43.10").packed not in der_text

    assert cert.not_valid_after_utc - cert.not_valid_before_utc == timedelta(days=730)
    assert before - timedelta(days=1, seconds=5) <= cert.not_valid_before_utc <= before - timedelta(hours=23)

    der = cert.public_bytes(serialization.Encoding.DER)
    assert FINGERPRINT_RE.fullmatch(info.fingerprint)
    assert info.fingerprint == ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


def test_certificate_is_reused_even_if_ips_change(tmp_path, fixed_ips):
    first = ensure_certificate(tmp_path, "laptop")
    cert_bytes, key_bytes = first.cert_path.read_bytes(), first.key_path.read_bytes()
    fixed_ips[0]["ip"] = "10.42.7.35"                     # hotspot gave a new address
    second = ensure_certificate(tmp_path, "laptop")
    assert second.fingerprint == first.fingerprint
    assert second.cert_path.read_bytes() == cert_bytes
    assert second.key_path.read_bytes() == key_bytes


def _write_cert(info_dir: Path, key, not_after_days: float, not_before_days: float = -1) -> None:
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "old")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now + timedelta(days=not_before_days))
            .not_valid_after(now + timedelta(days=not_after_days))
            .sign(key, hashes.SHA256()))
    (info_dir / security.CERT_FILE).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (info_dir / security.KEY_FILE).write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))


def test_certificate_regenerated_when_expiring_soon(tmp_path, fixed_ips):
    key = ec.generate_private_key(ec.SECP256R1())
    _write_cert(tmp_path, key, not_after_days=10)
    old = (tmp_path / security.CERT_FILE).read_bytes()
    info = ensure_certificate(tmp_path, "laptop")
    assert info.cert_path.read_bytes() != old
    assert load_cert(info).not_valid_after_utc > datetime.now(timezone.utc) + timedelta(days=700)


def test_certificate_kept_when_not_expiring_soon(tmp_path, fixed_ips):
    key = ec.generate_private_key(ec.SECP256R1())
    _write_cert(tmp_path, key, not_after_days=60)
    old = (tmp_path / security.CERT_FILE).read_bytes()
    info = ensure_certificate(tmp_path, "laptop")
    assert info.cert_path.read_bytes() == old


def test_certificate_regenerated_when_not_yet_valid(tmp_path, fixed_ips):
    key = ec.generate_private_key(ec.SECP256R1())
    _write_cert(tmp_path, key, not_after_days=400, not_before_days=5)
    old = (tmp_path / security.CERT_FILE).read_bytes()
    assert ensure_certificate(tmp_path, "laptop").cert_path.read_bytes() != old


def test_certificate_regenerated_on_key_mismatch(tmp_path, fixed_ips):
    _write_cert(tmp_path, ec.generate_private_key(ec.SECP256R1()), not_after_days=400)
    other = ec.generate_private_key(ec.SECP256R1())
    (tmp_path / security.KEY_FILE).write_bytes(other.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    info = ensure_certificate(tmp_path, "laptop")
    cert = load_cert(info)
    key = serialization.load_pem_private_key(info.key_path.read_bytes(), password=None)
    spki = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    assert cert.public_key().public_bytes(*spki) == key.public_key().public_bytes(*spki)
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "PhoneCam"


@pytest.mark.parametrize("breakage", ["garbage_cert", "garbage_key", "missing_key", "missing_cert"])
def test_certificate_regenerated_when_unusable(tmp_path, fixed_ips, breakage):
    first = ensure_certificate(tmp_path, "laptop")
    if breakage == "garbage_cert":
        first.cert_path.write_text("-----BEGIN CERTIFICATE-----\nnope\n")
    elif breakage == "garbage_key":
        first.key_path.write_bytes(b"\x00\x01")
    elif breakage == "missing_key":
        first.key_path.unlink()
    else:
        first.cert_path.unlink()
    second = ensure_certificate(tmp_path, "laptop")
    assert second.fingerprint != first.fingerprint
    make_ssl_context(second)                                  # usable pair again


@pytest.mark.parametrize("hostname", ["Laptop With Spaces", "", "localhost", "bücher-pc", "h" * 80])
def test_certificate_never_contains_the_hostname(tmp_path, fixed_ips, hostname):
    info = ensure_certificate(tmp_path, hostname)
    cert = load_cert(info)
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "PhoneCam"
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["localhost"]


def test_certificate_does_not_need_the_interface_list(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("psutil broke")
    monkeypatch.setattr(security, "list_local_ipv4", boom)
    info = ensure_certificate(tmp_path, "laptop")
    san = load_cert(info).extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("127.0.0.1")]


def test_make_ssl_context(tmp_path, fixed_ips):
    ctx = make_ssl_context(ensure_certificate(tmp_path, "laptop"))
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.protocol == ssl.PROTOCOL_TLS_SERVER
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2


# ----------------------------------------------------------------- network
def test_list_local_ipv4(fake_ifaces):
    result = list_local_ipv4()
    assert result == [
        {"ip": "192.168.43.10", "netmask": "255.255.255.0", "interface": "Wi-Fi"},
        {"ip": "100.64.1.2", "netmask": "255.255.255.0", "interface": "Hotspot CGNAT"},
        {"ip": "172.20.16.1", "netmask": "255.255.240.0", "interface": "vEthernet (WSL)"},
    ]
    result[0]["ip"] = "changed"                               # callers get copies
    assert list_local_ipv4()[0]["ip"] == "192.168.43.10"


def test_list_local_ipv4_survives_psutil_errors(monkeypatch):
    def boom():
        raise OSError("no access")
    monkeypatch.setattr(security.psutil, "net_if_addrs", boom)
    security.clear_interface_cache()
    assert list_local_ipv4() == []
    assert PeerFilter().is_allowed("127.0.0.1") is True
    assert PeerFilter().is_allowed("192.168.43.20") is False


def test_interface_list_is_cached(fake_ifaces, monkeypatch):
    pf = PeerFilter()
    for _ in range(50):
        pf.is_allowed("192.168.43.1")
        list_local_ipv4()
    assert fake_ifaces.calls["scans"] == 1
    # A new hotspot appears; it is picked up once the cache expires.
    fake_ifaces.data["Wi-Fi"] = (True, [addr(V4, "10.42.7.35", "255.255.255.0")])
    fake_ifaces.gateways[:] = ["10.42.7.22"]
    assert pf.is_allowed("10.42.7.22") is False             # still cached
    monkeypatch.setattr(security, "IFACE_CACHE_S", 0.0)
    assert pf.is_allowed("10.42.7.22") is True
    assert pf.is_allowed("192.168.43.1") is False


# Hotspot mode (the default): only the phone that is this laptop's gateway.
@pytest.mark.parametrize("ip, allowed", [
    ("127.0.0.1", True), ("127.8.9.10", True), ("::1", True), ("[::1]", True),   # loopback
    ("192.168.43.10", True), ("172.20.16.1", True),                             # this laptop
    ("192.168.43.1", True), ("::ffff:192.168.43.1", True),                     # the hotspot phone
    ("192.168.43.22", False), ("192.168.43.255", False),                       # others on that Wi-Fi
    ("172.20.20.5", False), ("100.64.1.77", False),                            # other subnets
    ("192.168.44.22", False), ("10.1.2.3", False), ("172.16.0.1", False),       # other private
    ("10.0.0.6", False),                                                        # iface is down
    ("8.8.8.8", False), ("203.0.113.7", False),                                 # public (even on-link)
    ("169.254.21.10", False),                                                   # IPv4 link-local
    ("fe80::1", False), ("fe80::abcd%12", False),                               # IPv6: never
    ("fd12:3456:789a:1::99", False), ("2001:db8::99", False),
    ("", False), ("not-an-ip", False), (None, False), ("192.168.43", False),
])
def test_peer_filter_hotspot_mode(fake_ifaces, ip, allowed):
    assert PeerFilter().is_allowed(ip) is allowed


def test_peer_filter_gateway_must_be_on_a_local_subnet(fake_ifaces):
    # A gateway address that isn't on-link (or is public) doesn't open the door.
    fake_ifaces.gateways[:] = ["192.168.99.1", "203.0.113.1"]
    security.clear_interface_cache()
    assert PeerFilter().is_allowed("192.168.99.1") is False
    assert PeerFilter().is_allowed("203.0.113.1") is False
    assert PeerFilter().is_allowed("192.168.43.1") is False


def test_peer_filter_no_gateway_allows_only_this_laptop(fake_ifaces):
    fake_ifaces.gateways.clear()
    security.clear_interface_cache()
    pf = PeerFilter()
    assert pf.is_allowed("127.0.0.1") and pf.is_allowed("192.168.43.10")
    assert not pf.is_allowed("192.168.43.1") and not pf.is_allowed("192.168.43.22")


# Same-Wi-Fi mode (setting "Allow phones on the same Wi-Fi"): the whole local subnet.
@pytest.mark.parametrize("ip, allowed", [
    ("127.0.0.1", True), ("127.8.9.10", True), ("::1", True), ("[::1]", True),   # loopback
    ("192.168.43.22", True), ("192.168.43.255", True),                         # same subnet
    ("::ffff:192.168.43.22", True),                                             # v4-mapped
    ("172.20.20.5", True),                                                      # other up iface
    ("100.64.1.77", True),                                                      # CGNAT subnet
    ("192.168.44.22", False), ("10.1.2.3", False), ("172.16.0.1", False),       # other private
    ("10.0.0.6", False),                                                        # iface is down
    ("8.8.8.8", False), ("203.0.113.7", False),                                 # public (even on-link)
    ("169.254.21.10", False),                                                   # IPv4 link-local
    ("fe80::1", True), ("fe80::abcd%12", True),                                 # IPv6 link-local
    ("fd12:3456:789a:1::99", True), ("fd12:3456:789a:2::99", False),            # ULA in/out prefix
    ("2001:db8::99", False),                                                    # global IPv6
    ("", False), ("not-an-ip", False), (None, False), ("192.168.43", False),
])
def test_peer_filter_subnet_mode(fake_ifaces, ip, allowed):
    assert PeerFilter(allow_subnet=True).is_allowed(ip) is allowed


def test_peer_filter_ipv6_link_local_needs_local_link_local(fake_ifaces):
    fake_ifaces.data["Wi-Fi"] = (True, [addr(V4, "192.168.43.10", "255.255.255.0")])
    security.clear_interface_cache()
    assert PeerFilter(allow_subnet=True).is_allowed("fe80::1") is False


def test_peer_filter_setting_applies_at_once(fake_ifaces):
    setting = {"allow_lan": False}
    pf = PeerFilter(allow_subnet=lambda: setting["allow_lan"])
    assert pf.is_allowed("192.168.43.22") is False
    setting["allow_lan"] = True
    assert pf.is_allowed("192.168.43.22") is True
    def broken():
        raise RuntimeError("config gone")
    assert PeerFilter(allow_subnet=broken).is_allowed("192.168.43.22") is False   # fails closed


def test_default_gateway_reader_on_this_os():
    # The real ctypes reader (read-only API): never raises, returns unique IPv4 addresses.
    result = REAL_SCAN_GATEWAYS()
    assert isinstance(result, list)
    assert all(isinstance(a, ipaddress.IPv4Address) and not a.is_unspecified for a in result)
    assert len(set(result)) == len(result)


class FakeUdpSocket:
    result: object = "192.168.43.10"

    def __init__(self, *_args):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def connect(self, address):
        assert address == ("8.8.8.8", 80)
        if isinstance(self.result, Exception):
            raise self.result

    def getsockname(self):
        return (self.result, 54321)


@pytest.mark.parametrize("udp_result, expected", [
    ("192.168.43.10", "192.168.43.10"),            # default-route address
    ("10.42.7.35", "10.42.7.35"),            # private, even if not cached yet
    (OSError("network unreachable"), "192.168.43.10"),   # fallback: first local address
    ("203.0.113.5", "192.168.43.10"),              # public address: fall back
    ("0.0.0.0", "192.168.43.10"),
])
def test_primary_ipv4(fake_ifaces, monkeypatch, udp_result, expected):
    monkeypatch.setattr(FakeUdpSocket, "result", udp_result)
    monkeypatch.setattr(security.socket, "socket", FakeUdpSocket)
    assert primary_ipv4() == expected


def test_primary_ipv4_none_without_network(fake_ifaces, monkeypatch):
    fake_ifaces.data.clear()
    monkeypatch.setattr(FakeUdpSocket, "result", OSError("unreachable"))
    monkeypatch.setattr(security.socket, "socket", FakeUdpSocket)
    assert primary_ipv4() is None
