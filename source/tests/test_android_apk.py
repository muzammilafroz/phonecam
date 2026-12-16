"""Checks of the Android app shipped with PhoneCam (web/android/PhoneCam.apk).

The laptop serves this file at /app/PhoneCam.apk so a phone can install it over the
hotspot. source/android/build_apk.sh builds, signs and copies it here; these tests
make sure the committed file is a real, signed APK whose manifest asks for exactly
the permissions in ANDROID_APP_BRIEF.md (section 5.7).

The manifest and signature checks need the Android SDK's build tools (aapt2,
apksigner) and are skipped where they aren't installed (for example on the
Windows laptop); the basic file checks run everywhere.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1]
APK = SOURCE / "phonecam" / "web" / "android" / "PhoneCam.apk"
ANDROID = SOURCE / "android"
CHECK_APK = ANDROID / "tools" / "check_apk.py"
GRADLE_FILE = ANDROID / "app" / "build.gradle.kts"
MAX_APK_BYTES = 8 * 1024 * 1024        # the brief aims for < 5 MB; this only catches a wrong file


def _sdk_dir() -> Path | None:
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        value = os.environ.get(name)
        if value and Path(value).is_dir():
            return Path(value)
    local = ANDROID / "local.properties"          # git-ignored; written on build machines
    if local.is_file():
        m = re.search(r"^sdk\.dir=(.+)$", local.read_text(encoding="utf-8"), re.M)
        if m and Path(m.group(1).strip()).is_dir():
            return Path(m.group(1).strip())
    return None


def _build_tool(name: str) -> str | None:
    """Newest build-tools copy of ``name`` (aapt2, apksigner), else one on PATH."""
    sdk = _sdk_dir()
    if sdk is not None:
        def version(p: Path) -> list[int]:
            return [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", p.parent.name)]
        found = sorted((sdk / "build-tools").glob(f"*/{name}"), key=version)
        if found:
            return str(found[-1])
    return shutil.which(name)


def test_apk_is_committed_and_looks_like_an_android_app():
    assert APK.is_file(), f"{APK} is missing: run source/android/build_apk.sh"
    size = APK.stat().st_size
    assert 0 < size <= MAX_APK_BYTES, f"unexpected APK size {size} bytes"
    with zipfile.ZipFile(APK) as apk:
        names = set(apk.namelist())
        assert apk.testzip() is None
    assert {"AndroidManifest.xml", "classes.dex", "resources.arsc"} <= names
    # minSdk 26 means apksigner uses the v2/v3 schemes only, so there are no v1 JAR
    # signature files; the signature itself is checked in test_apk_signature below.
    assert not any(n.startswith("META-INF/") and n.endswith((".RSA", ".EC", ".DSA")) for n in names)


def test_apk_manifest_matches_the_brief():
    aapt2 = _build_tool("aapt2")
    if aapt2 is None:
        pytest.skip("aapt2 (Android SDK build-tools) isn't installed")
    result = subprocess.run([sys.executable, str(CHECK_APK), str(APK), "--aapt2", aapt2,
                             "--gradle-file", str(GRADLE_FILE)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


def test_apk_signature():
    apksigner = _build_tool("apksigner")
    if apksigner is None or shutil.which("java") is None:
        pytest.skip("apksigner (Android SDK build-tools) or Java isn't installed")
    result = subprocess.run([apksigner, "verify", "--print-certs", "-v", str(APK)],
                            capture_output=True, text=True, timeout=120)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert re.search(r"Verified using v2 scheme \(APK Signature Scheme v2\): true", out), out
    assert re.search(r"^Number of signers: 1$", out, re.M), out
    # "Signer #1 certificate …" in older build-tools, "V3.0 Signer: certificate …" with -v in newer.
    digests = set(re.findall(r"[Ss]igner.*certificate SHA-256 digest: ([0-9a-f]{64})$", out, re.M))
    assert len(digests) == 1, out
