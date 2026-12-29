import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from match_monitor import Monitor, match_count
from stats_api import StatsAPI, LookupErrorMessage
from api_budget import Budget

class MonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name)/'matches.db'
        self.now = datetime(2026,12,29,0,tzinfo=timezone.utc)
        self.rows = []
        self.calls = []
        self.saved = []
        self.fail_fetch = False
        self.m = Monitor(self.db,self.fetch,self.store,lambda:self.now)
    def profile(self,pid='a',n=10):
        return {'id':pid,'season_mode_records':{'s':{'ranked-solo-bomb':{'matches':n}}}}
    def match(self,mid='m',pid='a',minutes=-1):
        return {'id':mid,'playlist':'ranked-solo','ended_at':(self.now+timedelta(minutes=minutes)).isoformat(),'player_summary':{'profile_id':pid,'outcome':'win'}}
    async def fetch(self,path,background=False):
        self.assertTrue(background)
        self.calls.append(path)
        if self.fail_fetch: raise LookupErrorMessage('budget')
        cursor = parse_qs(urlparse(path).query).get('before',[None])[0]
        start = next((i+1 for i,m in enumerate(self.rows) if m['id']==cursor),0)
        return self.rows[start:start+20]
    def store(self,pid,rows): self.saved.extend((pid,m['id']) for m in rows)
    async def observe(self,pid='a',n=10): return await self.m.observe(self.profile(pid,n),'s','ranked-solo')
    async def test_idle_and_baseline(self):
        self.assertEqual(await self.observe(),0)
        self.now+=timedelta(hours=1)
        self.assertEqual(await self.observe(),0)
        self.assertEqual(self.calls,[])
    async def test_multiple_new_matches_and_restart(self):
        await self.observe(); self.now+=timedelta(hours=1)
        self.rows=[self.match('m1'),self.match('m2',minutes=-5),self.match('old',minutes=-90)]
        self.assertEqual(await self.observe(n=12),2)
        self.m=Monitor(self.db,self.fetch,self.store,lambda:self.now)
        self.assertEqual(await self.observe(n=12),0)
        self.assertEqual(len(self.calls),1)
    async def test_global_deduplication(self):
        await self.observe(); await self.observe('b'); self.now+=timedelta(hours=1)
        self.rows=[self.match()]; self.assertEqual(await self.observe(n=11),1)
        self.rows=[self.match(pid='b')]; self.assertEqual(await self.observe('b',11),0)
        self.assertEqual(len(self.saved),2)
    async def test_quota_failure_retries(self):
        await self.observe(); self.now+=timedelta(hours=1); self.rows=[self.match()]; self.fail_fetch=True
        with self.assertRaises(LookupErrorMessage): await self.observe(n=11)
        self.fail_fetch=False; self.assertEqual(await self.observe(n=11),1)
    async def test_pagination(self):
        await self.observe(); self.now+=timedelta(hours=1)
        self.rows=[self.match(str(i),minutes=-i) for i in range(1,26)]
        self.assertEqual(await self.observe(n=35),25)
        self.assertEqual(len(self.calls),2)
    async def test_delayed_history_reconciliation(self):
        await self.observe(); self.now+=timedelta(hours=1)
        self.assertEqual(await self.observe(n=11),0)
        self.now+=timedelta(hours=6); self.rows=[self.match(minutes=-370)]
        self.assertEqual(await self.observe(n=11),1)
    async def test_missing_counts_and_season_reset(self):
        self.assertIsNone(match_count({},'s','ranked-solo'))
        await self.m.observe({'id':'a'},'s','ranked-solo')
        self.now+=timedelta(hours=1); self.rows=[self.match()]
        self.assertEqual(await self.observe(n=1),1)
        self.assertEqual(await self.m.observe(self.profile(),'new','ranked-solo'),0)
    async def test_inactive_no_reconciliation(self):
        await self.observe(); self.now+=timedelta(hours=7)
        p=self.profile(); p['last_played_at']=(self.now-timedelta(days=3)).isoformat()
        self.assertEqual(await self.m.observe(p,'s','ranked-solo'),0)
        self.assertFalse(self.calls)
    async def test_background_fetch_reserves_manual_quota(self):
        b=Budget(Path(self.tmp.name)/'quota.sqlite',daily=1,monthly=5,daily_reserve=1,monthly_reserve=1)
        def request(*a,**k): self.fail('request should not be sent')
        api=StatsAPI('https://example.invalid','test',request,OSError,interval=0,budget=b)
        with self.assertRaises(LookupErrorMessage): await api.fetch('/profiles/a/matches',background=True)
        self.assertEqual(b.snapshot()[0][1],0)
