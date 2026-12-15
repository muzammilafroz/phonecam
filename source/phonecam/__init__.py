"""PhoneCam: use your phone's camera as a webcam on this Windows laptop.

The phone opens a page in its browser (served by this app over HTTPS on the
local network, e.g. the phone's own Wi-Fi hotspot) and streams JPEG frames
over a WebSocket. The laptop decodes them and feeds them to the
"OBS Virtual Camera" DirectShow device, which video apps can select.
"""

__version__ = "1.0.0"
APP_NAME = "PhoneCam"
