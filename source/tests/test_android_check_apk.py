"""Tests of source/android/tools/check_apk.py itself: does it catch a bad APK, and does it
refuse to run (exit status 2) instead of quietly skipping checks?

aapt2 is replaced by canned output modelled on a real release build, so these tests run
everywhere (no Android SDK needed); test_android_apk.py runs the tool on the real APK.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

CHECK_APK = Path(__file__).resolve().parents[1] / "android" / "tools" / "check_apk.py"
_spec = importlib.util.spec_from_file_location("phonecam_check_apk", CHECK_APK)
check_apk = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = check_apk      # dataclasses look their module up while it loads
_spec.loader.exec_module(check_apk)

PKG = check_apk.PACKAGE
NS = "http://schemas.android.com/apk/res/android:"

GRADLE = """
android {
    compileSdk = 37
    defaultConfig {
        applicationId = "io.github.muzammilafroz.phonecam"
        minSdk = 26
        targetSdk = 36
        versionCode = 1
        versionName = "1.0.0"
    }
}
"""

BADGING = (
    f"package: name='{PKG}' versionCode='1' versionName='1.0.0' platformBuildVersionName='17'\n"
    "minSdkVersion:'26'\n"
    "targetSdkVersion:'36'\n"
    + "".join(f"uses-permission: name='{p}'\n" for p in sorted(check_apk.EXPECTED_PERMISSIONS))
    + "application-label:'PhoneCam'\n"
    f"launchable-activity: name='{PKG}.MainActivity'  label='' icon=''\n"
)

XMLTREE = f"""N: android=http://schemas.android.com/apk/res/android (line=2)
  E: manifest (line=2)
    A: package="{PKG}" (Raw: "{PKG}")
      E: uses-sdk (line=7)
        A: {NS}minSdkVersion(0x0101020c)=26
        A: {NS}targetSdkVersion(0x01010270)=36
      E: application (line=32)
        A: {NS}allowBackup(0x01010280)=false
        A: {NS}networkSecurityConfig(0x01010527)=@0x7f0d0002
        A: {NS}dataExtractionRules(0x0101063e)=@0x7f0d0001
          E: activity (line=50)
            A: {NS}name(0x01010003)="{PKG}.MainActivity" (Raw: "{PKG}.MainActivity")
            A: {NS}exported(0x01010010)=true
            A: {NS}launchMode(0x0101001d)=1
              E: intent-filter (line=54)
                  E: action (line=55)
                    A: {NS}name(0x01010003)="android.intent.action.MAIN" (Raw: "android.intent.action.MAIN")
          E: service (line=73)
            A: {NS}name(0x01010003)="{PKG}.StreamService" (Raw: "{PKG}.StreamService")
            A: {NS}exported(0x01010010)=false
            A: {NS}foregroundServiceType(0x01010599)=0x00000040
"""


@pytest.fixture
def fake_aapt2(monkeypatch):
    """Make check_apk see ``outputs["badging"]`` / ``outputs["xmltree"]`` from aapt2."""
    outputs = {"badging": BADGING, "xmltree": XMLTREE}

    def run(cmd, **kwargs):
        kind = "badging" if "badging" in cmd else "xmltree"
        return subprocess.CompletedProcess(cmd, 0, stdout=outputs[kind], stderr="")

    monkeypatch.setattr(check_apk.subprocess, "run", run)
    return outputs


@pytest.fixture
def files(tmp_path):
    apk = tmp_path / "PhoneCam.apk"
    apk.write_bytes(b"not read: aapt2 is faked")
    gradle = tmp_path / "build.gradle.kts"
    gradle.write_text(GRADLE, encoding="utf-8")
    return apk, gradle


def _main(apk: Path, gradle: Path) -> int:
    return check_apk.main([str(apk), "--aapt2", "aapt2-fake", "--gradle-file", str(gradle)])


def test_a_good_apk_passes(fake_aapt2, files, capsys):
    apk, gradle = files
    assert _main(apk, gradle) == 0
    assert "APK check passed" in capsys.readouterr().out


@pytest.mark.parametrize("old, new", [
    ("targetSdkVersion:'36'", "targetSdkVersion:'37'"),
    ("minSdkVersion:'26'", "minSdkVersion:'24'"),
    ("versionCode='1'", "versionCode='2'"),
    ("versionName='1.0.0'", "versionName='1.0.1'"),
    ("uses-permission: name='android.permission.WAKE_LOCK'\n", ""),
    ("application-label", "uses-permission: name='android.permission.RECORD_AUDIO'\napplication-label"),
    ("application-label", "uses-permission-sdk-23: name='android.permission.ACCESS_LOCAL_NETWORK'\n"
                          "application-label"),
])
def test_a_bad_badging_fails(fake_aapt2, files, old, new):
    apk, gradle = files
    assert old in fake_aapt2["badging"]
    fake_aapt2["badging"] = fake_aapt2["badging"].replace(old, new)
    assert _main(apk, gradle) == 1


@pytest.mark.parametrize("old, new", [
    ("exported(0x01010010)=false", "exported(0x01010010)=true"),
    ("allowBackup(0x01010280)=false", "allowBackup(0x01010280)=true"),
    ("launchMode(0x0101001d)=1", "launchMode(0x0101001d)=0"),
    ("=0x00000040", "=0x00000008"),
])
def test_a_bad_manifest_fails(fake_aapt2, files, old, new):
    apk, gradle = files
    assert old in fake_aapt2["xmltree"]
    fake_aapt2["xmltree"] = fake_aapt2["xmltree"].replace(old, new)
    assert _main(apk, gradle) == 1


def test_a_missing_gradle_file_cannot_run(fake_aapt2, files, capsys):
    # A wrong --gradle-file used to skip the version checks and still say "passed".
    apk, gradle = files
    fake_aapt2["badging"] = fake_aapt2["badging"].replace("versionCode='1'", "versionCode='9'")
    assert _main(apk, gradle.with_name("build.gradle.ktx")) == 2
    err = capsys.readouterr()
    assert "Gradle file" in err.err
    assert "passed" not in err.out


@pytest.mark.parametrize("key", list(check_apk.GRADLE_KEYS))
def test_a_gradle_file_without_a_key_cannot_run(fake_aapt2, files, capsys, key):
    apk, gradle = files
    text = "\n".join(line for line in GRADLE.splitlines() if not line.strip().startswith(f"{key} "))
    assert len(text.splitlines()) == len(GRADLE.splitlines()) - 1
    gradle.write_text(text, encoding="utf-8")
    assert _main(apk, gradle) == 2
    assert key in capsys.readouterr().err


def test_min_and_target_sdk_are_fixed_whatever_the_gradle_file_says(fake_aapt2, files):
    # The Gradle file and the APK agree on targetSdk 37, but PhoneCam targets 36 on purpose
    # (raising it needs the changes DESIGN.md lists): the check still fails.
    apk, gradle = files
    gradle.write_text(GRADLE.replace("targetSdk = 36", "targetSdk = 37"), encoding="utf-8")
    fake_aapt2["badging"] = fake_aapt2["badging"].replace("targetSdkVersion:'36'", "targetSdkVersion:'37'")
    assert _main(apk, gradle) == 1
    gradle.write_text(GRADLE.replace("minSdk = 26", "minSdk = 24"), encoding="utf-8")
    fake_aapt2["badging"] = BADGING.replace("minSdkVersion:'26'", "minSdkVersion:'24'")
    assert _main(apk, gradle) == 1
    # Without a Gradle file (library use) the fixed values are still checked.
    problems = check_apk.check(apk, "aapt2-fake", None)
    assert any("minSdk" in p for p in problems)


def test_the_real_gradle_file_names_all_five():
    gradle = CHECK_APK.parents[1] / "app" / "build.gradle.kts"
    expected = check_apk.read_gradle_expectations(gradle)
    assert expected["applicationId"] == PKG
    assert expected["minSdk"] == str(check_apk.MIN_SDK)
    assert expected["targetSdk"] == str(check_apk.TARGET_SDK)
