"""Multi-game queue, consent, quota and delivery tests without external services."""
import asyncio
from datetime import timedelta
import importlib.util
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch
from uuid import UUID
import sys

stub=types.ModuleType("discord")
stub.app_commands=types.SimpleNamespace()
stub.HTTPException=type("HTTPException",(Exception,),{})
stub.AllowedMentions=types.SimpleNamespace(none=lambda:None)
spec=importlib.util.spec_from_file_location("review_test_module",Path(__file__).resolve().parents[1]/"match_reviews.py")
module=importlib.util.module_from_spec(spec)
with patch.dict(sys.modules,{"discord":stub}):
    spec.loader.exec_module(module)


def uid(i):return str(UUID(int=i))


def history(mid,seed,ended,queue="ranked"):
    return {"id":mid,"playlist":queue,"ended_at":ended.isoformat(),"map":"club-house",
            "player_summary":{"profile_id":seed,"outcome":"win","kills":7,"deaths":5,"assists":2},
            "ranked_session":{"rank_points_delta":25}}


class MatchReviewTests(unittest.TestCase):
    def service(self,folder):
        seed=uid(1)
        class Channel:
            guild=types.SimpleNamespace(id=1)
            sent=[]
            fail=False
            async def send(self,**kwargs):
                if self.fail: raise module.discord.HTTPException("simulated")
                self.sent.append(kwargs)
        channel=Channel()
        channel.sent=[]
        bot=types.SimpleNamespace(get_channel=lambda _:channel)
        class API:
            calls=[]
            async def fetch(self,path,background=True):
                self.calls.append(path)
                if "playlist=ranked-solo" in path:
                    return []
                return self.matches
        api=API()
        api.calls=[]
        integrity=types.SimpleNamespace(manual_enabled=True,consent=lambda guild,user:seed,owned=lambda rows,*args:rows)
        with patch.dict("os.environ",{"INTEGRITY_MATCH_REVIEWS":"true","INTEGRITY_REVIEW_DAILY_LIMIT":"60"}):
            svc=module.MatchReviews(bot,api,Path(folder),types.SimpleNamespace(get=lambda:{"ranks":{}}),lambda:("s",None),integrity)
        svc.store.set_channel("1","10")
        svc.store.share("1","2",seed,"ConsentingSeed")
        api.matches=[history(uid(i),seed,module.now()+timedelta(seconds=i)) for i in (103,102,101)]
        p={"platform":"pc","season_mode_records":{"s":{"ranked-bomb":{"matches":3},"ranked-solo-bomb":{"matches":0}}}}
        return svc,channel,api,{seed:p},{seed:[{"profile_id":seed}]}

    def test_review_embed_links_every_match_even_without_analysis(self):
        class Embed:
            def __init__(self,**kwargs): self.fields=[]
            def add_field(self,**kwargs): self.fields.append(kwargs)
            def set_footer(self,**kwargs): self.footer=kwargs
        mid=uid(10)
        basic=module.own_summary(history(mid,uid(1),module.now()),"Player")
        result={"basic":basic,"review":None,"note":"Baseline unavailable"}
        with patch.object(module.discord,"Embed",Embed,create=True):
            embed=module.review_embed(result)
        links=[f for f in embed.fields if f["name"]=="Match details"]
        self.assertEqual(len(links),1)
        self.assertIn(f"https://stats.cc/siege/matches/{mid}",links[0]["value"])
        self.assertIn("Data from stats.cc",embed.footer["text"])

    def test_multiple_games_one_hour_and_restart_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            svc,channel,api,profiles,groups=self.service(d)
            reviewed=[]
            async def fake_review(api,seed,season,queue,baseline,ranks,h,**kw):
                reviewed.append(h["id"])
                return {"status":"reviewed"}
            with patch.object(module,"load_baseline",return_value={}),patch.object(module,"review_match",fake_review),patch.object(module,"review_embed",side_effect=lambda p:p):
                asyncio.run(svc.poll(profiles,groups))
                self.assertEqual(len(reviewed),3)
                self.assertEqual(len(channel.sent),3)
                self.assertEqual(svc.store.status("1")[0],{"sent":3})
                reloaded=module.ReviewStore(svc.store.path,60)
                self.assertEqual(reloaded.jobs(),[])
                asyncio.run(svc.poll(profiles,groups))
                self.assertEqual(len(channel.sent),3)
                self.assertEqual(len(reviewed),3)

    def test_discord_failure_keeps_prepared_payload_no_extra_api(self):
        with tempfile.TemporaryDirectory() as d:
            svc,channel,api,profiles,groups=self.service(d)
            channel.fail=True
            with patch.object(module,"load_baseline",side_effect=ValueError("missing")),patch.object(module,"review_embed",side_effect=lambda p:p):
                asyncio.run(svc.poll(profiles,groups))
                self.assertEqual(svc.store.status("1")[0],{"ready":3})
                calls=len(api.calls)
                channel.fail=False
                asyncio.run(svc.poll(profiles,groups))
                self.assertEqual(svc.store.status("1")[0],{"sent":3})
                self.assertEqual(len(channel.sent),3)
                self.assertTrue(all(msg["embed"]["basic"]["match_url"].startswith("https://stats.cc/siege/matches/") for msg in channel.sent))
                self.assertEqual(len(api.calls),calls)

    def test_same_match_two_friends_and_cutoff(self):
        with tempfile.TemporaryDirectory() as d:
            s=module.ReviewStore(Path(d)/"reviews.sqlite",3)
            p1,p2=uid(1),uid(2)
            s.share("1","1",p1,"PlayerOne")
            s.share("1","2",p2,"PlayerTwo")
            a,b=s.shares()
            cutoff=module.now()
            for sub in (a,b):
                data=[history(uid(20),sub["seed"],cutoff+timedelta(seconds=2)),
                      history(uid(19),sub["seed"],cutoff-timedelta(seconds=2))]
                s.discovered([(sub,cutoff)],"ranked","s",data,1,cutoff)
            self.assertEqual(len(s.jobs()),1)
            self.assertEqual(s.jobs()[0]["match_id"],uid(20))
            self.assertTrue(s.reserve(2)); self.assertTrue(s.reserve()); self.assertFalse(s.reserve())
            s.unshare("1",s.jobs()[0]["user"])
            self.assertEqual(s.jobs(),[])


if __name__=="__main__":
    unittest.main()
