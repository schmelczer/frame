#!/usr/bin/env python3
import json
import random
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.request import Request

from crop import heads_fit_in_crop
from net import urlopen_with_retry
from PIL import Image

HISTORY_FILE = Path(__file__).parent.parent / "photo_history.json"
CACHE_DIR = Path(tempfile.gettempdir()) / "frame_cache"

# Soft preference for picking photos whose orientation matches the frame.
# Mismatched-orientation photos still appear, just less often, since
# face_aware_crop can often compose them without losing heads.
ORIENTATION_MATCH_WEIGHT = 0.8
ORIENTATION_DIFFER_WEIGHT = 0.2
FRAME_LANDSCAPE = (800, 480)
FRAME_PORTRAIT = (480, 800)

_ROTATED_EXIF_ORIENTATIONS = {5, 6, 7, 8, "5", "6", "7", "8"}


def _cache_get(key: str) -> list[dict] | None:
    path = CACHE_DIR / f"{key}.json"
    try:
        if time.time() - path.stat().st_mtime > 3600:
            return None
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _cache_set(key: str, value: list[dict]) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    (CACHE_DIR / f"{key}.json").write_text(json.dumps(value))


def _load_history() -> tuple[set[str], datetime]:
    """Load (displayed, created_at). Resets if missing/corrupt or older than 7 days."""
    try:
        data = json.loads(HISTORY_FILE.read_text())
        created_at = datetime.fromisoformat(data["created_at"])
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        if datetime.now(UTC) - created_at <= timedelta(days=7):
            return set(data.get("displayed", [])), created_at
        print("Photo history expired (>7 days), clearing...")
    except (FileNotFoundError, json.JSONDecodeError, ValueError, KeyError):
        pass
    return set(), datetime.now(UTC)


def _save_history(displayed: set[str], created_at: datetime) -> None:
    HISTORY_FILE.write_text(
        json.dumps(
            {
                "created_at": created_at.isoformat(),
                "displayed": sorted(displayed),
            },
            indent=2,
        )
    )


@dataclass
class ImmichClient:
    base_url: str
    api_key: str

    def __post_init__(self):
        self.base_url = self.base_url.rstrip("/")

    def _request(self, method: str, endpoint: str, data: dict | None = None) -> dict | list[dict]:
        headers = {"x-api-key": self.api_key}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()

        req = Request(f"{self.base_url}/api{endpoint}", data=body, headers=headers, method=method)
        with urlopen_with_retry(req, timeout=30) as resp:
            return json.loads(resp.read().decode())

    def get_person_id(self, name: str) -> str | None:
        for person in self._request("GET", "/people")["people"]:
            if (person.get("name") or "").lower() == name.lower():
                return person["id"]
        return None

    def search_assets_by_people(self, person_ids: list[str]) -> list[dict]:
        key = "people_" + "_".join(sorted(person_ids))
        cached = _cache_get(key)
        if cached is not None:
            return cached

        items = []
        page = 1
        while True:
            assets = self._request(
                "POST",
                "/search/metadata",
                {
                    "personIds": person_ids,
                    "size": 250,
                    "page": page,
                    "type": "IMAGE",
                    "withExif": True,
                },
            ).get("assets", {})
            items.extend(assets.get("items", []))
            if not assets.get("nextPage"):
                break
            page += 1
        _cache_set(key, items)
        return items

    def download_asset(self, asset_id: str, dest: Path) -> Path:
        # The faces endpoint returns coordinates after Immich's image edits.
        url = f"{self.base_url}/api/assets/{asset_id}/thumbnail?size=preview&edited=true"
        req = Request(url, headers={"x-api-key": self.api_key})
        with urlopen_with_retry(req, timeout=30) as resp:
            dest.write_bytes(resp.read())
        return dest

    def get_asset_faces(self, asset_id: str) -> list[dict]:
        """Face boxes for people assigned on this asset.

        Each face has imageWidth, imageHeight, boundingBoxX1/Y1/X2/Y2.
        Unassigned faces are skipped — they're often false positives (posters,
        reflections) and shouldn't drag the crop off the real subjects.
        """
        faces = self._request("GET", f"/faces?id={asset_id}")
        return [face for face in faces if face.get("person")]

    def get_album_id(self, name: str) -> str | None:
        for album in self._request("GET", "/albums"):
            if album["albumName"].lower() == name.lower():
                return album["id"]
        return None

    def get_album_assets(self, album_id: str) -> list[dict]:
        key = f"album_{album_id}"
        cached = _cache_get(key)
        if cached is not None:
            return cached
        assets = self._request("GET", f"/albums/{album_id}").get("assets", [])
        _cache_set(key, assets)
        return assets


def _is_portrait(asset: dict) -> bool | None:
    """True if the asset's pixel orientation is portrait, None if EXIF dims are missing."""
    exif = asset.get("exifInfo") or {}
    w, h = exif.get("exifImageWidth") or 0, exif.get("exifImageHeight") or 0
    if not (w and h):
        return None
    if exif.get("orientation") in _ROTATED_EXIF_ORIENTATIONS:
        w, h = h, w
    return h > w


def _orientation_pools(candidates: list[dict], frame_portrait: bool) -> Iterator[list[dict]]:
    """Try the preferred orientation first, then the other if every crop fails."""
    matching, differing = [], []
    for a in candidates:
        is_p = _is_portrait(a)
        # Unknown orientation defaults to "matching" — better to include than to drop.
        if is_p is None or is_p == frame_portrait:
            matching.append(a)
        else:
            differing.append(a)
    if matching and differing:
        first = random.choices(
            [matching, differing], weights=[ORIENTATION_MATCH_WEIGHT, ORIENTATION_DIFFER_WEIGHT]
        )[0]
        chosen = "matching" if first is matching else "differing"
        print(f"Orientation: {len(matching)} matching, {len(differing)} differing, picked {chosen}")
        yield first
        yield differing if first is matching else matching
    elif matching or differing:
        yield matching or differing


def target_size_for_orientation(orientation: int) -> tuple[int, int]:
    """Pre-rotation crop target for the Waveshare panel."""
    return FRAME_PORTRAIT if orientation in (90, 270) else FRAME_LANDSCAPE


def capture_date(asset: dict) -> date | None:
    """Read the photo's calendar date as recorded, including its original time zone."""
    exif = asset.get("exifInfo") or {}
    for timestamp in (exif.get("dateTimeOriginal"), asset.get("fileCreatedAt")):
        if isinstance(timestamp, str):
            try:
                return datetime.fromisoformat(timestamp).date()
            except ValueError:
                continue
    return None


def _on_this_day_candidates(assets: list[dict]) -> tuple[list[dict], bool]:
    """Photos taken on today's month-day in past years, with a ±3-day fallback.

    Returns (candidates, is_exact). `is_exact` is True when same-month-day matches
    exist; callers use it to weight the pool higher than the looser ±3-day fallback.
    """
    today = date.today()
    dated = []
    for a in assets:
        dt = capture_date(a)
        if dt is not None and dt.year < today.year:
            dated.append((a, dt))

    exact = [a for a, dt in dated if (dt.month, dt.day) == (today.month, today.day)]
    if exact:
        return exact, True

    nearby_md = set()
    for offset in range(-3, 4):
        d = today + timedelta(days=offset)
        nearby_md.add((d.month, d.day))
    return [a for a, dt in dated if (dt.month, dt.day) in nearby_md], False


def _pick_album_asset(assets: list[dict]) -> dict:
    """Pick an album photo, biased towards on-this-day memories, favorites, and recents."""
    cutoff = datetime.now(UTC) - timedelta(days=30)
    favorites = [a for a in assets if a.get("isFavorite")]
    recent = []
    for a in assets:
        try:
            if datetime.fromisoformat(a.get("createdAt", "").replace("Z", "+00:00")) >= cutoff:
                recent.append(a)
        except (ValueError, AttributeError):
            pass
    on_this_day, on_this_day_exact = _on_this_day_candidates(assets)

    candidates = [
        ("on this day", on_this_day, 0.30 if on_this_day_exact else 0.10),
        ("favorites", favorites, 0.18),
        ("recent", recent, 0.36),
        ("all", assets, 0.36),
    ]
    active = [(label, pool, w) for label, pool, w in candidates if pool]
    print("Pool sizes: " + ", ".join(f"{label}={len(pool)}" for label, pool, _ in active))
    label, pool, _ = random.choices(active, weights=[w for _, _, w in active])[0]
    print(f"Picked pool: {label} ({len(pool)} candidates)")
    return {**random.choice(pool), "_is_memory": label == "on this day"}


def _album_candidates(assets: list[dict], frame_portrait: bool) -> Iterator[dict]:
    for pool in _orientation_pools(assets, frame_portrait):
        while pool:
            asset = _pick_album_asset(pool)
            yield asset
            pool = [a for a in pool if a["id"] != asset["id"]]


@dataclass
class _PeopleSelection:
    # An unresolved name can never match a face or qualify a photo for the whole group.
    person_ids: set[str | None]
    together_asset_ids: set[str]

    def matches_faces(self, asset: dict, faces: list[dict]) -> bool:
        visible = {pid for face in faces if (pid := face["person"].get("id"))}
        if self.person_ids.isdisjoint(visible):
            return False
        if asset["_is_memory"]:
            return True
        # Search results are cached, so confirm group membership using the current faces.
        return self.person_ids.issubset(visible) == (asset["id"] in self.together_asset_ids)

    def candidates(self, assets: list[dict], frame_portrait: bool) -> Iterator[dict]:
        memories, _ = _on_this_day_candidates(assets)
        memory_ids = {a["id"] for a in memories}
        together, some = [], []
        for asset in assets:
            if asset["id"] not in memory_ids:
                pool = together if asset["id"] in self.together_asset_ids else some
                pool.append(asset)

        # If only one people group is available, it takes the full random-photo share.
        groups = [
            ("on this day", memories, 20),
            ("all selected people", together, 60 if some else 80),
            ("some selected people", some, 20 if together else 80),
        ]
        groups = [group for group in groups if group[1]]
        while groups:
            group = random.choices(groups, weights=[weight for _, _, weight in groups])[0]
            groups.remove(group)
            label, photos, _ = group
            print(f"Picked pool: {label} ({len(photos)} candidates)")
            for pool in _orientation_pools(photos, frame_portrait):
                random.shuffle(pool)
                for asset in pool:
                    yield {**asset, "_is_memory": label == "on this day"}


def _asset_label(asset: dict) -> str:
    return asset.get("originalFileName") or asset.get("originalPath") or asset.get("id", "unknown")


def _download_if_heads_fit(
    client: ImmichClient, asset: dict, target_w: int, target_h: int, people: _PeopleSelection | None
) -> tuple[Path, dict] | None:
    faces = client.get_asset_faces(asset["id"])
    if people is not None and not people.matches_faces(asset, faces):
        print(f"Rejected photo: {_asset_label(asset)} (faces do not match the chosen group)")
        return None

    with tempfile.NamedTemporaryFile(prefix="immich_photo_", suffix=".jpg", delete=False) as tmp:
        dest = Path(tmp.name)

    try:
        client.download_asset(asset["id"], dest)
        if faces:
            with Image.open(dest) as img:
                fits = heads_fit_in_crop(img, target_w, target_h, faces)
            if not fits:
                dest.unlink(missing_ok=True)
                print(
                    f"Rejected photo: {_asset_label(asset)} "
                    f"(heads do not fit {target_w}x{target_h} crop)"
                )
                return None
    except Exception:
        dest.unlink(missing_ok=True)
        raise

    selected = dict(asset)
    selected["_faces"] = faces
    return dest, selected


def _pick_and_download(
    client: ImmichClient,
    assets: list[dict],
    orientation: int,
    source_label: str,
    people: _PeopleSelection | None = None,
) -> tuple[Path, dict]:
    if not assets:
        raise ValueError(f"No photos in {source_label}")

    displayed, created_at = _load_history()
    unseen = [a for a in assets if a["id"] not in displayed]
    shown = [a for a in assets if a["id"] in displayed]
    print(f"Photos: {len(unseen)} new / {len(assets)} total")
    target_w, target_h = target_size_for_orientation(orientation)
    frame_portrait = orientation in (90, 270)
    order_candidates = people.candidates if people is not None else _album_candidates
    for candidates in (unseen, shown):
        if candidates is shown and shown:
            print("No eligible new photos, trying previously shown photos")
        for asset in order_candidates(candidates, frame_portrait):
            result = _download_if_heads_fit(client, asset, target_w, target_h, people)
            if result is not None:
                displayed.add(asset["id"])
                _save_history(displayed, created_at)
                return result

    raise ValueError(f"No eligible photos in {source_label} for the {target_w}x{target_h} crop")


def get_random_photo_of_people(
    client: ImmichClient, names: list[str], orientation: int = 0
) -> tuple[Path, dict]:
    person_ids = {client.get_person_id(name) for name in names}
    if not any(person_ids):
        raise ValueError(f"No people found: {names}")

    assets_by_id = {}
    ids_by_person = []
    for person_id in person_ids:
        assets = client.search_assets_by_people([person_id]) if person_id else []
        ids_by_person.append({asset["id"] for asset in assets})
        assets_by_id.update((asset["id"], asset) for asset in assets)
    if not assets_by_id:
        raise ValueError(f"No photos found for: {names}")

    people = _PeopleSelection(person_ids, set.intersection(*ids_by_person))
    return _pick_and_download(
        client, list(assets_by_id.values()), orientation, f"photos for {', '.join(names)}", people
    )


def get_random_photo_from_album(
    client: ImmichClient, album_name: str, orientation: int = 0
) -> tuple[Path, dict]:
    album_id = client.get_album_id(album_name)
    if not album_id:
        raise ValueError(f"Album not found: {album_name}")

    assets = [a for a in client.get_album_assets(album_id) if a.get("type") == "IMAGE"]
    if not assets:
        raise ValueError(f"No photos in album: {album_name}")

    return _pick_and_download(client, assets, orientation, f"album {album_name!r}")
