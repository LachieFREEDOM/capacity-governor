# capacity-governor

Pace background jobs against a weekly quota. The governor reads a usage snapshot, compares consumption with time elapsed, and recommends **0 to 5 concurrent jobs**. Run it from cron every 15–30 minutes. It makes no model calls or network requests itself.

Built for my Grok Bot agent fleet, where I run it (author-reported; the fleet is private and not in this repo). Author: **LachieFREEDOM** · [cyberfreedom.org](https://cyberfreedom.org) · License: MIT

Python 3.9+ · Standard library only · [MIT](LICENSE)


![Capacity Governor — pace weekly AI quota smoothly across the cycle](docs/images/capacity-governor-hero.jpg)

## Visual Walkthrough

| Polling without burn | Pacing modes | Closed-loop governor |
|---|---|---|
| ![Zero-AI polling loop](docs/images/capacity-governor-polling.jpg) | ![Conservative, steady, and harvest modes](docs/images/capacity-governor-modes.jpg) | ![End-to-end capacity governor loop](docs/images/capacity-governor-loop.jpg) |

*Part of the CyberFreedom agent-ops stack alongside [switchboard](https://github.com/LachieFREEDOM/switchboard), [contracts](https://github.com/LachieFREEDOM/contracts), [pulse](https://github.com/LachieFREEDOM/pulse), [sprint](https://github.com/LachieFREEDOM/sprint), and [skills](https://github.com/LachieFREEDOM/skills).*

## Quickstart

Try a pool with 48 hours left and 40% used. This example creates a fresh snapshot each time you run it.

```sh
git clone https://github.com/LachieFREEDOM/capacity-governor
cd capacity-governor
python3 - <<'PY' > usage.json
from datetime import datetime, timedelta, timezone
import json

now = datetime.now(timezone.utc)
print(json.dumps({
    "pct_used": 40,
    "observed_at": now.isoformat(),
    "resets_at": (now + timedelta(hours=48)).isoformat()
}))
PY
echo '{"items":[{"label":"docs","prompt":"Review the quickstart","status":"pending"}]}' > queue.json

python3 capacity_governor.py --feed usage.json --status
python3 capacity_governor.py --feed usage.json --queue queue.json --dry-run
```

Expect `accelerate` with three slots. The preview lists the one pending job and leaves the queue unchanged.

## How it works

```mermaid
flowchart TD
  feed["Usage snapshot"] --> gov["capacity_governor.py"]
  queue["Queue and active jobs"] --> gov
  gov --> plan{"Check freshness, ceiling and pace"}
  plan --> stop["Conserve · 0"]
  plan --> steady["Steady · 1"]
  plan --> fast["Accelerate · 3"]
  plan --> sprint["Sprint · 4 or 5"]
  steady --> runner["Submit up to available slots"]
  fast --> runner
  sprint --> runner
  classDef base fill:#f1f5f9,stroke:#475569,color:#0f172a
  classDef action fill:#dcfce7,stroke:#15803d,color:#14532d
  classDef pause fill:#fff7ed,stroke:#c2410c,color:#7c2d12
  class feed,queue,gov,plan,steady,fast,sprint base
  class runner action
  class stop pause
  linkStyle default stroke:#475569
```

Slack is the percentage of the 168-hour week elapsed minus the percentage of quota used. At 50% elapsed and 30% used, you have 20 points of slack.

The first matching rule wins. The ceiling rises from **95% to 98%** at exactly 12 hours remaining.

| Mode | Rule | Concurrent jobs | Ceiling |
| --- | --- | ---: | --- |
| `conserve` | Invalid feed, usage at or above the ceiling, or slack below −15 points with more than 12 hours left | 0 | 95% or 98% |
| `sprint` | Less than 24 hours left | 4, rising to 5 in the final 12 hours | 95% → 98% |
| `accelerate` | Slack above 15 points and usage below 90%, or less than 36 hours left and usage below 88% | 3 | 95% |
| `steady` | All other valid snapshots | 1 | 95% |

Refresh the feed two or three times daily, more often near a ceiling. Use timezone-aware timestamps. Missing or malformed data, snapshots older than 30 hours and expired reset windows stop new submissions. The ceiling applies to the latest snapshot. Running jobs and usage between snapshots can take you past it.

## Connect a runner

Replace `worker.py` with your own submission program. Run a single dispatcher per queue.

```sh
python3 capacity_governor.py --feed usage.json --queue queue.json \
  --runner-cmd "python3 worker.py" --state governor.json --dispatch
```

The governor splits the command with `shlex` and runs it without a shell. Each invocation receives one JSON object on stdin with `label`, `prompt`, `kind`, `backend` and `from`. Exit zero to mark the item `submitted`. The last nonempty stdout line becomes its `job_id`. A nonzero exit leaves it pending.

Have your integration update completed jobs to `done`. Items marked `queued`, `submitted` or `running` occupy slots. Keep actions requiring approval outside the automatic queue.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

See [SKILL.md](SKILL.md) for the scheduling pattern. Released under the [MIT License](LICENSE) © 2026 LachieFREEDOM.
