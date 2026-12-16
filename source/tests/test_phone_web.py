"""Tests for the phone page's hand-off to the PhoneCam app for Android (ANDROID_APP_BRIEF.md
7.2) and the install page (web/phone/app.html + app-install.js).

- Static checks: the strict CSP rules (no inline scripts, styles or event handlers, no
  forms, scripts only from /static/), plain-ASCII scripts that never use innerHTML, every
  element the scripts look up exists, and the intent links' package equals the Android
  app's applicationId.
- The pure link helpers of app.js and app-install.js, run with Node.js (skipped when
  Node.js isn't installed), including that both copies agree.
- The real scripts in a small fake DOM (tests/phone_page_sim.js): once the user chose
  the app, the page never redeems the code, connects or starts the camera.
- tests/e2e_phone_sim.py's pairing-URL parsing (that script itself needs Windows).
"""

from __future__ import annotations

import ast
import base64
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

SOURCE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = SOURCE_DIR / "phonecam" / "web" / "phone"
APP_JS = WEB_DIR / "app.js"
INSTALL_JS = WEB_DIR / "app-install.js"
INDEX_HTML = WEB_DIR / "index.html"
APP_HTML = WEB_DIR / "app.html"
GRADLE_APP = SOURCE_DIR / "android" / "app" / "build.gradle.kts"
SIM_JS = Path(__file__).resolve().parent / "phone_page_sim.js"
E2E_SCRIPT = Path(__file__).resolve().parent / "e2e_phone_sim.py"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")

CODE = "Abc-DEF_123456789xyzQR"
FP_BYTES = bytes(range(32))
FP = base64.urlsafe_b64encode(FP_BYTES).rstrip(b"=").decode("ascii")
LOC_8443 = {"hostname": "10.42.0.7", "port": "8443", "origin": "https://10.42.0.7:8443"}
LOC_443 = {"hostname": "192.168.43.20", "port": "", "origin": "https://192.168.43.20"}


# =================================================================== HTML structure
class _Page(HTMLParser):
    """Collects what the CSP checks need from an HTML file."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.ids: dict[str, bool] = {}          # id -> has the hidden attribute
        self.duplicate_ids: list[str] = []
        self.inline_script = False
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        self.tags.append((tag, a))
        if "id" in a and a["id"]:
            if a["id"] in self.ids:
                self.duplicate_ids.append(a["id"])
            self.ids[a["id"]] = "hidden" in a
        self._in_script = tag == "script"

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline_script = True


def parse_page(path: Path) -> _Page:
    page = _Page()
    page.feed(path.read_text(encoding="utf-8"))
    return page


@pytest.mark.parametrize("path", [INDEX_HTML, APP_HTML], ids=lambda p: p.name)
def test_pages_follow_the_csp_rules(path):
    page = parse_page(path)
    assert not page.inline_script, "inline <script> content (CSP script-src 'self')"
    assert not page.duplicate_ids, page.duplicate_ids
    scripts = [a for tag, a in page.tags if tag == "script"]
    assert scripts, "the page has no script"
    for a in scripts:
        assert (a.get("src") or "").startswith("/static/"), a
    for tag, a in page.tags:
        assert tag not in ("style", "form", "iframe", "object", "embed"), tag   # form-action 'none'
        assert "style" not in a, f"inline style on <{tag}>"
        for name, value in a.items():
            assert not name.startswith("on"), f"inline event handler {name} on <{tag}>"
            if name in ("href", "src", "action"):
                assert value is not None and value.startswith("/") and not value.startswith("//"), \
                    f"<{tag} {name}={value!r}> must be a same-origin path"
    assert "javascript:" not in path.read_text(encoding="utf-8").lower()


def test_install_page_content():
    text = APP_HTML.read_text(encoding="utf-8")
    page = parse_page(APP_HTML)
    links = {a.get("id"): a for tag, a in page.tags if tag == "a"}
    assert links["apk-link"]["href"] == "/app/PhoneCam.apk"
    assert "/static/app-install.js" in [a.get("src") for tag, a in page.tags if tag == "script"]
    assert "/static/style.css" in text
    for wording in [
        "Download PhoneCam.apk",
        "Needs Android 8 or newer.",
        "Chrome may warn that the file could be harmful: choose to download it anyway "
        "(for example <b>Download anyway</b>). Tap <b>Open</b>.",
        "If Android says it can't install apps from this source, tap <b>Settings</b>, turn on "
        "<b>Allow from this source</b>, go back and tap <b>Install</b>.",
        "If Google Play Protect shows a message, choose the option that installs the app anyway "
        "(the wording varies, for example <b>Install anyway</b> or <b>Install without scanning</b>).",
        "Do this only for PhoneCam.apk downloaded from your own laptop.",
        "Open the PhoneCam app",
        "Codes from <b>Pair a phone</b> last 3 minutes, often less than an install takes. If the "
        "app says the code has expired, click <b>Pair a phone</b> on the laptop, scan the new "
        # The page remembers the app choice, so the next scan shows "Continue in the PhoneCam app".
        "code and tap <b>Continue in the PhoneCam app</b>.",
        "on the laptop, click <b>Pair a phone</b>, scan the code with this phone's camera and "
        "tap <b>Use the PhoneCam app</b> (or <b>Continue in the PhoneCam app</b>)",
        # Chrome's "Desktop site" (the default on many tablets) hides "Android" from the page.
        "turn off <b>Desktop site</b> in Chrome's menu",
        # Most visitors chose the app already: "/" then shows the app screen first.
        "If it shows <b>Use this page instead</b>, tap it; you may need to scan the code on "
        "the laptop again.",
    ]:
        assert wording in text, wording
    # The intent link has no href in the file: app-install.js builds it from sessionStorage.
    assert "href" not in links["open-app"]


def test_phone_page_offers_the_app():
    text = INDEX_HTML.read_text(encoding="utf-8")
    page = parse_page(INDEX_HTML)
    for wording in ["Use the PhoneCam app (recommended)",
                    "Keeps sending video while you use other apps or lock the screen.",
                    "Use this browser page", "Continue in the PhoneCam app",
                    "Use this page instead",
                    "The PhoneCam app keeps sending video while you use other apps."]:
        assert wording in text, wording
    tags = {a.get("id"): (tag, a) for tag, a in page.tags if a.get("id")}
    # The app is opened with real links (never a form, never a bare phonecam:// link).
    for link_id in ("choice-app", "app-continue"):
        assert tags[link_id][0] == "a", link_id
    assert page.ids["tip-app"] is True                      # shown by app.js on Android only
    tip_links = [a for tag, a in page.tags if tag == "a" and a.get("href") == "/static/app.html"]
    assert tip_links, "the tip and the app screen link to the install page"
    # New screens start hidden like the others.
    for screen in ("screen-choice", "screen-app"):
        assert page.ids[screen] is True, screen


# =================================================================== scripts
@pytest.mark.parametrize("path", [APP_JS, INSTALL_JS], ids=lambda p: p.name)
def test_scripts_are_safe_plain_ascii(path):
    data = path.read_bytes()
    assert all(b < 128 for b in data), f"{path.name} must stay plain ASCII"
    text = data.decode("ascii")
    assert text.lstrip().startswith("/*") and "'use strict';" in text
    for banned in (".innerHTML", ".outerHTML", ".insertAdjacentHTML(", "document.write(",
                   "eval(", "new Function(", "setAttribute('on", 'setAttribute("on'):
        assert banned not in text, banned
    # A bare phonecam:// link may only be mentioned in comments, never built.
    for line in text.splitlines():
        if "phonecam://" in line:
            assert line.strip().startswith(("*", "//", "/*")), line


def test_stylesheet_is_ascii_and_styles_links():
    css = (WEB_DIR / "style.css").read_bytes()
    assert all(b < 128 for b in css), "style.css says it stays ASCII-only"
    text = css.decode("ascii")
    for selector in ("a.btn", ".choices", ".tip-app", ".install-step", ".step-number"):
        assert selector in text, selector


@pytest.mark.parametrize("script, html", [(APP_JS, INDEX_HTML), (INSTALL_JS, APP_HTML)],
                         ids=["app.js", "app-install.js"])
def test_every_element_the_script_uses_exists(script, html):
    used = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", script.read_text(encoding="ascii")))
    assert used, "no element lookups found"
    missing = used - set(parse_page(html).ids)
    assert not missing, f"{script.name} uses ids missing from {html.name}: {sorted(missing)}"


def _application_id() -> str:
    text = GRADLE_APP.read_text(encoding="utf-8")
    found = re.findall(r'^\s*applicationId\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert len(found) == 1, found
    return found[0]


def test_intent_package_is_the_android_application_id():
    app_id = _application_id()
    assert app_id == "io.github.muzammilafroz.phonecam"
    for path in (APP_JS, INSTALL_JS):
        packages = re.findall(r"package=([A-Za-z0-9_.]+)", path.read_text(encoding="ascii"))
        assert packages, f"no package= in {path.name}"
        assert set(packages) == {app_id}, (path.name, packages)


def test_both_scripts_share_storage_keys_and_link_rules():
    a, b = APP_JS.read_text(encoding="ascii"), INSTALL_JS.read_text(encoding="ascii")
    for key in ("'phonecam.v1.pendingPair'", "'phonecam.v1.useApp'"):
        assert key in a and key in b, key

    def const(text: str, name: str) -> str:
        match = re.search(rf"const {name} = (.+);", text)
        assert match, name
        return match.group(1)
    for name in ("APP_INTENT", "APP_CODE_RE", "FP_RE", "PENDING_PAIR_MAX_AGE_MS"):
        assert const(a, name) == const(b, name), name


# =================================================================== pure helpers (Node.js)
_HELPER_DRIVER = r"""
const [appPath, installPath] = process.argv.slice(1);
const mods = { app: require(appPath), install: require(installPath) };
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = {};
for (const [name, mod] of Object.entries(mods)) {
  out[name] = {
    parse: input.hashes.map((h) => mod.parsePairHash(h)),
    canUse: input.links.map((l) => mod.canUseApp(l)),
    intent: input.intents.map(([loc, code, fp]) => mod.appIntentUrl(loc, code, fp)),
    pending: input.pending.map(([raw, nowMs]) => mod.pendingPairFrom(raw, nowMs)),
  };
  if (mod.pairLinkAction) {
    out[name].action = input.actions.map(([link, opts]) => mod.pairLinkAction(link, opts));
    out[name].start = input.starts.map((opts) => mod.startAction(opts));
  }
  if (mod.formatSize) out[name].size = input.sizes.map((n) => mod.formatSize(n));
}
process.stdout.write(JSON.stringify(out));
"""

HASHES = [
    f"#pair={CODE}&fp={FP}",
    f"#pair={CODE}",
    "#pair=",
    "#pair=%E0%A4%A",                       # broken percent-encoding: damaged
    "#pair=%20" + CODE + "%20",             # trimmed
    "#pair=" + "a" * 200,
    "#pair=" + "a" * 201,                   # too long: damaged
    f"#pair={CODE}&x=1&fp={FP}",
    f"#pair={CODE}&fp={FP}&fp=other",
    f"#pair={CODE}&fp={FP[:-1]}",           # 42 chars
    f"#pair={CODE}&fp={FP}A",               # 44 chars
    f"#pair={CODE}&fp={FP[:-1]}B",          # last char's 2 low (padding) bits aren't zero
    f"#pair={CODE}&fp={FP}=",               # padding
    f"#pair={CODE}&fp=" + "+" * 42 + "A",   # standard base64, not base64url
    f"#pair={CODE}&fp=%E0",
    f"#pair={CODE}&fp=" + "%41" * 42 + "A", # percent-encoded but valid once decoded
    "#other",
    "",
    "#Pair=abc",
    "pair=abc",
    None,
]
EXPECTED_PARSE = [
    {"code": CODE, "fp": FP},
    {"code": CODE, "fp": ""},
    {"code": "", "fp": ""},
    {"code": "", "fp": ""},
    {"code": CODE, "fp": ""},
    {"code": "a" * 200, "fp": ""},
    {"code": "", "fp": ""},
    {"code": CODE, "fp": FP},
    {"code": CODE, "fp": FP},
    {"code": CODE, "fp": ""},
    {"code": CODE, "fp": ""},
    {"code": CODE, "fp": ""},
    {"code": CODE, "fp": ""},
    {"code": CODE, "fp": ""},
    {"code": CODE, "fp": ""},
    {"code": CODE, "fp": "A" * 43},
    None, None, None, None, None,
]

LINKS = [
    {"code": CODE, "fp": FP},
    {"code": "a" * 8, "fp": FP},
    {"code": "a" * 7, "fp": FP},            # the app wants 8..128 characters
    {"code": "a" * 128, "fp": FP},
    {"code": "a" * 129, "fp": FP},
    {"code": "abc.defgh", "fp": FP},
    {"code": CODE, "fp": ""},
    {"code": "", "fp": FP},
    {"code": CODE},
    None,
]
EXPECTED_CAN_USE = [True, True, False, True, False, False, False, False, False, False]

NOW = 1_800_000_000_000
MAX_AGE = 15 * 60 * 1000
PENDING = [
    [json.dumps({"code": CODE, "fp": FP, "at": NOW - 1000}), NOW],
    [json.dumps({"code": CODE, "fp": FP, "at": NOW - MAX_AGE}), NOW],       # exactly 15 minutes
    [json.dumps({"code": CODE, "fp": FP, "at": NOW - MAX_AGE - 1}), NOW],   # expired
    [json.dumps({"code": CODE, "fp": FP, "at": NOW + 5000}), NOW],          # from the future
    [json.dumps({"code": CODE, "fp": FP, "at": str(NOW)}), NOW],
    [json.dumps({"code": CODE, "fp": "short", "at": NOW}), NOW],
    [json.dumps({"code": "bad code!", "fp": FP, "at": NOW}), NOW],
    [json.dumps([CODE, FP, NOW]), NOW],
    ["not json", NOW],
    ["", NOW],
    [None, NOW],
    [json.dumps({"code": CODE, "fp": FP, "at": NOW, "pad": "x" * 1000}), NOW],
]
EXPECTED_PENDING = [{"code": CODE, "fp": FP, "at": NOW - 1000},
                    {"code": CODE, "fp": FP, "at": NOW - MAX_AGE}] + [None] * 10

VALID = {"code": CODE, "fp": FP}
NO_FP = {"code": CODE, "fp": ""}
ACTIONS = [
    [VALID, {"useApp": False, "android": True}],
    [VALID, {"useApp": False, "android": False}],
    [NO_FP, {"useApp": False, "android": True}],
    [{"code": "", "fp": FP}, {"useApp": False, "android": True}],
    [VALID, {"useApp": True, "android": True}],
    [NO_FP, {"useApp": True, "android": True}],
    [{"code": "", "fp": ""}, {"useApp": True, "android": False}],
]
EXPECTED_ACTIONS = ["choice", "page", "page", "page", "app", "app", "app"]
STARTS = [{"useApp": True, "paired": True}, {"useApp": True, "paired": False},
          {"useApp": False, "paired": True}, {"useApp": False, "paired": False}]
EXPECTED_STARTS = ["app", "app", "main", "pair"]
SIZES = [0, -5, None, 400, 999_400, 999_600, 4_200_000, 12_345_678]
EXPECTED_SIZES = ["", "", "", "1 kB", "999 kB", "1.0 MB", "4.2 MB", "12.3 MB"]


def check_intent(url: str, loc: dict, code: str, fp: str) -> None:
    """The intent link, taken apart the way Chrome and the app read it."""
    data_part, _, extras_part = url.partition("#Intent;")
    assert data_part.startswith("intent://pair?")
    query = parse_qs(urlsplit(data_part.replace("intent://", "phonecam://", 1)).query,
                     strict_parsing=True)
    assert query == {"h": [loc["hostname"]], "p": [loc["port"] or "443"], "c": [code], "f": [fp]}
    extras = extras_part.split(";")
    assert extras[-1] == "end" and extras[:2] == ["scheme=phonecam",
                                                  "package=io.github.muzammilafroz.phonecam"]
    assert len(extras) == 4 and extras[2].startswith("S.browser_fallback_url=")
    raw_fallback = extras[2].split("=", 1)[1]
    assert not set("#;&=") & set(raw_fallback), "the fallback URL must be fully encoded"
    fallback = unquote(raw_fallback)
    assert fallback == f"{loc['origin']}/static/app.html#pair={code}&fp={fp}"


@pytest.fixture(scope="module")
def helpers() -> dict:
    if NODE is None:
        pytest.skip("Node.js is not installed")
    intents = [[LOC_8443, CODE, FP], [LOC_443, CODE, FP]]
    payload = {"hashes": HASHES, "links": LINKS, "intents": intents, "pending": PENDING,
               "actions": ACTIONS, "starts": STARTS, "sizes": SIZES}
    result = subprocess.run([NODE, "-e", _HELPER_DRIVER, str(APP_JS), str(INSTALL_JS)],
                            input=json.dumps(payload), capture_output=True, text=True,
                            timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@needs_node
def test_parse_pair_hash(helpers):
    for name in ("app", "install"):
        for hash_, got, want in zip(HASHES, helpers[name]["parse"], EXPECTED_PARSE, strict=True):
            assert got == want, (name, hash_)


@needs_node
def test_can_use_app(helpers):
    for name in ("app", "install"):
        assert helpers[name]["canUse"] == EXPECTED_CAN_USE, name


@needs_node
def test_intent_link(helpers):
    for name in ("app", "install"):
        url_8443, url_443 = helpers[name]["intent"]
        check_intent(url_8443, LOC_8443, CODE, FP)
        check_intent(url_443, LOC_443, CODE, FP)
        assert "p=8443&" in url_8443 and "https%3A%2F%2F10.42.0.7%3A8443%2Fstatic%2Fapp.html" in url_8443
        assert "p=443&" in url_443
    assert helpers["app"]["intent"] == helpers["install"]["intent"]


@needs_node
def test_pending_pair_expiry_and_validation(helpers):
    for name in ("app", "install"):
        assert helpers[name]["pending"] == EXPECTED_PENDING, name


@needs_node
def test_pair_link_and_start_actions(helpers):
    assert helpers["app"]["action"] == EXPECTED_ACTIONS
    assert helpers["app"]["start"] == EXPECTED_STARTS


@needs_node
def test_apk_size_text(helpers):
    assert helpers["install"]["size"] == EXPECTED_SIZES


# =================================================================== the real pages (fake DOM)
@pytest.fixture(scope="module")
def sim() -> dict:
    if NODE is None:
        pytest.skip("Node.js is not installed")
    payload = {"app_js": str(APP_JS), "install_js": str(INSTALL_JS),
               "index_ids": parse_page(INDEX_HTML).ids, "app_ids": parse_page(APP_HTML).ids}
    result = subprocess.run([NODE, str(SIM_JS)], input=json.dumps(payload), capture_output=True,
                            text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def assert_inert(obs: dict) -> None:
    """The page neither redeemed a code, nor connected, nor asked for the camera."""
    assert obs["errors"] == []
    assert obs["pairFetches"] == [], "the page redeemed a pairing code"
    assert obs["sockets"] == 0, "the page connected to the laptop"
    assert obs["cameraRequests"] == 0, "the page asked for the camera"


def intent_code(href: str) -> str:
    return parse_qs(urlsplit(href.split("#", 1)[0].replace("intent://", "x://", 1)).query)["c"][0]


@needs_node
def test_sim_android_scan_asks_first_then_hands_over(sim):
    c = sim["constants"]
    s = sim["index"]["android_scan_then_app"]
    first = s["first"]
    assert first["screen"] == "choice"
    assert_inert(first)
    assert first["hash"] == ""                                   # code gone from the address bar
    pending = json.loads(first["session"]["phonecam.v1.pendingPair"])
    assert (pending["code"], pending["fp"]) == (c["CODE"], c["FP"])
    loc = {"hostname": "10.42.0.7", "port": "8443", "origin": c["ORIGIN"]}
    check_intent(first["choiceHref"], loc, c["CODE"], c["FP"])
    for obs in (s["afterChoice"], s["later"]):                   # incl. visibility + bfcache
        assert obs["screen"] == "app" and obs["useAppFlag"] is True
        assert_inert(obs)
        assert obs["local"]["phonecam.v1.useApp"] == "1"
        assert obs["continueHidden"] is False and obs["continueHref"] == first["choiceHref"]


@needs_node
def test_sim_reload_and_old_home_screen_icon_stay_off(sim):
    reload = sim["index"]["reload_after_choice"]
    assert reload["screen"] == "app"
    assert_inert(reload)
    assert reload["continueHidden"] is False and intent_code(reload["continueHref"]) == sim["constants"]["CODE"]
    icon = sim["index"]["home_icon_after_choice"]["before"]
    assert icon["screen"] == "app"
    assert_inert(icon)
    assert icon["continueHidden"] is True and icon["noCodeHidden"] is False


@needs_node
def test_sim_use_this_page_instead(sim):
    after = sim["index"]["home_icon_after_choice"]["afterUsePage"]
    assert after["screen"] == "main" and after["useAppFlag"] is False
    assert "phonecam.v1.useApp" not in after["local"]
    assert after["sockets"] == 1 and after["pairFetches"] == []   # the old pairing carries on
    unpaired = sim["index"]["use_page_unpaired"]
    assert unpaired["screen"] == "pair"
    assert unpaired["pairFetches"] == [] and unpaired["sockets"] == 0   # the code is NOT redeemed
    assert unpaired["session"] == {} and unpaired["local"] == {}


@needs_node
def test_sim_browser_page_choice_and_other_browsers_pair_as_before(sim):
    code = sim["constants"]["CODE"]
    for name in ("android_scan_then_page", "iphone_scan", "android_scan_without_fp"):
        obs = sim["index"][name]
        assert [f["code"] for f in obs["pairFetches"]] == [code], name
        assert obs["screen"] == "main" and obs["sockets"] == 1, name
        assert obs["session"] == {} and "phonecam.v1.useApp" not in obs["local"], name
    assert sim["index"]["iphone_scan"]["choiceHref"] is None          # no choice on iPhone
    assert sim["index"]["android_scan_without_fp"]["choiceHref"] is None


@needs_node
def test_sim_new_or_damaged_scan_after_choosing_the_app(sim):
    new = sim["index"]["new_scan_after_choice"]
    assert new["screen"] == "app"
    assert_inert(new)
    assert intent_code(new["continueHref"]) == sim["constants"]["NEW_CODE"]
    damaged = sim["index"]["damaged_scan_after_choice"]
    assert damaged["screen"] == "app"
    assert_inert(damaged)
    assert damaged["continueHidden"] is True and damaged["session"] == {}   # old code dropped
    expired = sim["index"]["expired_pending"]
    assert expired["screen"] == "app" and expired["continueHidden"] is True
    assert expired["session"] == {}
    assert_inert(expired)


@needs_node
def test_sim_app_tip_on_android_only(sim):
    tip = sim["index"]["paired_android_tip"]
    assert tip["before"]["screen"] == "main" and tip["before"]["tipHidden"] is False
    assert tip["afterDismiss"]["tipHidden"] is True
    assert tip["afterDismiss"]["local"]["phonecam.v1.appTipDismissed"] == "1"
    assert tip["reload"]["tipHidden"] is True                         # dismissal remembered
    assert sim["index"]["paired_iphone"]["tipHidden"] is True


@needs_node
def test_sim_choice_made_elsewhere_stops_this_tab(sim):
    other = sim["index"]["other_tab_chooses_app"]
    assert other["before"]["screen"] == "main" and other["before"]["socketsOpen"] == 1
    for obs in (other["after"], other["later"], sim["index"]["app_chosen_while_hidden"],
                sim["index"]["app_chosen_before_reconnect"]):
        assert obs["screen"] == "app"
        assert obs["socketsOpen"] == 0 and obs["sockets"] == 1      # closed, never reopened
        assert obs["camera"] == "off"
        assert obs["errors"] == []
    # The page redeemed its code before the app was chosen elsewhere; it still stays off.
    pairing = sim["index"]["app_chosen_while_page_pairs"]
    assert len(pairing["pairFetches"]) == 1
    assert pairing["screen"] == "app" and pairing["sockets"] == 0
    assert pairing["cameraRequests"] == 0 and pairing["errors"] == []
    bfcache = sim["index"]["bfcache_after_choice"]
    assert bfcache["restored"]["screen"] == "app" and bfcache["restored"]["socketsOpen"] == 0
    assert bfcache["restored"]["sockets"] == 1 and bfcache["restored"]["camera"] == "off"
    after = bfcache["afterUsePage"]
    assert after["screen"] == "main" and after["sockets"] == 2 and after["socketsOpen"] == 1
    # Restored (not yet visible) with a connection that is still open: only the pageshow
    # check catches it.
    open_socket = sim["index"]["bfcache_open_socket_after_choice"]
    assert open_socket["before"]["screen"] == "main" and open_socket["before"]["socketsOpen"] == 1
    restored = open_socket["restored"]
    assert restored["screen"] == "app" and restored["socketsOpen"] == 0
    assert restored["sockets"] == 1 and restored["camera"] == "off" and restored["errors"] == []
    scan = sim["index"]["hashchange_while_streaming"]
    assert scan["screen"] == "choice" and scan["socketsOpen"] == 0 and scan["camera"] == "off"
    assert scan["pairFetches"] == []


@needs_node
def test_sim_install_page(sim):
    c = sim["constants"]
    loc = {"hostname": "10.42.0.7", "port": "8443", "origin": c["ORIGIN"]}
    s = sim["install"]["install_with_code"]
    first = s["first"]
    assert first["errors"] == []
    assert first["hash"] == "" and first["path"] == "/static/app.html"
    check_intent(first["openHref"], loc, c["CODE"], c["FP"])
    assert first["withCodeHidden"] is False and first["noCodeHidden"] is True
    assert first["failedHidden"] is True
    assert first["apkSize"] == "(4.2 MB)"
    # The only request is the size check: the code never goes to the laptop.
    assert first["fetches"] == [{"url": "/app/PhoneCam.apk", "method": "HEAD", "body": None}]
    assert first["local"] == {}
    after = s["afterOpen"]
    assert after["local"] == {"phonecam.v1.useApp": "1"}               # the app was chosen
    assert after["failedHidden"] is False                             # Chrome fell back: not installed
    reload = s["reload"]
    assert reload["openHref"] == first["openHref"] and reload["withCodeHidden"] is False
    for name in ("install_without_code", "install_bad_fp"):
        obs = sim["install"][name]
        assert obs["openHref"] is None and obs["withCodeHidden"] is True, name
        assert obs["noCodeHidden"] is False and obs["session"] == {} and obs["hash"] == "", name
    damaged = sim["install"]["install_damaged_link_drops_old_code"]
    for obs in (damaged["onLoad"], damaged["afterHashChange"]):
        assert obs["errors"] == [] and obs["hash"] == ""
        assert obs["session"] == {}, "an older pending code must not be kept for a new link"
        assert obs["openHref"] is None and obs["withCodeHidden"] is True
        assert obs["noCodeHidden"] is False and obs["failedHidden"] is True
    assert intent_code(damaged["withCode"]["openHref"]) == c["CODE"]      # it was offered before
    missing = sim["install"]["install_apk_missing"]
    assert missing["apkMissingHidden"] is False and missing["apkLinkHidden"] is True
    for group in sim["install"].values():
        for obs in ([group] if "fetches" in group else group.values()):
            for f in obs["fetches"]:
                assert c["CODE"] not in json.dumps(f)


# =================================================================== e2e_phone_sim.py
def _load_parse_pair_url():
    """parse_pair_url from tests/e2e_phone_sim.py, without importing that Windows-only
    script (it loads kernel32 at import time)."""
    tree = ast.parse(E2E_SCRIPT.read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "parse_pair_url")
    namespace: dict = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(E2E_SCRIPT), "exec"), namespace)
    return namespace["parse_pair_url"]


@pytest.mark.parametrize("url, expected", [
    (f"https://10.42.0.7:18443/#pair={CODE}&fp={FP}", (CODE, FP)),
    (f"https://10.42.0.7:18443/#pair={CODE}", (CODE, None)),
    (f"https://127.0.0.1:18443/#pair={CODE}&x=1&fp={FP}", (CODE, FP)),
    ("https://127.0.0.1:18443/", ("", None)),
    ("https://127.0.0.1:18443/#other", ("", None)),
])
def test_e2e_script_parses_the_pairing_url(url, expected):
    assert _load_parse_pair_url()(url) == expected
