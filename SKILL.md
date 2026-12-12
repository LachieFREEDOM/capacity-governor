---
name: Capacity Governor
description: >-
  Design or run a zero-AI, time-weighted weekly capacity governor that conserves
  usage early, accelerates background work when under-paced, and pushes up to
  95–98% before reset.
---
# Capacity Governor (Zero-AI Weekly Pool Pacer)

Use this pattern to keep an autonomous agent fleet busy around the clock without wasting inference on polling or letting paid weekly capacity expire unused.

## Architecture

1. **Tiny Quota Feed (AI, 2–3×/day, <0.1% pool cost):**
   A lightweight scheduled routine calls the platform usage tool and writes a single JSON snapshot to a known state file:
   ```json
   {
     "pct_used": 16.7,
     "resets_at": "2026-12-14T10:36:00+11:00",
     "observed_at": "2026-12-12T11:39:00+11:00"
   }
   ```
   Never poll usage with AI every few minutes. Two or three snapshots per day are plenty.

2. **Deterministic Governor Script (Zero AI, runs every 15–30 min via cron/daemon):**
   Compute linear week progress from the reset timestamp:
   - `elapsed_h = 168 - hours_left`
   - `week_elapsed_pct = (elapsed_h / 168) * 100`
   - `slack_pct = week_elapsed_pct - pct_used` (positive = under-utilized, negative = burning ahead of pace)

   Use a **time-aware reserve ceiling** (`95%` when >12h remain; `98%` in the final 12h before reset so paid quota isn't wasted), failing closed to `conserve` only when the feed is missing, malformed, or >30h stale:
   - **`conserve`** (`pct_used >= active_cap` OR `slack_pct < -15` with `hours_left > 12` OR stale/missing feed):
     Background concurrency `0`; route non-critical work to secondary backends; keep reserve for live chat.
   - **`steady`** (`-15 <= slack_pct <= +15`):
     Concurrency `1`; keep background work ticking steadily.
   - **`accelerate`** (`slack_pct > +15` and `pct_used < 90`, OR `hours_left < 36` and `pct_used < 88`):
     Concurrency `3`; pull eligible backlog jobs directly into the runner.
   - **`sprint`** (`hours_left < 24` and `pct_used < active_cap`):
     Concurrency `4` (or `5` in the final 12h); burn down remaining backlog up to the `95%`/`98%` ceiling before auto-braking.

3. **Non-Restrictive Work Queue (`capacity_queue.json`):**
   Any real engineering, research, audit, synthesis, testing, or documentation work belongs in the queue. Only irreversible actions (external sends, destructive deletes, paid spend) stay gated outside auto-dispatch.

4. **Event-Only Bot Wakes (Zero Polling):**
   The daemon submits work directly to the runner without waking chat agents. Chat agents are only woken via webhook when a completed result needs judgment, escalation, or a human decision.

## Verification Checklist
- Missing or stale (>30h) snapshot fails closed to `conserve`.
- `pct_used >= 95%` (>12h left) or `>= 98%` (<=12h left) automatically brakes to `conserve`.
- Early-week spikes (`slack_pct < -15`) automatically throttle before the pool runs dry.
- Late-week surplus automatically ramps up to 4–5 concurrent jobs without human babysitting.
