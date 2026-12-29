import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from match_storage import store_matches
from stats_api import match_history_path
from contextlib import closing

class MatchStorageTests(unittest.TestCase):
    def test_legacy_import_and_idempotency(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / 'matches.db'
            m = {'id':'a', 'ended_at':'2026-01-01T00:00:00Z', 'playlist':'ranked', 'player_summary':{'profile_id':'p','outcome':'win'}}
            with closing(sqlite3.connect(db)) as c, c:
                c.execute('CREATE TABLE matches (data TEXT)')
                c.execute('INSERT INTO matches VALUES (?)', (json.dumps(m),))
            n = dict(m, id='b')
            rows, added, total = store_matches(db, 'p', [n, n, dict(m, id='c', playlist='casual')])
            self.assertEqual((added,total), (1,2))
            self.assertEqual({row['id'] for row in rows}, {'a','b'})
            self.assertEqual(store_matches(db,'p',[n])[1:], (0,2))
    def test_path_encoding(self):
        self.assertEqual(match_history_path('a/b','s','ranked',20,'a+b'), '/profiles/a%2Fb/matches?season=s&playlist=ranked&limit=20&before=a%2Bb')
