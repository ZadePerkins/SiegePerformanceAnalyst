"""Offline test: uses temporary SQLite and synthetic API snapshots."""
import json
import tempfile
import unittest
from pathlib import Path
import rank_alerts as a

CONFIG_PATH = Path(__file__).resolve().parents[1] / 'game_config.json'


class RankAlertsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'matches.db'
        self.config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        self.season = self.config['constants']['slugs']['current_season']
        a.set_channel(self.db, 1, 10)

    def profile(self, rank='v7-platinum-i', rp=3490, season=None, platform='pc'):
        return {
            'id': 'profile-1', 'username': 'TestPlayer', 'platform': platform,
            'ranked_solo_season_records': {season or self.season: {'rank': rank, 'rank_points': rp}},
            'ranked_season_records': {season or self.season: {'rank': 'v7-gold-i', 'rank_points': 2990}}
        }

    def subscribe(self, p=None, mode='solo', guild=1):
        p = p or self.profile()
        a.subscribe(self.db, guild, p, 11, self.season, self.config)
        return next(r['id'] for r in a.subscriptions(self.db, guild) if r['profile_id'] == p['id'] and r['playlist'] == mode)

    def observe(self, sid, p, season=None):
        return a.observe(self.db, sid, p, self.config, season or self.season)

    def test_promotion_retry_restart_and_same_rank(self):
        sid = self.subscribe()
        self.assertFalse(self.observe(sid, self.profile(rp=3495)))
        self.assertTrue(self.observe(sid, self.profile('v7-emerald-v', 3520)))
        events = a.pending(self.db)
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]['payload'])['previous']['rp'], 3495)
        # Reopening DB / repeated polling should not create another event.
        self.assertFalse(self.observe(sid, self.profile('v7-emerald-v', 3520)))
        self.assertEqual(a.pending(self.db), events)
        a.delivered(self.db, events[0]['id'])
        self.assertEqual(a.pending(self.db), [])

    def test_demotion_and_repromotion(self):
        sid = self.subscribe()
        self.assertFalse(self.observe(sid, self.profile('v7-platinum-ii', 3390)))
        self.assertTrue(self.observe(sid, self.profile('v7-platinum-i', 3410)))

    def test_season_reset_and_missing_rank(self):
        sid = self.subscribe()
        self.assertFalse(self.observe(sid, self.profile('unknown', 5000)))
        self.assertEqual(json.loads(a.subscriptions(self.db)[0]['baseline'])['rp'], 3490)
        next_season = 'next-season'
        self.config['seasons'][next_season] = self.config['seasons'][self.season]
        self.assertFalse(self.observe(sid, self.profile('v7-copper-v', 1000, next_season), next_season))
        self.assertTrue(self.observe(sid, self.profile('v7-copper-iv', 1100, next_season), next_season))

    def test_same_division_config_reorder_is_not_promotion(self):
        sid = self.subscribe()
        ranks = self.config['seasons'][self.season]['ranks']
        # Move the same rank one position higher, mimicking revised definitions.
        i = ranks.index('v7-platinum-i')
        ranks[i], ranks[i+1] = ranks[i+1], ranks[i]
        self.assertFalse(self.observe(sid, self.profile(rp=3495)))
        self.assertEqual(a.pending(self.db), [])

    def test_new_season_with_no_record_then_first_rank_is_silent(self):
        sid = self.subscribe()
        next_season = 'next-season'
        self.config['seasons'][next_season] = self.config['seasons'][self.season]
        self.assertFalse(self.observe(sid, self.profile(), next_season))
        row = a.subscriptions(self.db)[0]
        self.assertEqual(row['season'], next_season)
        self.assertIsNone(row['baseline'])
        self.assertFalse(self.observe(sid, self.profile('v7-copper-v', 1000, next_season), next_season))
        self.assertTrue(self.observe(sid, self.profile('v7-copper-iv', 1110, next_season), next_season))

    def test_unranked_first_placement(self):
        sid = self.subscribe(self.profile('v7-unranked', 0))
        self.assertFalse(self.observe(sid, self.profile('v7-copper-v', 1000)))
        self.assertTrue(self.observe(sid, self.profile('v7-copper-iv', 1100)))

    def test_console_and_playlist_isolation(self):
        p = self.profile(platform='xbox')
        solo = self.subscribe(p)
        flex = self.subscribe(p, 'flex')
        self.assertFalse(self.observe(solo, self.profile('v7-emerald-v', 3520, platform='pc')))
        promotion = self.profile('v7-emerald-v', 3520, platform='xbox')
        self.assertTrue(self.observe(solo, promotion))
        self.assertFalse(self.observe(flex, promotion))
        self.assertEqual(len(a.pending(self.db)), 1)

    def test_permissions_and_removal(self):
        sid = self.subscribe()
        self.assertFalse(a.subscribe(self.db, 1, self.profile(), 12, self.season, self.config))
        with self.assertRaises(ValueError):
            a.unsubscribe(self.db, 1, 'TestPlayer', 'pc', 12)
        self.assertTrue(self.observe(sid, self.profile('v7-emerald-v', 3520)))
        a.set_channel(self.db, 1, 22)
        self.assertEqual(a.pending(self.db)[0]['channel_id'], '22')
        self.assertTrue(a.unsubscribe(self.db, 1, 'testplayer', 'pc', 12, manager=True))
        self.assertEqual(a.pending(self.db), [])

    def test_guild_isolation(self):
        self.subscribe()
        a.set_channel(self.db, 2, 20)
        self.subscribe(guild=2)
        self.assertEqual(len(a.subscriptions(self.db)), 4)
        self.assertEqual(len(a.subscriptions(self.db, 1)), 2)
        self.assertEqual(a.get_channel(self.db, 2), '20')

    def test_both_modes_promote_independently(self):
        p = self.profile()
        self.assertTrue(a.subscribe(self.db, 1, p, 11, self.season, self.config))
        rows = {r['playlist']: r for r in a.subscriptions(self.db)}
        self.assertEqual(set(rows), {'solo', 'flex'})
        self.assertFalse(a.subscribe(self.db, 1, p, 11, self.season, self.config))
        p = self.profile('v7-emerald-v', 3520)
        p['ranked_season_records'][self.season] = {'rank':'v7-platinum-v','rank_points':3010}
        for row in rows.values():
            self.assertTrue(self.observe(row['id'], p))
        self.assertEqual({json.loads(e['payload'])['playlist'] for e in a.pending(self.db)}, {'solo', 'flex'})
        self.assertTrue(a.unsubscribe(self.db, 1, 'TestPlayer','pc',11))
        self.assertEqual(a.subscriptions(self.db), [])
        self.assertEqual(a.pending(self.db), [])

    def test_upgrade_preserves_baseline_queue_and_silent_first_observation(self):
        sid = self.subscribe()
        self.assertTrue(self.observe(sid, self.profile('v7-emerald-v', 3520)))
        with a.database(self.db) as c:
            c.execute("DELETE FROM rank_alert_subscriptions WHERE playlist='flex'")
        previous = a.subscriptions(self.db)[0]
        queue = a.pending(self.db)
        self.assertEqual(a.upgrade_existing(self.db), 1)
        self.assertEqual(a.upgrade_existing(self.db), 0)
        rows = {r['playlist']:r for r in a.subscriptions(self.db)}
        self.assertEqual(rows['solo'], previous)
        self.assertEqual(a.pending(self.db), queue)
        self.assertIsNone(rows['flex']['baseline'])
        self.assertFalse(self.observe(rows['flex']['id'], self.profile()))
        self.assertEqual(a.pending(self.db), queue)

    def test_limit_counts_accounts_not_modes(self):
        for i in range(a.LIMIT):
            p = dict(self.profile(), id=f'p{i}')
            self.assertTrue(a.subscribe(self.db, 1, p, 11, self.season, self.config))
        self.assertEqual(len(a.subscriptions(self.db)), 2*a.LIMIT)
        with self.assertRaises(ValueError):
            a.subscribe(self.db, 1, dict(self.profile(), id='extra'), 11, self.season, self.config)

    def test_different_legacy_owners_require_manager_for_combined_removal(self):
        self.subscribe()
        with a.database(self.db) as c:
            c.execute("UPDATE rank_alert_subscriptions SET owner_id='12' WHERE playlist='flex'")
        with self.assertRaises(ValueError):
            a.unsubscribe(self.db, 1, 'TestPlayer','pc',11)
        self.assertTrue(a.unsubscribe(self.db, 1, 'TestPlayer','pc',11,manager=True))
        self.assertFalse(a.subscriptions(self.db))


if __name__ == '__main__':
    unittest.main(verbosity=2)
