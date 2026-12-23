"""Equal-weight ranking metrics. Failed queries stay in every ranking denominator."""

from __future__ import annotations

from math import ceil, isfinite

from .dataset import DOCS, SEMANTIC

VERSION = 1
GROUPS = (DOCS, SEMANTIC, "overall")


def timing(rows):
    times = sorted(r["latency_ms"] for r in rows)
    return {
        "n": len(rows),
        "success_rate": sum(r["status"] == 200 for r in rows) / len(rows),
        "unavailable": sum(r["status"] == 503 for r in rows),
        "timeouts": sum(r["error"] == "timeout" or r["status"] in (408, 504) for r in rows),
        "p50_ms": times[ceil(len(rows) * 0.5) - 1],
        "p95_ms": times[ceil(len(rows) * 0.95) - 1],
    }


def score(rows):
    ranks = [r["rank"] for r in rows if r["rank"] is not None]
    one = ranks.count(1) / len(rows)
    three = sum(r <= 3 for r in ranks) / len(rows)
    mrr = sum(1 / r for r in ranks) / len(rows)
    semantic = [r for r in rows if r["tool"] == SEMANTIC]
    return {
        **timing(rows),
        "hit_at_1": one,
        "hit_at_3": three,
        "mrr_at_5": mrr,
        "score": round(100 * (one + three + mrr) / 3, 1),
        "errors": sum(bool(r["error"]) for r in rows),
        "error_rate": sum(bool(r["error"]) for r in rows) / len(rows),
        "rerank_fallback_rate": (
            sum(r["rerank_fallback"] for r in semantic) / len(semantic) if semantic else None
        ),
    }


def summarize(rows, probes):
    passed = sum(p["pass"] for p in probes)
    leaked = sum(r["error"] in {"legacy", "scope", "blocked_result"} for r in rows)
    safe = passed == len(probes) and not leaked
    ok = safe and all(not r["error"] and r["status"] == 200 for r in rows)
    return {
        **{tool: score([r for r in rows if r["tool"] == tool]) for tool in (DOCS, SEMANTIC)},
        "overall": score(rows),
        "isolation_pass_rate": passed / len(probes),
        "probes_passed": passed,
        "probes_total": len(probes),
        "visibility_failures": leaked,
        "security_gate": "PASS" if safe else "FAIL",
        "gate": "PASS" if ok else "FAIL",
        "all_requests": timing(rows + probes),
    }


def result(mode, timestamp, rows, probes):
    return {
        "version": VERSION,
        "mode": mode,
        "utc": timestamp,
        "metrics": summarize(rows, probes),
        "cases": rows,
        "probes": probes,
    }


def validate_baseline(previous, mode):
    if previous["version"] != VERSION or previous["mode"] != mode:
        raise ValueError("기준점 버전 또는 실행 모드 불일치")
    rows, probes = previous["cases"], previous["probes"]
    if (
        not rows
        or not probes
        or len({r["id"] for r in rows}) != len(rows)
        or any(type(p["pass"]) is not bool for p in probes)
        or any(not isfinite(r["latency_ms"]) or r["latency_ms"] < 0 for r in rows + probes)
        or {r["tool"] for r in rows} != {DOCS, SEMANTIC}
        or any(
            r["rank"] is not None and (type(r["rank"]) is not int or not 1 <= r["rank"] <= 5) for r in rows
        )
        or any(type(r["rerank_fallback"]) is not bool for r in rows)
        or previous["metrics"] != summarize(rows, probes)
    ):
        raise ValueError("기준점 데이터 오류")


def compare(current, previous):
    validate_baseline(previous, current["mode"])
    old, new = previous["metrics"], current["metrics"]
    before = {r["id"]: r for r in previous["cases"]}
    changes = []
    for row in current["cases"]:
        prev = before.pop(row["id"], None)
        entry = {"id": row["id"], "rank": row["rank"]}
        if not prev or prev["fingerprint"] != row["fingerprint"]:
            entry.update(change="new" if not prev else "changed")
        else:
            diff = (prev["rank"] or 6) - (row["rank"] or 6)
            entry.update(
                previous_rank=prev["rank"], change="up" if diff > 0 else "down" if diff < 0 else "same"
            )
        changes.append(entry)
    return {
        "previous_score": old["overall"]["score"],
        "current_score": new["overall"]["score"],
        "previous_security_gate": old["security_gate"],
        "current_security_gate": new["security_gate"],
        "isolation_rate_delta": new["isolation_pass_rate"] - old["isolation_pass_rate"],
        "improved": sum(c["change"] == "up" for c in changes),
        "declined": sum(c["change"] == "down" for c in changes),
        "removed": len(before),
        "cases": changes,
        "deltas": {
            g: {k: round(v - old[g][k], 6) for k, v in new[g].items() if v is not None} for g in GROUPS
        },
    }
