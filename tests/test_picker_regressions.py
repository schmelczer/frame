import io
import json
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/lib"))
import immich
import net
import overlay
from crop import face_aware_crop_geometry, heads_fit_in_crop_size
from dates import capture_date

ROOT = Path(__file__).resolve().parents[1]


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(immich, "CACHE_DIR", self.directory))
        self.enterContext(patch.object(immich, "HISTORY_FILE", self.directory / "history"))
        self.client = immich.ImmichClient("https://example.invalid", "test")

    def test_album_search_paginates_and_ignores_old_empty_cache(self):
        immich._cache_set("album_id", [])
        items = [{"id": "one", "type": "IMAGE"}, {"id": "two", "type": "IMAGE"}]
        responses = [
            {"assets": {"items": items[:1], "nextPage": "2"}},
            {"assets": {"items": items[1:], "nextPage": None}},
        ]
        with patch.object(self.client, "_request", side_effect=responses) as request:
            self.assertEqual(self.client.get_album_assets("id"), items)
            self.assertEqual(self.client.get_album_assets("id"), items)
        for page, call in enumerate(request.call_args_list, 1):
            self.assertEqual(
                call.args,
                (
                    "POST",
                    "/search/metadata",
                    {
                        "albumIds": ["id"],
                        "type": "IMAGE",
                        "withExif": True,
                        "page": page,
                        "size": 250,
                    },
                ),
            )
        self.assertEqual(request.call_count, 2)

    def test_person_on_second_page_and_absent_person(self):
        for name, expected in [("Zoë", "z"), ("Absent", None)]:
            with (
                self.subTest(name=name),
                patch.object(
                    self.client,
                    "_request",
                    side_effect=[
                        {"people": [{"id": "a", "name": "Alpha"}], "hasNextPage": True},
                        {"people": [{"id": "z", "name": "ZOË"}], "hasNextPage": False},
                    ],
                ) as request,
            ):
                self.assertEqual(self.client.get_person_id(name), expected)
                self.assertEqual(request.call_args.args, ("GET", "/people?page=2"))

    def test_skip_missing_and_corrupt_previews_then_show_valid_candidate(self):
        items = [{"id": name, "type": "IMAGE"} for name in ("missing", "gone", "broken", "ok")]
        visited = []

        def download(asset_id, dest):
            visited.append(dest)
            if asset_id == "gone":
                raise HTTPError("https://example.invalid", 410, "Gone", {}, None)
            if asset_id == "broken":
                dest.write_bytes(b"not a preview")
            else:
                Image.new("RGB", (80, 48)).save(dest)

        def faces(asset_id):
            if asset_id == "missing":
                msg = io.BytesIO(b'{"message":"Not found or no asset.read access"}')
                raise HTTPError("https://example.invalid", 400, "Bad Request", {}, msg)
            return []

        with (
            patch.object(self.client, "get_asset_faces", side_effect=faces),
            patch.object(self.client, "download_asset", side_effect=download),
            patch.object(immich, "_album_candidates", side_effect=lambda assets, _: iter(assets)),
        ):
            path, asset = immich._pick_and_download(self.client, items, 0, "album")
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertEqual(asset["id"], "ok")
        self.assertEqual([p.exists() for p in visited], [False, False, True])
        self.assertEqual(immich._load_history()[0], {"ok"})

    def test_read_failure_is_retried_but_auth_and_missing_resources_are_not(self):
        with patch.object(net.time, "sleep") as sleep, patch.object(net, "urlopen") as open_url:
            response = Mock(wraps=io.BytesIO())
            response.read.side_effect = IncompleteRead(b"ab", 3)

            open_url.side_effect = [closing(response), io.BytesIO(b"whole response")]
            self.assertEqual(
                net.read_with_retry(Request("https://example.invalid")), b"whole response"
            )
            response.close.assert_called_once()
            sleep.assert_called_once_with(3)
        for code in (401, 403, 404):
            with (
                self.subTest(code=code),
                patch.object(net.time, "sleep") as sleep,
                patch.object(
                    net,
                    "urlopen",
                    side_effect=HTTPError("https://example.invalid", code, "error", {}, None),
                ),
            ):
                with self.assertRaises(HTTPError):
                    net.read_with_retry(Request("https://example.invalid"))
                sleep.assert_not_called()

    def test_unavailable_faces_do_not_hide_library_permission_errors(self):
        asset = {"id": "private"}
        for code, missing in [(401, False), (403, False), (404, True)]:
            with (
                self.subTest(code=code),
                patch.object(
                    self.client,
                    "get_asset_faces",
                    side_effect=HTTPError("https://example.invalid", code, "error", {}, None),
                ),
            ):
                if missing:
                    self.assertIsNone(immich._candidate_faces(self.client, asset))
                else:
                    with self.assertRaises(HTTPError):
                        immich._candidate_faces(self.client, asset)


class CropAndDateTest(unittest.TestCase):
    def test_heads_that_span_exactly_the_frame_width_fit(self):
        size = (1000, 480)
        faces = [
            {
                "imageWidth": 1000,
                "imageHeight": 480,
                "boundingBoxX1": left,
                "boundingBoxX2": left + 25,
                "boundingBoxY1": 150,
                "boundingBoxY2": 200,
            }
            for left in (102, 873)
        ]
        # With the two-pixel safety margins, the heads span x=100 through x=900.
        self.assertTrue(heads_fit_in_crop_size(size, 800, 480, faces))
        geometry = face_aware_crop_geometry(size, 800, 480, faces)
        self.assertEqual(geometry.resized_size, size)
        self.assertEqual(geometry.crop_box, (100, 0, 900, 480))

    def test_bundled_family_portrait_fits_a_landscape_crop(self):
        faces = json.loads((ROOT / "photos/faces.json").read_text())["mother_and_daughter.jpg"]
        size = (800, 1200)
        self.assertTrue(heads_fit_in_crop_size(size, 800, 480, faces))
        self.assertEqual(face_aware_crop_geometry(size, 800, 480, []).crop_box, (0, 360, 800, 840))

    def test_today_and_yesterday_share_one_thirty_percent_draw(self):
        today = date(2026, 1, 1)
        recent = [{"fileCreatedAt": "2026-01-01"}, {"localDateTime": "2025-12-31T23:59:00Z"}]
        other = [{"fileCreatedAt": value} for value in ("2025-12-30", "2026-01-02", "2025-01-01")]
        other.append({})
        with patch.object(immich.random, "random", side_effect=[0.2999, 0.30]) as draw:
            self.assertEqual(immich._capture_day_pools(recent + other, today), [recent, other])
            self.assertEqual(immich._capture_day_pools(recent + other, today), [other, recent])
            self.assertEqual(immich._capture_day_pools(recent, today), [recent])
            self.assertEqual(immich._capture_day_pools(other, today), [other])
            self.assertEqual(draw.call_count, 2)

    def test_local_capture_day_and_album_recency(self):
        old = {"id": "old", "createdAt": "2026-05-04T10:00:00Z", "fileCreatedAt": "2019-04-04"}
        new = {
            "id": "new",
            "exifInfo": {
                "dateTimeOriginal": "2026-05-05T01:30:00Z",
                "timeZone": "America/New_York",
            },
        }
        self.assertEqual(capture_date(new), date(2026, 5, 4))
        self.assertEqual(
            capture_date({**new, "localDateTime": "2026-05-03T23:00:00Z"}), date(2026, 5, 3)
        )
        with (
            patch.object(immich, "date") as clock,
            patch.object(immich.random, "choices") as choose,
        ):
            clock.today.return_value = date(2026, 5, 5)
            choose.side_effect = lambda pools, weights: [next(p for p in pools if p[0] == "recent")]
            self.assertEqual(immich._pick_album_asset([old, new])["id"], "new")
            self.assertEqual(choose.call_args.args[0][0][1], [new])

    def test_anniversaries_across_new_year_and_leap_day(self):
        with patch.object(immich, "date") as clock, patch.object(overlay, "date") as caption_clock:
            for today, captured, caption, eligible in [
                (date(2026, 1, 2), date(2025, 12, 31), "December 31, 2025", False),
                (date(2026, 1, 2), date(2023, 12, 31), "Around this day 2 years ago", True),
                (date(2025, 12, 31), date(2025, 1, 2), "Around this day 1 year ago", True),
                (date(2026, 2, 28), date(2024, 2, 29), "Around this day 2 years ago", True),
                (date(2026, 1, 2), date(2025, 1, 2), "On this day 1 year ago", True),
            ]:
                with self.subTest(today=today, captured=captured):
                    clock.today.return_value = caption_clock.today.return_value = today
                    photos, exact = immich._on_this_day_candidates(
                        [{"fileCreatedAt": captured.isoformat()}]
                    )
                    self.assertEqual(bool(photos), eligible)
                    self.assertEqual(exact, caption.startswith("On this day"))
                    self.assertEqual(overlay.format_date_caption(captured, is_memory=True), caption)

    def test_long_location_keeps_readable_prefix_within_frame(self):
        font = overlay._load_font(20)
        name = "Llanfairpwllgwyngyllgogerychwyrndrobwllllantysiliogogogoch"
        text = overlay._fit_label(name, font, 440)
        self.assertTrue(text.endswith("…"))
        self.assertTrue(name.startswith(text[:-1]))
        self.assertLessEqual(font.getlength(text), 440)
