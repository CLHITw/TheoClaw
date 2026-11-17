"""Old (plain Python) vs new (LangGraph) sermon engine on the same prompts, deterministic graders only.

    python -m experiments.langgraph_sermon.compare --model deepseek-flash [--only 0] [--cap 0.9]

Records go to runs/langgraph-compare/<stamp>/records.jsonl (git-ignored); the summary table is
printed and written next to them as summary.json. No model is used as a judge: the graders are
the project's own deterministic ones (scripture quoted word for word, no internal words, 繁體),
plus the pipeline's own check counts (未能核實 = unsupported claims, unknown brief points,
scripture markers that could not be filled), cost, latency and retries.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from theoclaw.agent import sermon as old
from theoclaw.evals.grading import load_graders
from theoclaw.evals.tasks import Task

from . import engine as new

ROOT = Path(__file__).resolve().parents[2]
KB = "methodist.en.deepseek-flash"

PROMPTS = [
    {"passage": "路加福音 15:11-32", "theme": "父親的愛", "audience": "主日崇拜"},
    {"passage": "羅馬書 5:1-11", "theme": "因信稱義與神的愛", "audience": "主日崇拜"},
    {"passage": "約翰福音 3:1-16", "theme": "重生", "audience": "青年團契"},
    {"passage": "以弗所書 2:1-10", "theme": "恩典與行為", "audience": "主日崇拜", "length": "約二十分鐘"},
    {"passage": "詩篇 23", "theme": "耶和華是我的牧者", "audience": "長者團契"},
]


def grade(rec: dict) -> dict:
    g = load_graders()
    task = Task(id="sermon", prompt="", graders=[])
    cs = rec.get("check_summary") or {}
    out = {name: g[name](task, rec).passed for name in ("no_misquotes", "no_internal_words", "example_traditional_only")}
    out.update(unverified=cs.get("unsupported"), partial=cs.get("partial"), claims=cs.get("claims"),
               unknown_points=len(cs.get("unknown_points") or []), failed_scripture=len(cs.get("failed_scripture") or []),
               chars=len(rec.get("final_text") or ""), cost_usd=round(rec.get("cost_usd") or 0.0, 4),
               latency_s=round(rec.get("latency_s") or 0.0, 1), retries=rec.get("retries", 1 if rec.get("revised") else 0),
               outcome=rec.get("outcome"))
    return out


def one(engine: str, i: int, p: dict, model: str, kb: str | None) -> dict:
    fn = new.prepare if engine == "langgraph" else old.prepare
    t0 = time.perf_counter()
    try:
        rec = fn(p["passage"], theme=p.get("theme", ""), audience=p.get("audience", ""), length=p.get("length", ""),
                 model=model, kb=kb)
    except Exception as e:  # keep going; the failure is a result too
        return {"engine": engine, "prompt": i, "error": f"{type(e).__name__}: {e}", "latency_s": time.perf_counter() - t0}
    return {"engine": engine, "prompt": i, "grades": grade(rec), "record": rec}


def summarize(rows: list[dict]) -> dict:
    out = {}
    for eng in ("plain", "langgraph"):
        gs = [r["grades"] for r in rows if r["engine"] == eng and "grades" in r]
        if not gs:
            continue
        mean = lambda k: round(statistics.mean(x[k] or 0 for x in gs), 3)  # noqa: E731
        out[eng] = {"n": len(gs), "errors": sum(1 for r in rows if r["engine"] == eng and "error" in r),
                    "no_misquotes": sum(x["no_misquotes"] for x in gs), "no_internal_words": sum(x["no_internal_words"] for x in gs),
                    "traditional_only": sum(x["example_traditional_only"] for x in gs),
                    "unverified_mean": mean("unverified"), "claims_mean": mean("claims"),
                    "unverified_share": round(sum(x["unverified"] or 0 for x in gs) / max(1, sum(x["claims"] or 0 for x in gs)), 3),
                    "unknown_points": sum(x["unknown_points"] for x in gs), "failed_scripture": sum(x["failed_scripture"] for x in gs),
                    "retries_mean": mean("retries"), "chars_mean": mean("chars"),
                    "cost_total": round(sum(x["cost_usd"] for x in gs), 4), "cost_mean": mean("cost_usd"),
                    "latency_mean": mean("latency_s"), "latency_max": max(x["latency_s"] for x in gs)}
    return out


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--only", type=int, nargs="*", help="prompt indexes (default all)")
    ap.add_argument("--cap", type=float, default=0.9, help="stop starting new prompts once this much is spent (USD)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    kb = KB if (ROOT / "knowledge" / KB / "wiki").is_dir() else None
    out = Path(a.out or ROOT / "runs" / "langgraph-compare" / time.strftime("%Y%m%d-%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    rows, spent = [], 0.0
    for i in (a.only if a.only is not None else range(len(PROMPTS))):
        if spent >= a.cap:
            print(f"cap reached (${spent:.3f}); stopping before prompt {i}")
            break
        with ThreadPoolExecutor(max_workers=2) as ex:  # the two engines on the same prompt side by side
            pair = list(ex.map(lambda e: one(e, i, PROMPTS[i], a.model, kb), ["plain", "langgraph"]))
        for r in pair:
            spent += (r.get("grades") or {}).get("cost_usd", 0.0)
            with open(out / "records.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            print(i, r["engine"], json.dumps(r.get("grades") or r.get("error"), ensure_ascii=False), flush=True)
        print(f"spent so far ${spent:.4f}", flush=True)
    rows = [json.loads(line) for line in open(out / "records.jsonl", encoding="utf-8")]
    s = summarize(rows) | {"spent_usd": round(spent, 4), "model": a.model, "kb": kb}
    (out / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(s, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
