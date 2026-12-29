"""Offline config refresh/rollover tests. No live API or Discord calls."""
import copy
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from season_config import ConfigStore, season_info
from stats_api import StatsAPI, LookupErrorMessage
from tests.test_stats_api import Response


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.bundled = root / 'game_config.json'
        self.cache = root / 'game_config.cache.sqlite'
        self.original = json.loads((Path(__file__).resolve().parents[1] / 'game_config.json').read_text(encoding='utf-8'))
        self.bundled.write_text(json.dumps(self.original), encoding='utf-8')
        self.old, start = season_info(self.original)
        self.next = copy.deepcopy(self.original)
        self.new = self.old + '-test-next'
        self.next['constants']['slugs']['current_season'] = self.new
        self.next['seasons'][self.new] = copy.deepcopy(self.original['seasons'][self.old])
        self.next['seasons'][self.new]['started_at'] = (datetime.fromisoformat(start.replace('Z','+00:00')) + timedelta(days=90)).isoformat()
        self.store = ConfigStore(self.bundled, self.cache)

    def test_valid_live_refresh_and_restart(self):
        original_bytes = self.bundled.read_bytes()
        self.assertEqual(self.store.install(self.next), (self.old, self.new, True))
        self.assertEqual(season_info(self.store.get())[0], self.new)
        self.assertEqual(self.bundled.read_bytes(), original_bytes)
        restarted = ConfigStore(self.bundled, self.cache)
        self.assertEqual(restarted.source, 'saved cache')
        self.assertEqual(season_info(restarted.get())[0], self.new)

    def test_same_season_metadata_update(self):
        self.assertEqual(self.store.install(self.original), (self.old, self.old, True))

    def test_invalid_response_preserves_previous(self):
        self.store.install(self.next)
        bad = copy.deepcopy(self.next)
        bad['seasons'][self.new]['ranks'] = ['not-a-rank']
        for candidate in ({}, None, bad, []):
            with self.assertRaises(ValueError):
                self.store.install(candidate)
            self.assertEqual(season_info(self.store.get())[0], self.new)
        self.assertEqual(season_info(ConfigStore(self.bundled, self.cache).get())[0], self.new)

    def test_older_response_rejected(self):
        self.store.install(self.next)
        with self.assertRaisesRegex(ValueError, 'older'):
            self.store.install(self.original)
        self.assertEqual(season_info(self.store.get())[0], self.new)

    def test_newer_bundled_config_beats_old_cache(self):
        self.store.install(self.original)
        self.bundled.write_text(json.dumps(self.next), encoding='utf-8')
        self.assertEqual(season_info(ConfigStore(self.bundled, self.cache).get())[0], self.new)

    def test_corrupt_cache_fallback(self):
        self.cache.write_bytes(b'not a database')
        recovered = ConfigStore(self.bundled, self.cache)
        self.assertEqual(season_info(recovered.get())[0], self.old)
        self.assertIsNotNone(recovered.warning)

    def test_cache_survives_missing_bundled_file(self):
        self.store.install(self.next)
        self.bundled.unlink()
        self.assertEqual(season_info(ConfigStore(self.bundled, self.cache).get())[0], self.new)

    def test_disk_failure_keeps_valid_live_config(self):
        self.cache.mkdir()
        self.assertEqual(self.store.install(self.next), (self.old, self.new, False))
        self.assertEqual(season_info(self.store.get())[0], self.new)


class ConfigAPITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.reply = Response({'example':'config'})
        def request(method, url, **kwargs):
            self.calls.append((method, url))
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply
        self.api = StatsAPI('https://example.invalid/siege/v2', 'test', request, OSError, interval=0)

    async def test_config_quota_exempt_and_preserves_quota(self):
        self.api.quota_remaining = 0
        self.api.quota_reset = time.time()+3600
        self.assertEqual(await self.api.config(), {'example':'config'})
        self.assertEqual(self.calls, [('GET','https://example.invalid/siege/v2/config')])
        self.assertEqual(self.api.quota_remaining, 0)
        with self.assertRaises(LookupErrorMessage):
            await self.api.fetch('/profiles/1')

    async def test_config_respects_rate_limit_and_network_error(self):
        self.reply = OSError('offline')
        with self.assertRaises(LookupErrorMessage):
            await self.api.config()
        self.reply = Response(status=429,headers={'Retry-After':'120'})
        with self.assertRaises(LookupErrorMessage):
            await self.api.config()
        with self.assertRaises(LookupErrorMessage):
            await self.api.config()
        self.assertEqual(len(self.calls), 2)

    async def test_invalidate_clears_profile_and_alias_cache(self):
        self.api._remember_profile({'id':'1','platform':'pc','username':'Player'})
        self.api._put('/profiles/1/matches?season=old', [])
        self.assertTrue(self.api.aliases)
        await self.api.invalidate()
        self.assertFalse(self.api.cache)
        self.assertFalse(self.api.aliases)


if __name__ == '__main__':
    unittest.main(verbosity=2)
