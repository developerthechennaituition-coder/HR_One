"""Summarise WFH face verification results from the backend's server logs.

The backend logs one line per face match (no employee or biometric data):

    WFH face verification failed in 2140 ms (10 frames, 5 samples, median 0.412/0.48, worst 0.631/0.60).

and, from 24 Dec 2026, one line per liveness (head-turn) failure. This script
counts them and shows whether face-match failures come from the median limit
(0.48) or from the per-frame limit on the worst frame (0.60, added on
23 Dec 2026), which usually fails on the head-turned frame. It also counts
check-in and check-out HTTP responses from the Uvicorn access log, so the
failures that never reach face matching (location, liveness) are visible too.

Usage (on the server):
    python scripts/check_wfh_face_logs.py /path/to/backend.log [more.log ...]
    journalctl -u hrms-backend --since "2026-12-20" | python scripts/check_wfh_face_logs.py
    docker logs hrms-backend 2>&1 | python scripts/check_wfh_face_logs.py
"""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict

MATCH_LINE = re.compile(
    r"WFH face verification (?P<result>passed|failed) in (?P<ms>\d+) ms "
    r"\((?P<frames>\d+) frames, (?P<samples>\d+) samples, "
    r"median (?P<median>[\d.]+|inf)/(?P<median_limit>[\d.]+), "
    r"worst (?P<worst>[\d.]+|inf)/(?P<worst_limit>[\d.]+)\)"
)
LIVENESS_LINE = re.compile(r"WFH face verification failed at liveness")
ACCESS_LINE = re.compile(r'"POST [^"]*/wfh/(?P<action>check-in|check-out|face/challenge)[^"]*" (?P<status>\d{3})')
DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _float(value: str) -> float:
    return float("inf") if value == "inf" else float(value)


def main(paths: list[str]) -> int:
    streams = [open(path, encoding="utf-8", errors="replace") for path in paths] or [sys.stdin]
    per_day: dict[str, Counter] = defaultdict(Counter)
    failures: list[dict[str, float]] = []
    passes: list[dict[str, float]] = []
    durations: list[int] = []
    access: Counter = Counter()
    liveness = 0

    for stream in streams:
        for line in stream:
            day_match = DATE.search(line)
            day = day_match.group(1) if day_match else "unknown date"
            match = MATCH_LINE.search(line)
            if match:
                row = {key: _float(match.group(key)) for key in ("median", "median_limit", "worst", "worst_limit")}
                durations.append(int(match.group("ms")))
                if match.group("result") == "passed":
                    passes.append(row)
                    per_day[day]["passed"] += 1
                else:
                    failures.append(row)
                    per_day[day]["match failed"] += 1
                continue
            if LIVENESS_LINE.search(line):
                liveness += 1
                per_day[day]["liveness failed"] += 1
                continue
            access_match = ACCESS_LINE.search(line)
            if access_match:
                access[(access_match.group("action"), access_match.group("status"))] += 1

    total = len(passes) + len(failures)
    print("WFH face verification log check")
    print("=" * 40)
    if not total and not liveness and not access:
        print("No WFH face verification lines found. Check the log source (stdout of the backend process).")
        return 1

    print(f"Face matches: {total}  (passed {len(passes)}, failed {len(failures)})")
    print(f"Liveness (head-turn) failures logged: {liveness}  (logged only by builds from 24 Dec 2026)")
    if durations:
        durations.sort()
        print(f"Server verification time: median {durations[len(durations) // 2]} ms, slowest {durations[-1]} ms")

    if failures:
        only_worst = [f for f in failures if f["median"] <= f["median_limit"] and f["worst"] > f["worst_limit"]]
        only_median = [f for f in failures if f["median"] > f["median_limit"] and f["worst"] <= f["worst_limit"]]
        both = [f for f in failures if f["median"] > f["median_limit"] and f["worst"] > f["worst_limit"]]
        near_worst = [f for f in only_worst if f["worst"] <= f["worst_limit"] + 0.05]
        print()
        print("Why face matches failed:")
        print(f"  Median OK, worst frame over its limit : {len(only_worst):4d}"
              f"   <- caused by the per-frame limit (0.60, added 23 Dec)")
        print(f"     of which within 0.05 of the limit  : {len(near_worst):4d}")
        print(f"  Median over its limit, worst OK       : {len(only_median):4d}")
        print(f"  Both over their limits                : {len(both):4d}   <- likely a genuinely poor match or a different person")
        if only_worst and len(only_worst) >= len(failures) / 2:
            print()
            print("  => Most failures are the worst-frame limit. Measuring it on front-facing frames only")
            print("     (or relaxing it) should remove most repeat attempts.")

    if passes:
        tight = [p for p in passes if p["median"] > p["median_limit"] - 0.04]
        print()
        print(f"Passed but within 0.04 of the median limit: {len(tight)} of {len(passes)}"
              " (these employees are close to failing; re-registering may help)")

    if access:
        print()
        print("HTTP responses (from the access log):")
        for (action, status), count in sorted(access.items()):
            print(f"  {action:15s} {status}: {count}")
        print("  (422 = a verification step failed; on check-in/out that includes location, liveness and face match)")

    if per_day:
        print()
        print("Per day:")
        for day in sorted(per_day):
            counts = per_day[day]
            print(f"  {day}: passed {counts['passed']}, match failed {counts['match failed']}, liveness failed {counts['liveness failed']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
