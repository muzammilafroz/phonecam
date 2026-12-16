"""Check a built PhoneCam APK: identity, the exact permission list and exported components.

Used by build_apk.sh after signing and by source/tests/test_android_apk.py. It reads the
FINAL APK (what phones install), not Gradle's intermediate files, so anything a library
merges into the manifest is checked too. Standard library only; needs ``aapt2`` from the
Android SDK build-tools.

    python3 check_apk.py [--aapt2 PATH] [--gradle-file app/build.gradle.kts] PhoneCam.apk

The expected versionCode and versionName come from app/build.gradle.kts (the default
--gradle-file). If that file is missing, or any of applicationId, versionCode, versionName,
minSdk and targetSdk can't be read from it, the tool stops with status 2 rather than quietly
skipping those checks. minSdk and targetSdk are also checked against fixed values
(MIN_SDK, TARGET_SDK below), so raising targetSdk means changing it here too, on purpose.

Exit status 0 = all checks passed, 1 = a check failed, 2 = could not run.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE = "io.github.muzammilafroz.phonecam"
# Owner decision 5: minSdk 26, targetSdk 36. Targeting 37 needs the changes DESIGN.md lists
# (ACCESS_LOCAL_NETWORK among them), so it must be a deliberate edit here as well.
MIN_SDK = 26
TARGET_SDK = 36
GRADLE_KEYS = ("applicationId", "versionCode", "versionName", "minSdk", "targetSdk")

# ANDROID_APP_BRIEF.md 5.7: exactly these, nothing more (including what libraries merge in).
EXPECTED_PERMISSIONS = frozenset({
    "android.permission.CAMERA",
    "android.permission.INTERNET",
    "android.permission.ACCESS_NETWORK_STATE",
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.FOREGROUND_SERVICE_CAMERA",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.WAKE_LOCK",
    "android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS",
})
# The only component the app may export (5.2). Everything else must be exported="false".
EXPORTED_ALLOWED = frozenset({f"{PACKAGE}.MainActivity"})
STREAM_SERVICE = f"{PACKAGE}.StreamService"
COMPONENT_TAGS = ("activity", "activity-alias", "service", "receiver", "provider")
FGS_TYPE_CAMERA = 0x40          # ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA
LAUNCH_SINGLE_TOP = 1

_ANDROID_NS = "http://schemas.android.com/apk/res/android:"


@dataclass
class Node:
    tag: str
    depth: int
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["Node"] = field(default_factory=list)

    def find_all(self, tag: str) -> list["Node"]:
        found = [c for c in self.children if c.tag == tag]
        for c in self.children:
            found.extend(c.find_all(tag))
        return found


def parse_xmltree(text: str) -> Node:
    """Parse ``aapt2 dump xmltree`` output into a tree (attributes keyed by local name)."""
    root = Node("<root>", -1)
    stack = [root]
    for line in text.splitlines():
        stripped = line.lstrip(" ")
        depth = len(line) - len(stripped)
        if stripped.startswith("E: "):
            tag = stripped[3:].split(" ", 1)[0]
            while stack[-1].depth >= depth:
                stack.pop()
            node = Node(tag, depth)
            stack[-1].children.append(node)
            stack.append(node)
        elif stripped.startswith("A: ") and len(stack) > 1:
            m = re.match(r"A: (?:" + re.escape(_ANDROID_NS) + r")?([\w-]+)(?:\(0x[0-9a-f]+\))?=(.*)$",
                         stripped)
            if m:
                value = m.group(2)
                raw = re.match(r'"(.*?)"(?: \(Raw: .*\))?$', value)
                stack[-1].attrs[m.group(1)] = raw.group(1) if raw else value
    return root


def _as_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value, 0)
    except ValueError:
        return None


def _is_true(value: str | None) -> bool:
    return value is not None and value.lower() in ("true", "0xffffffff", "-1")


class CannotRun(Exception):
    """The check can't be done properly (exit status 2)."""


def read_gradle_expectations(path: Path) -> dict[str, str]:
    """applicationId, versionCode, versionName, minSdk, targetSdk from app/build.gradle.kts.

    Raises CannotRun when the file can't be read or any of the five is missing: a check
    that silently skips them would pass an APK with the wrong versions.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CannotRun(f"could not read the Gradle file {path}: {exc}") from exc
    out: dict[str, str] = {}
    for key in ("applicationId", "versionName"):
        m = re.search(rf'^\s*{key}\s*=\s*"([^"]+)"', text, re.M)
        if m:
            out[key] = m.group(1)
    for key in ("versionCode", "minSdk", "targetSdk"):
        m = re.search(rf"^\s*{key}\s*=\s*(\d+)", text, re.M)
        if m:
            out[key] = m.group(1)
    missing = [key for key in GRADLE_KEYS if key not in out]
    if missing:
        raise CannotRun(f"could not find {', '.join(missing)} in the Gradle file {path}")
    return out


def find_aapt2(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    found = shutil.which("aapt2")
    if found:
        return found
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not sdk:
        return None
    tools = sorted((Path(sdk) / "build-tools").glob("*/aapt2"),
                   key=lambda p: [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", p.parent.name)])
    return str(tools[-1]) if tools else None


def check(apk: Path, aapt2: str, gradle_file: Path | None) -> list[str]:
    """All problems found (empty list = the APK passes).

    With ``gradle_file`` None only the fixed expectations (package, MIN_SDK, TARGET_SDK) are
    checked, not versionCode/versionName; the command line always passes a file. Raises
    CannotRun if the Gradle file can't be used.
    """
    problems: list[str] = []
    # Read the Gradle file first: a bad path must stop the check before anything is reported.
    from_gradle = read_gradle_expectations(gradle_file) if gradle_file is not None else {}
    badging = subprocess.run([aapt2, "dump", "badging", str(apk)], capture_output=True,
                             text=True, check=True).stdout
    tree_text = subprocess.run([aapt2, "dump", "xmltree", "--file", "AndroidManifest.xml", str(apk)],
                               capture_output=True, text=True, check=True).stdout

    # ---- identity
    m = re.search(r"^package: name='([^']*)' versionCode='([^']*)' versionName='([^']*)'", badging, re.M)
    if not m:
        return ["aapt2 badging has no package line"]
    package, version_code, version_name = m.groups()
    min_sdk = re.search(r"^minSdkVersion:'(\d+)'", badging, re.M)
    target_sdk = re.search(r"^targetSdkVersion:'(\d+)'", badging, re.M)
    actual = {"applicationId": package, "versionCode": version_code, "versionName": version_name,
              "minSdk": min_sdk.group(1) if min_sdk else "?",
              "targetSdk": target_sdk.group(1) if target_sdk else "?"}
    for key, want in from_gradle.items():
        if actual.get(key) != want:
            problems.append(f"{key} is {actual.get(key)!r}, but {gradle_file} says {want!r}")
    # Fixed too, so no Gradle-file mistake can let a different minSdk or targetSdk through.
    for key, want in (("minSdk", str(MIN_SDK)), ("targetSdk", str(TARGET_SDK))):
        if actual[key] != want:
            problems.append(f"{key} is {actual[key]!r}, must be {want!r} (MIN_SDK/TARGET_SDK in check_apk.py)")
    if package != PACKAGE:
        problems.append(f"package is {package!r}, must always be {PACKAGE!r}")

    # ---- permissions (exactly the brief's list)
    perms = re.findall(r"^uses-permission(?:-sdk-23)?: name='([^']+)'", badging, re.M)
    if len(perms) != len(set(perms)):
        problems.append("a permission is listed twice")
    extra = sorted(set(perms) - EXPECTED_PERMISSIONS)
    missing = sorted(EXPECTED_PERMISSIONS - set(perms))
    if extra:
        problems.append("unexpected permissions (remove them, e.g. tools:node=\"remove\"): "
                        + ", ".join(extra))
    if missing:
        problems.append("missing permissions: " + ", ".join(missing))

    # ---- manifest structure
    root = parse_xmltree(tree_text)
    manifests = root.find_all("manifest")
    if len(manifests) != 1:
        return problems + ["could not find the <manifest> element"]
    manifest = manifests[0]
    declared = [p.attrs.get("name") for p in manifest.find_all("permission")]
    if declared:
        problems.append("the app must not declare its own permissions: " + ", ".join(map(str, declared)))
    apps = manifest.find_all("application")
    if len(apps) != 1:
        return problems + ["could not find the <application> element"]
    app = apps[0]
    if app.attrs.get("allowBackup", "").lower() != "false":
        problems.append('android:allowBackup must be "false" (the device token must never be backed up)')
    if "dataExtractionRules" not in app.attrs:
        problems.append("android:dataExtractionRules is missing (exclude everything from backup/transfer)")
    if "networkSecurityConfig" not in app.attrs:
        problems.append("android:networkSecurityConfig is missing (cleartext must be off)")
    if "usesCleartextTraffic" in app.attrs:
        problems.append("don't use the deprecated android:usesCleartextTraffic (use the network security config)")
    if _is_true(app.attrs.get("debuggable")):
        problems.append("the APK is debuggable")

    components = [n for tag in COMPONENT_TAGS for n in app.find_all(tag)]
    for comp in components:
        name = comp.attrs.get("name", "?")
        exported_attr = comp.attrs.get("exported")
        has_filter = bool(comp.find_all("intent-filter"))
        exported = _is_true(exported_attr) if exported_attr is not None else has_filter
        if name in EXPORTED_ALLOWED:
            if not exported:
                problems.append(f"{name} must be exported (it is the launcher and receives pairing links)")
        elif exported:
            problems.append(f"{comp.tag} {name} is exported; only MainActivity may be")
    names = {c.attrs.get("name") for c in components}
    if f"{PACKAGE}.MainActivity" not in names:
        problems.append("MainActivity is missing")
    else:
        main = next(c for c in components if c.attrs.get("name") == f"{PACKAGE}.MainActivity")
        if _as_int(main.attrs.get("launchMode")) != LAUNCH_SINGLE_TOP:
            problems.append('MainActivity must use launchMode="singleTop"')
    services = [c for c in components if c.attrs.get("name") == STREAM_SERVICE]
    if not services:
        problems.append("StreamService is missing")
    else:
        fgs_type = _as_int(services[0].attrs.get("foregroundServiceType")) or 0
        if not fgs_type & FGS_TYPE_CAMERA:
            problems.append('StreamService must declare android:foregroundServiceType="camera"')
    return problems


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("apk", type=Path)
    parser.add_argument("--aapt2", help="path to aapt2 (default: newest in $ANDROID_HOME/build-tools)")
    parser.add_argument("--gradle-file", type=Path, default=here.parent / "app" / "build.gradle.kts",
                        help="app/build.gradle.kts to read the expected ids and versions from "
                             "(it must exist and set applicationId, versionCode, versionName, minSdk "
                             "and targetSdk)")
    args = parser.parse_args(argv)
    aapt2 = find_aapt2(args.aapt2)
    if not aapt2 or not args.apk.is_file():
        print("check_apk: aapt2 or the APK was not found", file=sys.stderr)
        return 2
    try:
        problems = check(args.apk, aapt2, args.gradle_file)
    except CannotRun as exc:
        print(f"check_apk: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"check_apk: could not inspect the APK: {exc}", file=sys.stderr)
        return 2
    if problems:
        print("APK check FAILED:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"APK check passed: {PACKAGE}, exactly {len(EXPECTED_PERMISSIONS)} permissions, "
          "only MainActivity exported, no backup, no cleartext.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
