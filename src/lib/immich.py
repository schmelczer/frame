#!/usr/bin/env python3
import json
import random
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from crop import heads_fit_in_crop
from dates import anniversary_years, capture_date
from net import read_with_retry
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
        return json.loads(read_with_retry(req))

    def get_person_id(self, name: str) -> str | None:
        page = 1
        while True:
            response = self._request("GET", "/people" if page == 1 else f"/people?page={page}")
            for person in response["people"]:
                if (person.get("name") or "").casefold() == name.casefold():
                    return person["id"]
            if not response.get("hasNextPage"):
                return None
            page += 1

    def search_assets_by_people(self, person_ids: list[str]) -> list[dict]:
        return self._search_images(
            "people_" + "_".join(sorted(person_ids)), {"personIds": person_ids}
        )

    def _search_images(self, key: str, filters: dict) -> list[dict]:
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
                    **filters,
                    "size": 250,
                    "page": page,
                    "type": "IMAGE",
                    "withExif": True,
                },
            )["assets"]
            items.extend(assets["items"])
            next_page = assets.get("nextPage")
            if not next_page:
                break
            next_page = int(next_page)
            if next_page <= page:
                raise ValueError(f"Immich returned a repeated search page ({next_page})")
            page = next_page
        _cache_set(key, items)
        return items

    def download_asset(self, asset_id: str, dest: Path) -> Path:
        # The faces endpoint returns coordinates after Immich's image edits.
        url = f"{self.base_url}/api/assets/{asset_id}/thumbnail?size=preview&edited=true"
        req = Request(url, headers={"x-api-key": self.api_key})
        dest.write_bytes(read_with_retry(req))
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
        # A separate key avoids reusing empty results cached from v3 album metadata.
        return self._search_images(f"album_images_{album_id}", {"albumIds": [album_id]})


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


def _capture_day_pools(assets: list[dict], today: date) -> list[list[dict]]:
    """Choose which date group to try first, keeping the other as a fallback."""
    recent_dates = (today, today - timedelta(days=1))
    last_two_days, other = [], []
    for asset in assets:
        if capture_date(asset) in recent_dates:
            last_two_days.append(asset)
        else:
            other.append(asset)

    if last_two_days and other and random.random() < 0.30:
        return [last_two_days, other]
    return [pool for pool in (other, last_two_days) if pool]


def _on_this_day_candidates(assets: list[dict]) -> tuple[list[dict], bool]:
    """Photos taken on today's month-day in past years, with a ±3-day fallback.

    Returns (candidates, is_exact). `is_exact` is True when same-month-day matches
    exist; callers use it to weight the pool higher than the looser ±3-day fallback.
    """
    today = date.today()
    exact, nearby = [], []
    for asset in assets:
        captured = capture_date(asset)
        if captured is None or anniversary_years(captured, today) is None:
            continue
        if (captured.month, captured.day) == (today.month, today.day):
            exact.append(asset)
        else:
            nearby.append(asset)
    return exact or nearby, bool(exact)


def _pick_album_asset(assets: list[dict]) -> dict:
    """Pick an album photo, biased towards on-this-day memories, favorites, and recents."""
    today = date.today()
    cutoff = today - timedelta(days=29)
    favorites = [a for a in assets if a.get("isFavorite")]
    recent = [a for a in assets if (captured := capture_date(a)) and cutoff <= captured <= today]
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

    def candidates(
        self, client: ImmichClient, assets: list[dict], frame_portrait: bool
    ) -> Iterator[dict]:
        memories, _ = _on_this_day_candidates(assets)
        memory_ids = {a["id"] for a in memories}
        together, some = [], []
        for asset in assets:
            if asset["id"] not in memory_ids:
                pool = together if asset["id"] in self.together_asset_ids else some
                pool.append(asset)

        memory, all_people, some_people = (
            "on this day",
            "all selected people",
            "some selected people",
        )
        pools = {memory: memories, all_people: together, some_people: some}
        moved: dict[str, list[dict]] = {label: [] for label in pools}
        while labels := [label for label in pools if pools[label] or moved[label]]:
            weights = {
                memory: 20,
                all_people: 60 if some_people in labels else 80,
                some_people: 20 if all_people in labels else 80,
            }
            label = random.choices(labels, weights=[weights[k] for k in labels])[0]
            print(f"Picked pool: {label}")
            # Check likely members first. Retain corrected candidates in their live
            # group, including groups already exhausted, without fetching faces twice.
            for asset in _shuffled_candidates(pools[label], frame_portrait):
                faces = _candidate_faces(client, asset)
                if faces is None:
                    continue
                visible = {face["person"]["id"] for face in faces}
                if self.person_ids.isdisjoint(visible):
                    continue
                candidate = {**asset, "_is_memory": label == memory, "_faces": faces}
                actual = all_people if self.person_ids.issubset(visible) else some_people
                if label in (memory, actual):
                    yield candidate
                else:
                    moved[actual].append(candidate)
            pools[label].clear()
            yield from _shuffled_candidates(moved[label], frame_portrait)
            moved[label].clear()


def _shuffled_candidates(assets: list[dict], frame_portrait: bool) -> Iterator[dict]:
    for pool in _orientation_pools(assets, frame_portrait):
        random.shuffle(pool)
        yield from pool


def _asset_label(asset: dict) -> str:
    return asset.get("originalFileName") or asset.get("originalPath") or asset.get("id", "unknown")


@contextmanager
def _skip_unavailable(asset: dict):
    try:
        yield
    except HTTPError as error:
        # Immich also returns 400 for a deleted asset or revoked asset-level access.
        missing = error.code in (404, 410)
        if error.code == 400:
            try:
                body = json.loads(error.read())
                missing = isinstance(body, dict) and body.get("message") in (
                    "Not found or no asset.read access",
                    "Not found or no asset.view access",
                )
            except ValueError:
                pass
        if not missing:
            raise
        error.close()
        print(f"Skipping unavailable photo: {_asset_label(asset)} (HTTP {error.code})")
    except IncompleteRead:
        print(f"Skipping unavailable photo: {_asset_label(asset)} (incomplete response)")


def _candidate_faces(client: ImmichClient, asset: dict) -> list[dict] | None:
    with _skip_unavailable(asset):
        return client.get_asset_faces(asset["id"])
    return None


def _download_if_heads_fit(
    client: ImmichClient, asset: dict, target_w: int, target_h: int
) -> tuple[Path, dict] | None:
    faces = asset.get("_faces")
    if faces is None:
        faces = _candidate_faces(client, asset)
    if faces is None:
        return None

    with tempfile.NamedTemporaryFile(prefix="immich_photo_", suffix=".jpg", delete=False) as tmp:
        dest = Path(tmp.name)
    accepted = False
    try:
        with _skip_unavailable(asset):
            client.download_asset(asset["id"], dest)
            try:
                with Image.open(dest) as img:
                    img.load()
                    fits = heads_fit_in_crop(img, target_w, target_h, faces)
            except (
                OSError,
                EOFError,
                ValueError,
                SyntaxError,
                Image.DecompressionBombError,
            ) as error:
                print(f"Skipping unreadable photo: {_asset_label(asset)} ({error})")
                return None
            if fits:
                accepted = True
                return dest, {**asset, "_faces": faces}
            print(
                f"Rejected photo: {_asset_label(asset)} (heads do not fit {target_w}x{target_h} crop)"
            )
        return None
    finally:
        if not accepted:
            dest.unlink(missing_ok=True)


def _pick_and_download(
    client: ImmichClient,
    assets: list[dict],
    orientation: int,
    source_label: str,
    people: _PeopleSelection | None = None,
) -> tuple[Path, dict]:
    if not assets:
        raise ValueError(f"No photos in {source_label}")

    assets = [
        asset for asset in assets if not asset.get("isOffline") and not asset.get("isTrashed")
    ]
    displayed, created_at = _load_history()
    unseen = [a for a in assets if a["id"] not in displayed]
    shown = [a for a in assets if a["id"] in displayed]
    print(f"Photos: {len(unseen)} new / {len(assets)} total")
    target_w, target_h = target_size_for_orientation(orientation)
    frame_portrait = orientation in (90, 270)
    today = date.today()
    for history_pool in (unseen, shown):
        if history_pool is shown and shown:
            print("No eligible new photos, trying previously shown photos")
        for candidates in _capture_day_pools(history_pool, today):
            ordered = (
                people.candidates(client, candidates, frame_portrait)
                if people is not None
                else _album_candidates(candidates, frame_portrait)
            )
            for asset in ordered:
                result = _download_if_heads_fit(client, asset, target_w, target_h)
                if result is not None:
                    displayed.add(asset["id"])
                    _save_history(displayed, created_at)
                    return result

    raise ValueError(f"No eligible photos in {source_label} for the {target_w}x{target_h} crop")


def get_random_photo_of_people(
    client: ImmichClient, names: list[str], orientation: int = 0
) -> tuple[Path, dict]:
    resolved = {name: client.get_person_id(name) for name in dict.fromkeys(names)}
    person_ids = set(resolved.values())
    if not any(person_ids):
        raise ValueError(f"No people found: {names}")

    if None in person_ids:
        print(
            "Unknown Immich people: "
            + ", ".join(name for name, pid in resolved.items() if pid is None)
        )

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
