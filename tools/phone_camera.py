#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["python-toon==0.1.3", "pillow>=11"]
# ///
"""
name: phone_camera
description: Take a look at something on Jim's desk. Picks up the USB-connected Pixel phone, takes a photo, and returns image paths to read. Use for "look at this", "what does this look like", "pick up the phone", "take a photo".
categories: [camera, photo, phone, look, see, eyes, desk, android, pixel, adb]
axi: true
usage: |
  look [--keep-on-phone] [--force] [--json]
  zoom <PHOTO> --region LEFT,TOP,WIDTH,HEIGHT [--rotate DEGREES] [--json]
  status [--json]
  Read `preview` first, then `zoom` into the original for small print.
  --region values are fractions of the photo, e.g. 0.5,0.5,0.25,0.25.
operations:
  look:
    tier: write
    argv: ["look"]
    optional:
      keep_on_phone: "--keep-on-phone"
      force: "--force"
    notes: "Photographs whatever the phone is pointed at, then removes that one photo from the phone once copied."
  zoom:
    tier: read
    argv: ["zoom", "{photo}", "--region", "{region}"]
    optional:
      rotate: "--rotate"
    notes: "Writes the enlarged crop beside the photo and returns its path."
  status:
    tier: read
    argv: ["status"]
"""

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sherpa.render import bin_line, emit, fail, parse_strict

PHOTO_DIR = Path.home() / ".sherpa" / "cache" / "phone_camera"
PHONE_PHOTO_DIR = "/sdcard/DCIM/Camera"
PHONE_MODEL = "Pixel_2_XL"
CAMERA_PACKAGE = "com.google.android.GoogleCamera"
SHUTTER_POSITION = (0.5, 0.796)
PREVIEW_EDGE = 1600
MIN_MILLIVOLTS = 3300
LOW_BATTERY_PERCENT = 10
CAMERA_OPEN_SECONDS = 8
PHOTO_SAVE_SECONDS = 15
AUTOFOCUS_SECONDS = 1.5
POLL_SECONDS = 0.3


class PhoneError(Exception):
    def __init__(self, message: str, help: str, needs_change: bool = False):
        super().__init__(message)
        self.help = help
        self.needs_change = needs_change


def run_adb(*args: str, timeout: float = 20) -> str:
    if not shutil.which("adb"):
        raise PhoneError("adb is not installed", "install android-tools, then sherpa phone_camera status", True)
    try:
        result = subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PhoneError("the phone stopped responding", "replug the USB cable, then sherpa phone_camera status")
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
        raise PhoneError("the phone rejected a command", "sherpa phone_camera status")
    return result.stdout


def parse_devices(listing: str) -> list[dict[str, str]]:
    devices = []
    for line in listing.splitlines()[1:]:
        serial, _, rest = line.partition(" ")
        if not rest.strip():
            continue
        state, *attributes = rest.split()
        devices.append({"serial": serial, "state": state, **dict(a.split(":", 1) for a in attributes if ":" in a)})
    return devices


def choose_phone(devices: list[dict[str, str]], wanted_serial: str | None = None) -> str:
    if wanted_serial:
        devices = [device for device in devices if device["serial"] == wanted_serial]
    if any(device["state"] == "unauthorized" for device in devices):
        raise PhoneError(
            "the phone has not allowed this computer", "tap Allow on the phone, then sherpa phone_camera status", True
        )
    ready = [device for device in devices if device["state"] == "device"]
    camera_phones = [device for device in ready if device.get("model") == PHONE_MODEL] or ready
    if not camera_phones:
        raise PhoneError(
            "no phone is connected", "plug the phone in with USB debugging on, then sherpa phone_camera status", True
        )
    if len(camera_phones) > 1:
        raise PhoneError(
            "several phones are connected", "PHONE_CAMERA_SERIAL=<serial> sherpa phone_camera look", True
        )
    return camera_phones[0]["serial"]


def parse_battery(report: str) -> dict[str, int | bool]:
    values = dict(re.findall(r"^\s{2}([\w ]+): (\S+)$", report, re.MULTILINE))
    return {
        "percent": int(values["level"]),
        "millivolts": int(values["voltage"]),
        "charging": values["status"] in ("2", "5"),
    }


def parse_region(text: str) -> tuple[float, float, float, float]:
    help = "sherpa phone_camera zoom <photo> --region 0.25,0.25,0.5,0.5"
    try:
        left, top, width, height = (float(part) for part in text.split(","))
    except ValueError:
        raise PhoneError("--region needs LEFT,TOP,WIDTH,HEIGHT", help, True)
    inside = left >= 0 and top >= 0 and width > 0 and height > 0 and left + width <= 1 and top + height <= 1
    if not inside:
        raise PhoneError("--region must lie within 0 to 1", help, True)
    return left, top, width, height


class Phone:
    def __init__(self, serial: str):
        self.serial = serial

    def shell(self, command: str) -> str:
        return run_adb("-s", self.serial, "shell", command)

    def battery(self) -> dict[str, int | bool]:
        return parse_battery(self.shell("dumpsys battery"))

    def is_locked(self) -> bool:
        return "secure=true" in self.shell("dumpsys window policy | grep -E '^ +secure='; true")

    def wake(self) -> None:
        self.shell("input keyevent KEYCODE_WAKEUP; sleep 0.4; wm dismiss-keyguard")

    def sleep(self) -> None:
        self.shell("input keyevent KEYCODE_HOME; input keyevent KEYCODE_SLEEP")

    def focused_window(self) -> str:
        return self.shell("dumpsys window | grep mCurrentFocus; true")

    def open_camera(self) -> None:
        self.shell("am start -a android.media.action.STILL_IMAGE_CAMERA >/dev/null 2>&1")
        deadline = time.monotonic() + CAMERA_OPEN_SECONDS
        while CAMERA_PACKAGE not in self.focused_window():
            if time.monotonic() > deadline:
                blocker = "its screen lock" if self.is_locked() else "a pop-up"
                raise PhoneError(
                    f"the camera did not open, probably because of {blocker}",
                    "clear the phone's screen, then sherpa phone_camera look",
                    True,
                )
            time.sleep(POLL_SECONDS)
        time.sleep(AUTOFOCUS_SECONDS)

    def tap_shutter(self) -> None:
        width, height = map(int, re.findall(r"(\d+)x(\d+)", self.shell("wm size"))[-1])
        across, down = SHUTTER_POSITION
        self.shell(f"input tap {round(width * across)} {round(height * down)}")

    def photos(self) -> dict[str, int]:
        listing = self.shell(f"stat -c '%s %n' {PHONE_PHOTO_DIR}/*.jpg 2>/dev/null; true")
        return {path: int(size) for size, path in (line.split(" ", 1) for line in listing.splitlines())}

    def wait_for_new_photo(self, before: dict[str, int]) -> tuple[str, int]:
        deadline = time.monotonic() + PHOTO_SAVE_SECONDS
        previous: dict[str, int] = {}
        while time.monotonic() < deadline:
            new = {path: size for path, size in self.photos().items() if path not in before}
            settled = [path for path, size in new.items() if size and previous.get(path) == size]
            if settled:
                return settled[0], new[settled[0]]
            previous = new
            time.sleep(POLL_SECONDS)
        raise PhoneError(
            "the shutter was tapped but no photo was saved",
            "check the phone's camera for a pop-up, then sherpa phone_camera look",
        )

    def take_photo(self) -> tuple[str, int]:
        before = self.photos()
        self.wake()
        try:
            self.open_camera()
            self.tap_shutter()
            return self.wait_for_new_photo(before)
        finally:
            self.sleep()

    def copy_photo(self, remote: str, size: int, destination: Path) -> None:
        run_adb("-s", self.serial, "pull", remote, str(destination), timeout=60)
        if destination.stat().st_size != size:
            raise PhoneError("the photo copied incompletely; it is still on the phone", "sherpa phone_camera look")

    def delete_photo(self, remote: str) -> None:
        self.shell(f"rm {shlex.quote(remote)}")
        self.shell(
            "content delete --uri content://media/external/images/media "
            f"--where {shlex.quote(f'_data=\"/storage/emulated/0/{remote.removeprefix("/sdcard/")}\"')} >/dev/null 2>&1; true"
        )


def connect() -> Phone:
    return Phone(choose_phone(parse_devices(run_adb("devices", "-l")), os.environ.get("PHONE_CAMERA_SERIAL")))


def write_preview(photo: Path) -> tuple[Path, str]:
    destination = photo.with_name(f"{photo.stem}-preview.jpg")
    with Image.open(photo) as image:
        upright = ImageOps.exif_transpose(image)
        size = f"{upright.width}x{upright.height}"
        upright.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE))
        upright.save(destination, quality=88)
    return destination, size


def write_crop(photo: Path, region: tuple[float, float, float, float], rotate: float) -> Path:
    left, top, width, height = region
    label = "-".join(f"{round(value * 1000)}" for value in region)
    destination = photo.with_name(f"{photo.stem}-zoom-{label}-r{rotate:g}.jpg")
    with Image.open(photo) as image:
        upright = ImageOps.exif_transpose(image).convert("RGB")
        box = (left * upright.width, top * upright.height, (left + width) * upright.width, (top + height) * upright.height)
        crop = upright.crop(tuple(round(edge) for edge in box)).rotate(-rotate, expand=True)
        scale = PREVIEW_EDGE / max(crop.size)
        crop.resize((round(crop.width * scale), round(crop.height * scale)), Image.LANCZOS).save(destination, quality=92)
    return destination


def cmd_look(args: argparse.Namespace) -> None:
    phone = connect()
    battery = phone.battery()
    if battery["millivolts"] < MIN_MILLIVOLTS and not args.force:
        raise PhoneError(
            f"the phone's battery is too low for the camera ({battery['percent']}%, {battery['millivolts']} mV)",
            "let it charge, or sherpa phone_camera look --force",
            True,
        )
    remote, size = phone.take_photo()
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    photo = PHOTO_DIR / Path(remote).name
    phone.copy_photo(remote, size, photo)
    if not args.keep_on_phone:
        phone.delete_photo(remote)
    preview, dimensions = write_preview(photo)
    payload = {"preview": str(preview), "original": str(photo), "size": dimensions, "battery_percent": battery["percent"]}
    if battery["percent"] < LOW_BATTERY_PERCENT:
        payload["warning"] = "phone battery is low; leave it charging between photos"
    payload["help"] = [f"sherpa phone_camera zoom {photo} --region <left,top,width,height>"]
    emit(payload, as_json=args.json)


def cmd_zoom(args: argparse.Namespace) -> None:
    photo = args.photo.expanduser().resolve()
    if not photo.is_file():
        raise PhoneError(f"no photo at {photo}", "sherpa phone_camera look", True)
    emit({"zoomed": str(write_crop(photo, parse_region(args.region), args.rotate)), "original": str(photo)}, as_json=args.json)


def describe_phone() -> dict:
    phone = connect()
    battery = phone.battery()
    return {
        "connected": True,
        "battery_percent": battery["percent"],
        "battery_millivolts": battery["millivolts"],
        "charging": battery["charging"],
        "screen_lock": phone.is_locked(),
        "ready": battery["millivolts"] >= MIN_MILLIVOLTS and not phone.is_locked(),
    }


def cmd_home() -> None:
    print(bin_line(sys.argv[0]))
    print("description: Take a look at something on Jim's desk through the USB-connected phone.")
    try:
        state = describe_phone()
        print(f"phone: connected, {state['battery_percent']}% battery, {'ready' if state['ready'] else 'not ready'}")
    except PhoneError as error:
        print(f"phone: {error}")
    print("hint: sherpa phone_camera look")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Take a look through the USB-connected phone.")
    sub = parser.add_subparsers(dest="command")

    look = sub.add_parser("look", help="Take a photo and copy it to this computer")
    look.add_argument("--keep-on-phone", action="store_true", help="Leave the photo on the phone after copying it")
    look.add_argument("--force", action="store_true", help="Try even when the battery is nearly flat")

    zoom = sub.add_parser("zoom", help="Enlarge part of a photo")
    zoom.add_argument("photo", type=Path, help="Path to the original photo")
    zoom.add_argument("--region", required=True, help="LEFT,TOP,WIDTH,HEIGHT as fractions of the photo")
    zoom.add_argument("--rotate", type=float, default=0, help="Degrees clockwise")

    status = sub.add_parser("status", help="Report whether the phone is ready")
    subparsers = {"look": look, "zoom": zoom, "status": status}
    for subparser in subparsers.values():
        subparser.add_argument("--json", action="store_true", help="Emit JSON")

    args = parse_strict(parser, subparsers, argv)
    try:
        match args.command:
            case "look":
                cmd_look(args)
            case "zoom":
                cmd_zoom(args)
            case "status":
                emit(describe_phone(), as_json=args.json)
            case _:
                cmd_home()
    except PhoneError as error:
        fail(str(error), help=error.help, usage=error.needs_change)


if __name__ == "__main__":
    main()
