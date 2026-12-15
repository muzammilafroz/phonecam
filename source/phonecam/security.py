"""Pairing, device tokens, the TLS certificate and "who may connect" checks.

* ``DeviceStore`` keeps the list of paired phones. Each phone holds a random
  256-bit token; the laptop stores only its SHA-256, so the devices file is
  useless to anyone who copies it.
* ``PairingManager`` owns the one-time code shown as a QR code on the laptop
  screen. Codes are single use, expire, and wrong guesses are rate limited.
* ``ensure_certificate`` / ``make_ssl_context`` give the phone server a
  self-signed certificate generated on this laptop (the key never leaves it).
* ``list_local_ipv4`` / ``primary_ipv4`` / ``PeerFilter`` describe the local
  network and decide which peers may talk to the phone server at all.

Nothing in this module ever logs a token or a pairing code.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
import unicodedata
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Union

import psutil
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .config import write_json_atomic

log = logging.getLogger(__name__)

# ----------------------------------------------------------------- tunables
TOKEN_BYTES = 32                 # device token entropy (256 bits)
PAIR_CODE_BYTES = 16             # pairing code entropy (128 bits)
PAIR_TTL_S = 600                 # pairing code lifetime
TOUCH_SAVE_INTERVAL_S = 60.0     # devices.json is rewritten by touch() at most this often
FAILURE_WINDOW_S = 300.0         # rate-limit window for wrong pairing codes
MAX_FAILURES_PER_IP = 5
# (There is deliberately no global failure limit: a single-use, expiring 128-bit code
# can't be guessed, and a global limit would let a few hosts lock out the real phone.)
MAX_NAME_LEN = 60
DEFAULT_DEVICE_NAME = "Phone"
MAX_TOKEN_LEN = 512              # longer "tokens" are rejected without hashing
MAX_CODE_LEN = 128

CERT_FILE = "phonecam-cert.pem"
KEY_FILE = "phonecam-key.pem"
CERT_VALID_DAYS = 730            # Apple rejects server certificates valid > 825 days
CERT_RENEW_BEFORE_DAYS = 30

IFACE_CACHE_S = 5.0              # network interface list is re-read at most this often

DEVICES_FILE_VERSION = 1

_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
_IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

# "Private" for PhoneCam's purposes: RFC 1918 plus carrier-grade NAT space,
# which some phone hotspots hand out.
_PRIVATE_V4_NETS = tuple(ipaddress.ip_network(n) for n in
                         ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"))
_ULA_NET = ipaddress.ip_network("fc00::/7")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sanitize_device_name(name: object) -> str:
    """Make a phone-supplied name safe to show in the panel and logs.

    Control characters become spaces, invisible formatting characters (for
    example right-to-left overrides) are dropped, runs of whitespace collapse
    to one space, and the result is cut to 60 characters. Empty -> "Phone".
    """
    if not isinstance(name, str):
        return DEFAULT_DEVICE_NAME
    name = unicodedata.normalize("NFC", name[: MAX_NAME_LEN * 8])
    out = []
    for ch in name:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Zl", "Zp"):
            out.append(" ")
        elif cat in ("Cf", "Cs", "Co", "Cn"):
            continue
        else:
            out.append(ch)
    cleaned = " ".join("".join(out).split())[:MAX_NAME_LEN].rstrip()
    return cleaned or DEFAULT_DEVICE_NAME


# ================================================================== devices
@dataclass
class Device:
    id: str
    name: str
    created: str                 # UTC ISO-8601
    last_seen: str | None        # UTC ISO-8601, None until the first connection
    token_hash: str              # sha256 hex of the raw token; the raw token is never stored


class DeviceStore:
    """Paired phones, persisted to ``path`` (normally ``devices.json``).

    Thread-safe. Methods return copies, so callers cannot mutate the store.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._path = Path(path)
        self._clock = clock
        self._lock = threading.RLock()
        self._devices: dict[str, Device] = {}
        self._last_touch_save: float | None = None
        self._dirty = False          # in-memory changes that failed to reach the disk
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("Could not read the list of paired phones (%s). "
                        "Phones will need to be paired again.", exc)
            return
        entries = raw.get("devices") if isinstance(raw, dict) else raw
        if not isinstance(entries, list):
            return
        for entry in entries:
            device = self._parse_entry(entry)
            if device is not None:
                self._devices[device.id] = device

    @staticmethod
    def _parse_entry(entry: object) -> Device | None:
        if not isinstance(entry, dict):
            return None
        try:
            dev_id, name, created = entry["id"], entry["name"], entry["created"]
            token_hash = entry["token_hash"]
            last_seen = entry.get("last_seen")
        except KeyError:
            return None
        if not all(isinstance(v, str) and v for v in (dev_id, created, token_hash)):
            return None
        if not _SHA256_HEX_RE.fullmatch(token_hash):
            return None
        if last_seen is not None and not isinstance(last_seen, str):
            last_seen = None
        return Device(id=dev_id, name=sanitize_device_name(name), created=created,
                      last_seen=last_seen, token_hash=token_hash)

    def _save(self) -> None:
        """Write the file (caller holds the lock). Raises OSError on failure."""
        data = {"version": DEVICES_FILE_VERSION,
                "devices": [asdict(d) for d in self._devices.values()]}
        try:
            write_json_atomic(self._path, data)
        except OSError:
            self._dirty = True
            raise
        self._dirty = False

    # ------------------------------------------------------------------- API
    def add(self, name: str) -> tuple[Device, str]:
        """Register a new phone. Returns (device, raw_token); the raw token is
        handed to the phone once and never stored. Raises OSError if the
        device list cannot be saved (the device is then not added)."""
        token = secrets.token_urlsafe(TOKEN_BYTES)
        with self._lock:
            dev_id = secrets.token_hex(8)
            while dev_id in self._devices:
                dev_id = secrets.token_hex(8)
            device = Device(id=dev_id, name=sanitize_device_name(name), created=_utc_now_iso(),
                            last_seen=None, token_hash=_hash_token(token))
            self._devices[dev_id] = device
            try:
                self._save()
            except OSError:
                del self._devices[dev_id]
                raise
            return replace(device), token

    def verify(self, token: str) -> Device | None:
        """Return the device owning ``token`` or None. Compares against every
        device with hmac.compare_digest so timing reveals nothing useful."""
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LEN:
            return None
        digest = _hash_token(token)
        found: Device | None = None
        with self._lock:
            for device in self._devices.values():
                if hmac.compare_digest(device.token_hash, digest):
                    found = device
            return replace(found) if found is not None else None

    def get(self, device_id: str) -> Device | None:
        with self._lock:
            device = self._devices.get(device_id)
            return replace(device) if device is not None else None

    def touch(self, device_id: str) -> None:
        """Record that a device connected now. The in-memory time is always
        updated; the file is rewritten at most once per TOUCH_SAVE_INTERVAL_S.
        Never raises (a full disk must not break streaming)."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                return
            device.last_seen = _utc_now_iso()
            now = self._clock()
            if (self._last_touch_save is not None
                    and now - self._last_touch_save < TOUCH_SAVE_INTERVAL_S):
                return
            self._last_touch_save = now
            try:
                self._save()
            except OSError as exc:
                log.warning("Could not save the paired phones list: %s", exc)

    def revoke(self, device_id: str) -> bool:
        """Forget a device; its token stops working immediately. Returns False
        if there was no such device. If the file cannot be written the device
        stays revoked for this run and the error is logged (and retried on
        the next save)."""
        with self._lock:
            device = self._devices.pop(device_id, None)
            if device is None:
                return False
            try:
                self._save()
            except OSError as exc:
                log.error("Phone %r was removed, but the change could not be saved (%s). "
                          "It may reappear after PhoneCam restarts.", device.name, exc)
            return True

    def list(self) -> list[Device]:
        with self._lock:
            return sorted((replace(d) for d in self._devices.values()), key=lambda d: d.created)


# ================================================================== pairing
class RateLimited(Exception):
    """Too many wrong pairing codes; ``retry_after`` is in whole seconds."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"Too many wrong pairing codes. Try again in {self.retry_after} seconds.")


class PairingManager:
    """One active pairing code shown as a QR on the laptop.

    Code = secrets.token_urlsafe(16). Single use, expires after ``ttl``
    seconds (or the ttl given to rotate()); current() rotates automatically
    when used/expired, peek() never makes a code. redeem() compares in
    constant time and checks the code before any limit, so the right code is
    never refused; wrong codes are limited to 5 per IP per 5 minutes
    (RateLimited). Thread-safe.
    """

    def __init__(self, devices: DeviceStore, ttl: int = PAIR_TTL_S,
                 clock: Callable[[], float] = time.time) -> None:
        self._devices = devices
        self._ttl = float(ttl)
        self._clock = clock
        self._lock = threading.Lock()
        self._code = ""
        self._expires_at = 0.0
        self._used = True                       # forces a fresh code on first use
        self._failures: deque[tuple[float, str]] = deque()   # (time, ip), oldest first

    def current(self) -> tuple[str, float]:
        """(code, expires_at). Makes a new code if the old one was used or expired."""
        with self._lock:
            if self._used or not self._code or self._clock() >= self._expires_at:
                return self._rotate_locked(None)
            return self._code, self._expires_at

    def peek(self) -> tuple[str, float] | None:
        """(code, expires_at) of the code that can be used right now, or None.
        Never makes a new code (the panel only shows a code the user asked for)."""
        with self._lock:
            if self._used or not self._code or self._clock() >= self._expires_at:
                return None
            return self._code, self._expires_at

    def rotate(self, ttl: float | None = None) -> tuple[str, float]:
        """Invalidate the current code and make a new one (valid ``ttl`` seconds,
        default: the manager's ttl)."""
        with self._lock:
            return self._rotate_locked(ttl)

    def _rotate_locked(self, ttl: float | None) -> tuple[str, float]:
        self._code = secrets.token_urlsafe(PAIR_CODE_BYTES)
        self._expires_at = self._clock() + (self._ttl if ttl is None else max(1.0, float(ttl)))
        self._used = False
        return self._code, self._expires_at

    def _check_rate_limit_locked(self, now: float, remote_ip: str) -> None:
        cutoff = now - FAILURE_WINDOW_S
        while self._failures and self._failures[0][0] <= cutoff:
            self._failures.popleft()
        per_ip = [t for t, ip in self._failures if ip == remote_ip]
        if len(per_ip) >= MAX_FAILURES_PER_IP:
            # Unblocked once enough of this IP's failures have aged out.
            raise RateLimited(math.ceil(per_ip[-MAX_FAILURES_PER_IP] + FAILURE_WINDOW_S - now))

    def redeem(self, code: str, device_name: str, remote_ip: str) -> tuple[Device, str] | None:
        """Pair a new device if ``code`` is the current, unused, unexpired code.

        Returns (device, raw_token), or None for a wrong/expired/used code.
        The code is checked first: the right code always works. A wrong code
        raises RateLimited while the caller's IP is over the failure limit
        (that attempt is not counted). Raises OSError if the new device cannot
        be saved; the code then stays valid.
        """
        with self._lock:
            now = self._clock()
            valid = (isinstance(code, str) and 0 < len(code) <= MAX_CODE_LEN
                     and bool(self._code) and not self._used and now < self._expires_at
                     and hmac.compare_digest(code.encode("utf-8"), self._code.encode("ascii")))
            if valid:
                result = self._devices.add(device_name)
                self._used = True
                return result
            self._check_rate_limit_locked(now, remote_ip)
            self._failures.append((now, remote_ip))
            return None


# ============================================================== certificate
@dataclass
class CertInfo:
    cert_path: Path
    key_path: Path
    fingerprint: str             # "AB:CD:…" SHA-256 of the DER certificate


def cert_fingerprint(cert: x509.Certificate) -> str:
    return ":".join(f"{b:02X}" for b in cert.fingerprint(hashes.SHA256()))


CERT_COMMON_NAME = "PhoneCam"


def _san_entries() -> list[x509.GeneralName]:
    """Deliberately generic: no hostname and no list of the laptop's addresses, so the
    certificate (sent to anyone who opens a TLS connection) doesn't identify the laptop
    or the networks it was on. Browsers ignore the names of a self-signed certificate
    the user accepted anyway."""
    return [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]


def _write_bytes_atomic(path: Path, data: bytes, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if private:
            os.chmod(tmp, 0o600)  # POSIX only; on Windows %APPDATA% is already per-user
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_reusable_certificate(cert_path: Path, key_path: Path) -> x509.Certificate | None:
    """The existing certificate if it is still fine to use, else None."""
    if not cert_path.is_file() or not key_path.is_file():
        return None
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        log.info("Existing TLS certificate is unreadable (%s); making a new one.", exc)
        return None
    spki = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if cert.public_key().public_bytes(*spki) != key.public_key().public_bytes(*spki):
        log.info("TLS certificate and key do not match; making a new certificate.")
        return None
    now = datetime.now(timezone.utc)
    if cert.not_valid_after_utc - now < timedelta(days=CERT_RENEW_BEFORE_DAYS):
        log.info("TLS certificate expires soon; making a new one.")
        return None
    if cert.not_valid_before_utc > now:
        log.info("TLS certificate is not valid yet (clock changed?); making a new one.")
        return None
    return cert


def _generate_certificate(cert_path: Path, key_path: Path) -> x509.Certificate:
    key = ec.generate_private_key(ec.SECP256R1())
    common_name = CERT_COMMON_NAME
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "PhoneCam"),
    ])
    not_before = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_before + timedelta(days=CERT_VALID_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(_san_entries()), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    # Key first: a crash in between leaves a mismatched pair, which the next
    # start detects and regenerates.
    _write_bytes_atomic(key_path, key_pem, private=True)
    _write_bytes_atomic(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    log.info("Created a new TLS certificate for %s.", common_name)
    return cert


def ensure_certificate(directory: Path, hostname: str = "") -> CertInfo:
    """ECDSA P-256 self-signed cert, CN 'PhoneCam', SAN: DNS localhost and IP
    127.0.0.1 only (``hostname`` is no longer put in the certificate: it would
    let anyone who connects identify and track the laptop), valid 2 years.
    Existing files are reused unless missing, unparsable, mismatched or
    expiring within 30 days (an IP change does NOT regenerate — the phone would
    have to accept the browser warning again; older certificates that still
    name the laptop are replaced at their normal renewal). The key is written
    PEM, unencrypted, only inside ``directory`` (the data folder)."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = directory / CERT_FILE, directory / KEY_FILE
    cert = _load_reusable_certificate(cert_path, key_path)
    if cert is None:
        cert = _generate_certificate(cert_path, key_path)
    return CertInfo(cert_path=cert_path, key_path=key_path, fingerprint=cert_fingerprint(cert))


def make_ssl_context(cert: CertInfo) -> ssl.SSLContext:
    """Server-side TLS context (TLS 1.2 or newer) for the phone server."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert.cert_path), keyfile=str(cert.key_path))
    return ctx


# ================================================================== network
@dataclass(frozen=True)
class _Iface:
    name: str
    address: _IPAddress
    network: _IPNetwork


def _is_private_v4(addr: _IPAddress) -> bool:
    return addr.version == 4 and any(addr in net for net in _PRIVATE_V4_NETS)


def _parse_ip(value: object) -> _IPAddress | None:
    """Parse a peer address ("10.0.0.2", "fe80::1%12", "[::1]", "::ffff:10.0.0.2")."""
    if not isinstance(value, str) or not value.strip():
        return None
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.split("%", 1)[0]          # drop an IPv6 zone id
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _scan_interfaces() -> list[_Iface]:
    """Read the addresses of all interfaces that are up (no caching)."""
    try:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
    except Exception as exc:
        log.warning("Could not read the network interfaces: %s", exc)
        return []
    result: list[_Iface] = []
    for name, entries in addrs.items():
        st = stats.get(name)
        if st is not None and not st.isup:
            continue
        for entry in entries:
            if entry.family not in (socket.AF_INET, socket.AF_INET6):
                continue
            addr = _parse_ip(entry.address)
            if addr is None or addr.version != (4 if entry.family == socket.AF_INET else 6):
                continue
            # Windows reports no IPv6 prefix length; assume the usual /64. A
            # missing IPv4 netmask (not seen in practice) is treated as /24.
            default_prefix = 24 if addr.version == 4 else 64
            try:
                network = ipaddress.ip_network(f"{addr}/{entry.netmask or default_prefix}",
                                               strict=False)
            except ValueError:
                network = ipaddress.ip_network(f"{addr}/{default_prefix}", strict=False)
            result.append(_Iface(name=name, address=addr, network=network))
    return result


def _scan_default_gateways() -> list[_IPAddress]:
    """IPv4 next hops of the default routes (0.0.0.0/0), from the Windows routing
    table (iphlpapi GetIpForwardTable; no caching). On a phone hotspot this is the
    phone itself. Returns [] off Windows or on any error."""
    import ctypes
    import struct

    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
    except (AttributeError, OSError):
        return []
    fn = iphlpapi.GetIpForwardTable
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_long]
    fn.restype = ctypes.c_ulong
    size = ctypes.c_ulong(0)
    buf = None
    for _ in range(4):                           # the table can grow between calls
        rc = fn(buf, ctypes.byref(size), 0)
        if rc == 0:
            break
        if rc != 122 or size.value <= 0:         # 122 = ERROR_INSUFFICIENT_BUFFER
            if rc != 232:                        # 232 = ERROR_NO_DATA (no routes)
                log.debug("GetIpForwardTable failed: %d", rc)
            return []
        buf = ctypes.create_string_buffer(size.value + 1024)
        size = ctypes.c_ulong(len(buf))
    else:
        return []
    if buf is None:
        return []
    raw = buf.raw
    # MIB_IPFORWARDTABLE: DWORD count, then rows of 14 DWORDs (MIB_IPFORWARDROW).
    # Addresses are stored in network byte order.
    count = struct.unpack_from("<I", raw, 0)[0]
    row_size = 14 * 4
    count = min(count, (len(raw) - 4) // row_size)
    result: list[_IPAddress] = []
    for i in range(count):
        dest, mask, _policy, next_hop = struct.unpack_from("<IIII", raw, 4 + i * row_size)
        if dest != 0 or mask != 0 or next_hop == 0:
            continue
        addr = ipaddress.IPv4Address(struct.pack("<I", next_hop))
        if addr not in result:
            result.append(addr)
    return result


class _InterfaceCache:
    """Thread-safe interface list and default gateways, re-read at most every
    IFACE_CACHE_S seconds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value: list[_Iface] = []
        self._gateways: list[_IPAddress] = []
        self._stamp: float | None = None

    def _refresh_locked(self) -> None:
        now = time.monotonic()
        if self._stamp is None or now - self._stamp >= IFACE_CACHE_S:
            self._value = _scan_interfaces()
            try:
                self._gateways = _scan_default_gateways()
            except Exception as exc:     # never break the filter over this
                log.warning("Could not read the default gateway: %s", exc)
                self._gateways = []
            self._stamp = now

    def get(self) -> list[_Iface]:
        with self._lock:
            self._refresh_locked()
            return self._value

    def gateways(self) -> list[_IPAddress]:
        with self._lock:
            self._refresh_locked()
            return self._gateways

    def clear(self) -> None:
        with self._lock:
            self._stamp = None


_IFACES = _InterfaceCache()


def clear_interface_cache() -> None:
    """Forget the cached interface list (tests; or after a known network change)."""
    _IFACES.clear()


def default_gateways() -> list[str]:
    """IPv4 default gateways (cached like the interface list)."""
    return [str(a) for a in _IFACES.gateways()]


_PREFERRED_IFACE = re.compile(r"wi-?fi|wlan|wireless", re.I)
_VIRTUAL_IFACE = re.compile(
    r"vethernet|virtualbox|vmware|hyper-v|wsl|docker|loopback|bluetooth|tap|tun|vpn|"
    r"zerotier|tailscale|hamachi|npcap", re.I)


def _iface_rank(name: str) -> int:
    if _PREFERRED_IFACE.search(name):
        return 0
    if _VIRTUAL_IFACE.search(name):
        return 2
    return 1


def list_local_ipv4() -> list[dict]:
    """[{"ip", "netmask", "interface"}] for interfaces that are up and have a
    private address (not loopback / link-local). Wi-Fi first, virtual adapters last."""
    result: list[dict] = []
    seen: set[str] = set()
    for iface in _IFACES.get():
        addr = iface.address
        if addr.version != 4 or addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            continue
        if not _is_private_v4(addr) or str(addr) in seen:
            continue
        seen.add(str(addr))
        result.append({"ip": str(addr), "netmask": str(iface.network.netmask),
                       "interface": iface.name})
    result.sort(key=lambda item: _iface_rank(item["interface"]))   # stable
    return result


def primary_ipv4() -> str | None:
    """The address phones should use: the one on the default route (found by
    "connecting" a UDP socket, which sends no packets), else the first private
    local address, else None."""
    ip: str | None = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
    except OSError:
        ip = None
    addr = _parse_ip(ip)
    if addr is not None and _is_private_v4(addr):
        return str(addr)
    candidates = list_local_ipv4()
    return candidates[0]["ip"] if candidates else None


class PeerFilter:
    """Decides which peers may use the phone server.

    Loopback and this laptop's own addresses are always allowed.

    Default (hotspot mode, ``allow_subnet`` false): the only other peer allowed
    is the phone whose hotspot the laptop is on, i.e. a private IPv4 address
    (RFC 1918 or 100.64/10) that is a current default gateway AND inside the
    subnet of a local interface. Other devices on the same Wi-Fi (a café, a
    hotel, a shared home network) can't even open the pairing page. IPv6 peers
    are refused (Android hotspots hand out IPv4 to the laptop; the phone page
    uses the IPv4 address).

    Same-Wi-Fi mode (``allow_subnet`` true, the panel's "Allow phones on the
    same Wi-Fi" setting): any private IPv4 peer inside a local interface subnet;
    IPv6 link-local peers when this laptop has a link-local address, ULA peers
    only inside a local ULA prefix; global addresses never.

    ``allow_subnet`` may be a callable so a setting change applies at once.
    Interface and gateway lists are refreshed at most every 5 s.
    """

    def __init__(self, allow_subnet: bool | Callable[[], bool] = False) -> None:
        self._allow_subnet = allow_subnet

    def subnet_mode(self) -> bool:
        value = self._allow_subnet
        try:
            return bool(value() if callable(value) else value)
        except Exception:
            return False

    def is_allowed(self, ip: str) -> bool:
        addr = _parse_ip(ip)
        if addr is None:
            return False
        if addr.is_loopback:
            return True
        ifaces = _IFACES.get()
        if any(iface.address == addr for iface in ifaces):
            return True                       # this laptop itself
        in_local_subnet = addr.version == 4 and _is_private_v4(addr) and any(
            iface.address.version == 4 and _is_private_v4(iface.address)
            and addr in iface.network
            for iface in ifaces)
        if not self.subnet_mode():
            return in_local_subnet and addr in _IFACES.gateways()
        if addr.version == 4:
            return in_local_subnet
        if addr.is_link_local:
            return any(i.address.version == 6 and i.address.is_link_local for i in ifaces)
        if addr in _ULA_NET:
            return any(i.address.version == 6 and i.address in _ULA_NET and addr in i.network
                       for i in ifaces)
        return False
