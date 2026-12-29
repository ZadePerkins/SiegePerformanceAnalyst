"""Service persistence and poll with fake Discord/API (no gateway or network)."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

# Import just the service with a minimal Discord surface, independent of installed package.
stub=types.ModuleType("discord")
stub.app_commands=types.SimpleNamespace()
stub.HTTPException=type("HTTPException",(Exception,),{})
stub.AllowedMentions=types.SimpleNamespace(none=lambda:None)
spec=importlib.util.spec_from_file_location("integrity_service_test_module",Path(__file__).resolve().parents[1]/"integrity_discord.py")
module=importlib.util.module_from_spec(spec)
with patch.dict(sys.modules,{"discord":stub}):
    spec.loader.exec_module(module)


class ServiceTests(unittest.TestCase):
    def service(self,folder):
        class Bot:
            sent=[]
            def get_user(self,user):
                async def send(**kwargs): self.sent.append(kwargs)
                return types.SimpleNamespace(send=send)
        bot=Bot()
        with patch.dict("os.environ",{"INTEGRITY_ENABLED":"true","INTEGRITY_AUTO_ALERTS":"true"}):
            service=module.IntegrityService(bot,None,Path(folder),types.SimpleNamespace(get=lambda:{"ranks":{}}),lambda:("s",None),None)
        return service,bot

    def test_reservation_and_consent(self):
        with tempfile.TemporaryDirectory() as folder:
            service,_=self.service(folder)
            service.enroll(1,2,"seed")
            self.assertEqual(service.consent(1,2),"seed")
            self.assertEqual([service.reserve() for _ in range(7)],[True]*6+[False])
            self.assertEqual(service.remove(1,2),1)
            self.assertIsNone(service.consent(1,2))

    def test_poll_initialises_then_reviews_only_new_match(self):
        with tempfile.TemporaryDirectory() as folder:
            service,bot=self.service(folder)
            service.enroll(1,2,"seed")
            groups={"seed":[{"guild_id":"1","owner_id":"2","platform":"pc","profile_id":"seed"}]}
            p={"platform":"pc","season_mode_records":{"s":{"ranked-bomb":{"matches":10},"ranked-solo-bomb":{"matches":20}}}}
            calls=[]
            async def review(*args,**kw):
                calls.append(args[3])
                return {"status":"reviewed","notify":True,"match_digest":"token"}
            with patch.object(module,"load_baseline",return_value={}),patch.object(module,"review_latest",review),patch.object(module,"embed_review",return_value="aggregate"):
                asyncio.run(service.poll({"seed":p},groups))
                self.assertEqual(calls,[])
                p["season_mode_records"]["s"]["ranked-bomb"]["matches"]=11
                asyncio.run(service.poll({"seed":p},groups))
                self.assertEqual(calls,["ranked"])
                self.assertEqual(len(bot.sent),1)
                asyncio.run(service.poll({"seed":p},groups))
                self.assertEqual(len(bot.sent),1)
                asyncio.run(service.prune([]))
                self.assertIsNone(service.consent(1,2))


if __name__=="__main__":
    unittest.main()
