# PhoneCam for Android: building and testing

This folder is the PhoneCam app for Android: a Gradle project with a pure-Kotlin `core` module
and the Android `app` module. The app streams the phone's camera to the PhoneCam laptop app from
a foreground service, so it keeps going while other apps are in front or the screen is locked.

- How users install and use it: the "Android app" part of the guide (`README.md` in the
  repository root).
- How it works, and every decision behind it: "PhoneCam for Android (as built)" in
  `source/DESIGN.md`.
- The original task description: `ANDROID_APP_BRIEF.md` in the repository root.

## What you need

- **JDK 17 or newer** (developed with JDK 21).
- **Android SDK** with **platform 37** (compileSdk 37) and **build-tools** (`build_apk.sh` uses
  the newest installed version; it needs `apksigner`, `zipalign` and `aapt2`). Set
  `ANDROID_HOME` to the SDK folder, or put `sdk.dir=<path>` in `local.properties` (git-ignored).
- **Python 3.10 or newer** with the laptop app's requirements
  (`pip install -r source/requirements.txt`) for the end-to-end tests; `build_apk.sh` also uses
  it (with `cryptography`) to make a throwaway key. Point `PHONECAM_PYTHON` at it (default:
  `python3`).
- Internet access to `services.gradle.org`, Google's Maven repository and Maven Central the
  first time (Gradle downloads itself and the libraries).
- No emulator and no phone for the automatic tests. Trying the app needs a real phone (see
  "Manual test on a phone" below).

Versions are in `gradle/libs.versions.toml` and `gradle/wrapper/gradle-wrapper.properties`
(Gradle 9.9.4, Android Gradle Plugin 9.5.3 with its built-in Kotlin for `app`, Kotlin 2.5.0 for
`core`, CameraX 1.7.0, OkHttp 5.5.1). minSdk 26, targetSdk 36, compileSdk 37; targetSdk stays 36
on purpose (see "Raising targetSdk to 37" in `source/DESIGN.md`).

`build_apk.sh` is a bash script; it was developed and run on Linux. On Windows, `gradlew.bat`
takes the same Gradle commands (not tried yet).

## Build and test

From this folder (`source/android`):

```
./gradlew :core:test                    # core unit tests (JVM)
PHONECAM_PYTHON=/path/to/python ./gradlew :core:e2eTest
                                        # core against the REAL laptop server (Python harness)
./gradlew :app:testReleaseUnitTest      # the app's JVM unit tests
./gradlew :app:lintRelease              # Android Lint; errors fail
./gradlew :app:assembleRelease          # unsigned release APK (R8)
python3 tools/check_apk.py app/build/outputs/apk/release/app-release-unsigned.apk
./build_apk.sh                          # all of it, then sign, verify and copy the APK
```

- Gradle skips test tasks whose inputs didn't change; add `--rerun` after a test task to force it
  (for example `./gradlew :core:test --rerun`).
- `:core:e2eTest` starts `source/tests/android_server_harness.py` (the real phone server on
  loopback) and always reruns, because Gradle can't see the Python side. It takes about half a
  minute, prints one `E2E-METRICS …` line (also written to `core/build/e2e/E2E-METRICS.txt`;
  harness logs in `core/build/e2e/logs`) and is not part of `:core:test` or `check`.
  `PHONECAM_SKIP_E2E=1` skips it (`build_apk.sh` says so loudly). Its `wire_fps` is the
  throughput of pre-encoded frames with no 30 fps cap, not the app's frame rate: the real frame
  rate and encode time need a phone.
- `tools/check_apk.py [--aapt2 PATH] [--gradle-file app/build.gradle.kts] <apk>` checks a built
  APK: package id, versionCode, versionName, minSdk and targetSdk against `app/build.gradle.kts`;
  the package id, minSdk and targetSdk also against the tool's own fixed values
  (`io.github.muzammilafroz.phonecam`, 26, 36); **exactly** the eight permissions, only
  `MainActivity` exported, `StreamService` of type camera, no backup, a network security config,
  not debuggable. Exit 0 = passed, 1 = a check failed, 2 = couldn't run. A missing Gradle file,
  or one that doesn't set all five of `applicationId`, `versionCode`, `versionName`, `minSdk` and
  `targetSdk`, is exit 2: the tool never skips those checks.
- The laptop side has its own tests: from `source`, `python -m pytest -q` (including
  `tests/test_android_apk.py`, which checks the committed APK, `tests/test_android_check_apk.py`,
  which tests `check_apk.py` itself with `aapt2` faked, so it runs without the Android SDK, and
  `tests/test_phone_web.py`, which checks that the page's intent links use this app's
  `applicationId`).

## Signing

`build_apk.sh` signs the APK with `apksigner` (APK Signature Scheme v2 and v3; no v1, which
Android 8+ never checks, and no v4 file). Gradle never signs, and no password ever goes into a
Gradle file or a command line. The key comes from four environment secrets:

| Secret | What it is |
|---|---|
| `PHONECAM_KEYSTORE_B64` | the PKCS#12 keystore file, base64-encoded, on one line |
| `PHONECAM_KEYSTORE_PASSWORD` | its password |
| `PHONECAM_KEY_ALIAS` | the key's alias (`phonecam`) |
| `PHONECAM_KEY_PASSWORD` | the key's password (the same as the keystore password) |

**Create the permanent key once, on your own computer**, with `tools/make_release_key.py`. It
needs only Python 3.10+ and `cryptography`, so on the Windows laptop PhoneCam's own Python works,
for example the one `build_exe.ps1` made:

```
"%LOCALAPPDATA%\PhoneCam\build-venv\Scripts\python.exe" source\android\tools\make_release_key.py
```

(or `%LOCALAPPDATA%\PhoneCam\venv\Scripts\python.exe` if you run PhoneCam from source). It
creates a new RSA 4096 key with a self-signed certificate (subject `CN=PhoneCam`, no personal
details: every APK carries the certificate; valid about 27 years) and writes two files to a
folder outside any git repository (default: `PhoneCam-signing` in your home folder; `--out`
picks another): `phonecam-release.p12` (the keystore) and `phonecam-release-secrets.txt` (its
password and the four values). It refuses to write inside a git checkout and never overwrites an
existing key. It prints the four values and the certificate's SHA-256 (which developer
verification needs, see below).

Then:

1. Make the four values **environment variables** of the machine or environment that runs
   `build_apk.sh`, copying each value exactly. In a Claude Code cloud environment, use its
   environment variables, not its network secrets: network secrets are only added to HTTP
   requests and never reach the script.
2. **Back up the folder** (a USB stick, a password manager). Android installs an update only if
   it is signed with the same key as the installed app: if the key is lost, every phone must
   uninstall PhoneCam before it can install a newer build.
3. **Never commit the files or the values**: the repository is public. (`.gitignore` ignores
   `*.p12`, but not the secrets file: that is why the script writes outside the repository.)

**Without the secrets**, `build_apk.sh` makes a throwaway key (with the same script, in a
temporary folder outside the repository that is deleted afterwards) and says so loudly. Setting
only some of the four is an error. A throwaway-signed APK works, but:

- installing a later build signed with the permanent key requires uninstalling the throwaway
  build first (and pairing again);
- it can't be registered for Android developer verification.

The first APK committed (version 1.0.0) is signed with a throwaway key, so phones that installed
it must uninstall it once when the first permanent-key build arrives. The guide's troubleshooting
table tells users what to do.

At the end `build_apk.sh` prints the APK's size and the signing certificate's SHA-256. It checks
that the APK has exactly one signer, a v2 signature and a single certificate across the signature
schemes (it reads the digest from either `apksigner` output format, "Signer #1 …" or
"V3.0 Signer: …").

## The committed APK

`build_apk.sh` copies the signed APK to `source/phonecam/web/android/PhoneCam.apk` (about
1.1 MB). It is committed on purpose:

- the laptop app serves it at `GET /app/PhoneCam.apk`, so a phone installs it over the hotspot
  without internet or an app store;
- `source/build_exe.ps1` bundles all of `phonecam\web`, so PhoneCam.exe carries the APK, and the
  Windows build machine needs no Android SDK.

Don't add `*.apk` to `.gitignore` (`build_apk.sh` fails if git would ignore the file). After a new
APK is committed, rebuild PhoneCam.exe on Windows (`source\build_exe.ps1`) so the exe offers it.

## Releasing a new version

1. In `app/build.gradle.kts`, raise `versionCode` (it must increase with every release: Android
   won't install a lower one over a higher one) and set `versionName`.
2. Never change `applicationId` (`io.github.muzammilafroz.phonecam`): phones only update an app
   with the same id and key, and the phone page's intent links name it. Keep signing with the
   same permanent key forever.
3. Run `./build_apk.sh` with the four secrets set. Check the printed certificate SHA-256 against
   the one `make_release_key.py` printed.
4. Commit `source/phonecam/web/android/PhoneCam.apk`, then rebuild PhoneCam.exe on Windows.

## Android developer verification

Certified Android devices are starting to require that apps come from a registered developer:
the package name plus the signing certificate's SHA-256, registered in the Android Developer
Console. As checked in December 2026, enforcement began on 30 September 2026 in Brazil,
Indonesia, Singapore and Thailand, and only for installs from a few participating app stores;
installs like PhoneCam's (an APK from the laptop's web page) are not covered yet. Google has
announced the global rollout for 2027, for certified devices on Android 8 and newer, which is
every phone PhoneCam supports. After that, an unregistered app needs Android's "advanced flow"
(a one-time setting with extra warnings) or ADB to install.

What to do before the 2027 rollout:

1. Create the permanent key (above) and build with it.
2. In the Android Developer Console, register the package `io.github.muzammilafroz.phonecam`
   with the **permanent** key's certificate SHA-256 (printed by `make_release_key.py` and by
   `build_apk.sh`, and written in `phonecam-release-secrets.txt`). Registration needs the private
   key (the console may ask for a challenge APK signed with it). A free limited-distribution
   account covers a small number of devices (50 when checked, each accepting an invitation);
   distributing to anyone needs a full developer account. Register early: a package name can be
   claimed by whoever registers it first.
3. A build signed with a throwaway key can't be registered (its key is deleted after the build).

The account needs personal details (name, address, contact email): keep them out of this
repository.

## Folder layout

```
source/android/
  build.gradle.kts, settings.gradle.kts, gradle.properties   Gradle setup (no keys or passwords)
  gradle/libs.versions.toml                                  library versions
  gradlew, gradlew.bat, gradle/wrapper/                      the Gradle wrapper
  build_apk.sh                                               test, lint, build, sign, check, copy
  core/                                                      pure Kotlin/JVM, no Android imports
    src/main/kotlin/…/core/    pairing/ tls/ net/ protocol/ stream/ control/ diag/
    src/test/kotlin/           unit tests
    src/testFixtures/kotlin/   TestAddressPolicy (allows 127/8), ManualScheduler: tests only
    src/e2e/kotlin/            end-to-end tests against source/tests/android_server_harness.py
  app/                                                       the Android app
    src/main/java/…/phonecam/  MainActivity, StreamService; camera/ net/ service/ storage/ ui/
    src/main/res/              layouts, strings (all user-visible text), icons, xml/ configs
    src/test/java/             JVM unit tests of the app's pure parts
    proguard-rules.pro         R8 rules
  tools/
    check_apk.py               checks a built APK (used by build_apk.sh and the Python tests)
    make_release_key.py        creates the permanent signing key outside the repository
    make_launcher_icon.py      rebuilds the launcher icon layers from the phone page's artwork
```

`make_launcher_icon.py` (needs Pillow), from this folder, when the artwork changes:

```
python tools/make_launcher_icon.py ../phonecam/web/phone/icon-512.png app/src/main/res
```

## Rules for changes

- Keep the permission list at exactly the eight in `tools/check_apk.py` and `MainActivity` the
  only exported component; `tools:node="remove"` in the manifest removes what libraries merge in.
- minSdk and targetSdk are pinned in `tools/check_apk.py` (`MIN_SDK`, `TARGET_SDK`) as well as
  in `app/build.gradle.kts`: changing one without the other fails `build_apk.sh` and the Python
  tests. Before raising targetSdk, read "Raising targetSdk to 37" in `source/DESIGN.md`.
- No new libraries without a clear need; no analytics, crash reporters or ads; no network traffic
  except to the paired laptop.
- Never log or show the device token, the pairing code, a pairing link, frames, addresses or the
  full fingerprint; **Copy diagnostics** must stay free of them (users paste it into public
  issues). Never put keys or passwords in tracked files.
- Plain English, in `res/values/strings.xml` only. Keep the pure logic in `core` (or in the app's
  pure helpers) so it stays testable on the JVM.

## Manual test on a phone

Nothing here can run on a device in the cloud (no emulator). On a real phone, with the laptop on
its hotspot:

1. On the laptop, click **Pair a phone**. Scan the QR code with the phone's camera, accept the
   "not private" warning if shown, and tap **Use the PhoneCam app**. Download and install the app
   (Chrome's file warning: download anyway; allow unknown apps; Play Protect: install anyway).
   Check that the download works on the page opened after the certificate warning. Note any Play
   Protect message.
2. Scan a new code if needed, tap **Open the PhoneCam app** (or **Continue in the PhoneCam app**),
   confirm pairing, tap **Start sending**, allow camera and notifications. Dismissing the first
   camera prompt (Back) must not send you to Settings.
3. The laptop's PhoneCam window shows the picture; pick the camera in a video app.
4. Press Home, open other apps (browser, YouTube, a chat), and lock the screen for 5 minutes: the
   video keeps updating on the laptop.
5. Open the phone's own camera app: the laptop shows "paused". Close it: streaming resumes by
   itself.
6. Quit PhoneCam on the laptop and start it again: the phone reconnects by itself.
7. Restart the phone (new hotspot address): open the app, tap **Start sending**: it finds the
   laptop without pairing again.
8. Remove the phone in the laptop panel: the app says to pair again.
9. Stop from the notification: the camera is released (the green dot goes away).
10. Leave it streaming for 30 minutes, plugged in: no stops. Note battery and heat, and the encode
    time (`adb shell setprop log.tag.PhoneCamEncoder DEBUG`, then `adb logcat -s PhoneCamEncoder`).
11. Unplugged, screen off, stream for 10 minutes or more (Doze): the video keeps going. Also try
    `adb shell dumpsys deviceidle force-idle` while streaming (and `unforce` afterwards).
12. Turn off camera access in Quick Settings while streaming: the app says "Camera access is turned
    off in Quick Settings…" and the laptop shows "paused"; turn it on again: streaming resumes. A
    dark room or the phone lying face down must NOT trigger that message.
13. Change **Frame rate** from 15 to 30 while streaming: the new rate takes effect.
14. On a phone with an aggressive battery manager, let it kill PhoneCam: reopening shows "PhoneCam
    was stopped by the phone" and, with "Start sending when I open the app" on, starts again.
15. On Android 13+, tap **Stop** for PhoneCam under Active apps: reopening says "PhoneCam was
    stopped (from Active apps, Recents or Force stop)."
16. On Android 14+, swipe the notification away while streaming: streaming continues; pausing
    brings the notification back.
17. On an older phone with Do Not Disturb blocking the camera (some Android 9 devices): the app
    shows "Turn off Do Not Disturb, then tap Start".
18. On a tablet with Chrome's **Desktop site** on: the page offers no app choice; turning Desktop
    site off and scanning a new code brings it back.
19. After pairing in the app, remove the phone's older browser entry (without "(app)") under
    **Paired phones** on the laptop.
