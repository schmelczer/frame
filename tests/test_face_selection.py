import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "lib"))
import immich
from crop import face_aware_crop, heads_fit_in_crop_size

# Face on the far right, outside a blind portrait crop. Immich detected it
# on a preview half the size of the one returned by the download endpoint.
FACE = {
    "person": {"id": "ruby"},
    "imageWidth": 600,
    "imageHeight": 300,
    "boundingBoxX1": 500,
    "boundingBoxY1": 100,
    "boundingBoxX2": 550,
    "boundingBoxY2": 150,
}


class FaceSelectionTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(immich, "HISTORY_FILE", directory / "history.json"))
        self.enterContext(patch.object(immich, "CACHE_DIR", directory / "cache"))
        self.client = immich.ImmichClient("http://immich.test", "test-key")
        self.responses = {"/people": {"people": [{"name": "Ruby", "id": "ruby"}]}}
        self.enterContext(
            patch.object(
                self.client,
                "_request",
                side_effect=lambda method, url, data=None: self.responses[url],
            )
        )
        self.download = self.enterContext(
            patch.object(self.client, "download_asset", side_effect=self.write_preview)
        )

    @staticmethod
    def write_preview(asset_id, dest):
        upright = Image.new("RGB", (1200, 600))
        upright.paste("red", (1000, 200, 1100, 300))
        # Store the preview sideways with an EXIF rotation back to upright.
        exif = Image.Exif()
        exif[274] = 6
        upright.transpose(Image.Transpose.ROTATE_90).save(dest, "PNG", exif=exif)
        return dest

    def test_people_picker_uses_assigned_faces_and_renders_the_verified_crop(self):
        self.responses.update(
            {
                "/search/metadata": {"assets": {"items": [{"id": "confirmed"}]}},
                "/faces?id=confirmed": [FACE, {**FACE, "person": None}],
            }
        )
        path, asset = immich.get_random_photo_of_people(self.client, ["Ruby"], orientation=90)
        self.addCleanup(path.unlink, missing_ok=True)
        self.download.assert_called_once_with("confirmed", path)
        self.assertEqual(asset["_faces"], [FACE])
        self.assertEqual(json.loads(immich.HISTORY_FILE.read_text())["displayed"], ["confirmed"])
        with Image.open(path) as preview:
            rendered = face_aware_crop(
                preview.convert("RGB"), *immich.FRAME_PORTRAIT, asset["_faces"]
            )
        self.assertEqual(rendered.size, immich.FRAME_PORTRAIT)
        self.assertGreater(rendered.getchannel("R").histogram()[255], 15000)

    def test_people_picker_rejects_stale_results_without_a_requested_person(self):
        self.responses.update(
            {
                "/search/metadata": {"assets": {"items": [{"id": "empty"}, {"id": "stranger"}]}},
                "/faces?id=empty": [],
                "/faces?id=stranger": [{**FACE, "person": {"id": "someone-else"}}],
            }
        )
        with self.assertRaises(ValueError):
            immich.get_random_photo_of_people(self.client, ["Ruby"])
        self.download.assert_not_called()
        self.assertFalse(immich.HISTORY_FILE.exists())

    def test_people_picker_exhausts_candidates_when_heads_do_not_fit(self):
        self.responses.update(
            {
                "/search/metadata": {"assets": {"items": [{"id": "group"}]}},
                "/faces?id=group": [FACE, {**FACE, "boundingBoxX1": 10, "boundingBoxX2": 60}],
            }
        )
        with self.assertRaises(ValueError):
            immich.get_random_photo_of_people(self.client, ["Ruby"], orientation=90)
        self.assertFalse(self.download.call_args.args[1].exists())
        self.assertFalse(immich.HISTORY_FILE.exists())

    def test_unusable_face_coordinates_fail_the_fit_check(self):
        for change in (
            {"imageHeight": None},
            {"imageHeight": 600},
            {"boundingBoxX2": FACE["boundingBoxX1"]},
            {"boundingBoxX1": 700, "boundingBoxX2": 750},
        ):
            with self.subTest(change=change):
                self.assertFalse(
                    heads_fit_in_crop_size((1200, 600), 480, 800, [{**FACE, **change}])
                )

    def test_album_photo_without_assigned_faces_is_eligible(self):
        self.responses.update(
            {
                "/albums": [{"id": "album", "albumName": "Holiday"}],
                "/search/metadata": {"assets": {"items": [{"id": "scenery", "type": "IMAGE"}]}},
                "/faces?id=scenery": [],
            }
        )
        path, asset = immich.get_random_photo_from_album(self.client, "Holiday")
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertEqual(asset["_faces"], [])
