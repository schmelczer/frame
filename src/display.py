#!/usr/bin/env python3
import argparse
import math
import os
import sys
from datetime import datetime
from http.client import HTTPException
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from env import load_env, require


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Display a photo from Immich on the e-ink frame.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--people",
        metavar="NAMES",
        help="Comma-separated Immich names (falls back to IMMICH_PEOPLE)",
        default=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--album",
        metavar="NAME",
        help="Use this Immich album (overrides --people)",
        default=argparse.SUPPRESS,
    )
    parser.add_argument(
        "-o",
        "--orientation",
        type=int,
        choices=[0, 90, 180, 270],
        default=0,
        help="Panel rotation in degrees",
    )
    parser.add_argument(
        "--saturation",
        type=float,
        default=1.3,
        help="Colour saturation factor (0 gives grayscale)",
    )
    parser.add_argument(
        "--contrast", type=float, default=1.05, help="Contrast factor (1 preserves contrast)"
    )
    parser.add_argument(
        "--gamma",
        type=float,
        default=0.90,
        help="Positive gamma correction factor (1 preserves brightness)",
    )
    args = parser.parse_args()

    if not math.isfinite(args.gamma) or args.gamma <= 0:
        parser.error("--gamma must be a finite number greater than zero")
    for option in ("saturation", "contrast"):
        value = getattr(args, option)
        if not math.isfinite(value) or value < 0:
            parser.error(f"--{option} must be a finite number greater than or equal to zero")

    album = getattr(args, "album", None)
    if album is not None and not album.strip():
        parser.error("--album needs a non-empty name")
    now = datetime.now()
    print(f"Time: {now:%H:%M}")
    if now.hour < 7:
        print("Night time, skipping")
        return

    load_env()
    people = getattr(args, "people", os.environ.get("IMMICH_PEOPLE", ""))
    names = [name.strip() for name in people.split(",") if name.strip()]
    if not album and not names:
        parser.error("specify --people or --album, or set IMMICH_PEOPLE in .env")

    try:
        url, key = require("IMMICH_URL"), require("IMMICH_API_KEY")
    except RuntimeError as error:
        parser.error(str(error))

    import fcntl

    with open("/tmp/frame.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another instance running, skipping")
            return
        try:
            _refresh(args, url, key, album.strip() if album else None, names)
        except (ValueError, OSError, HTTPException) as error:
            sys.exit(f"Frame refresh failed: {error}")


def _refresh(
    args: argparse.Namespace, url: str, key: str, album: str | None, names: list[str]
) -> None:
    from crop import face_aware_crop
    from dates import capture_date
    from immich import (
        ImmichClient,
        get_random_photo_from_album,
        get_random_photo_of_people,
        target_size_for_orientation,
    )
    from overlay import format_date_caption, format_location
    from PIL import Image

    client = ImmichClient(url, key)
    if album:
        print(f"Album: {album}")
        image_path, asset = get_random_photo_from_album(client, album, args.orientation)
    else:
        print(f"People: {', '.join(names)}")
        image_path, asset = get_random_photo_of_people(client, names, args.orientation)

    try:
        print(f"Immich image: {client.base_url}/photos/{asset['id']}")
        left_text = format_date_caption(capture_date(asset), is_memory=asset["_is_memory"])
        right_text = format_location(asset)
        if left_text or right_text:
            print(f"Overlay: {left_text or '-'} | {right_text or '-'}")

        faces = asset["_faces"]
        print(f"Faces: {len(faces)}")
        target_w, target_h = target_size_for_orientation(args.orientation)
        with Image.open(image_path) as preview:
            img = face_aware_crop(preview.convert("RGB"), target_w, target_h, faces)
        if args.orientation:
            img = img.rotate(args.orientation, expand=True)

        # Importing the Waveshare configuration claims GPIO pins.
        from waveshare_epd import epd7in3e

        epd = epd7in3e.EPD()
        buf = epd.getbuffer(
            img,
            saturation=args.saturation,
            contrast=args.contrast,
            gamma=args.gamma,
            left_text=left_text,
            right_text=right_text,
            orientation=args.orientation,
        )
        try:
            epd.init()
            epd.display(buf)
        except BaseException:
            # A failed or unresponsive panel may be unable to accept a sleep command.
            try:
                epd.power_off()
            except Exception as cleanup_error:
                print(f"Panel power-off also failed: {cleanup_error}", file=sys.stderr)
            raise
        epd.sleep()
    finally:
        image_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
