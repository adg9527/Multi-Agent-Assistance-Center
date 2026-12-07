"""Offline paired benchmark. Run from the repository root."""
import hashlib
import json
import math
import platform
import statistics
import time
from dataclasses import replace
from pathlib import Path

from agent_hub.config import load_settings
from agent_hub.events import Event
from agent_hub.judge import HeuristicJudge, apply_policy


def main():
    folder = Path(__file__).parent
    dataset = (folder / "cases.json").read_bytes().replace(b"\r\n", b"\n")
    cases = json.loads(dataset)
    settings = replace(load_settings(), jev_min_confidence=0.7, gitlab_complex_labels=())
    judge = HeuristicJudge(settings)
    records = []
    for case in cases:
        event = Event("gitlab", "issue", case["title"], "", event_id=case["id"])
        times = []
        for _ in range(5):
            start = time.perf_counter_ns()
            verdict = apply_policy(judge.judge(event), settings, event.kind)
            times.append((time.perf_counter_ns() - start) / 1000)
        records.append({**case, "baseline": "claude", "actual": verdict.model, "microseconds": times})
    summary = {}
    for split in ("development", "holdout"):
        group = [r for r in records if r["split"] == split]
        samples = sorted(t for r in group for t in r["microseconds"])
        summary[split] = {
            "cases": len(group), "baseline_correct": sum(r["baseline"] == r["expected"] for r in group),
            "policy_correct": sum(r["actual"] == r["expected"] for r in group),
            "smart_routes": sum(r["actual"] == "claude" for r in group),
            "median_us": statistics.median(samples), "p95_us": samples[math.ceil(.95 * len(samples))-1],
        }
    print(json.dumps({"python": platform.python_version(), "system": platform.system(),
                      "dataset_sha256": hashlib.sha256(dataset).hexdigest(), "repetitions": 5,
                      "summary": summary, "records": records}, indent=2))


if __name__ == "__main__":
    main()
