#!/usr/bin/env bash
# Build, test, sign and check PhoneCam for Android with one command, then copy the APK to
# source/phonecam/web/android/PhoneCam.apk (the laptop app serves it to phones from there).
#
#   source/android/build_apk.sh
#
# Steps, in order (any failure stops the build):
#   1. core unit tests            5. assembleRelease (R8 on; unsigned)
#   2. end-to-end tests against   6. sign with apksigner (permanent key from environment
#      the real laptop server        secrets, or a throwaway key, announced loudly)
#   3. app unit tests             7. apksigner verify --print-certs
#   4. Android Lint               8. aapt2 badging + manifest check (tools/check_apk.py)
#                                 9. copy the APK, print its size and certificate SHA-256
#
# Signing key (see tools/make_release_key.py): set these four environment secrets to sign
# with the permanent key. Passwords go to apksigner as "env:NAME", never on a command line,
# and are never printed or written to tracked files.
#   PHONECAM_KEYSTORE_B64  PHONECAM_KEYSTORE_PASSWORD  PHONECAM_KEY_ALIAS  PHONECAM_KEY_PASSWORD
#
# Other settings: ANDROID_HOME (Android SDK), PHONECAM_PYTHON (a Python with the laptop app's
# requirements, for step 2 and the throwaway key; default python3), PHONECAM_SKIP_E2E=1 to skip
# step 2 (not recommended).
set -euo pipefail
set +x   # never trace: commands below handle secrets

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
OUT_APK="$REPO/source/phonecam/web/android/PhoneCam.apk"
UNSIGNED="$HERE/app/build/outputs/apk/release/app-release-unsigned.apk"
PYTHON="${PHONECAM_PYTHON:-python3}"
MAX_APK_BYTES=$((5 * 1024 * 1024))

say()  { printf '\n==> %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
loud() {
  printf '\n%s\n' "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!" >&2
  printf '!! %s\n' "$@" >&2
  printf '%s\n\n' "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!" >&2
}

# ------------------------------------------------------------------ tools
ANDROID_HOME="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [ -z "$ANDROID_HOME" ] && [ -f "$HERE/local.properties" ]; then
  ANDROID_HOME="$(sed -n 's/^sdk\.dir=//p' "$HERE/local.properties" | tail -n 1)"
fi
[ -n "$ANDROID_HOME" ] && [ -d "$ANDROID_HOME" ] || fail "Set ANDROID_HOME to the Android SDK folder."
export ANDROID_HOME
BUILD_TOOLS="$(ls -d "$ANDROID_HOME"/build-tools/*/ 2>/dev/null | sort -V | tail -n 1)"
BUILD_TOOLS="${BUILD_TOOLS%/}"
for tool in apksigner zipalign aapt2; do
  [ -x "$BUILD_TOOLS/$tool" ] || fail "$tool not found in $BUILD_TOOLS (install Android SDK build-tools)."
done
command -v "$PYTHON" >/dev/null || fail "Python not found ($PYTHON). Set PHONECAM_PYTHON."

# Work folder for keys: always OUTSIDE the repository, removed on exit.
WORK="$(mktemp -d "${TMPDIR:-/tmp}/phonecam-build.XXXXXXXX")"
case "$WORK" in "$REPO"/*) fail "Temporary folder is inside the repository: $WORK";; esac
chmod 700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

cd "$HERE"
gradle() { ./gradlew --console=plain -q "$@"; }

# ------------------------------------------------------------------ 1-4: tests and lint
say "1/9 core unit tests"
gradle :core:test

say "2/9 end-to-end tests: the app's networking code against the real PhoneCam server"
if [ "${PHONECAM_SKIP_E2E:-}" = "1" ]; then
  loud "End-to-end tests SKIPPED (PHONECAM_SKIP_E2E=1)."
else
  if ! "$PYTHON" -c "import aiohttp, cryptography, psutil, PIL" 2>/dev/null; then
    fail "$PYTHON lacks the laptop app's requirements (pip install -r source/requirements.txt), or set PHONECAM_SKIP_E2E=1."
  fi
  PHONECAM_PYTHON="$PYTHON" gradle :core:e2eTest
fi

say "3/9 app unit tests"
gradle :app:testReleaseUnitTest

say "4/9 Android Lint (errors fail the build)"
gradle :app:lintRelease

# ------------------------------------------------------------------ 5: release build
say "5/9 release build (R8)"
rm -f "$UNSIGNED"
gradle :app:assembleRelease
[ -f "$UNSIGNED" ] || fail "No unsigned release APK at $UNSIGNED"
"$BUILD_TOOLS/zipalign" -c -P 16 4 "$UNSIGNED" || fail "The release APK is not zip-aligned (16 KB pages)."

# ------------------------------------------------------------------ 6: signing
say "6/9 signing"
KEYSTORE="$WORK/release.p12"
if [ -n "${PHONECAM_KEYSTORE_B64:-}" ] && [ -n "${PHONECAM_KEYSTORE_PASSWORD:-}" ] \
   && [ -n "${PHONECAM_KEY_ALIAS:-}" ] && [ -n "${PHONECAM_KEY_PASSWORD:-}" ]; then
  printf '%s' "$PHONECAM_KEYSTORE_B64" | tr -d ' \r\n' | base64 -d > "$KEYSTORE" \
    || fail "PHONECAM_KEYSTORE_B64 is not valid base64."
  KEY_KIND="permanent"
  echo "Signing with the PERMANENT key from the environment secrets."
else
  if [ -n "${PHONECAM_KEYSTORE_B64:-}${PHONECAM_KEYSTORE_PASSWORD:-}${PHONECAM_KEY_ALIAS:-}${PHONECAM_KEY_PASSWORD:-}" ]; then
    fail "Only some of the four PHONECAM_KEY* secrets are set. Set all four, or none for a throwaway key."
  fi
  # Same code path as the permanent key (tools/make_release_key.py), so this build also proves
  # that apksigner accepts the keystores that script writes.
  "$PYTHON" "$HERE/tools/make_release_key.py" --out "$WORK/throwaway" --no-print-secrets >/dev/null \
    || fail "Could not create a throwaway key (does $PYTHON have the 'cryptography' package?)."
  cp "$WORK/throwaway/phonecam-release.p12" "$KEYSTORE"
  # Read the throwaway values into this process only (never echoed).
  while IFS='=' read -r name value; do
    case "$name" in
      PHONECAM_KEYSTORE_PASSWORD|PHONECAM_KEY_ALIAS|PHONECAM_KEY_PASSWORD) export "$name=$value";;
    esac
  done < "$WORK/throwaway/phonecam-release-secrets.txt"
  KEY_KIND="throwaway"
  loud "No PHONECAM_KEY* secrets: signing with a THROWAWAY key." \
       "Installing a later build signed with the permanent key will require uninstalling this one" \
       "first, and this build can't be registered for Android developer verification." \
       "Create the permanent key with source/android/tools/make_release_key.py."
fi
# v2 + v3 only: v1 (JAR) signatures are never checked on Android 8+ (minSdk 26); no v4 file.
SIGNED="$WORK/PhoneCam.apk"
"$BUILD_TOOLS/apksigner" sign --ks "$KEYSTORE" --ks-type PKCS12 --ks-key-alias "$PHONECAM_KEY_ALIAS" \
  --ks-pass env:PHONECAM_KEYSTORE_PASSWORD --key-pass env:PHONECAM_KEY_PASSWORD \
  --v1-signing-enabled false --v2-signing-enabled true --v3-signing-enabled true \
  --v4-signing-enabled false --out "$SIGNED" "$UNSIGNED" \
  || fail "apksigner could not sign with this keystore (wrong password or alias?)."

# ------------------------------------------------------------------ 7-8: verify and check
say "7/9 apksigner verify --print-certs"
VERIFY="$("$BUILD_TOOLS/apksigner" verify --print-certs -v "$SIGNED")" || fail "apksigner verify failed."
printf '%s\n' "$VERIFY" | grep -E "^Verified using v[23] scheme|^Number of signers|[Ss]igner.*certificate (DN|SHA-256)" || true
# apksigner labels the signer "Signer #1" or, with -v in newer build-tools, "V3.0 Signer:".
printf '%s\n' "$VERIFY" | grep -qx "Number of signers: 1" || fail "The APK must have exactly one signer."
CERT_SHA256="$(printf '%s\n' "$VERIFY" \
  | sed -nE 's/^.*[Ss]igner.*certificate SHA-256 digest: ([0-9a-f]{64})$/\1/p' | sort -u)"
[ -n "$CERT_SHA256" ] || fail "Could not read the signing certificate's SHA-256."
[ "$(printf '%s\n' "$CERT_SHA256" | wc -l | tr -d ' ')" = "1" ] \
  || fail "The APK's signature schemes name different certificates (key rotation is not used)."
printf '%s\n' "$VERIFY" | grep -q "^Verified using v2 scheme (APK Signature Scheme v2): true" \
  || fail "The APK has no v2 signature."

say "8/9 badging and manifest check (exact permissions, only MainActivity exported)"
"$PYTHON" "$HERE/tools/check_apk.py" --aapt2 "$BUILD_TOOLS/aapt2" "$SIGNED"

# ------------------------------------------------------------------ 9: copy
say "9/9 copy to source/phonecam/web/android/PhoneCam.apk"
mkdir -p "$(dirname "$OUT_APK")"
cp "$SIGNED" "$OUT_APK"
if git -C "$REPO" check-ignore -q "$OUT_APK"; then
  fail "git ignores $OUT_APK: it must be committed (don't ignore *.apk)."
fi
SIZE="$(wc -c < "$OUT_APK" | tr -d ' ')"
printf '\nPhoneCam.apk: %s bytes (%s MB), signed with the %s key.\n' "$SIZE" \
  "$(awk -v b="$SIZE" 'BEGIN { printf "%.2f", b / 1048576 }')" "$KEY_KIND"
printf 'Signing certificate SHA-256: %s\n' "$CERT_SHA256"
if [ "$SIZE" -gt "$MAX_APK_BYTES" ]; then
  loud "The APK is larger than the 5 MB target."
fi
if [ "$KEY_KIND" = "throwaway" ]; then
  loud "Reminder: this APK is signed with a THROWAWAY key (see above)."
fi
