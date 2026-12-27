#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["python-toon==0.1.3", "pillow>=11"]
# ///
"""
name: phone_camera
description: Take a look at something on Jim's desk. Drives the desk-mounted Pixel (DeskEye) over WiFi to take a photo and returns image paths to read. Use for "look at this", "what does this look like", "pick up the phone", "take a photo".
categories: [camera, photo, phone, look, see, eyes, desk, android, pixel, deskeye]
axi: true
secrets:
  - DESKEYE_HOST
  - DESKEYE_TOKEN
usage: |
  look [--torch] [--keep-on-phone] [--usb] [--force] [--json]
  zoom <PHOTO> --region LEFT,TOP,WIDTH,HEIGHT [--rotate DEGREES] [--json]
  list [--all] [--json]
  delete <ID> [--json]
  clear [--all] [--json]
  status [--json]
  Read `preview` first, then `zoom` into the original for small print.
  --region values are fractions of the photo, e.g. 0.5,0.5,0.25,0.25.
operations:
  look:
    tier: write
    argv: ["look"]
    optional:
      torch: "--torch"
      keep_on_phone: "--keep-on-phone"
      usb: "--usb"
      force: "--force"
    notes: "Takes a photo through the desk phone and copies it here, removing that one shot from the phone unless --keep-on-phone. --usb uses the cabled Google Camera instead of DeskEye for a higher-quality shot."
  zoom:
    tier: read
    argv: ["zoom", "{photo}", "--region", "{region}"]
    optional:
      rotate: "--rotate"
    notes: "Writes the enlarged crop beside the photo and returns its path."
  list:
    tier: read
    argv: ["list"]
    optional:
      all: "--all"
    notes: "Lists DeskEye's photos; --all also includes shots taken in the phone's own camera."
  delete:
    tier: write
    argv: ["delete", "{id}"]
    notes: "Removes one photo from the phone by id."
  clear:
    tier: dangerous
    argv: ["clear"]
    optional:
      all: "--all"
    notes: "Deletes every DeskEye photo from the phone; --all also deletes the phone's own camera shots."
  status:
    tier: read
    argv: ["status"]
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sherpa.render import bin_line, emit, fail, parse_strict

PHOTO_DIR = Path.home() / ".sherpa" / "cache" / "phone_camera"
VAULT_PATH = Path.home() / ".sherpa" / "vault.json"
DEFAULT_PORT = 8080
PREVIEW_EDGE = 1600
LOW_BATTERY_PERCENT = 15
MIN_BATTERY_PERCENT = 5
HTTP_TIMEOUT = 30

# --- USB fallback (adb + Google Camera) constants ---
PHONE_PHOTO_DIR = "/sdcard/DCIM/Camera"
PHONE_MODEL = "Pixel_2_XL"
CAMERA_PACKAGE = "com.google.android.GoogleCamera"
SHUTTER_POSITION = (0.5, 0.796)
MIN_MILLIVOLTS = 3300
CAMERA_OPEN_SECONDS = 8
PHOTO_SAVE_SECONDS = 15
AUTOFOCUS_SECONDS = 1.5
POLL_SECONDS = 0.3


class PhoneError(Exception):
    def __init__(self, message: str, help: str, needs_change: bool = False):
        super().__init__(message)
        self.help = help
        self.needs_change = needs_change


# --------------------------------------------------------------------------- #
# DeskEye HTTP client — the default path                                       #
# --------------------------------------------------------------------------- #

def _vault() -> dict:
    if VAULT_PATH.exists():
        return json.loads(VAULT_PATH.read_text())
    return {}


def _config() -> tuple[str, str]:
    vault = _vault()
    host = os.environ.get("DESKEYE_HOST") or vault.get("DESKEYE_HOST")
    token = os.environ.get("DESKEYE_TOKEN") or vault.get("DESKEYE_TOKEN")
    missing = [name for name, value in (("DESKEYE_HOST", host), ("DESKEYE_TOKEN", token)) if not value]
    if missing:
        for name in missing:
            print(f"MISSING_SECRET: {name}", file=sys.stderr)
        raise PhoneError(
            "DeskEye is not configured yet",
            "run ~/src/scratch/deskeye/provision.sh to print the phone's host and token, then set them",
            True,
        )
    return host, token


class DeskEye:
    def __init__(self):
        host, self.token = _config()
        self.base = host if host.startswith("http") else f"http://{host}"
        if not re.search(r":\d+$", self.base):
            self.base += f":{DEFAULT_PORT}"

    def _url(self, path: str, params: dict | None = None) -> str:
        query = dict(params or {})
        query["t"] = self.token
        return f"{self.base}{path}?{urllib.parse.urlencode(query)}"

    def _request(self, path: str, method: str = "GET", params: dict | None = None) -> bytes:
        request = urllib.request.Request(self._url(path, params), method=method)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            detail = _error_message(error.read())
            if error.code == 401:
                raise PhoneError("DeskEye rejected the token", "re-run provision.sh and update DESKEYE_TOKEN", True)
            raise PhoneError(f"the phone could not {method} {path}: {detail}", "sherpa phone_camera status")
        except urllib.error.URLError as error:
            raise PhoneError(
                f"the desk phone is not answering ({error.reason})",
                "check the phone is on, awake on WiFi, and DeskEye is running; then sherpa phone_camera status",
                True,
            )

    def _json(self, path: str, method: str = "GET", params: dict | None = None) -> dict:
        return json.loads(self._request(path, method, params))

    def health(self) -> dict:
        return json.loads(self._request("/health"))

    def battery(self) -> dict:
        return self._json("/battery")

    def capture(self, torch: bool) -> dict:
        return self._json("/photo", "POST", {"torch": "1"} if torch else None)

    def download(self, photo_id: str, destination: Path) -> None:
        destination.write_bytes(self._request(f"/photo/{photo_id}"))

    def list(self, include_user_photos: bool) -> list[dict]:
        return self._json("/list", params={"all": "1"} if include_user_photos else None)["photos"]

    def delete(self, photo_id: str) -> None:
        self._json(f"/photo/{photo_id}", "DELETE")

    def clear(self, include_user_photos: bool) -> int:
        return self._json("/clear", "POST", {"scope": "all"} if include_user_photos else None)["cleared"]


def _error_message(body: bytes) -> str:
    try:
        return json.loads(body).get("error", body.decode(errors="replace"))
    except (json.JSONDecodeError, ValueError):
        return body.decode(errors="replace")[:200]


# --------------------------------------------------------------------------- #
# Shared image helpers                                                         #
# --------------------------------------------------------------------------- #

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


# --------------------------------------------------------------------------- #
# USB fallback — adb + Google Camera (higher quality, needs the cable)         #
# --------------------------------------------------------------------------- #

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
            "no phone is connected over USB", "plug the phone in with USB debugging on, then sherpa phone_camera status", True
        )
    if len(camera_phones) > 1:
        raise PhoneError("several phones are connected", "PHONE_CAMERA_SERIAL=<serial> sherpa phone_camera look --usb", True)
    return camera_phones[0]["serial"]


def parse_battery(report: str) -> dict[str, int | bool]:
    values = dict(re.findall(r"^\s{2}([\w ]+): (\S+)$", report, re.MULTILINE))
    return {
        "percent": int(values["level"]),
        "millivolts": int(values["voltage"]),
        "charging": values["status"] in ("2", "5"),
    }


class UsbPhone:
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
                    "clear the phone's screen, then sherpa phone_camera look --usb",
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
            "check the phone's camera for a pop-up, then sherpa phone_camera look --usb",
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
            raise PhoneError("the photo copied incompletely; it is still on the phone", "sherpa phone_camera look --usb")

    def delete_photo(self, remote: str) -> None:
        self.shell(f"rm {shlex.quote(remote)}")
        self.shell(
            "content delete --uri content://media/external/images/media "
            f"--where {shlex.quote(f'_data=\"/storage/emulated/0/{remote.removeprefix("/sdcard/")}\"')} >/dev/null 2>&1; true"
        )


def connect_usb() -> UsbPhone:
    return UsbPhone(choose_phone(parse_devices(run_adb("devices", "-l")), os.environ.get("PHONE_CAMERA_SERIAL")))


# --------------------------------------------------------------------------- #
# Commands                                                                     #
# --------------------------------------------------------------------------- #

def cmd_look(args: argparse.Namespace) -> None:
    if args.usb:
        _look_usb(args)
    else:
        _look_deskeye(args)


def _look_deskeye(args: argparse.Namespace) -> None:
    phone = DeskEye()
    health = phone.health()
    battery = health.get("battery", 100)
    if battery < MIN_BATTERY_PERCENT and not args.force:
        raise PhoneError(
            f"the phone's battery is too low for the camera ({battery}%)",
            "let it charge, or sherpa phone_camera look --force",
            True,
        )
    shot = phone.capture(args.torch)
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    photo = PHOTO_DIR / shot["id"]
    phone.download(shot["id"], photo)
    if not args.keep_on_phone:
        phone.delete(shot["id"])
    preview, dimensions = write_preview(photo)
    payload = {"preview": str(preview), "original": str(photo), "size": dimensions, "battery_percent": battery}
    if battery < LOW_BATTERY_PERCENT:
        payload["warning"] = "phone battery is low; leave it charging between photos"
    payload["help"] = [f"sherpa phone_camera zoom {photo} --region <left,top,width,height>"]
    emit(payload, as_json=args.json)


def _look_usb(args: argparse.Namespace) -> None:
    phone = connect_usb()
    battery = phone.battery()
    if battery["millivolts"] < MIN_MILLIVOLTS and not args.force:
        raise PhoneError(
            f"the phone's battery is too low for the camera ({battery['percent']}%, {battery['millivolts']} mV)",
            "let it charge, or sherpa phone_camera look --usb --force",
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


def cmd_list(args: argparse.Namespace) -> None:
    photos = DeskEye().list(args.all)
    payload = {
        "count": len(photos),
        "photos": [{"id": p["id"], "bytes": p["bytes"], "mine": p["mine"]} for p in photos],
    }
    emit(payload, as_json=args.json)


def cmd_delete(args: argparse.Namespace) -> None:
    DeskEye().delete(args.id)
    emit({"deleted": args.id}, as_json=args.json)


def cmd_clear(args: argparse.Namespace) -> None:
    cleared = DeskEye().clear(args.all)
    emit({"cleared": cleared, "scope": "all photos" if args.all else "DeskEye photos"}, as_json=args.json)


def describe_phone() -> dict:
    phone = DeskEye()
    health = phone.health()
    battery = health.get("battery", 0)
    detail = {}
    try:
        detail = phone.battery()
    except PhoneError:
        pass
    state = {
        "connected": True,
        "host": phone.base,
        "battery_percent": battery,
        "charging": health.get("charging", detail.get("charging")),
        "free_bytes": health.get("freeBytes"),
        "ready": battery >= MIN_BATTERY_PERCENT,
    }
    if detail:
        state["temperature_c"] = detail.get("temperatureC")
        state["battery_health"] = detail.get("health")
        state["battery_status"] = detail.get("status")
    return state


def cmd_home() -> None:
    print(bin_line(sys.argv[0]))
    print("description: Take a look at something on Jim's desk through the DeskEye phone.")
    try:
        state = describe_phone()
        charge = "charging" if state.get("charging") else "on battery"
        print(f"phone: {state['host']}, {state['battery_percent']}% ({charge}), {'ready' if state['ready'] else 'not ready'}")
    except PhoneError as error:
        print(f"phone: {error}")
    print("hint: sherpa phone_camera look")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Take a look through the desk-mounted DeskEye phone.")
    sub = parser.add_subparsers(dest="command")

    look = sub.add_parser("look", help="Take a photo and copy it to this computer")
    look.add_argument("--torch", action="store_true", help="Turn the phone's flash on for the shot")
    look.add_argument("--keep-on-phone", action="store_true", help="Leave the photo on the phone after copying it")
    look.add_argument("--usb", action="store_true", help="Use the cabled Google Camera instead of DeskEye (higher quality)")
    look.add_argument("--force", action="store_true", help="Try even when the battery is nearly flat")

    zoom = sub.add_parser("zoom", help="Enlarge part of a photo")
    zoom.add_argument("photo", type=Path, help="Path to the original photo")
    zoom.add_argument("--region", required=True, help="LEFT,TOP,WIDTH,HEIGHT as fractions of the photo")
    zoom.add_argument("--rotate", type=float, default=0, help="Degrees clockwise")

    listing = sub.add_parser("list", help="List photos on the phone")
    listing.add_argument("--all", action="store_true", help="Include the phone's own camera shots")

    delete = sub.add_parser("delete", help="Remove one photo from the phone")
    delete.add_argument("id", help="The photo id from list")

    clear = sub.add_parser("clear", help="Delete DeskEye photos from the phone")
    clear.add_argument("--all", action="store_true", help="Also delete the phone's own camera shots")

    status = sub.add_parser("status", help="Report whether the phone is ready")
    subparsers = {"look": look, "zoom": zoom, "list": listing, "delete": delete, "clear": clear, "status": status}
    for subparser in subparsers.values():
        subparser.add_argument("--json", action="store_true", help="Emit JSON")

    args = parse_strict(parser, subparsers, argv)
    try:
        match args.command:
            case "look":
                cmd_look(args)
            case "zoom":
                cmd_zoom(args)
            case "list":
                cmd_list(args)
            case "delete":
                cmd_delete(args)
            case "clear":
                cmd_clear(args)
            case "status":
                emit(describe_phone(), as_json=args.json)
            case _:
                cmd_home()
    except PhoneError as error:
        fail(str(error), help=error.help, usage=error.needs_change)


if __name__ == "__main__":
    main()
