"""Tests for the phone_camera tool.

Run: uv run --with pytest --with pillow pytest tests/test_phone_camera.py -v
No phone required — adb is stubbed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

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


@pytest.fixture
def phone(monkeypatch, tmp_path):
    """A pretend phone: `files` is its camera folder, `snap` is what the shutter does."""

    class FakePhone:
        files = {"/sdcard/DCIM/Camera/family.jpg": b"keep me"}
        voltage = 3900
        level = 50
        window = phone_camera.CAMERA_PACKAGE
        commands: list[str] = []
        truncate_copy = False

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
                del self.files[command.removeprefix("rm ")]
            if command == "wm size":
                return "Physical size: 1440x2880"
            if command.startswith("input tap"):
                self.snap()
            return self.window if "mCurrentFocus" in command else ""

    fake = FakePhone()
    fake.files = dict(FakePhone.files)
    fake.commands = []
    monkeypatch.setattr(phone_camera, "run_adb", fake.adb)
    monkeypatch.setattr(phone_camera, "PHOTO_DIR", tmp_path / "photos")
    monkeypatch.setattr(phone_camera, "AUTOFOCUS_SECONDS", 0)
    monkeypatch.setattr(phone_camera, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(phone_camera, "CAMERA_OPEN_SECONDS", 0.05)
    monkeypatch.setattr(phone_camera, "PHOTO_SAVE_SECONDS", 0.05)
    return fake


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


def test_look_copies_the_new_photo_and_removes_only_that_one(phone, capsys):
    phone_camera.main(["look"])

    assert list(phone.files) == ["/sdcard/DCIM/Camera/family.jpg"]
    assert (phone_camera.PHOTO_DIR / "new.jpg").is_file()
    assert (phone_camera.PHOTO_DIR / "new-preview.jpg").is_file()
    assert "400x300" in capsys.readouterr().out


def test_keep_on_phone_leaves_the_photo(phone):
    phone_camera.main(["look", "--keep-on-phone"])
    assert "/sdcard/DCIM/Camera/new.jpg" in phone.files


def test_an_incomplete_copy_never_deletes_the_original(phone):
    phone.truncate_copy = True
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["look"])
    assert exit_info.value.code == 1
    assert "/sdcard/DCIM/Camera/new.jpg" in phone.files


def test_the_phone_goes_back_to_sleep_when_the_shutter_fails(phone, capsys):
    phone.snap = lambda: None
    with pytest.raises(SystemExit):
        phone_camera.main(["look"])
    assert "KEYCODE_SLEEP" in phone.commands[-1]
    assert "no photo was saved" in capsys.readouterr().out


def test_nothing_is_tapped_when_the_camera_is_not_in_front(phone):
    phone.window = "NotificationShade"
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["look"])
    assert exit_info.value.code == 2
    assert not any(command.startswith("input tap") for command in phone.commands)


def test_a_nearly_flat_battery_blocks_the_camera_until_forced(phone):
    phone.voltage = 3100
    with pytest.raises(SystemExit) as exit_info:
        phone_camera.main(["look"])
    assert exit_info.value.code == 2
    phone_camera.main(["look", "--force"])
    assert (phone_camera.PHOTO_DIR / "new.jpg").is_file()


def test_zoom_enlarges_the_requested_corner(tmp_path):
    photo = tmp_path / "photo.jpg"
    image = Image.new("RGB", (400, 400), "white")
    image.paste("blue", (200, 200, 400, 400))
    image.save(photo, quality=95)

    with Image.open(phone_camera.write_crop(photo, (0.5, 0.5, 0.5, 0.5), 0)) as crop:
        assert max(crop.size) == phone_camera.PREVIEW_EDGE
        red, _, blue = crop.getpixel((800, 800))
        assert blue > 200 and red < 60
