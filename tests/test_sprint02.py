import io
import time
import unittest
import zipfile
from unittest.mock import patch, Mock
import sniper

class Sprint02Tests(unittest.TestCase):
    def test_jobicy_contract_and_original_url(self):
        row = {"id": 1, "jobType": ["contract"], "url": "https://jobicy.com/jobs/1",
               "jobTitle": "Python script", "jobDescription": "<p>Build a script</p>"}
        with patch.object(sniper, "public_json", return_value={"jobs": [row, dict(row, id=2, jobType=["full-time"])]}):
            jobs = sniper.fetch_jobicy_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["url"], row["url"])

    def test_hn_buyer_only(self):
        responses = [{"submitted": [1]}, {"id":1,"by":"whoishiring","title":"Freelancer? Seeking freelancer?",
                     "time":time.time(),"kids":[2,3]},
                     {"parent":1,"text":"SEEKING WORK Python"},
                     {"parent":1,"text":"SEEKING FREELANCER Python script"}]
        sniper.SOURCE_ERRORS.clear()
        with patch.object(sniper,"public_json",side_effect=responses):
            jobs = sniper.fetch_hn_official_jobs()
        self.assertEqual([j["id"] for j in jobs], ["hn-official-3"])

    def test_backoff(self):
        state = {}
        def blocked():
            sniper.SOURCE_ERRORS.append("HTTP 403")
            return []
        sniper.poll_source("Jobicy", blocked, state)
        fetch = Mock()
        sniper.poll_source("Jobicy", fetch, state)
        fetch.assert_not_called()
        self.assertEqual(sniper.SOURCE_HEALTH["Jobicy"]["status"],"backoff")

    def test_retry_after(self):
        response = Mock(status_code=429, headers={"Retry-After":"7200"})
        with patch.object(sniper.requests,"get",return_value=response):
            self.assertIsNone(sniper.public_json("https://jobicy.com/api/jobs"))
        self.assertGreaterEqual(sniper.SOURCE_RETRY_SECONDS,7200)

    def test_discord_smoke_no_gemini(self):
        with patch.object(sniper,"post_discord",return_value=True) as post, patch.object(sniper.genai,"Client") as ai:
            self.assertTrue(sniper.discord_smoke_test())
            ai.assert_not_called()
            args = post.call_args.args
            self.assertIn("[TEST]",args[1]["content"])
            with zipfile.ZipFile(io.BytesIO(args[2][1])) as z:
                self.assertIn("test.txt",z.namelist())

    def test_source_mode_no_ai_or_discord(self):
        with patch.object(sniper,"RUN_MODE","source_test"), patch.object(sniper,"poll_source",return_value=[]), patch.object(sniper,"load_seen_ids",return_value=[]), patch.object(sniper,"load_source_poll_state",return_value={}), patch.object(sniper,"save_source_poll_state"), patch.object(sniper.genai,"Client") as ai, patch.object(sniper,"post_discord") as post:
            sniper.main()
            ai.assert_not_called()
            post.assert_not_called()

    def test_mocked_pipeline(self):
        job={"id":"fixture","platform":"Jobicy","title":"Python script","description":"Return 42","budget":"Contract","priority_tier":3,"url":"https://jobicy.com/jobs/1"}
        eligible={"id":"fixture","score":10,"eligible":True,"all_inputs_present":True,"one_off_project":True,"deliverable_can_be_created_now":True,"external_dependencies":False,"blockers":[]}
        pack={"proposal":"I can deliver the script.","readme":"Complete synthetic script instructions. Run Python to print the expected integer. No external dependencies are needed.","deliverable_files":[{"filename":"solution.py","content":"print(42)"}],"qa_checks":["Syntax","Review"],"limitations":[]}
        candidates,_=sniper.prefilter_jobs([job],set())
        with patch.object(sniper,"call_gemini_json",side_effect=[([eligible],"flash"),(pack,"flash")]), patch.object(sniper,"post_discord",return_value=True) as post:
            scores=sniper.batch_score_jobs(object(),["flash"],candidates)
            ids,count=sniper.process_candidates(object(),["flash"],candidates,scores,[])
            self.assertEqual((ids,count),(["fixture"],1))
            with zipfile.ZipFile(io.BytesIO(post.call_args.kwargs["attachment"][1])) as z:
                self.assertEqual(z.read("solution.py"),b"print(42)")
