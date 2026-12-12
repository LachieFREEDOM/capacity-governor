#!/usr/bin/env python3
"""Capacity Governor — zero-AI weekly pool pacer.

Reads a usage snapshot (a few times a day is enough) and computes time-weighted
burn against a 168-hour reset window. Run it every 15–30 minutes from cron.
It does not call a model.

Smart ceiling:
  - 95% while more than 12 hours remain (reserve for interactive work)
  - 98% in the final 12 hours (use the paid pool before reset)

Modes:
  - conserve    at or above the active ceiling, more than 15 points ahead of
                the weekly pace with more than 12 hours left, or a missing,
                malformed, or stale (>30h) feed. Concurrency 0.
  - steady      within +/-15 points of linear weekly pace. Concurrency 1.
  - accelerate  more than 15 points under pace and under 90% used, or under
                36 hours left and under 88% used. Concurrency 3.
  - sprint      under 24 hours left and still below the active ceiling.
                Concurrency 4, or 5 in the final 12 hours.

The work queue is non-restrictive: engineering, research, audit, synthesis,
testing, and documentation. Keep irreversible actions (external sends,
destructive deletes, paid spend) out of auto-dispatch.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import subprocess
import sys

WEEK_HOURS = 168.0
STANDARD_CAP_PCT = 95.0
FINAL_12H_CAP_PCT = 98.0
FRESH_HOURS = 30.0
IN_FLIGHT = ("running", "submitted", "queued")


def _parse_ts(val: str) -> datetime:
    if not isinstance(val, str):
        raise ValueError("timestamp must be a string")
    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timestamp missing timezone")
    return dt


def evaluate(feed: dict | None, now: datetime) -> dict:
    """Pure, deterministic capacity evaluation. Fails closed on missing/stale data."""
    base = {
        "evaluated_at": now.isoformat(),
        "mode": "conserve",
        "pct_used": None,
        "week_elapsed_pct": None,
        "slack_pct": None,
        "hours_left": None,
        "target_cap_pct": STANDARD_CAP_PCT,
        "recommended_concurrency": 0,
        "preferred_backend": "secondary",
        "reason": "missing or invalid usage feed (fail-closed conservative)",
    }
    if not isinstance(feed, dict):
        return base
    try:
        pct = feed["pct_used"]
        if type(pct) not in (int, float) or not 0 <= pct <= 100:
            return base
        resets_at = _parse_ts(feed["resets_at"])
        obs_at = _parse_ts(feed["observed_at"])
    except (KeyError, TypeError, ValueError):
        return base

    age_h = (now - obs_at).total_seconds() / 3600.0
    hours_left = (resets_at - now).total_seconds() / 3600.0
    if not -0.25 <= age_h <= FRESH_HOURS or not 0 < hours_left <= WEEK_HOURS:
        base.update(
            pct_used=pct,
            hours_left=round(hours_left, 2),
            reason=f"stale/out-of-window feed (age={age_h:.1f}h, left={hours_left:.1f}h)",
        )
        return base

    active_cap = FINAL_12H_CAP_PCT if hours_left <= 12.0 else STANDARD_CAP_PCT
    elapsed_h = max(0.0, min(WEEK_HOURS, WEEK_HOURS - hours_left))
    week_pct = round((elapsed_h / WEEK_HOURS) * 100.0, 1)
    slack = round(week_pct - pct, 1)

    base.update(
        pct_used=round(pct, 1),
        week_elapsed_pct=week_pct,
        slack_pct=slack,
        hours_left=round(hours_left, 2),
        target_cap_pct=active_cap,
    )

    if pct >= active_cap:
        base.update(
            mode="conserve",
            recommended_concurrency=0,
            preferred_backend="secondary",
            reason=f"at/above {active_cap:.0f}% reserve ceiling ({pct:.1f}% used, {hours_left:.1f}h left)",
        )
    elif slack < -15.0 and hours_left > 12.0:
        base.update(
            mode="conserve",
            recommended_concurrency=0,
            preferred_backend="secondary",
            reason=f"burning ahead of weekly pace ({pct:.1f}% used vs {week_pct:.1f}% week elapsed)",
        )
    elif hours_left <= 12.0 and pct < active_cap:
        base.update(
            mode="sprint",
            recommended_concurrency=5,
            preferred_backend="default",
            reason=(
                f"final 12h sprint ({hours_left:.1f}h left, "
                f"{active_cap - pct:.1f}% headroom to {active_cap:.0f}% cap)"
            ),
        )
    elif hours_left < 24.0 and pct < active_cap:
        base.update(
            mode="sprint",
            recommended_concurrency=4,
            preferred_backend="default",
            reason=(
                f"<24h to reset ({hours_left:.1f}h) with "
                f"{active_cap - pct:.1f}% headroom to {active_cap:.0f}% cap"
            ),
        )
    elif (slack > 15.0 and pct < 90.0) or (hours_left < 36.0 and pct < 88.0):
        base.update(
            mode="accelerate",
            recommended_concurrency=3,
            preferred_backend="default",
            reason=(
                f"under-utilized by {slack:.1f} pts "
                f"({pct:.1f}% used vs {week_pct:.1f}% week elapsed, {hours_left:.1f}h left)"
            ),
        )
    else:
        base.update(
            mode="steady",
            recommended_concurrency=1,
            preferred_backend="default",
            reason=f"on pace ({pct:.1f}% used vs {week_pct:.1f}% week elapsed)",
        )
    return base


def _load_json(path: str | None) -> dict | None:
    if not path:
        return None
    file = Path(path)
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def in_flight(queue: dict | None) -> int:
    if not isinstance(queue, dict):
        return 0
    items = queue.get("items", [])
    if not isinstance(items, list):
        return 0
    return sum(isinstance(item, dict) and item.get("status") in IN_FLIGHT for item in items)


def dispatch_from_queue(
    plan: dict,
    queue: dict,
    runner_cmd: str | None,
    dry_run: bool = False,
) -> list[dict]:
    """Launch pending items up to the mode's concurrency. No shell interpolation."""
    if plan["mode"] not in ("accelerate", "sprint", "steady"):
        return []
    items = queue.get("items", [])
    if not isinstance(items, list):
        return []
    slots = max(0, int(plan["recommended_concurrency"]) - in_flight(queue))
    launched: list[dict] = []
    changed = False
    for item in items:
        if slots <= 0:
            break
        if not isinstance(item, dict) or item.get("status") != "pending":
            continue
        if "label" not in item or "prompt" not in item:
            continue
        backend = item.get("backend", "default")
        if dry_run or not runner_cmd:
            launched.append({"label": item["label"], "dry_run": True, "backend": backend})
            slots -= 1
            continue
        payload = {
            "label": item["label"],
            "prompt": item["prompt"],
            "kind": item.get("kind", "task"),
            "backend": backend,
            "from": item.get("from", "operator"),
        }
        try:
            argv = shlex.split(runner_cmd)
        except ValueError:
            break
        if not argv:
            break
        result = subprocess.run(
            argv,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            job_id = lines[-1] if lines else "ok"
            item["status"] = "submitted"
            item["job_id"] = job_id
            item["submitted_at"] = datetime.now(timezone.utc).isoformat()
            launched.append({"label": item["label"], "job_id": job_id, "backend": backend})
            slots -= 1
            changed = True
    queue["_changed"] = changed
    return launched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capacity governor (zero-AI weekly pool pacer)")
    parser.add_argument("--feed", help="Usage snapshot JSON: pct_used, resets_at, observed_at")
    parser.add_argument("--queue", help="Work queue JSON with an items list")
    parser.add_argument(
        "--runner-cmd",
        help="Command that reads one job as JSON on stdin. Executed without a shell.",
    )
    parser.add_argument("--state", help="Write the evaluation JSON to this path")
    parser.add_argument("--status", action="store_true", help="Print the evaluation JSON")
    parser.add_argument("--dispatch", action="store_true", help="Submit eligible queued jobs")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what --dispatch would submit without running the runner",
    )
    args = parser.parse_args(argv)

    if args.dispatch and not args.queue:
        print("capacity_governor: --dispatch requires --queue", file=sys.stderr)
        return 2
    if args.dispatch and not args.dry_run and not args.runner_cmd:
        print("capacity_governor: --dispatch requires --runner-cmd (or pass --dry-run)", file=sys.stderr)
        return 2

    feed = _load_json(args.feed)
    now = datetime.now(timezone.utc)
    plan = evaluate(feed, now)
    queue = _load_json(args.queue) if args.queue else None
    if args.queue and queue is None:
        queue = {"items": []}
    plan["in_flight"] = in_flight(queue)

    if (args.dispatch or args.dry_run) and queue is not None:
        plan["dispatched"] = dispatch_from_queue(
            plan,
            queue,
            args.runner_cmd,
            dry_run=args.dry_run or not args.dispatch,
        )
        if queue.pop("_changed", False) and args.queue and not args.dry_run:
            Path(args.queue).write_text(json.dumps(queue, indent=2) + "\n")

    if args.state and not args.dry_run:
        Path(args.state).write_text(json.dumps(plan, indent=2) + "\n")
    print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
