"""Create PhoneCam for Android's permanent signing key, outside the repository.

Run this ONCE, on your own computer (it works on Windows with PhoneCam's own Python):

    "%LOCALAPPDATA%\\PhoneCam\\venv\\Scripts\\python.exe" source\\android\\tools\\make_release_key.py

What it does:

* creates a new RSA key and a self-signed certificate (subject "CN=PhoneCam", no personal
  details: the certificate is copied into every APK and anyone can read it);
* writes a PKCS#12 keystore and a file with its random password to a folder OUTSIDE the
  repository (default: a "PhoneCam-signing" folder in your home folder);
* prints the four values to store as environment secrets for the build
  (PHONECAM_KEYSTORE_B64, PHONECAM_KEYSTORE_PASSWORD, PHONECAM_KEY_ALIAS,
  PHONECAM_KEY_PASSWORD) and the certificate's SHA-256 (needed to register the app for
  Android developer verification).

Why it matters: Android installs an update over an existing app only if both are signed
with the same key, and developer verification ties the package name to that key. If the
keystore is lost, every phone has to uninstall PhoneCam before it can install a newer
build. Back up the folder (for example on a USB stick or in a password manager) and never
commit it: the repository is public.

Needs only Python 3.10+ and the ``cryptography`` package (PhoneCam already uses it).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import os
import secrets
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

KEY_ALIAS = "phonecam"
KEYSTORE_NAME = "phonecam-release.p12"
SECRETS_NAME = "phonecam-release-secrets.txt"
RSA_BITS = 4096
VALID_DAYS = 10000                # about 27 years, as Android recommends (25+ years)
DEFAULT_FOLDER = Path.home() / "PhoneCam-signing"
REPO_ROOT = Path(__file__).resolve().parents[3]


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _in_any_git_checkout(path: Path) -> bool:
    """True if ``path`` (or a parent) is a git working tree: never write keys there."""
    for folder in (path.resolve(), *path.resolve().parents):
        if (folder / ".git").exists():
            return True
    return False


def make_keystore(password: str) -> tuple[bytes, x509.Certificate]:
    """A PKCS#12 keystore (bytes) holding a new RSA key + self-signed certificate."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=RSA_BITS)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PhoneCam")])
    not_before = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_before + dt.timedelta(days=VALID_DAYS))
        .sign(key, hashes.SHA256())
    )
    # PBES2 (PBKDF2 + AES-256-CBC) with an HMAC-SHA256 MAC: read by apksigner/keytool on
    # Java 11.0.12+ (the Android build tools need Java 17 anyway).
    encryption = (
        serialization.PrivateFormat.PKCS12.encryption_builder()
        .kdf_rounds(600_000)
        .key_cert_algorithm(pkcs12.PBES.PBESv2SHA256AndAES256CBC)
        .hmac_hash(hashes.SHA256())
        .build(password.encode("utf-8"))
    )
    data = pkcs12.serialize_key_and_certificates(
        KEY_ALIAS.encode("ascii"), key, cert, None, encryption)
    return data, cert


def _write_new(path: Path, data: bytes) -> None:
    """Write a new file that only the current user may read (fails if it exists)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create PhoneCam for Android's permanent signing key outside the repository.")
    parser.add_argument("--out", type=Path, default=DEFAULT_FOLDER,
                        help=f"folder for the keystore (default: {DEFAULT_FOLDER})")
    parser.add_argument("--no-print-secrets", action="store_true",
                        help="don't print the values; read them from the secrets file instead")
    args = parser.parse_args(argv)
    out: Path = args.out.expanduser()

    if _inside(out, REPO_ROOT) or _in_any_git_checkout(out):
        print(f"Refusing to write the key to {out}: it is inside a git repository.\n"
              "Choose a folder outside any repository (the default is fine).", file=sys.stderr)
        return 2
    keystore_path, secrets_path = out / KEYSTORE_NAME, out / SECRETS_NAME
    if keystore_path.exists() or secrets_path.exists():
        print(f"{keystore_path} already exists. PhoneCam already has a permanent key: keep "
              "using it (replacing it would force every phone to uninstall the app).\n"
              "To really start over, move the old folder somewhere safe first.", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)

    password = secrets.token_urlsafe(24)
    data, cert = make_keystore(password)
    b64 = base64.b64encode(data).decode("ascii")
    fingerprint = cert.fingerprint(hashes.SHA256()).hex(":").upper()
    values = {
        "PHONECAM_KEYSTORE_B64": b64,
        "PHONECAM_KEYSTORE_PASSWORD": password,
        "PHONECAM_KEY_ALIAS": KEY_ALIAS,
        # Java's PKCS#12 keystores use one password for the store and the key.
        "PHONECAM_KEY_PASSWORD": password,
    }
    _write_new(keystore_path, data)
    _write_new(secrets_path, (
        "PhoneCam for Android: permanent signing key. KEEP PRIVATE, BACK UP, NEVER COMMIT.\n"
        f"Keystore file: {KEYSTORE_NAME} (PKCS#12)\n"
        f"Certificate SHA-256: {fingerprint}\n\n"
        + "".join(f"{k}={v}\n" for k, v in values.items())).encode("utf-8"))

    print(f"Created the permanent signing key in {out}")
    print(f"  {KEYSTORE_NAME}  (the keystore)")
    print(f"  {SECRETS_NAME}  (its password and the four values below)")
    print(f"\nCertificate SHA-256 (for Android developer verification):\n  {fingerprint}\n")
    if args.no_print_secrets:
        print(f"The four environment secrets are in {secrets_path}.")
    else:
        print("Store these four values as environment secrets for the build (copy each value "
              "exactly, on one line):\n")
        for k, v in values.items():
            print(f"{k}={v}\n")
    print("IMPORTANT: back up this folder now (USB stick, password manager...). If the key is "
          "lost, every phone must uninstall PhoneCam before it can install a newer build.\n"
          "Never put these files or values in the repository: it is public.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
