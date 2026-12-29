import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import UUID
from integrity_research import collect, demo_fixture, features, opponents, save_summary, summarize


class IntegrityTests(unittest.TestCase):
    def test_full_synthetic_flow(self):
        api, seed, season, ranks, calls = demo_fixture()
        rows, diagnostics = asyncio.run(collect(api, seed, season, ranks))
        self.assertEqual(len(calls), 5)
        self.assertEqual(diagnostics["unique_candidates"], 10)
        self.assertEqual(len(rows), 10)
        self.assertEqual(len(summarize(rows)), 4)
        self.assertNotIn(seed, json.dumps(rows))

    def test_duplicate_opponents_are_deduplicated(self):
        api, seed, season, ranks, calls = demo_fixture()
        original = api.request
        first_id = str(UUID(int=2))
        second_id = str(UUID(int=7))
        def request(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if url.endswith(str(UUID(int=101))):
                data = response.data
                for row in data["player_summaries"]:
                    if row["profile_id"] == second_id:
                        row["profile_id"] = first_id
                for row in data["profiles"]:
                    if row["id"] == second_id:
                        row["id"] = first_id
            return response
        api.request = request
        rows, diagnostics = asyncio.run(collect(api, seed, season, ranks))
        self.assertEqual(diagnostics["unique_candidates"], 9)
        self.assertEqual(len(calls), 5)
        self.assertEqual(len(rows), 9)  # No fabricated flex record for the repeated player.

    def test_hidden_and_team_filter(self):
        ids = [str(UUID(int=i)) for i in range(1, 7)]
        seed, mid, teammate, visible, hidden, private = ids
        detail = {"id": mid, "playlist": "ranked", "player_summaries": [
            {"profile_id": seed, "team": 0}, {"profile_id": teammate, "team": 0},
            {"profile_id": visible, "team": 1}, {"profile_id": hidden, "team": 1, "hidden": True},
            {"profile_id": private, "team": 1, "privacy_username": "private"}],
            "profiles": [{"id": i, "platform": "pc"} for i in ids]}
        self.assertEqual(opponents(detail, seed, mid, "ranked"), {visible})
        with self.assertRaises(ValueError):
            opponents(detail, seed, mid, "ranked-solo")

    def test_missing_data_and_flags(self):
        p = {"platform": "pc", "season_mode_records": {"s": {"ranked-bomb": {"matches": 5}}}}
        r = features(p, "s", "ranked", {})
        self.assertIsNone(r["metrics"]["kd"])
        self.assertFalse(r["ubisoft_positive"])
        self.assertEqual(summarize([r]), [])
        p["hidden"] = True
        self.assertIsNone(features(p, "s", "ranked", {}))

    def test_snapshot_replaces_and_closes(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder)/"pilot.sqlite"
            save_summary(db, "s1", [], True)
            save_summary(db, "s2", [], True)
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute("SELECT season,synthetic FROM pilot").fetchall(), [("s2", 1)])


if __name__ == "__main__":
    unittest.main()
