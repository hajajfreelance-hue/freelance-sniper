import io
import unittest
import zipfile
from unittest.mock import patch

import sniper


class StrictEligibilityTests(unittest.TestCase):
    def test_score_is_eligible_only_when_every_strict_flag_is_true(self):
        parsed = [{
            "id": "job-1",
            "score": 10,
            "eligible": True,
            "all_inputs_present": True,
            "one_off_project": True,
            "deliverable_can_be_created_now": True,
            "external_dependencies": False,
            "blockers": [],
            "language": "en",
            "reason": "Self-contained task",
        }]
        with patch.object(sniper, "call_gemini_json", return_value=(parsed, "flash")):
            result = sniper.batch_score_jobs(object(), ["flash"], [{
                "id": "job-1", "platform": "Mostaql", "title": "Python script",
                "budget": "50", "description": "Complete script requirements"
            }])
        self.assertTrue(result["job-1"]["eligible"])
        self.assertEqual(result["job-1"]["score"], 10)

    def test_missing_client_inputs_makes_task_ineligible(self):
        parsed = [{
            "id": "job-2", "score": 10, "eligible": True,
            "all_inputs_present": False, "one_off_project": True,
            "deliverable_can_be_created_now": True, "external_dependencies": False,
            "blockers": ["Client workbook missing"], "language": "en",
            "reason": "Missing input file",
        }]
        with patch.object(sniper, "call_gemini_json", return_value=(parsed, "flash")):
            result = sniper.batch_score_jobs(object(), ["flash"], [{
                "id": "job-2", "platform": "Mostaql", "title": "Excel automation",
                "budget": "50", "description": "Need workbook from client"
            }])
        self.assertFalse(result["job-2"]["eligible"])
        self.assertLess(result["job-2"]["score"], 10)


class DeliverablePackageTests(unittest.TestCase):
    def test_builds_zip_with_complete_files_and_readme(self):
        data, error = sniper.build_deliverable_zip(
            [{"filename": "solution.py", "content": "def main():\n    return 42\n"}],
            "# Client Delivery\n\nThis package contains a complete Python solution. " * 2,
            ["Python syntax parsed successfully", "File content and extension checked"],
        )
        self.assertIsNone(error)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertIn("solution.py", archive.namelist())
            self.assertIn("README.md", archive.namelist())
            self.assertIn("QUALITY_CHECKS.md", archive.namelist())

    def test_rejects_python_syntax_errors(self):
        data, error = sniper.build_deliverable_zip(
            [{"filename": "solution.py", "content": "def broken(:\n pass"}],
            "# Complete README\n\n" + ("Details " * 20),
            ["Static check", "Syntax check"],
        )
        self.assertIsNone(data)
        self.assertIn("syntax error", error.lower())

    def test_rejects_placeholders(self):
        data, error = sniper.build_deliverable_zip(
            [{"filename": "solution.py", "content": "API_KEY = 'YOUR_API_KEY'\n"}],
            "# Complete README\n\n" + ("Details " * 20),
            ["Static check", "Review"],
        )
        self.assertIsNone(data)
        self.assertIn("placeholder", error.lower())

    def test_rejects_path_traversal(self):
        data, error = sniper.build_deliverable_zip(
            [{"filename": "../solution.py", "content": "print('ok')"}],
            "# Complete README\n\n" + ("Details " * 20),
            ["Static check", "Review"],
        )
        self.assertIsNone(data)
        self.assertIn("unsafe", error.lower())


class ProcessCandidatesTests(unittest.TestCase):
    def setUp(self):
        self.job = {
            "id": "job-1", "priority_tier": 1, "platform": "Mostaql",
            "title": "Python automation", "url": "https://example.com/job",
            "budget": "50", "description": "A fully specified one-off script"
        }
        self.score = {
            "score": 10, "eligible": True, "language": "en",
            "reason": "All inputs included", "model": "flash",
            "all_inputs_present": True, "one_off_project": True,
            "deliverable_can_be_created_now": True, "external_dependencies": False,
            "blockers": [],
        }
        self.pack = {
            "proposal": "I can deliver the complete requested script.",
            "deliverable_files": [{"filename": "solution.py", "content": "print('ok')"}],
            "deliverable_zip": b"zip-content",
            "deliverable_filename": "deliverable-job-1.zip",
            "qa_checks": ["Syntax checked", "Package checked"],
            "estimated_delivery": "1 hour", "model": "flash",
        }

    @patch.object(sniper, "has_time_budget", return_value=True)
    @patch.object(sniper, "generate_complete_package", return_value=None)
    def test_failed_package_is_not_marked_seen(self, *_):
        completed, sent = sniper.process_candidates(
            object(), ["flash"], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, [])
        self.assertEqual(sent, 0)

    @patch.object(sniper, "has_time_budget", return_value=True)
    @patch.object(sniper, "generate_complete_package")
    @patch.object(sniper, "send_discord_alert", return_value=False)
    def test_failed_attachment_delivery_is_not_marked_seen(self, send, generate, *_):
        generate.return_value = self.pack
        completed, sent = sniper.process_candidates(
            object(), ["flash"], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, [])
        self.assertEqual(sent, 0)

    @patch.object(sniper, "has_time_budget", return_value=True)
    @patch.object(sniper, "generate_complete_package")
    @patch.object(sniper, "send_discord_alert", return_value=True)
    def test_successful_complete_package_is_marked_seen(self, send, generate, *_):
        generate.return_value = self.pack
        completed, sent = sniper.process_candidates(
            object(), ["flash"], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, ["job-1"])
        self.assertEqual(sent, 1)

    @patch.object(sniper, "has_time_budget", return_value=True)
    def test_ineligible_job_is_rejected_without_package_generation(self, *_):
        rejected = dict(self.score, score=8, eligible=False)
        with patch.object(sniper, "generate_complete_package") as generate:
            completed, sent = sniper.process_candidates(
                object(), ["flash"], [self.job], {"job-1": rejected}, []
            )
        self.assertEqual(completed, ["job-1"])
        self.assertEqual(sent, 0)
        generate.assert_not_called()

    @patch.object(sniper, "has_time_budget", return_value=True)
    def test_missing_score_is_kept_for_retry(self, *_):
        completed, sent = sniper.process_candidates(
            object(), ["flash"], [self.job], {}, []
        )
        self.assertEqual(completed, [])
        self.assertEqual(sent, 0)

    @patch.object(sniper, "MAX_ALERTS_PER_RUN", 0)
    @patch.object(sniper, "has_time_budget", return_value=True)
    def test_alert_limit_keeps_unprocessed_candidate_retryable(self, *_):
        completed, sent = sniper.process_candidates(
            object(), ["flash"], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, [])
        self.assertEqual(sent, 0)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.job = {"id": "remote-1", "platform": "RemoteOK", "priority_tier": 3,
                    "title": "Python data automation", "url": "https://example.com",
                    "description": "Build a Python data cleanup script", "budget": "Contract"}

    @patch.object(sniper, "TEST_MODE", False)
    def test_contract_metadata_reaches_gemini(self):
        candidates, rejected = sniper.prefilter_jobs([self.job], set())
        self.assertEqual([j["id"] for j in candidates], ["remote-1"])
        self.assertEqual(rejected, [])

    @patch.object(sniper, "TEST_MODE", False)
    def test_permanent_and_part_time_roles_rejected(self):
        for title in ("Permanent full-time Python role", "Part-time Python role"):
            candidates, rejected = sniper.prefilter_jobs([dict(self.job, title=title)], set())
            self.assertEqual(candidates, [])
            self.assertEqual(rejected, ["remote-1"])

    @patch.object(sniper, "TEST_MODE", False)
    def test_counts_reconcile_and_duplicates_not_scored(self):
        diagnostics = {}
        jobs = [self.job, self.job, dict(self.job, id="old"),
                dict(self.job, id="wrong", budget="Unknown")]
        candidates, rejected = sniper.prefilter_jobs(jobs, {"old"}, diagnostics)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(rejected, ["wrong"])
        self.assertEqual(diagnostics["seen"], 1)
        self.assertEqual(diagnostics["duplicate_in_run"], 1)
        self.assertEqual(diagnostics["raw"], sum(v for k,v in diagnostics.items() if k != "raw"))

    @patch.object(sniper, "TEST_MODE", False)
    def test_source_health_distinguishes_empty_and_degraded(self):
        state = {}
        def degraded():
            sniper.SOURCE_ERRORS.append("HTTP 429")
            return []
        sniper.poll_source("Reddit", degraded, state)
        self.assertEqual(sniper.SOURCE_HEALTH["Reddit"]["status"], "degraded")
        sniper.poll_source("RemoteOK", lambda: [], state)
        self.assertEqual(sniper.SOURCE_HEALTH["RemoteOK"]["status"], "empty")
        sniper.poll_source("RemoteOK", lambda: [], state)
        self.assertEqual(sniper.SOURCE_HEALTH["RemoteOK"]["status"], "skipped_interval")

    def test_reserved_zip_name_rejected(self):
        data, error = sniper.build_deliverable_zip(
            [{"filename": "README.md", "content": "duplicate"}], "Details " * 20, ["a", "b"])
        self.assertIsNone(data)
        self.assertIn("Reserved", error)


if __name__ == "__main__":
    unittest.main()
