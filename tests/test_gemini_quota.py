import tempfile
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timezone
import sniper

class GeminiQuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for key, value in {"GEMINI_USAGE_FILE": self.tmp.name+"/usage.json",
                           "MODEL_STATE": {}, "VERIFIED_MODELS": set(),
                           "GEMINI_CALLS_TODAY": 0, "GEMINI_CALLS_THIS_RUN": 0,
                           "GEMINI_USAGE_DATE": sniper.quota_date()}.items():
            p = patch.object(sniper,key,value)
            p.start()
            self.addCleanup(p.stop)

    def test_discovery_exact_allowlist_and_capability(self):
        client=Mock()
        client.models.list.return_value=[
            Mock(name="unused"),]
        client.models.list.return_value=[
            type("M",(),{"name":"models/gemini-3.5-flash-lite","supported_actions":["generateContent"]})(),
            type("M",(),{"name":"models/gemini-3.8-flash","supported_actions":["generateContent"]})(),
            type("M",(),{"name":"models/gemini-3.8-flash-image","supported_actions":["generateContent"]})(),
            type("M",(),{"name":"models/gemini-3.6-flash","supported_actions":[],"supported_generation_methods":[]})()]
        self.assertEqual(sniper.discover_models(client),(["gemini-3.5-flash-lite"],["gemini-3.8-flash"]))

    def test_pacific_day(self):
        stamp=datetime(2026,12,8,3,tzinfo=timezone.utc).timestamp()
        self.assertEqual(sniper.quota_date(stamp),"2026-12-07")

    def test_reservation_pacing_and_reload(self):
        import time
        name="gemini-3.5-flash-lite"
        sniper.VERIFIED_MODELS.add(name)
        now=time.time()
        sniper.record_gemini_call(name,now)
        self.assertFalse(sniper.model_available(name,now+1))
        self.assertTrue(sniper.model_available(name,now+7))
        sniper.load_gemini_usage()
        self.assertEqual(sniper.MODEL_STATE[name]["calls"],1)

    def test_quota_error_stops_fallback_and_persists(self):
        names=sniper.LIGHT_PRIORITY
        sniper.VERIFIED_MODELS.update(names)
        client=Mock()
        client.models.generate_content.side_effect=RuntimeError("429 RESOURCE_EXHAUSTED")
        self.assertEqual(sniper.call_gemini_json(client,names,"score","fixture"),(None,None))
        self.assertEqual(client.models.generate_content.call_count,1)
        sniper.load_gemini_usage()
        self.assertIn("until",sniper.MODEL_STATE[names[0]])

    def test_unknown_model_never_called(self):
        client=Mock()
        self.assertEqual(sniper.call_gemini_json(client,["unknown"],"score","fixture"),(None,None))
        client.models.generate_content.assert_not_called()

    def test_pending_roundtrip(self):
        import time
        with patch.object(sniper,"PENDING_FILE",self.tmp.name+"/pending.json"):
            records={"fixture":{"first_seen":time.time()},"expired":{"first_seen":0}}
            sniper.save_pending(records)
            self.assertEqual(list(sniper.load_pending()),["fixture"])

    def test_global_cooldown_blocks_other_models(self):
        import time
        sniper.VERIFIED_MODELS.update(sniper.LIGHT_PRIORITY)
        client=Mock()
        client.models.generate_content.side_effect=RuntimeError("429 RESOURCE_EXHAUSTED")
        sniper.call_gemini_json(client,sniper.LIGHT_PRIORITY,"score","fixture")
        self.assertFalse(sniper.model_available(sniper.LIGHT_PRIORITY[1],time.time()))
        sniper.load_gemini_usage()
        self.assertFalse(sniper.model_available(sniper.LIGHT_PRIORITY[1],time.time()))

    def test_metadata_only_mode_no_generation(self):
        client=Mock()
        with patch.object(sniper,"RUN_MODE","model_check"), patch.object(sniper,"GEMINI_API_KEY","fixture"), patch.object(sniper.genai,"Client",return_value=client), patch.object(sniper,"discover_models",return_value=(["score"],["generate"])):
            sniper.main()
        client.models.generate_content.assert_not_called()

    def test_incomplete_score_stays_retryable(self):
        job={"id":"fixture","platform":"Jobicy","title":"Python script","description":"Return 42","budget":"Contract"}
        with patch.object(sniper,"call_gemini_json",return_value=([{"id":"fixture","score":10}],"fixture")):
            self.assertEqual(sniper.batch_score_jobs(object(),[],[job]),{})
