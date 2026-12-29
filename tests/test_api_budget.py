import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone
from api_budget import Budget
from stats_api import StatsAPI, LookupErrorMessage
from tests.test_stats_api import Response


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'usage.sqlite'
        self.now = datetime(2026,12,29,tzinfo=timezone.utc)
        self.b = Budget(self.path, daily=5, monthly=10, daily_reserve=2, monthly_reserve=3, clock=lambda:self.now)

    def test_daily_reserve_and_restart(self):
        for _ in range(3): self.assertTrue(self.b.consume(True))
        self.assertFalse(self.b.consume(True))
        restored = Budget(self.path, daily=5, monthly=10, daily_reserve=2, monthly_reserve=3, clock=lambda:self.now)
        self.assertEqual(restored.snapshot()[0][1],3)
        self.assertTrue(restored.consume())
        self.assertTrue(restored.consume())
        self.assertFalse(restored.consume())

    def test_monthly_reserve_and_reset(self):
        self.b.reconcile(10,3)
        self.assertFalse(self.b.consume(True))
        self.assertTrue(self.b.consume())
        self.now = datetime(2026,12,30,tzinfo=timezone.utc)
        self.assertEqual([r[1] for r in self.b.snapshot()],[0,8])
        self.assertFalse(self.b.consume(True))
        self.now = datetime(2027,1,1,tzinfo=timezone.utc)
        self.assertEqual([r[1] for r in self.b.snapshot()],[0,0])
        self.assertTrue(self.b.consume(True))

    def test_reconcile_never_decreases(self):
        self.b.reconcile(5,1)
        self.b.reconcile(5,3)
        self.assertEqual(self.b.snapshot()[0][1],4)


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_cache_and_config_count(self):
        with tempfile.TemporaryDirectory() as d:
            b = Budget(Path(d)/'usage.sqlite', daily=2, monthly=10, daily_reserve=1, monthly_reserve=1)
            calls=[]
            def request(method,url,**kw):
                calls.append(url)
                if method=='POST':
                    return Response([{'id':p,'platform':'pc','username':'P'+p} for p in kw['json']['profile_ids']])
                return Response({'config':True})
            api=StatsAPI('https://example.invalid','test',request,OSError,interval=0,budget=b)
            ids=[str(i) for i in range(10)]
            found, issues=await api.profiles(ids, background=True)
            self.assertEqual(len(found),10)
            self.assertFalse(issues)
            self.assertEqual(await api.profiles(ids,background=True),(found,[]))
            self.assertTrue((await api.profiles(['new'],background=True))[1])
            await api.config()
            self.assertEqual([r[1] for r in b.snapshot()],[1,1])
            await api.profiles(['new'])
            with self.assertRaises(LookupErrorMessage): await api.fetch('/profiles/another')
            self.assertEqual(len(calls),3)
