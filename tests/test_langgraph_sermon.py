"""The LangGraph sermon engine (experiments/langgraph_sermon) with a fake model: no API calls.

Skipped where langgraph is not installed (production and the main .venv do not have it)."""

import json
import threading
import time

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langgraph.checkpoint.sqlite")

from theoclaw.agent import sermon as S  # noqa: E402
from theoclaw.agent import workspace as W  # noqa: E402
from theoclaw.evals.fake import _Block, _Response, _Usage  # noqa: E402

from experiments.langgraph_sermon import engine, graph  # noqa: E402


class FakeLLM:
    """Answers by role (the system prompt), records every call; thread-safe for the parallel research.

    unsupported: how many model checks report one unsupported claim before they all pass.
    fail_once:   the role whose first call raises (to test resuming from a checkpoint)."""

    def __init__(self, unsupported=0, fail_once=None, delay=0.0):
        self.unsupported = unsupported
        self.fail_once = fail_once
        self.delay = delay
        self.calls = []
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    @property
    def messages(self):
        return self

    def _role(self, system):
        if system.startswith(S.RESEARCH_SCRIPTURE[:20]):
            return "scripture"
        if system.startswith(S.RESEARCH_TRADITION[:20]):
            return "tradition"
        if system.startswith(W.ASSISTANT[:15]):
            return "assistant"
        if system.startswith(S.WRITER[:15]):
            return "writer"
        if system.startswith(S.CHECK[:15]):
            return "check"
        return "other"

    def create(self, **kw):
        role = self._role(kw.get("system") or "")
        with self.lock:
            self.calls.append({"role": role, "prompt": kw["messages"][0]["content"]})
            n = sum(1 for c in self.calls if c["role"] == role)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if role == self.fail_once and n == 1:
                self.active -= 1
                raise RuntimeError("fake outage")
            checks_so_far = n if role == "check" else 0
        try:
            if self.delay and role in ("scripture", "tradition"):
                time.sleep(self.delay)
            text = {
                "scripture": "## 經文研究摘要\n[A1] 神在我們還作罪人的時候顯明祂的愛。出處：羅馬書 5:8",
                "tradition": "## 衛斯理與循道傳統研究摘要\n[B1] 衛斯理說這是神愛的明證。出處：衛斯理註釋 羅馬書 5:8",
                "assistant": "講題：神的愛\n一、愛的顯明 [A1]\n二、愛的回應 [B1]",
                "writer": "講題：神的愛\n經文：羅馬書 5:8\n正文：神在我們還作罪人的時候顯明祂的愛 [A1]。衛斯理也這樣說 [B1]。",
                "check": json.dumps({"claims": [{"claim": "神的愛", "verdict": "unsupported" if checks_so_far <= self.unsupported
                                                 else "supported", "cites": "A1"}]}, ensure_ascii=False),
            }.get(role, "好")
            return _Response([_Block("text", text=text)], "end_turn", _Usage(input_tokens=100, output_tokens=20))
        finally:
            with self.lock:
                self.active -= 1

    def count(self, role):
        return sum(1 for c in self.calls if c["role"] == role)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "ckpt.sqlite"


def test_full_run_fans_out_research_in_parallel(db):
    fake = FakeLLM(delay=0.3)
    rec = engine.prepare("羅馬書 5:8", theme="神的愛", model="fake-honest", client=fake, checkpoints=db)
    assert rec["engine"] == "langgraph" and rec["kind"] == "sermon" and rec["outcome"] == "completed"
    assert fake.max_active >= 2                       # both research agents were running at once
    assert fake.count("scripture") == 1 and fake.count("tradition") == 1
    assert [e["node"] for e in rec["graph_trace"]][-3:] == ["sermon_assistant", "compose", "verifier"]
    assert "[A1]" in rec["briefs"] and "[B1]" in rec["briefs"] and "講題" in rec["final_text"]
    assert rec["check_summary"]["unsupported"] == 0 and rec["retries"] == 0 and not rec["revised"]
    assert set(rec) >= {"final_text", "steps", "briefs", "check_summary", "pipeline", "cost_usd", "latency_s", "script"}


def test_retry_loops_back_to_research_with_the_issues(db):
    fake = FakeLLM(unsupported=1)                      # the first check fails, the second passes
    rec = engine.prepare("羅馬書 5:8", model="fake-honest", client=fake, checkpoints=db)
    assert rec["retries"] == 1 and rec["revised"]
    assert fake.count("scripture") == 2 and fake.count("tradition") == 2 and fake.count("writer") == 2
    second = [c for c in fake.calls if c["role"] == "scripture"][1]["prompt"]
    assert "查核發現的問題" in second and "神的愛" in second
    assert "你上一版的草稿" in [c for c in fake.calls if c["role"] == "writer"][1]["prompt"]


def test_retry_loop_stops_at_the_cap(db):
    fake = FakeLLM(unsupported=99)                     # never passes
    rec = engine.prepare("羅馬書 5:8", model="fake-honest", client=fake, checkpoints=db)
    assert rec["retries"] == graph.MAX_RETRIES == 2
    assert fake.count("check") == 3 and fake.count("scripture") == 3
    assert rec["check_summary"]["unsupported"] == 1    # handed over as it is, the page shows 未能核實 1
    fake2 = FakeLLM(unsupported=99)
    rec2 = engine.prepare("羅馬書 5:8", model="fake-honest", client=fake2, checkpoints=db, revise=False)
    assert rec2["retries"] == 0 and fake2.count("check") == 1


def test_resume_from_checkpoint_after_a_failure(db):
    fake = FakeLLM(fail_once="tradition")
    with pytest.raises(RuntimeError):
        engine.prepare("羅馬書 5:8", model="fake-honest", client=fake, checkpoints=db, thread_id="t-fail")
    assert fake.count("scripture") == 1 and fake.count("writer") == 0
    out = engine.resume("t-fail", model="fake-honest", client=fake, checkpoints=db)
    assert out["draft"]["final_text"] and out["check"]
    assert fake.count("scripture") == 1               # the finished research was not run again
    assert fake.count("tradition") == 2 and fake.count("writer") == 1


def test_human_in_the_loop_interrupt_after_outline(db):
    fake = FakeLLM()
    rec = engine.prepare("羅馬書 5:8", model="fake-honest", client=fake, checkpoints=db, hitl=True, thread_id="t-hitl")
    assert rec["outcome"] == "interrupted" and "愛的顯明" in rec["outline"] and fake.count("writer") == 0
    out = engine.resume("t-hitl", value="一、牧者改過的大綱 [A1]", model="fake-honest", client=fake, checkpoints=db)
    assert out["outline"] == "一、牧者改過的大綱 [A1]"
    assert "牧者改過的大綱" in [c for c in fake.calls if c["role"] == "writer"][0]["prompt"]


def test_workspace_modes_keep_the_old_shapes(db, monkeypatch):
    monkeypatch.setenv("THEOCLAW_LG_CHECKPOINTS", str(db))
    fake = FakeLLM()
    p = engine.start({"passage": "羅馬書 5:8", "theme": "神的愛"}, owner="牧者甲", model="fake-honest", client=fake)
    assert p["engine"] == "langgraph" and p["briefs"].startswith("## 經文研究摘要") and p["board"] == []
    assert fake.count("assistant") == 0 and fake.count("writer") == 0     # research only
    t = engine.turn(p, "請寫引言", model="fake-honest", client=fake)
    assert t["kind"] == "sermon_turn" and t["final_text"] and p["turns"][-1]["ask"] == "請寫引言"
    assert set(t["check_summary"]) == {"claims", "unsupported", "partial", "unknown_points", "failed_scripture",
                                       "misquotes", "unsupported_claims"}
    p["board"] = [{"label": "引言", "text": t["final_text"]}]
    d = engine.assemble(p, model="fake-honest", client=fake)
    assert d["kind"] == "sermon_draft" and d["engine"] == "langgraph" and d["final_text"]


def test_server_switch(monkeypatch):
    from human_scoring import human_server
    monkeypatch.delenv("THEOCLAW_SERMON_ENGINE", raising=False)
    assert human_server.sermon_engine().name == "plain"
    monkeypatch.setenv("THEOCLAW_SERMON_ENGINE", "langgraph")
    assert human_server.sermon_engine().start is engine.start


def test_mermaid_has_the_parallel_research():
    m = graph.mermaid()
    for node in ("scripture_research", "wesley_research", "join_briefs", "verifier", "plan_retry"):
        assert node in m
