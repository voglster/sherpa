"""Tests for the phone_camera tool.

Run: uv run --with pytest --with pillow pytest tests/test_phone_camera.py -v
No phone required — the DeskEye HTTP transport and adb are both stubbed.
"""

from __future__ import annotations

import importlib.util
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

_SPEC = importlib.util.spec_from_file_location(
    "phone_camera", Path(__file__).resolve().parent.parent / "tools" / "phone_camera.py"
)
phone_camera = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(phone_camera)

PIXEL = "PIXEL1 device usb:7-1 product:taimen model:Pixel_2_XL device:taimen transport_id:15"
OTHER = "OTHER1 device usb:7-2 product:x model:Galaxy device:x transport_id:16"
BATTERY = """Current Battery Service state:
  USB powered: true
  Max charging voltage: 5000000
  status: 2
  level: {level}
  voltage: {voltage}
"""


def listing(*rows):
    return "\n".join(["List of devices attached", *rows, "", ""])


def choose(*rows, serial=None):
    return phone_camera.choose_phone(phone_camera.parse_devices(listing(*rows)), serial)


# --------------------------------------------------------------------------- #
# DeskEye HTTP path (the default)                                              #
# --------------------------------------------------------------------------- #

class _FakeResponse:
    def __init__(self, data: bytes):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def deskeye(monkeypatch, tmp_path):
    """A pretend DeskEye phone served from memory by stubbing urlopen, so the tool's own
    request/error handling runs for real."""
    import io

    monkeypatch.setenv("DESKEYE_HOST", "10.0.0.9")
    monkeypatch.setenv("DESKEYE_TOKEN", "testtoken")
    monkeypatch.setattr(phone_camera, "PHOTO_DIR", tmp_path / "photos")

    store: dict[str, bytes] = {}
    state = {"battery": 80, "freeBytes": 1000, "captures": 0, "charging": True}

    def fail(code, message):
        return urllib.error.HTTPError("", code, "err", {}, io.BytesIO(json.dumps({"error": message}).encode()))

    def fake_urlopen(request, timeout=None):
        parsed = urllib.parse.urlparse(request.full_url)
        path, query, method = parsed.path, urllib.parse.parse_qs(parsed.query), request.get_method()
        if path != "/health" and query.get("t", [""])[0] != "testtoken":
            raise fail(401, "bad or missing token")
        if path == "/health":
            return _FakeResponse(json.dumps({"ok": True, "battery": state["battery"], "charging": state["charging"], "freeBytes": state["freeBytes"]}).encode())
        if path == "/battery":
            return _FakeResponse(json.dumps({
                "percent": state["battery"], "charging": state["charging"], "status": "charging" if state["charging"] else "discharging",
                "plugged": "usb" if state["charging"] else "unplugged", "health": "good", "temperatureC": 21.4, "voltageMv": 4389,
            }).encode())
        if path == "/photo" and method == "POST":
            state["captures"] += 1
            pid = f"DESKEYE_{state['captures']}.jpg"
            source = tmp_path / "src.jpg"
            Image.new("RGB", (400, 300), "red").save(source)
            store[pid] = source.read_bytes()
            return _FakeResponse(json.dumps({"id": pid, "w": 400, "h": 300, "bytes": len(store[pid])}).encode())
        if path.startswith("/photo/") and method == "GET":
            pid = path.removeprefix("/photo/")
            if pid not in store:
                raise fail(404, "no such photo")
            return _FakeResponse(store[pid])
        if path.startswith("/photo/") and method == "DELETE":
            pid = path.removeprefix("/photo/")
            if pid not in store:
                raise fail(404, "no such photo")
            del store[pid]
            return _FakeResponse(json.dumps({"deleted": pid}).encode())
        if path == "/list":
            photos = [{"id": k, "bytes": len(v), "modified": 0, "mine": True} for k, v in store.items()]
            return _FakeResponse(json.dumps({"photos": photos, "count": len(photos)}).encode())
        if path == "/clear" and method == "POST":
            count = len(store)
            store.clear()
            return _FakeResponse(json.dumps({"cleared": count}).encode())
        raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(phone_camera.urllib.request, "urlopen", fake_urlopen)
    return SimpleNamespace(store=store, state=state)


def test_look_captures_downloads_and_clears_the_shot_from_the_phone(deskeye, capsys):
    phone_camera.main(["look"])
    assert deskeye.store == {}  # copied, then removed from the phone
    photos = list((phone_camera.PHOTO_DIR).glob("*.jpg"))
    assert any(p.name == "DESKEYE_1.jpg" for p in photos)
    assert any(p.name == "DESKEYE_1-preview.jpg" for p in photos)
    assert "400x300" in capsys.readouterr().out


def test_keep_on_phone_leaves_the_shot(deskeye):
    phone_camera.main(["look", "--keep-on-phone"])
    assert "DESKEYE_1.jpg" in deskeye.store


def test_a_nearly_flat_battery_blocks_the_camera_until_forced(deskeye):
    deskeye.state["battery"] = 2
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["look"])
    assert exit_info.value.code == 2
    phone_camera.main(["look", "--force"])
    assert (phone_camera.PHOTO_DIR / "DESKEYE_1.jpg").is_file()


def test_list_delete_and_clear(deskeye, capsys):
    phone_camera.main(["look", "--keep-on-phone"])
    phone_camera.main(["look", "--keep-on-phone"])
    capsys.readouterr()  # drain the look output
    phone_camera.main(["list", "--json"])
    assert json.loads(capsys.readouterr().out)["count"] == 2

    phone_camera.main(["delete", "DESKEYE_1.jpg"])
    assert "DESKEYE_1.jpg" not in deskeye.store
    capsys.readouterr()  # drain the delete output

    phone_camera.main(["clear", "--json"])
    assert json.loads(capsys.readouterr().out)["cleared"] == 1
    assert deskeye.store == {}


def test_deleting_an_unknown_photo_is_explained(deskeye, capsys):
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["delete", "nope.jpg"])
    assert exit_info.value.code == 1
    assert "no such photo" in capsys.readouterr().out


def test_the_request_carries_the_token():
    client = phone_camera.DeskEye.__new__(phone_camera.DeskEye)
    client.base, client.token = "http://10.0.0.9:8080", "secret123"
    assert "t=secret123" in client._url("/list")
    assert client._url("/list").startswith("http://10.0.0.9:8080/list?")


def test_status_reports_charging_and_temperature(deskeye):
    state = phone_camera.describe_phone()
    assert state["battery_percent"] == 80
    assert state["charging"] is True
    assert state["temperature_c"] == 21.4
    assert state["battery_health"] == "good"


def test_status_shows_on_battery_when_unplugged(deskeye):
    deskeye.state["charging"] = False
    state = phone_camera.describe_phone()
    assert state["charging"] is False
    assert state["battery_status"] == "discharging"


def test_missing_config_asks_for_the_secrets(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("DESKEYE_HOST", raising=False)
    monkeypatch.delenv("DESKEYE_TOKEN", raising=False)
    monkeypatch.setattr(phone_camera, "VAULT_PATH", tmp_path / "vault.json")
    with pytest.raises(SystemExit):
        phone_camera.main(["look"])
    err = capsys.readouterr().err
    assert "MISSING_SECRET: DESKEYE_HOST" in err and "MISSING_SECRET: DESKEYE_TOKEN" in err


def test_an_unreachable_phone_is_explained(monkeypatch, capsys):
    monkeypatch.setenv("DESKEYE_HOST", "10.0.0.9")
    monkeypatch.setenv("DESKEYE_TOKEN", "testtoken")

    def refuse(*args, **kwargs):
        raise urllib.error.URLError("Connection refused")

    monkeypatch.setattr(phone_camera.urllib.request, "urlopen", refuse)
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["list"])
    assert exit_info.value.code == 2
    assert "not answering" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Device selection and image helpers (transport-independent)                   #
# --------------------------------------------------------------------------- #

def test_prefers_the_pixel_when_other_phones_are_connected():
    assert choose(OTHER, PIXEL) == "PIXEL1"


def test_a_requested_serial_wins():
    assert choose(OTHER, PIXEL, serial="OTHER1") == "OTHER1"


@pytest.mark.parametrize("rows, message", [((), "no phone"), (("PIXEL1 unauthorized usb:7-1",), "not allowed")])
def test_unusable_connections_are_explained(rows, message):
    with pytest.raises(phone_camera.PhoneError, match=message):
        choose(*rows)


def test_battery_voltage_is_not_confused_with_charger_voltage():
    assert phone_camera.parse_battery(BATTERY.format(level=3, voltage=3903))["millivolts"] == 3903


@pytest.mark.parametrize("region", ["0,0,1", "a,b,c,d", "0.8,0,0.5,0.5", "0,0,0,1"])
def test_bad_regions_are_rejected(region):
    with pytest.raises(phone_camera.PhoneError):
        phone_camera.parse_region(region)


def test_zoom_enlarges_the_requested_corner(tmp_path):
    photo = tmp_path / "photo.jpg"
    image = Image.new("RGB", (400, 400), "white")
    image.paste("blue", (200, 200, 400, 400))
    image.save(photo, quality=95)

    with Image.open(phone_camera.write_crop(photo, (0.5, 0.5, 0.5, 0.5), 0)) as crop:
        assert max(crop.size) == phone_camera.PREVIEW_EDGE
        red, _, blue = crop.getpixel((800, 800))
        assert blue > 200 and red < 60


# --------------------------------------------------------------------------- #
# USB fallback (adb + Google Camera)                                           #
# --------------------------------------------------------------------------- #

@pytest.fixture
def usb(monkeypatch, tmp_path):
    class FakePhone:
        def __init__(self):
            self.files = {"/sdcard/DCIM/Camera/family.jpg": b"keep me"}
            self.voltage = 3900
            self.level = 50
            self.window = phone_camera.CAMERA_PACKAGE
            self.commands: list[str] = []
            self.truncate_copy = False

        def snap(self):
            source = tmp_path / "shot.jpg"
            Image.new("RGB", (400, 300), "red").save(source)
            self.files["/sdcard/DCIM/Camera/new.jpg"] = source.read_bytes()

        def adb(self, *args, timeout=20):
            if args[0] == "devices":
                return listing(PIXEL)
            if args[2] == "pull":
                content = self.files[args[3]]
                Path(args[4]).write_bytes(content[:10] if self.truncate_copy else content)
                return ""
            command = args[3]
            self.commands.append(command)
            if command == "dumpsys battery":
                return BATTERY.format(level=self.level, voltage=self.voltage)
            if command.startswith("stat"):
                return "\n".join(f"{len(content)} {path}" for path, content in self.files.items())
            if command.startswith("rm "):
                self.files.pop(command.removeprefix("rm "), None)
            if command == "wm size":
                return "Physical size: 1440x2880"
            if command.startswith("input tap"):
                self.snap()
            return self.window if "mCurrentFocus" in command else ""

    fake = FakePhone()
    monkeypatch.setattr(phone_camera, "run_adb", fake.adb)
    monkeypatch.setattr(phone_camera, "PHOTO_DIR", tmp_path / "photos")
    monkeypatch.setattr(phone_camera, "AUTOFOCUS_SECONDS", 0)
    monkeypatch.setattr(phone_camera, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(phone_camera, "CAMERA_OPEN_SECONDS", 0.05)
    monkeypatch.setattr(phone_camera, "PHOTO_SAVE_SECONDS", 0.05)
    return fake


def test_usb_look_copies_the_new_photo_and_removes_only_that_one(usb, capsys):
    phone_camera.main(["look", "--usb"])
    assert list(usb.files) == ["/sdcard/DCIM/Camera/family.jpg"]
    assert (phone_camera.PHOTO_DIR / "new.jpg").is_file()
    assert "400x300" in capsys.readouterr().out


def test_usb_incomplete_copy_never_deletes_the_original(usb):
    usb.truncate_copy = True
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["look", "--usb"])
    assert exit_info.value.code == 1
    assert "/sdcard/DCIM/Camera/new.jpg" in usb.files


def test_usb_nothing_is_tapped_when_the_camera_is_not_in_front(usb):
    usb.window = "NotificationShade"
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["look", "--usb"])
    assert exit_info.value.code == 2
    assert not any(command.startswith("input tap") for command in usb.commands)
