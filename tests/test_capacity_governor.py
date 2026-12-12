import unittest
from unittest.mock import patch
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import capacity_governor as cg


class TestCapacityGovernor(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 12, 0, 50, tzinfo=timezone.utc)

    def snapshot(self, used=50, left=84, age=0):
        return {
            "pct_used": used,
            "resets_at": (self.now + timedelta(hours=left)).isoformat(),
            "observed_at": (self.now - timedelta(hours=age)).isoformat(),
        }

    def test_steady_at_midpoint(self):
        plan = cg.evaluate(self.snapshot(), self.now)
        self.assertEqual((plan["mode"], plan["recommended_concurrency"]), ("steady", 1))

    def test_invalid_feeds_conserve(self):
        for feed in (self.snapshot(age=31), self.snapshot(left=0), self.snapshot(left=169),
                     self.snapshot(True), self.snapshot(float("nan")), self.snapshot(-1),
                     dict(self.snapshot(), observed_at=None), dict(self.snapshot(), resets_at=5)):
            with self.subTest(feed=feed):
                plan = cg.evaluate(feed, self.now)
                self.assertEqual(plan["recommended_concurrency"], 0)
                json.dumps(plan, allow_nan=False)

    def test_exact_ceiling_transition(self):
        for left, mode in [(12.01, "conserve"), (12, "sprint")]:
            self.assertEqual(cg.evaluate(self.snapshot(95, left), self.now)["mode"], mode)

    @patch("capacity_governor.subprocess.run")
    def test_dispatch_counts_active_jobs_and_records_submission(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "accepted\njob-42\n")
        plan = cg.evaluate(self.snapshot(10), self.now)
        job = {"label": "example", "prompt": "review", "status": "pending"}
        queue = {"items": [{"status": "running"}, {"status": "submitted"}, job, job.copy()]}
        preview = cg.dispatch_from_queue(plan, queue, "worker --submit", dry_run=True)
        self.assertEqual(len(preview), 1)
        run.assert_not_called()
        self.assertEqual(job["status"], "pending")
        cg.dispatch_from_queue(plan, queue, "worker --submit")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["worker", "--submit"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["prompt"], "review")
        self.assertEqual((job["status"], job["job_id"]), ("submitted", "job-42"))
        self.assertEqual(queue["items"][-1]["status"], "pending")

    def test_missing_feed_fails_closed(self):
        res = cg.evaluate(None, self.now)
        self.assertEqual(res["mode"], "conserve")
        self.assertEqual(res["recommended_concurrency"], 0)

    def test_underutilized_mid_weekend_accelerates(self):
        feed = {
            "pct_used": 16.7,
            "resets_at": (self.now + timedelta(hours=46.7)).isoformat(),
            "observed_at": (self.now - timedelta(minutes=5)).isoformat(),
        }
        res = cg.evaluate(feed, self.now)
        self.assertEqual(res["mode"], "accelerate")
        self.assertEqual(res["target_cap_pct"], 95.0)
        self.assertEqual(res["recommended_concurrency"], 3)

    def test_last_24h_sprints_up_to_95(self):
        feed = {
            "pct_used": 91.0,
            "resets_at": (self.now + timedelta(hours=18)).isoformat(),
            "observed_at": self.now.isoformat(),
        }
        res = cg.evaluate(feed, self.now)
        self.assertEqual(res["mode"], "sprint")
        self.assertEqual(res["recommended_concurrency"], 4)

    def test_final_12h_sprints_up_to_98(self):
        feed = {
            "pct_used": 96.0,
            "resets_at": (self.now + timedelta(hours=6)).isoformat(),
            "observed_at": self.now.isoformat(),
        }
        res = cg.evaluate(feed, self.now)
        self.assertEqual(res["mode"], "sprint")
        self.assertEqual(res["target_cap_pct"], 98.0)
        self.assertEqual(res["recommended_concurrency"], 5)

    def test_98_in_final_12h_conserves(self):
        feed = {
            "pct_used": 98.0,
            "resets_at": (self.now + timedelta(hours=4)).isoformat(),
            "observed_at": self.now.isoformat(),
        }
        res = cg.evaluate(feed, self.now)
        self.assertEqual(res["mode"], "conserve")
        self.assertEqual(res["recommended_concurrency"], 0)

    def test_95_with_more_than_12h_left_conserves(self):
        feed = {
            "pct_used": 95.0,
            "resets_at": (self.now + timedelta(hours=20)).isoformat(),
            "observed_at": self.now.isoformat(),
        }
        res = cg.evaluate(feed, self.now)
        self.assertEqual(res["mode"], "conserve")

    def test_burning_too_fast_early_week_conserves(self):
        feed = {
            "pct_used": 45.0,
            "resets_at": (self.now + timedelta(hours=144)).isoformat(),
            "observed_at": self.now.isoformat(),
        }
        res = cg.evaluate(feed, self.now)
        self.assertEqual(res["mode"], "conserve")


if __name__ == "__main__":
    unittest.main()
