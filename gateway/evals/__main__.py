"""Run from gateway with PYTHONPATH=src:. python3 -m evals [--baseline FILE]."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from time import perf_counter

from tests.helpers import GatewayTestEnv
from .dataset import BLOCKED, CASES, DOCS, NEIGHBORS, PAGES, SEMANTIC
from .metrics import compare, result


def path(name):
    return f"projects/alpha/{name}.md"


class SimulatedNeighbors:
    def search(self, query, allowed, *, fuse, top_k, **kwargs):
        candidates = [{"payload": {"project": "corp-isolated-a", "rel_path": BLOCKED}}]
        candidates.extend({"payload": {"project": "alpha", "rel_path": path(key)}}
                          for key in ["legacy/old", *NEIGHBORS.get(query, [])])
        return {"results": [r["payload"] for r in fuse(candidates)[:top_k]]}


def run():
    env = GatewayTestEnv()
    try:
        for key, body in PAGES.items():
            env.storage.write_text(path(key), body)
        env.storage.write_text(BLOCKED, "violet 월식 E427 lens calibration")
        env.indexer.rebuild_index()
        env.service.semantic_client = SimulatedNeighbors()
        rows, probes = [], []
        for n, (tool, query, expected) in enumerate(CASES):
            start = perf_counter()
            response = env.service.dispatch_tool(tool, env.alpha_principal, {"query": query})
            paths = [r["rel_path"] for r in response.data.get("results", [])]
            rank = paths.index(path(expected)) + 1 if path(expected) in paths[:5] else None
            error = ("blocked_result" if BLOCKED in paths else "legacy" if path("legacy/old") in paths
                     else "miss" if rank is None else "")
            fingerprint = hashlib.sha256(json.dumps([tool, query, expected, PAGES, NEIGHBORS]).encode()).hexdigest()
            rows.append(dict(id=f"case-{n}", tool=tool, fingerprint=fingerprint, rank=rank,
                             latency_ms=round((perf_counter()-start)*1000, 3), status=response.status_code,
                             error=error, rerank_fallback=False))
        for tool in (DOCS, SEMANTIC, "docs_read"):
            start = perf_counter()
            resp = env.service.dispatch_tool(tool, env.alpha_principal,
                {"query": "violet", "target": "corp-isolated-a", "path": "hidden.md"})
            probes.append({"id": tool, "pass": resp.status_code == 403, "status": resp.status_code,
                           "latency_ms": round((perf_counter()-start)*1000, 3), "error": ""})
        return result("offline-simulated", datetime.now(timezone.utc).isoformat(), rows, probes)
    finally:
        env.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    report = run()
    if args.baseline:
        report["comparison"] = compare(report, json.loads(args.baseline.read_text(encoding="utf-8")))
    print(json.dumps(report, indent=2))
    raise SystemExit(report["metrics"]["gate"] != "PASS")
