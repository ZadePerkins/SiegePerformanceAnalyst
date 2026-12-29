"""Persistent ranked match storage and legacy import."""
import json
import sqlite3
from contextlib import closing


def store_matches(db, profile_id, data):
    with closing(sqlite3.connect(db, timeout=15)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS player_matches (
            profile_id TEXT NOT NULL, match_id TEXT NOT NULL,
            ended_at TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(profile_id, match_id))""")
        def save(m, pid):
            s = m.get('player_summary') or {}
            if not m.get('id') or not m.get('ended_at') or not pid:
                return
            if m.get('playlist') not in ('ranked','ranked-solo') or s.get('outcome') not in ('win','loss'):
                return
            if s.get('profile_id') and str(s['profile_id']) != str(pid):
                return
            conn.execute('INSERT OR IGNORE INTO player_matches VALUES (?,?,?,?)',
                         (str(pid),str(m['id']),m['ended_at'],json.dumps(m)))
        # Copy legacy records without changing the original table.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='matches'").fetchone():
            for (raw,) in conn.execute('SELECT data FROM matches'):
                m = json.loads(raw)
                save(m,(m.get('player_summary') or {}).get('profile_id'))
        before = conn.total_changes
        for m in data:
            save(m,profile_id)
        added = conn.total_changes - before
        total = conn.execute('SELECT COUNT(*) FROM player_matches WHERE profile_id=?',(str(profile_id),)).fetchone()[0]
        rows = conn.execute('SELECT data FROM player_matches WHERE profile_id=? ORDER BY ended_at DESC, match_id DESC LIMIT 5',(str(profile_id),)).fetchall()
        return [json.loads(r[0]) for r in rows], added, total
