import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import closing
from uuid import UUID

from integrity_backfill import connect, initialise, discover, commit_match, digest, STEPS
from integrity_engine import export_baseline, load_baseline, percentile, account_signal, review_latest, public_report, LiveReference, report_fields, match_page_url, account_context, format_history_diagnostic, pooled_ranked_stats


def uid(i): return str(UUID(int=i))


class FakeAPI:
    def __init__(self,queue="ranked",returned="ranked",date="2026-12-30T00:00:00Z"):
        self.calls=[]
        self.seed,self.mid=uid(1),uid(100)
        self.queue=queue
        self.history={"id":self.mid,"playlist":queue,"ended_at":date,
            "player_summary":{"profile_id":self.seed,"outcome":"loss"},
            ("ranked_solo_session" if queue=="ranked-solo" else "ranked_session"):{"rank_points_delta":-25}}
        self.ids=[uid(i) for i in range(2,7)]
        self.detail={"id":self.mid,"playlist":returned,"mode":"ranked-bomb" if returned=="ranked" else "ranked-solo-bomb",
            "player_summaries":[{"team":0,"profile_id":self.seed}]+[
            {"team":1,"profile_id":i,"kills":10,"deaths":4,"rounds":6,"opening_kills":3,"headshots":8,"round_survivals":4} for i in self.ids],
            "profiles":[{"id":i,"platform":"pc"} for i in self.ids]}
        mode="ranked-solo-bomb" if queue=="ranked-solo" else "ranked-bomb"
        self.data={i:{"id":i,"platform":"pc","username":"SHOULD_NOT_APPEAR",
            "season_mode_records":{"s":{mode:{"matches":30,"kills":240,"deaths":120}},
                                   "old":{mode:{"matches":100,"kills":400,"deaths":400}}}} for i in self.ids}
    async def fetch(self,path,background):
        self.calls.append(path)
        return self.detail if path.startswith("/matches/") else [self.history]
    async def profiles(self,ids,background):
        self.calls.append("batch")
        return {i:self.data[i] for i in ids},[]


def baseline(cohort="ranked",n=100):
    return {"version":1,"season":"s","exported_at":"2026-12-29T00:00:00Z","steps":STEPS,
            "groups":{cohort:{"observations":n,"metrics":{"kills_per_round":[[5,n]],"opening_kills_per_round":[[0,n]],"survival_pct":[[3,n]]}}}}


class IntegrityEngineTests(unittest.TestCase):
    def test_match_level_review_no_identifiers(self):
        api=FakeAPI()
        result=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{}))
        self.assertEqual(len(api.calls),3)
        self.assertEqual(result["combined_anomaly_index"],70)
        self.assertEqual(result["account_anomaly_index"],60)
        self.assertTrue(result["notify"])
        self.assertEqual(result["hypothetical_full_loss_reversal_rp"],25)
        self.assertEqual(result["own_match"]["match_url"],f"https://stats.cc/siege/matches/{api.mid}")
        rendered=json.dumps(public_report(result))
        self.assertNotIn("SHOULD_NOT_APPEAR",rendered)
        for pid in api.ids:
            self.assertNotIn(pid,rendered)

    def test_match_page_url_validates_id(self):
        self.assertEqual(match_page_url(uid(42)),f"https://stats.cc/siege/matches/{uid(42)}")
        self.assertIsNone(match_page_url(None))
        self.assertIsNone(match_page_url("https://example.com"))
        self.assertIsNone(match_page_url(uid(42)+"/scoreboard"))

    def test_overlap_suppresses_alert(self):
        api=FakeAPI(date="2026-12-28T00:00:00Z")
        result=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{}))
        self.assertFalse(result["notify"])
        self.assertTrue(result["descriptive_only"])

    def test_unresolved_uses_only_unresolved_reference(self):
        api=FakeAPI(queue="ranked-solo")
        result=asyncio.run(review_latest(api,api.seed,"s","ranked-solo",baseline("unresolved_ranked"),{}))
        self.assertEqual(result["cohort"],"unresolved_ranked")
        self.assertTrue(result["descriptive_only"])
        api=FakeAPI(queue="ranked-solo")
        result=asyncio.run(review_latest(api,api.seed,"s","ranked-solo",baseline("ranked"),{}))
        self.assertIsNone(result["combined_anomaly_index"])
        self.assertEqual(result["account_anomaly_index"],60)
        self.assertTrue(result["notify"])

    def test_account_switches_to_empirical_reference_when_available(self):
        api=FakeAPI()
        p=api.data[api.ids[0]]
        a=account_signal(p,"s","ranked",{},{"kd_delta":[[0,100]],"kpm_delta":[[0,100]]})
        self.assertEqual(a["method"],"empirical")
        self.assertEqual(a["index"],100)
        self.assertTrue(a["elevated"])
        a=account_signal(p,"s","ranked",{},{"kd_delta":[[20,100]],"kpm_delta":[[20,100]]})
        self.assertEqual(a["index"],0)
        self.assertFalse(a["elevated"])

    def test_account_changes_can_flag_an_ordinary_match(self):
        api=FakeAPI()
        for row in api.detail["player_summaries"][1:]:
            row.update(kills=1,deaths=5,rounds=6,opening_kills=0,round_survivals=0,headshots=0)
        result=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{}))
        self.assertEqual(result["elevated_match_signal_count"],0)
        self.assertTrue(result["notify"])
        self.assertEqual(result["historical_change_count"],5)
        # The converse: match outliers alone should not trigger an account alert.
        api=FakeAPI()
        for p in api.data.values():
            p["season_mode_records"]["s"]["ranked-bomb"]={"matches":30,"kills":120,"deaths":120}
        result=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{}))
        self.assertFalse(result["notify"])
        self.assertEqual(result["historical_change_count"],0)

    def test_previous_flex_context_only_and_separate_learning(self):
        api=FakeAPI(queue="ranked-solo")
        for p in api.data.values():
            p["season_mode_records"]["old"]["ranked-bomb"]=p["season_mode_records"]["old"].pop("ranked-solo-bomb")
            # Same-season Flex is not previous history.
            p["season_mode_records"]["s"]["ranked-bomb"]={"matches":999,"kills":999,"deaths":999}
        p=api.data[api.ids[0]]
        a=account_signal(p,"s","ranked-solo",{},{"kd_delta":[[20,100]],"kpm_delta":[[20,100]]})
        self.assertTrue(a["cross_queue"])
        self.assertEqual(a["method"],"provisional")
        self.assertEqual(a["metrics"]["flex_history_prior_matches"],100)
        self.assertNotIn("kd_delta",a["metrics"])
        a=account_signal(p,"s","ranked-solo",{},{"flex_history_kd_delta":[[20,100]],"flex_history_kpm_delta":[[20,100]]})
        self.assertEqual(a["method"],"empirical")
        self.assertFalse(a["elevated"])
        with tempfile.TemporaryDirectory() as folder:
            live=LiveReference(Path(folder)/"live.sqlite")
            b=baseline("unresolved_ranked")
            r=asyncio.run(review_latest(api,api.seed,"s","ranked-solo",b,{},live_reference=live))
            self.assertEqual(r["account_evidence_n"],5)
            self.assertEqual(r["cross_queue_accounts"],5)
            self.assertFalse(r["notify"])
            self.assertTrue(r["account_descriptive_only"])
            fields=dict(report_fields(r))
            self.assertIn("pool Flex and Solo/Duo",fields["Coverage notes"])
            self.assertNotIn("unresolved_ranked",str(fields))
            merged,_=live.read(b,digest(api.mid))
            reference=merged["groups"]["unresolved_ranked"]["account_metrics"]
            self.assertIn("flex_history_kd_delta",reference)
            self.assertNotIn("kd_delta",reference)

    def test_missing_history_is_not_clean(self):
        api=FakeAPI(queue="ranked-solo")
        for p in api.data.values():
            p["season_mode_records"].pop("old")
        r=asyncio.run(review_latest(api,api.seed,"s","ranked-solo",baseline("unresolved_ranked"),{}))
        fields=dict(report_fields(r))
        self.assertEqual(r["history_coverage"],{"few_prior_matches":5})
        self.assertIn("No comparable historical records",fields["Historical comparison"])
        self.assertIn("5/5",fields["Accounts reviewed"])
        self.assertIn("without observed prior ranked records",fields["Coverage notes"])
        self.assertIn("High stats; prior history unavailable: **5/5**",fields["Season indicators"])
        self.assertNotIn("limited_history_high_stats",r["indicators"])
        self.assertEqual(fields["Opponent season K/D"],"2.00 median (both queues)")

    def test_same_queue_preferred_and_current_sample_required(self):
        api=FakeAPI(queue="ranked-solo")
        p=api.data[api.ids[0]]
        p["season_mode_records"]["old"]["ranked-bomb"]={"matches":999,"kills":100,"deaths":100}
        self.assertFalse(account_signal(p,"s","ranked-solo",{})["cross_queue"])
        p["season_mode_records"]["s"]["ranked-solo-bomb"]["matches"]=10
        self.assertEqual(account_signal(p,"s","ranked-solo",{})["coverage"],"few_current_matches")

    def test_partial_historical_comparison_not_used_for_learning_or_alert(self):
        api=FakeAPI(queue="ranked-solo")
        for p in api.data.values():
            p["season_mode_records"]["s"]["ranked-solo-bomb"]["matches"]=12
            p["season_mode_records"]["old"]["ranked-solo-bomb"]={"matches":25,"kills":100,"deaths":100}
        r=asyncio.run(review_latest(api,api.seed,"s","ranked-solo",baseline("unresolved_ranked"),{}))
        self.assertEqual(len(api.calls),3)
        self.assertEqual(r["account_evidence_n"],0)
        self.assertEqual(r["context_history_n"],5)
        self.assertEqual(r["context_history_changes"],5)
        self.assertFalse(r["notify"])
        self.assertEqual(r["indicators"]["limited_history_high_stats"],{"assessed":5,"count":5})
        self.assertIn("5/5",dict(report_fields(r))["Historical comparison"])

    def test_single_comparable_opponent_still_reported(self):
        api=FakeAPI()
        for pid in api.ids[1:]:
            api.data[pid]["season_mode_records"].pop("old")
        r=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{}))
        self.assertEqual(r["context_history_n"],1)
        self.assertEqual(r["context_history_changes"],1)
        self.assertFalse(r["notify"])
        self.assertIsNone(r["account_anomaly_index"])
        self.assertIn("1/1",dict(report_fields(r))["Historical comparison"])

    def test_missing_values_and_low_level_are_not_historical_changes(self):
        p={"platform":"pc","level":60,"season_mode_records":{"s":{"ranked-bomb":{"matches":3,"kd":4.0,"kpm":12}}}}
        a=account_context(p,"s","ranked",{},account_signal(p,"s","ranked",{}))
        self.assertEqual(a["checks"],{"low_level":True})
        self.assertTrue(a["early_season"])
        p["season_mode_records"]["s"]["ranked-bomb"]={"matches":20,"kd":1.9}
        a=account_context(p,"s","ranked",{},account_signal(p,"s","ranked",{}))
        self.assertTrue(a["checks"]["high_season_kd"])
        self.assertNotIn("high_season_kpm",a["checks"])
        self.assertTrue(a["checks"]["high_stats_history_unavailable"])
        self.assertNotIn("limited_history_high_stats",a["checks"])

    def test_rank_comparison_independent_of_kd_history(self):
        p={"platform":"pc","season_mode_records":{"s":{"ranked-bomb":{"matches":12,"kd":1.2,"kpm":5}}},
           "ranked_season_records":{"s":{"max_rank":"diamond"},"old":{"max_rank":"gold"}}}
        ranks={"diamond":{"tier":"diamond"},"gold":{"tier":"gold"}}
        a=account_context(p,"s","ranked",ranks,account_signal(p,"s","ranked",ranks))
        self.assertTrue(a["checks"]["peak_rank_jump"])
        self.assertFalse(a["checks"]["high_season_kd"])
        self.assertNotIn("historical_kd_jump",a["checks"])

    def test_current_flex_not_counted_as_prior_history(self):
        p={"platform":"pc","season_mode_records":{"s":{"ranked-solo-bomb":{"matches":12,"kills":44,"deaths":20},
                                                        "ranked-bomb":{"matches":200,"kills":1000,"deaths":500}}}}
        a=account_context(p,"s","ranked-solo",{},account_signal(p,"s","ranked-solo",{}))
        self.assertTrue(a["history_unavailable"])
        self.assertTrue(a["checks"]["high_stats_history_unavailable"])
        self.assertNotIn("limited_history_high_stats",a["checks"])

    def test_pool_uses_total_kills_deaths_and_games(self):
        r=pooled_ranked_stats([{"matches":10,"kills":60,"deaths":20},
                              {"matches":90,"kills":300,"deaths":300}])
        self.assertEqual(r["games"],100)
        self.assertAlmostEqual(r["kd"],360/320)
        self.assertAlmostEqual(r["kpm"],3.6)
        # No invented deaths when one of two rows only supplies a K/D ratio.
        r=pooled_ranked_stats([{"matches":10,"kd":2,"kpm":5},
                              {"matches":90,"kills":450,"deaths":450}])
        self.assertIsNone(r["kd"])
        self.assertEqual(r["kpm"],5)

    def test_pooled_context_uses_both_queues_and_rank_history(self):
        p={"platform":"pc","season_mode_records":{
            "s":{"ranked-solo-bomb":{"matches":5,"kills":20,"deaths":10},
                 "ranked-bomb":{"matches":20,"kills":100,"deaths":50}},
            "old":{"ranked-bomb":{"matches":100,"kills":400,"deaths":400}}},
            "ranked_season_records":{"old":{"max_rank":"gold"}},
            "ranked_solo_season_records":{"s":{"max_rank":"diamond"}}}
        ranks={"gold":{"tier":"gold"},"diamond":{"tier":"diamond"}}
        full=account_signal(p,"s","ranked-solo",ranks)
        self.assertIsNone(full["index"])
        a=account_context(p,"s","ranked-solo",ranks,full)
        self.assertEqual(a["current_games"],25)
        self.assertEqual(a["observed_prior"],100)
        self.assertEqual(a["current_kd"],2)
        self.assertTrue(a["checks"]["historical_kd_jump"])
        self.assertTrue(a["checks"]["peak_rank_jump"])
        self.assertFalse(a["checks"]["limited_history_high_stats"])
        self.assertFalse(a["early_season"])

    def test_prior_rank_without_counts_is_not_low_history(self):
        p={"platform":"pc","season_mode_records":{"s":{"ranked-bomb":{"matches":15,"kd":2,"kpm":8}}},
            "ranked_season_records":{"old":{"max_rank":"gold"}}}
        ranks={"gold":{"tier":"gold"}}
        a=account_context(p,"s","ranked",ranks,account_signal(p,"s","ranked",ranks))
        self.assertFalse(a["history_unavailable"])
        self.assertTrue(a["history_volume_unknown"])
        self.assertTrue(a["checks"]["high_stats_history_volume_unknown"])
        self.assertNotIn("limited_history_high_stats",a["checks"])

    def test_four_profile_diagnostic_shape_with_pooled_history(self):
        api=FakeAPI(queue="ranked-solo")
        api.detail["profiles"][-1]["hidden"]=True
        for i,pid in enumerate(api.ids[:4]):
            p=api.data[pid]
            p["season_mode_records"]["s"]={
                "ranked-solo-bomb":{"matches":15 if i<2 else 40,"kills":80,"deaths":60},
                "ranked-bomb":{"matches":35,"kills":150,"deaths":100}}
            if i<3:
                p["season_mode_records"]["old"]={"ranked-bomb":{"matches":1560+i,"kills":6000,"deaths":6000}}
                p["ranked_season_records"]={"old":{"max_rank":"gold"}}
            else:
                p["season_mode_records"].pop("old")
        with tempfile.TemporaryDirectory() as folder:
            live=LiveReference(Path(folder)/"live.sqlite")
            b=baseline("unresolved_ranked")
            r=asyncio.run(review_latest(api,api.seed,"s","ranked-solo",b,{"gold":{"tier":"gold"}},live_reference=live))
            self.assertEqual(len(api.calls),3)
            self.assertEqual(r["context_profiles"],4)
            self.assertEqual(r["context_history_n"],3)
            self.assertEqual(r["context_prior_games"],4683)
            self.assertEqual(r["context_prior_profiles"],3)
            self.assertEqual(r["unknown_history_profiles"],1)
            self.assertEqual(r["context_version"],2)
            self.assertFalse(r["notify"])
            self.assertIn("4,683",dict(report_fields(r))["Prior ranked games"])
            merged,_=live.read(b,digest(api.mid))
            self.assertNotIn("pooled_kd_delta",merged["groups"]["unresolved_ranked"].get("account_metrics",{}))

    def test_private_history_diagnostics_distinguish_returned_and_usable(self):
        api=FakeAPI(queue="ranked-solo")
        for p in api.data.values():
            p["season_mode_records"]["old"]={
                "ranked-bomb":{"matches":100,"kd":1.1,"kpm":5.0,"kills":500,"deaths":0},
                "ranked-legacy":{"matches":40,"kd":1.0}}
            p["ranked_season_records"]={"old":{"max_rank":"gold"}}
        ranks={"gold":{"tier":"gold"}}
        with tempfile.TemporaryDirectory() as folder:
            live=LiveReference(Path(folder)/"live.sqlite")
            b=baseline("unresolved_ranked")
            r=asyncio.run(review_latest(api,api.seed,"s","ranked-solo",b,ranks,live_reference=live,diagnostics=True))
            d=r["history_diagnostic"]
            self.assertEqual(len(api.calls),3)
            self.assertEqual(d["profiles"],5)
            self.assertEqual(d["flex_prior_raw_games"],500)
            self.assertEqual(d["flex_prior_usable_games"],0)
            self.assertEqual(d["flex_profiles_history_discarded"],5)
            self.assertEqual(d["flex_prior_kd_rows"],5)
            self.assertEqual(d["flex_prior_kpm_rows"],5)
            self.assertEqual(d["flex_prior_rank_resolved"],5)
            self.assertEqual(d["flex_excluded_zero_deaths"],5)
            self.assertEqual(d["other_ranked_mode_rows"],5)
            self.assertEqual(d["strict_few_prior_matches"],5)
            self.assertFalse(r["notify"])
            rendered=format_history_diagnostic(r)
            self.assertIn("Prior games: 500 | strict usable: 0",rendered)
            self.assertLess(len(rendered),4090)
            self.assertNotIn("SHOULD_NOT_APPEAR",rendered)
            for pid in api.ids:
                self.assertNotIn(pid,rendered)
            merged,seen=live.read(b,digest(api.mid))
            self.assertFalse(seen)
            self.assertEqual(merged["groups"]["unresolved_ranked"]["observations"],100)

    def test_normal_review_omits_diagnostics(self):
        api=FakeAPI()
        r=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{}))
        self.assertNotIn("history_diagnostic",r)

    def test_diagnostics_distinguish_current_sample_gate(self):
        api=FakeAPI()
        for p in api.data.values():
            p["season_mode_records"]["s"]["ranked-bomb"]["matches"]=15
        r=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{},diagnostics=True))
        d=r["history_diagnostic"]
        self.assertEqual(d["flex_current_10to24"],5)
        self.assertEqual(d["flex_prior_usable_games"],500)
        self.assertEqual(d["strict_few_current_matches"],5)
        self.assertEqual(r["context_profiles"],5)

    def test_duplicate_uses_one_request(self):
        api=FakeAPI()
        r=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{},digest(api.mid)))
        self.assertEqual(r,{"status":"duplicate"})
        self.assertEqual(len(api.calls),1)

    def test_small_sample_and_missing_history(self):
        self.assertIsNone(percentile({"kills_per_round":[[1,99]]},"kills_per_round",2))
        self.assertIsNone(account_signal({"platform":"pc"},"s","ranked",{})["index"])
        api=FakeAPI()
        result=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(n=46),{}))
        self.assertIsNone(result["combined_anomaly_index"])
        self.assertEqual(result["account_anomaly_index"],60)
        self.assertTrue(result["notify"])

    def test_hidden_and_batch_partial(self):
        api=FakeAPI()
        api.detail["profiles"][0]["hidden"]=True
        original=api.profiles
        async def incomplete(ids,background):
            found,_=await original(ids,background)
            return found,["unavailable"]
        api.profiles=incomplete
        result=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{}))
        self.assertEqual(result["visible_opponents"],4)
        self.assertFalse(result["notify"])

    def test_live_learning_dedup_and_no_self_comparison(self):
        with tempfile.TemporaryDirectory() as folder:
            live=LiveReference(Path(folder)/"live.sqlite")
            api=FakeAPI()
            r=asyncio.run(review_latest(api,api.seed,"s","ranked",baseline(),{},live_reference=live))
            self.assertEqual(r["reference_observations"],100)
            next_api=FakeAPI()
            r=asyncio.run(review_latest(next_api,next_api.seed,"s","ranked",baseline(),{},live_reference=live))
            self.assertEqual(r["reference_observations"],105)
            self.assertFalse(r["notify"])
            self.assertTrue(r["descriptive_only"])
            merged,_=live.read(baseline(),digest(api.mid))
            self.assertEqual(merged["groups"]["ranked"]["observations"],105)
            self.assertIn("kd_delta",merged["groups"]["ranked"]["account_metrics"])
            self.assertNotIn(api.ids[0],json.dumps(merged))

    def test_export_only_aggregates(self):
        with tempfile.TemporaryDirectory() as folder:
            db=Path(folder)/"db.sqlite"; dst=Path(folder)/"baseline.json"
            seed,mid=uid(1),uid(100)
            with closing(connect(db)) as c:
                initialise(c,seed,"s")
                discover(c,seed,"ranked",None,[{"id":mid,"playlist":"ranked","player_summary":{"outcome":"win"}}])
                discover(c,seed,"ranked-solo",None,[])
                commit_match(c,digest(mid),"ranked",[{"kills_per_round":.6}]*5)
            export_baseline(db,dst)
            self.assertEqual(load_baseline(dst,"s")["groups"]["ranked"]["observations"],5)
            text=dst.read_text()
            self.assertNotIn(seed,text); self.assertNotIn(mid,text); self.assertNotIn(digest(mid),text)
            with self.assertRaises(ValueError):
                load_baseline(dst,"other")


if __name__=="__main__":
    unittest.main()
