import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "lib"))
import immich


class PeopleMixTest(unittest.TestCase):
    def setUp(self):
        today = self.enterContext(patch.object(immich, "date"))
        today.today.return_value = date(2026, 5, 10)
        self.client = Mock(spec=immich.ImmichClient)
        self.client.get_person_id.side_effect = {"Alice": "a", "Bob": "b", "Cal": "c"}.get
        self.assets = {
            "a": [{"id": "memory", "fileCreatedAt": "2020-05-10"}, {"id": "group"}, {"id": "pair"}],
            "b": [{"id": "pair"}, {"id": "group"}],
            "c": [{"id": "group"}],
        }
        self.client.search_assets_by_people.side_effect = lambda ids: self.assets[ids[0]]
        self.client.get_asset_faces.side_effect = self.faces
        self.client.download_asset.side_effect = lambda _, dest: Image.new("RGB", (80, 48)).save(
            dest
        )
        self.enterContext(patch.object(immich, "_load_history", side_effect=lambda: (set(), None)))
        self.enterContext(patch.object(immich, "_save_history"))

    def faces(self, asset_id):
        return [
            {
                "person": {"id": person_id},
                "imageWidth": 80,
                "imageHeight": 48,
                "boundingBoxX1": 25,
                "boundingBoxY1": 15,
                "boundingBoxX2": 35,
                "boundingBoxY2": 25,
            }
            for person_id, assets in self.assets.items()
            if any(a["id"] == asset_id for a in assets)
        ]

    def pick(self, names, group_index, expected_weights):
        def choose_group(groups, weights):
            self.assertEqual(weights, expected_weights)
            return [groups[group_index]]

        with patch.object(immich.random, "choices", side_effect=choose_group):
            path, asset = immich.get_random_photo_of_people(self.client, names)
            self.addCleanup(path.unlink, missing_ok=True)
        return asset["id"], asset["_is_memory"]

    def test_weights_and_membership_with_three_people(self):
        for index, expected in enumerate([("memory", True), ("group", False), ("pair", False)]):
            with self.subTest(index=index):
                self.assertEqual(self.pick(["Alice", "Bob", "Cal"], index, [20, 60, 20]), expected)

    def test_single_person_and_nearby_memory(self):
        self.assets["a"] = [{"id": "nearby", "fileCreatedAt": "2020-05-12"}, {"id": "solo"}]
        self.assertEqual(self.pick(["Alice"], 0, [20, 80]), ("nearby", True))
        self.assertEqual(self.pick(["Alice"], 1, [20, 80]), ("solo", False))

    def test_no_memories_keeps_three_to_one_people_odds(self):
        self.assets["a"] = [{"id": "group"}, {"id": "pair"}]
        self.assertEqual(self.pick(["Alice", "Bob", "Cal"], 1, [60, 20]), ("pair", False))

    def test_recent_pick_falls_back_when_face_assignment_is_stale(self):
        self.assets["a"] = [{"id": "yesterday", "fileCreatedAt": "2026-05-09"}, {"id": "older"}]
        self.client.get_asset_faces.side_effect = lambda aid: (
            [] if aid == "yesterday" else self.faces(aid)
        )
        with patch.object(immich.random, "random", return_value=0):
            path, asset = immich.get_random_photo_of_people(self.client, ["Alice"])
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertEqual(asset["id"], "older")
        self.assertEqual(
            [c.args[0] for c in self.client.get_asset_faces.call_args_list], ["yesterday", "older"]
        )

    def test_stale_group_result_falls_back_to_an_eligible_photo(self):
        self.assets["a"] = [{"id": "group"}, {"id": "solo"}]
        self.assets["b"] = [{"id": "group"}]
        self.client.get_asset_faces.side_effect = lambda _: self.faces("solo")
        with patch.object(immich.random, "choices", side_effect=lambda groups, weights: groups[:1]):
            path, asset = immich.get_random_photo_of_people(self.client, ["Alice", "Bob"])
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertEqual(asset["id"], "solo")
        self.client.download_asset.assert_called_once_with("solo", path)

    def test_only_candidate_can_move_in_either_direction(self):
        for cached_together in (True, False):
            with self.subTest(cached_together=cached_together):
                self.assets["a"] = [{"id": "changed"}]
                self.assets["b"] = self.assets["a"] if cached_together else []
                alice = self.faces("changed")[0]
                faces = [alice] if cached_together else [alice, {**alice, "person": {"id": "b"}}]
                self.client.get_asset_faces.side_effect = None
                self.client.get_asset_faces.return_value = faces
                self.client.get_asset_faces.reset_mock()
                path, asset = immich.get_random_photo_of_people(self.client, ["Alice", "Bob"])
                self.addCleanup(path.unlink, missing_ok=True)
                self.assertEqual(asset["_faces"], faces)
                self.client.get_asset_faces.assert_called_once_with("changed")
