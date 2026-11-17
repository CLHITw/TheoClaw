"""LangGraph engine with the old engine's entry points and record shapes, so the web server can
switch with THEOCLAW_SERMON_ENGINE=langgraph and the page stays unchanged:

    prepare(passage, ...)            like theoclaw.agent.sermon.prepare   (mode full)
    start(fields, owner=..., ...)    like theoclaw.agent.workspace.start  (mode research)
    turn(project, message, ...)      like theoclaw.agent.workspace.turn   (mode turn)
    assemble(project, ...)           like theoclaw.agent.workspace.assemble (mode assemble)

Every record also carries engine="langgraph", the thread_id, the per-node trace and the number
of retries. Checkpoints go to THEOCLAW_LG_CHECKPOINTS (default runs/langgraph/checkpoints.sqlite);
resume(thread_id) continues a run that failed or was interrupted.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from theoclaw.agent import sermon as S
from theoclaw.agent import workspace as W

from .graph import MAX_RETRIES, build

ENGINE = "langgraph"
ROOT = Path(__file__).resolve().parents[2]
_lock = threading.Lock()
_graphs: dict[str, object] = {}


def checkpoint_path() -> Path:
    return Path(os.environ.get("THEOCLAW_LG_CHECKPOINTS") or ROOT / "runs" / "langgraph" / "checkpoints.sqlite")


def graph(path: str | Path | None = None):
    """The compiled graph with a SQLite checkpointer, one per database file and process."""
    from langgraph.checkpoint.sqlite import SqliteSaver
    p = Path(path) if path else checkpoint_path()
    key = str(p)
    with _lock:
        if key not in _graphs:
            p.parent.mkdir(parents=True, exist_ok=True)
            _graphs[key] = build(SqliteSaver(sqlite3.connect(str(p), check_same_thread=False)))
        return _graphs[key]


def _runtime(model: str, client):
    from theoclaw.llm import make_client, role
    rl = role("agent", model=model)
    return rl, client or make_client(provider=rl.provider, params=rl.params)


def _config(thread_id: str, rl, client) -> dict:
    return {"configurable": {"thread_id": thread_id, "rl": rl, "client": client}, "recursion_limit": 60}


def run(state: dict, *, model: str = "deepseek-flash", client=None, thread_id: str | None = None,
        checkpoints: str | Path | None = None) -> dict:
    rl, client = _runtime(model, client)
    thread_id = thread_id or f"{state['mode']}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    out = graph(checkpoints).invoke(state, _config(thread_id, rl, client))
    return {**out, "thread_id": thread_id, "model": rl.model}


def resume(thread_id: str, *, value=None, model: str = "deepseek-flash", client=None,
           checkpoints: str | Path | None = None) -> dict:
    """Continue a thread from its last checkpoint: after an exception (value None) or after the
    outline interrupt (value = the pastor's edited outline, or "" to keep it)."""
    from langgraph.types import Command
    rl, client = _runtime(model, client)
    out = graph(checkpoints).invoke(Command(resume=value) if value is not None else None, _config(thread_id, rl, client))
    return {**out, "thread_id": thread_id, "model": rl.model}


def _meta(out: dict) -> dict:
    trace = out.get("trace") or []
    return {"engine": ENGINE, "thread_id": out.get("thread_id"), "retries": out.get("retries", 0), "graph_trace": trace}


# ------------------------------------------------------------------ the old entry points

def prepare(passage: str, *, theme: str = "", audience: str = "", length: str = "", notes: str = "",
            model: str = "deepseek-flash", kb: str | None = None, client=None, revise: bool = True,
            denomination: str | None = None, hitl: bool = False, max_retries: int = MAX_RETRIES,
            thread_id: str | None = None, checkpoints=None) -> dict:
    t0 = time.perf_counter()
    fields = {"passage": passage, "theme": theme, "audience": audience, "length": length, "notes": notes}
    out = run({"mode": "full", "fields": fields, "denomination": denomination, "kb": kb, "hitl": hitl,
               "max_retries": max_retries if revise else 0}, model=model, client=client, thread_id=thread_id,
              checkpoints=checkpoints)
    return record_full(out, time.perf_counter() - t0)


def record_full(out: dict, latency: float) -> dict:
    """sermon.prepare's record from a finished mode-full state."""
    if "__interrupt__" in out and not out.get("draft"):
        return {"kind": "sermon", "outcome": "interrupted", "final_text": None, "outline": out.get("outline"),
                "briefs": out.get("briefs"), **_meta(out), "cost_usd": sum(e["cost_usd"] for e in out.get("trace") or []),
                "latency_s": latency}
    final = out["draft"]
    check = out["check"]
    rs, rt = out["research_scripture"], out["research_tradition"]
    steps = [s for r in (rs, rt) for s in r.get("steps", [])]
    steps += [s for s in final.get("steps", []) if any(c["name"] == "fill_quote" for c in s["tool_calls"])]
    total = sum(e["cost_usd"] for e in out.get("trace") or [])
    stages = {"research_scripture": rs, "research_tradition": rt, "outline": out.get("outline_run") or {}, "write": final}
    return {"kind": "sermon", "model": out["model"], "prompt": out["request"], "final_text": final.get("final_text"),
            "outcome": final.get("outcome", "completed"), "steps": steps, "script": final.get("script", "hant"),
            "briefs": out["briefs"], "word_study": out.get("word_study"), "outline": out.get("outline"),
            "revised": out.get("retries", 0) > 0,
            "check_summary": {"unsupported": len(check["model"]["unsupported"]), "partial": len(check["model"]["partial"]),
                              "claims": check["model"]["claims"],
                              "unknown_points": check["deterministic"]["unknown_points"],
                              "failed_scripture": check["deterministic"]["failed_scripture"],
                              "misquotes": check["deterministic"]["misquotes"]},
            "pipeline": {k: {kk: v.get(kk) for kk in ("final_text", "outcome", "cost_usd", "latency_s", "usage_total")}
                         for k, v in stages.items()} | {"checks": out.get("checks")},
            "usage_total": {}, "cost_usd": total, "latency_s": latency, **_meta(out)}


def start(fields: dict, *, owner: str, model: str = "deepseek-flash", kb: str | None = None, client=None,
          denomination: str | None = None) -> dict:
    pid = secrets.token_hex(6)
    lang = fields.get("lang") or "zh"
    f = {k: fields.get(k, "") for k in ("passage", "theme", "audience", "length", "notes")} | {"lang": lang}
    out = run({"mode": "research", "fields": f, "denomination": denomination, "kb": kb}, model=model, client=client,
              thread_id=f"start-{pid}")
    rs, rt = out["research_scripture"], out["research_tradition"]
    return {"id": pid, "owner": owner, "created": time.strftime("%Y%m%d-%H%M%S"),
            **{k: fields.get(k, "") for k in ("passage", "theme", "audience", "length", "notes")},
            "request": out["request"], "briefs": out["briefs"], "word_study": out["word_study"],
            "research_steps": [s for r in (rs, rt) for s in r.get("steps", [])],
            "research_cost_usd": (rs.get("cost_usd") or 0.0) + (rt.get("cost_usd") or 0.0), "kb": kb, "lang": lang,
            "denomination": denomination, "board": [], "turns": [], "engine": ENGINE, "thread_id": out["thread_id"]}


def turn(project: dict, message: str, *, model: str = "deepseek-flash", client=None) -> dict:
    t0 = time.perf_counter()
    out = run({"mode": "turn", "project": project, "message": message}, model=model, client=client,
              thread_id=f"turn-{project['id']}-{secrets.token_hex(4)}")
    run_ = out["reply"]
    reply = run_.get("final_text") or ""
    project.setdefault("turns", []).append({"ask": message, "reply": reply, "at": time.strftime("%Y%m%d-%H%M%S")})
    return {"kind": "sermon_turn", "project": project["id"], "model": out["model"],
            "prompt": f"{project['passage']}｜{message}", "final_text": reply, "outcome": run_.get("outcome"),
            "steps": run_.get("steps", []), "script": run_.get("script", "hant"),
            "writing": bool(W._WRITING_HINT.search(message)), "check_summary": W._summary(out["check"]),
            "usage_total": run_.get("usage_total", {}),
            "cost_usd": (run_["cost_usd"] or 0.0) + (out["check"]["cost_usd"] or 0.0),
            "latency_s": time.perf_counter() - t0, **_meta(out)}


def assemble(project: dict, *, model: str = "deepseek-flash", client=None, max_retries: int = MAX_RETRIES) -> dict:
    if not project.get("board"):
        raise ValueError("講稿板上還沒有段落")
    t0 = time.perf_counter()
    out = run({"mode": "assemble", "project": project, "max_retries": max_retries}, model=model, client=client,
              thread_id=f"assemble-{project['id']}-{secrets.token_hex(4)}")
    d = out["draft"]
    return {"kind": "sermon_draft", "project": project["id"], "model": out["model"],
            "prompt": f"{project['passage']}｜組成完整講稿", "final_text": d.get("final_text"),
            "outcome": d.get("outcome"), "steps": d.get("steps", []), "script": d.get("script", "hant"),
            "check_summary": W._summary(out["check"]), "usage_total": d.get("usage_total", {}),
            "cost_usd": sum(e["cost_usd"] for e in out.get("trace") or []),
            "latency_s": time.perf_counter() - t0, **_meta(out)}
