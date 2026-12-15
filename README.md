# PhoneCam

Use your phone's camera as a webcam on your Windows laptop. Nothing to install on the phone.

## What is in this folder

| | |
|---|---|
| **PhoneCam.exe** | The app. Double-click it. This is all you need. (It isn't stored in the GitHub repository: build it from the code with `source\build_exe.ps1`, see "Rebuild PhoneCam.exe" at the end.) |
| **README.md** | This guide. |
| **source** | PhoneCam's code. You don't need it to use PhoneCam (see "Where is the code?" at the end). |
| **ANDROID_APP_BRIEF.md** | The plan for a PhoneCam Android app that keeps sending video while you use other apps (for developers). |

## What PhoneCam is

PhoneCam turns your phone into a webcam for this laptop. The phone opens a PhoneCam page in its
normal web browser (Chrome on Android, Safari on iPhone) and sends its camera picture over the
phone's own Wi-Fi hotspot to the laptop. The laptop hands the picture to the free OBS virtual
camera, so Zoom, Microsoft Teams, Google Meet, Discord, Chrome, Edge and OBS can use it like any
other webcam. The picture never goes over the internet, and nothing is recorded.

```
   Phone                         phone's Wi-Fi hotspot              Laptop
  +-----------------------+      (encrypted, stays local)      +---------------------------+
  | browser: PhoneCam     | ---------------------------------> | PhoneCam.exe (tray icon)  |
  | page uses the camera  |                                    |   -> virtual camera       |
  +-----------------------+                                    |   -> Zoom / Teams / Meet  |
                                                               +---------------------------+
```

## What you need

- A Windows 11 laptop.
- **OBS Studio** installed (free, <https://obsproject.com>). PhoneCam only uses the virtual
  camera that comes with it: you never have to open OBS.
  If it is missing, the PhoneCam window says so; install OBS Studio and PhoneCam starts using it
  by itself a few seconds later.
- A phone with **Chrome** (Android) or **Safari** (iPhone).
- The laptop connected to the **phone's Wi-Fi hotspot**. (To use a phone on the same home Wi-Fi
  instead, turn on **Allow phones on the same Wi-Fi** in the PhoneCam window; it is off by default.)

Nothing else: no Python, no downloads, no internet connection.

## Quick start

1. **Double-click `PhoneCam.exe`.** Keep it in this folder, and keep the folder somewhere
   permanent that is only yours, for example `C:\Users\<your name>\PhoneCam` (not in Downloads,
   not on the Desktop or in Documents if those are synced to OneDrive, and not on a USB stick):
   the Start menu and desktop shortcuts point to it. PhoneCam warns you if the folder looks
   temporary. If Windows shows
   "Windows protected your PC", click **More info**, then **Run anyway** (that box appears for
   programs that came from the internet). PhoneCam takes a few seconds to start.
2. **Click Finish setup, then Yes.** The PhoneCam window opens and first checks Windows
   Firewall ("Checking Windows Firewall…", up to half a minute). Then a **Finish setting up
   PhoneCam** box appears at the top. Wait for it, and don't scan the QR code yet: your phone
   can't connect before setup. Click **Finish setup**, then **OK** in PhoneCam's box. Windows then
   asks **"Do you want to allow this app to make changes to your device?"** for **Windows
   PowerShell** (Verified publisher: **Microsoft Windows**), which PhoneCam uses for this one
   step. Click **Yes**, but only when that prompt appears right after you clicked OK in PhoneCam's
   box. Apart from the optional **Make the phone my default camera** switch and uninstalling, this
   is the only time PhoneCam needs administrator permission. It:
   - lets your phone through Windows Firewall: only PhoneCam, only on its port (8443), and only
     from devices on your local network, like your phone's hotspot;
   - names the camera **Phone Camera (PhoneCam)** in video apps (untick the box to keep the name
     "OBS Virtual Camera");
   - adds PhoneCam to the Start menu (and, if ticked, the desktop) and to
     **Settings > Apps > Installed apps**, so it can be removed from there.

   If no permission window appears, click the flashing shield (**User Account Control**) button
   on the taskbar.
3. **Pair your phone.** Connect the laptop to your phone's hotspot. The PhoneCam window shows a
   QR code. On the phone, scan it with the camera app and open the link.
   - The browser warns that the connection is **not private**. This is expected the first time
     (see "Why the warning is safe" below):
     **Chrome:** tap **Advanced**, then **Proceed to 10.x.x.x (unsafe)**.
     **Safari:** tap **Show Details**, then **visit this website**, then **Visit Website**.
   - The phone pairs by itself and turns its camera on. When the browser asks to use the
     camera, tap **Allow**. The big button then turns red and says **Stop**: only tap it when you
     want to stop sending video.
4. **Pick the camera in your video app.** In Zoom, Teams, Meet or any other video app, choose
   the camera the PhoneCam window names under **Use it in your video app**: normally
   **Phone Camera (PhoneCam)**, otherwise **OBS Virtual Camera**.

**Why the warning is safe:** the page comes from your own laptop over your own hotspot. PhoneCam
made its own security certificate on the laptop; the warning only means that no public company
vouched for it, which is normal for a device at home. The connection is still encrypted.
**Accept it only while the laptop is on your own phone's hotspot and the address matches the one
shown in the PhoneCam window. Never accept it on other Wi-Fi** (a cafe, hotel or campus network),
where someone else could be pretending to be your laptop. The warning comes back for every new
laptop address (for example after the phone restarts) and about once a week.

For one-tap start next time:
- **Android (Chrome):** tap the three-dot menu (top right), then **Add to Home screen**.
- **iPhone (Safari):** a Safari bookmark works best (Share, then **Add Bookmark** or **Add to
  Favorites**). A Home Screen icon opens PhoneCam in a separate mini-browser that may not keep the
  pairing, so it could ask you to pair again.

## Every day use

1. **Laptop:** open **PhoneCam** from the Start menu or the desktop shortcut (or double-click
   PhoneCam.exe). To have it always waiting in the tray (the icons near the clock), turn on
   **Start PhoneCam when I sign in** in the PhoneCam window. To open the window again later, click
   the PhoneCam camera icon in the tray. Windows 11 hides new tray icons: click the **^** arrow
   next to the clock to find it (drag it onto the taskbar to keep it visible). Starting PhoneCam
   again from the Start menu also opens its window.
2. **Phone:** turn on the hotspot (the laptop normally joins by itself), then tap the PhoneCam
   icon or bookmark. The camera starts by itself ("Auto-start camera when this page opens" in
   the page's **Settings** is on by default; if you turned it off, tap **Start camera**). If the
   phone was restarted, the laptop usually gets a new address
   and the icon stops working: pair again (click **Pair a phone** on the laptop and scan the
   code), add the icon to the home screen again, delete the old one, and remove the old entry
   under **Paired phones** in the PhoneCam window.
3. **Video app:** choose **Phone Camera (PhoneCam)** (or **OBS Virtual Camera**).
4. **When you're done**, lock the phone or switch to another app. The browser lets go of the
   camera at once and the phone works normally again. Meanwhile the video app shows a PhoneCam
   "paused" or "waiting" picture instead.

On the phone page you can also **Switch camera** (front/back), **Rotate**, **Zoom**, and use
**Dim screen** to darken the phone while it keeps streaming (tap the screen to show the controls
again). Turn the phone sideways for a full-width picture. If the picture on the laptop then turns
sideways, turn on the phone's **Auto-rotate** or tap **Rotate**.

Only one phone sends video at a time. While one is streaming, another paired phone is told that
the laptop is busy and can try again (**Reconnect**) when the first one stops. When a different
phone connects, or a new phone is paired, PhoneCam shows a notification on the laptop. To pair
another phone, click **Pair a phone**; each code works once, for a few minutes.

To close PhoneCam on the laptop: right-click its tray icon (behind the **^** arrow next to the
clock), then **Quit PhoneCam** (or click
**Quit PhoneCam** in its window).

## Make the phone the default camera

Some apps always pick the laptop's own webcam first. In the PhoneCam window, turn on
**Make the phone my default camera**. Windows has no "default camera" setting, so this turns off
the laptop's built-in webcam; apps then use the phone instead. Windows asks for administrator
permission each time you switch it: click **OK** in PhoneCam's own box, then **Yes** on the
Windows prompt for **Windows PowerShell**.

- **The webcam stays off even when PhoneCam isn't running.** While it is off, the picture PhoneCam
  shows in video apps says so.
- **To undo it:** switch it off again, or right-click the tray icon and choose **Turn the laptop
  camera back on**. When you quit PhoneCam while the webcam is off, it asks whether to turn it
  back on first. Uninstalling PhoneCam also turns it back on.
- While it is on, nothing can use the built-in webcam. If your laptop signs you in with your face
  (Windows Hello), that may stop working until you switch it off.
- If ever needed by hand: **Start > Device Manager > Cameras**, right-click the webcam,
  **Enable device**.

## How it stays secure

- **Only your own phone can reach it.** By default PhoneCam only answers the phone whose hotspot
  the laptop is connected to; every other device, even on the same network, is refused. (Turn on
  **Allow phones on the same Wi-Fi** to let devices on your home Wi-Fi open the page; they still
  need a code from the laptop screen to pair.) The firewall rule that Finish setup adds only lets
  in devices on the same local network, only on PhoneCam's port, and only for PhoneCam.exe. If
  Windows ever made its own, wider rule for PhoneCam (after you clicked Allow on its firewall
  question), Finish setup replaces it with this narrow one, and uninstalling removes both. Your
  hotspot password keeps strangers off that network in the first place.
- **PhoneCam doesn't listen before it is set up.** While Windows Firewall would block your phone,
  or while PhoneCam can't tell, it doesn't wait for phones until you click Finish setup (or
  **Start without it**), so Windows doesn't ask its own firewall question (whose default answer
  would block your phone on a hotspot).
- **Encrypted.** The phone and laptop talk over HTTPS, with a certificate made on this laptop.
  Its private key never leaves the laptop, and it contains no name or address of the laptop.
- **Pairing.** A phone must scan the QR code, which is only shown on the laptop screen, and only
  when you ask for it (**Pair a phone**) or while no phone is paired yet. Each code works once and
  expires after a few minutes; repeated wrong guesses from a device are blocked, but the right
  code always works. Pairing gives the phone a long random key; the laptop keeps only a
  fingerprint of it, and shows a notification when a new phone is paired. You can remove a phone
  at any time under **Paired phones** in the PhoneCam window (or tap **Forget this laptop** in the
  phone page's Settings).
- **Administrator steps can't be tampered with.** The one step that needs administrator rights
  runs only the exact commands PhoneCam prepared (checked by a fingerprint that is part of what
  you approve) and only Windows' own PowerShell modules.
- **The PhoneCam window only works on this laptop.** Other devices can't open it or change
  settings.
- **Nothing is recorded or stored, and nothing is sent to the internet.**
- **The camera is only used while the PhoneCam page is open and on screen.** Switching apps or
  locking the phone releases it.

## Limitations, honestly

- **The PhoneCam page must stay open and on screen while you stream.** Android and iPhone stop
  camera access for web pages in the background. Use **Dim screen** to darken the phone, leave
  "Keep screen awake while streaming" on in the page's Settings (it is on by default), and plug
  the phone in for long calls.
- **No microphone.** PhoneCam sends video only; keep using the laptop's microphone or a headset.
- **The Windows Camera app can't see this kind of camera.** That's normal. Zoom, Teams, Google
  Meet, Discord, Chrome, Edge, OBS and most other video apps can.
- **One at a time.** Don't click **Start Virtual Camera** in OBS Studio while PhoneCam is running;
  they share the same virtual camera.
- **New address after a phone restart.** Phone hotspots often change their addresses when the
  phone restarts. Click **Pair a phone** in the PhoneCam window and scan the new QR code; the
  browser shows the "not private" warning again for the new address.
- **The "not private" warning comes back about once a week** in Chrome. Check that you are on your
  phone's hotspot and that the address matches the PhoneCam window, then accept it again.
- **Updating OBS Studio** puts the camera name back to "OBS Virtual Camera". PhoneCam notices and
  shows **Finish setup** again; click it to rename the camera.
- **Moving PhoneCam.exe** breaks its shortcuts and firewall rule. Start it from its new place and
  click **Finish setup** again (PhoneCam offers it by itself).
- **Starting takes a few seconds**, because PhoneCam.exe unpacks itself into a temporary folder
  each time (it is removed again when PhoneCam quits).
- Picture smoothness depends on the Wi-Fi link: keep the phone near the laptop. The video stays on
  the local network and doesn't use mobile data.

## Troubleshooting

| Problem | What to do |
|---|---|
| The PhoneCam window says **Finish setup first** | Click **Finish setup** at the top of the window, then **OK**, then **Yes** on the Windows prompt (for Windows PowerShell). Until then your phone can't connect. |
| Windows asked "allow PhoneCam?" (Windows Security Alert) | That only happens after **Start without it**. Tick **Private networks** and **Public networks**, then **Allow**. Later, click **Finish setup** in the PhoneCam window: it replaces the wide rule Windows makes here with PhoneCam's narrow one. If you clicked Cancel, click **Finish setup** (or **Fix** next to Windows Firewall). |
| The PhoneCam window says Windows Firewall blocks **all** incoming connections | Open **Windows Security > Firewall & network protection > Public network** (or the network it names) and untick **Blocks all incoming connections, including those in the list of allowed apps**. |
| PhoneCam warns that its folder is temporary, in Downloads or in OneDrive | Quit PhoneCam, move the whole PhoneCam folder to a permanent place of your own (for example `C:\Users\<your name>\PhoneCam`), start PhoneCam.exe there and click **Finish setup**. |
| The phone can't open the page (loads forever, or "site can't be reached") | If the PhoneCam window shows **Finish setting up PhoneCam**, click **Finish setup** first. Check that PhoneCam is running on the laptop (tray icon) and that the laptop is connected to **this** phone's hotspot. Click **Pair a phone** and scan the **new** QR code (the address changes when the hotspot restarts). Turn off any VPN on the phone and on the laptop. If the PhoneCam window shows a Windows Firewall problem, click **Fix** next to it. |
| The page says PhoneCam only accepts the phone whose hotspot the laptop is on | The laptop is not on this phone's hotspot. Connect it to the hotspot, or (only on your own home Wi-Fi) turn on **Allow phones on the same Wi-Fi** in the PhoneCam window. |
| The phone page keeps saying "Laptop not reachable" although PhoneCam is running | Tap **Reload page**. If the browser then shows the "not private" warning, accept it (only on your own hotspot). |
| "Another phone is sending video to this laptop" | Only one phone streams at a time. Stop the other phone (or close its PhoneCam page), then tap **Reconnect**. |
| No permission window appears | Click the flashing shield (**User Account Control**) button on the taskbar, then **Yes**. |
| I can't find the PhoneCam tray icon | Click the **^** arrow next to the clock: Windows 11 hides new icons there. Or start PhoneCam from the Start menu, which opens its window. |
| PhoneCam.exe says it "couldn't unpack itself" | Check that your antivirus didn't block or quarantine PhoneCam.exe and that drive C: has free space. If it keeps happening, rebuild it (see "Where is the code?"). |
| PhoneCam had to be ended in Task Manager | End both "PhoneCam" processes (PhoneCam.exe runs as two). Each forced stop can leave a `_MEI...` folder of about 60 MB in `%TEMP%`; you can delete those while PhoneCam isn't running. |
| The built-in webcam is still off (Windows Hello, other apps) | Switch off **Make the phone my default camera**, or use **Turn the laptop camera back on** in the tray menu. Without PhoneCam: **Start > Device Manager > Cameras**, right-click the webcam, **Enable device**. |
| The "not private" page has no Proceed link | Tap **Advanced** (Chrome) or **Show Details** (Safari) first: the link is hidden underneath. |
| Camera blocked, or the phone never asks for the camera | **Android:** tap the icon left of the address, then **Permissions > Camera > Allow**; also check **Settings > Apps > Chrome > Permissions > Camera**. **iPhone:** **Settings > Safari > Camera** (on newer iPhones **Settings > Apps > Safari > Camera**), choose **Allow** or **Ask**, then reload the page. Close other apps that are using the camera. |
| Black, frozen or placeholder picture in the video app | Start PhoneCam first, then **restart the video app** (many apps only look for cameras when they start) and pick the phone camera again. |
| PhoneCam says the virtual camera is busy | OBS Studio's own virtual camera is running. Click **Stop Virtual Camera** in OBS (or close OBS). PhoneCam takes over by itself within a few seconds. |
| PhoneCam says the OBS Virtual Camera is not installed | Install OBS Studio (free, <https://obsproject.com>). PhoneCam starts using it by itself a few seconds later. |
| Port 8443 is used by another program | The PhoneCam window says so. Close that program and start PhoneCam again. |
| Another security program (Norton, McAfee, Avast, ...) | Allow PhoneCam.exe on port 8443 there too. |
| The shortcut stopped working | PhoneCam.exe was moved or deleted. Double-click PhoneCam.exe where it is now and click **Finish setup** again. |
| Choppy picture | The phone page's status line shows how many frames per second reach the laptop; if it stays low, the page shows a "Picture choppy?" hint. Move the phone closer to the laptop, plug it in, close other apps, and in the phone page's Settings pick a lower frame rate (24 or 15) or "Data saver" quality. The video app still gets a steady picture; it just updates less often. |
| Something else | The details are in `%APPDATA%\PhoneCam\phonecam.log`. |

## Uninstall

1. In the PhoneCam window, click **Uninstall PhoneCam...** at the bottom. (Or open
   **Settings > Apps > Installed apps**, click **...** next to **PhoneCam**, choose
   **Uninstall**, then **Uninstall** again.)
2. Answer **Yes** to "Remove PhoneCam from this laptop?", then **Yes** on the Windows prompt (for
   Windows PowerShell). This closes PhoneCam, removes its Windows Firewall rules (also any that
   Windows made for PhoneCam.exe), gives the virtual camera back its old name,
   turns the built-in webcam back on if PhoneCam turned it off, and removes PhoneCam from the
   Start menu, the desktop, your sign-in apps and Settings > Apps.
3. PhoneCam then asks whether to also delete your settings, paired phones and its security
   certificate. Choose **No** to keep them if you might use PhoneCam again.
4. **Delete PhoneCam.exe, this README and the source folder** (or the whole PhoneCam folder, if
   it holds only these). PhoneCam's last message tells you exactly what to delete.

If you click **No** on the Windows prompt, nothing is removed. Uninstalling doesn't touch OBS
Studio. On the phone, remove the home-screen icon or bookmark.

## Files & privacy

To open one of these folders, paste its name (for example `%APPDATA%\PhoneCam`) into the File
Explorer address bar.

| Where | What is there |
|---|---|
| This folder | PhoneCam.exe, this guide, and the source code. |
| `%APPDATA%\PhoneCam` | `config.json` (settings, including the turned-off webcam and "Allow phones on the same Wi-Fi"), `devices.json` (paired phones: name, dates and a fingerprint of each phone's key, never the key itself), the HTTPS certificate and its private key, `phonecam.log` (never contains keys, codes or pictures), and `panel.url` while PhoneCam is running. |
| `%LOCALAPPDATA%\PhoneCam\panel-browser` | The browser profile used for the PhoneCam window. |
| `%TEMP%\_MEI...` | PhoneCam.exe's unpacked files while it runs (removed when it quits normally). |
| Start menu, desktop, Startup folder | `PhoneCam` shortcuts (the Startup one only while "Start PhoneCam when I sign in" is on). |
| Windows settings | Windows Firewall rules in the group "PhoneCam" ("PhoneCam - phone camera link"); the virtual camera's display name (if you chose to rename it); the built-in webcam turned off (only while "Make the phone my default camera" is on); the PhoneCam entry in Settings > Apps (`HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\PhoneCam`). |
| On the phone | The pairing key, kept by the browser for the PhoneCam page. **Forget this laptop**, or clearing the page's site data, removes it. |

No pictures are stored anywhere, and PhoneCam never connects to the internet.

## Where is the code?

Everything PhoneCam is made of is in the **source** folder. PhoneCam is written in Python;
PhoneCam.exe is that code packed into one file together with Python itself.

| In `source` | What it is |
|---|---|
| `phonecam\` | The app. `app.py` starts and connects everything; `phone_server.py` serves the phone page and receives the video (HTTPS and WebSocket); `frames.py` converts the phone's pictures; `vcam.py` feeds the OBS virtual camera; `panel_server.py` runs the PhoneCam window; `security.py` handles pairing, the certificate and who may connect; `system.py` talks to Windows (firewall, cameras, shortcuts, Finish setup, uninstall); `runtime.py` knows whether PhoneCam runs as PhoneCam.exe or from source; `tray.py` is the tray icon; `config.py` and `state.py` hold settings and status. |
| `phonecam\web\phone\` | The page the phone opens (HTML, JavaScript, CSS). |
| `phonecam\web\panel\` | The PhoneCam window (HTML, JavaScript, CSS). |
| `tests\` | Automatic tests. `e2e_phone_sim.py` runs the real app and pretends to be a phone. |
| `PhoneCam.pyw` | Starts PhoneCam from the source code; also the starting point inside PhoneCam.exe. |
| `build_exe.ps1` | Builds PhoneCam.exe from this code. |
| `Setup.cmd`, `setup.ps1`, `Uninstall.cmd`, `uninstall.ps1` | The other way to run PhoneCam: straight from the source code instead of PhoneCam.exe (see below). |
| `requirements.txt` | The Python add-ons PhoneCam uses. |
| `DESIGN.md` | How the parts fit together, for developers. |
| `pytest.ini` | Settings for the tests. |

**Rebuild PhoneCam.exe** (for example after changing the code): quit PhoneCam, open PowerShell in
the `source` folder and run

```
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```

It needs Python 3.10 or newer and, the first time, an internet connection: it makes its own
Python environment in `%LOCALAPPDATA%\PhoneCam\build-venv` with PhoneCam's add-ons and
PyInstaller (the tool that packs everything into one file). It takes a few minutes and puts the
new PhoneCam.exe next to the `source` folder. `-Python <path to python.exe>` picks a Python;
`-UseThisPython` uses that Python as it is (it must already have the add-ons and PyInstaller).

**Run the tests** (needs Python with the add-ons plus `pytest`, `pytest-asyncio` and
`pytest-aiohttp`; the camera check also needs `opencv-python-headless`), in the `source` folder:

```
python -m pytest -q
python PhoneCam.pyw --selftest --port 18443 --host 127.0.0.1
python tests\e2e_phone_sim.py
```

Set `PHONECAM_DATA_DIR` to a temporary folder for the self-test so it doesn't touch your real
settings (the end-to-end script does this by itself). `tests\e2e_phone_sim.py` starts PhoneCam,
pairs and streams like a phone, and checks what the virtual camera shows. Set
`PHONECAM_E2E_EXE=..\PhoneCam.exe` to test the exe instead, and `PHONECAM_DSHOW_TEST=1` to also
read the camera the way a video app does.

**Run from source instead of PhoneCam.exe:** double-click `Setup.cmd` in the `source` folder. It
finds (or offers to install) Python, makes PhoneCam's own Python environment in
`%LOCALAPPDATA%\PhoneCam\venv`, asks once for administrator permission for the firewall rule and
the camera name, and creates shortcuts that start `PhoneCam.pyw`. `Uninstall.cmd` removes that
setup again. Use one way or the other, not both: they create the same shortcuts.
