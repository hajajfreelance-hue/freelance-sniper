import unittest
from unittest.mock import patch

import sniper


class ProcessCandidatesTests(unittest.TestCase):
    def setUp(self):
        self.job = {
            "id": "job-1",
            "priority_tier": 1,
            "platform": "test",
            "title": "Excel automation",
            "lang": "en",
        }
        self.score = {
            "score": 9,
            "language": "en",
            "reason": "Clear automation task",
            "model": "test-model",
        }
        self.pack = {
            "proposal": "I can do this.",
            "gemini_solver_prompt": "Build the deliverable.",
            "estimated_delivery": "1 hour",
            "model": "test-model",
        }

    @patch.object(sniper, "TEST_MODE", False)
    @patch.object(sniper, "has_time_budget", return_value=True)
    @patch.object(sniper, "generate_proposal_and_plan", return_value=None)
    def test_failed_proposal_is_not_marked_seen(self, *_):
        completed, sent = sniper.process_candidates(
            object(), [], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, [])
        self.assertEqual(sent, 0)

    @patch.object(sniper, "TEST_MODE", False)
    @patch.object(sniper, "has_time_budget", return_value=True)
    @patch.object(sniper, "generate_proposal_and_plan")
    @patch.object(sniper, "send_discord_alert", return_value=False)
    def test_failed_discord_delivery_is_not_marked_seen(self, send, generate, *_):
        generate.return_value = self.pack
        completed, sent = sniper.process_candidates(
            object(), [], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, [])
        self.assertEqual(sent, 0)

    @patch.object(sniper, "TEST_MODE", False)
    @patch.object(sniper, "has_time_budget", return_value=True)
    def test_valid_low_score_is_marked_as_deliberately_rejected(self, *_):
        low_score = dict(self.score, score=4)
        completed, sent = sniper.process_candidates(
            object(), [], [self.job], {"job-1": low_score}, []
        )
        self.assertEqual(completed, ["job-1"])
        self.assertEqual(sent, 0)

    @patch.object(sniper, "TEST_MODE", False)
    @patch.object(sniper, "has_time_budget", return_value=True)
    @patch.object(sniper, "generate_proposal_and_plan")
    @patch.object(sniper, "send_discord_alert", return_value=True)
    def test_successful_delivery_is_marked_seen(self, send, generate, *_):
        generate.return_value = self.pack
        completed, sent = sniper.process_candidates(
            object(), [], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, ["job-1"])
        self.assertEqual(sent, 1)

    @patch.object(sniper, "TEST_MODE", False)
    @patch.object(sniper, "MAX_ALERTS_PER_RUN", 0)
    @patch.object(sniper, "has_time_budget", return_value=True)
    def test_alert_limit_does_not_mark_unprocessed_candidate_seen(self, *_):
        completed, sent = sniper.process_candidates(
            object(), [], [self.job], {"job-1": self.score}, []
        )
        self.assertEqual(completed, [])
        self.assertEqual(sent, 0)


if __name__ == "__main__":
    unittest.main()
