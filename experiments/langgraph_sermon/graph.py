"""The pastor's sermon pipeline re-orchestrated as a LangGraph state graph.

Same roles, prompts and tools as theoclaw.agent.sermon / theoclaw.agent.workspace; only the
orchestration is new:

    START -> prep -+-> scripture_research ---------+-> join_briefs -> sermon_assistant -> outline_review -> compose -> verifier
                   +-> tradition_research x N (Send)+        |               (turn: -> verifier)               ^          |
                   |                                +-> END (mode "research")                          |          v
                   +-> sermon_assistant (mode "turn")                                     plan_retry <-+-- issues and retries < max
                   +-> compose (mode "assemble")                                          (full: back to research,
                                                                                            assemble: back to compose)

Traditions: one tradition_research node per tradition the pastor chose (state["traditions"],
at most MAX_TRADITIONS), started with the Send API, each with its own knowledge base and its own
letter for brief points (B, C, D); all run in parallel with the scripture research and are joined
before the outline. With more than one, the assistant and the composer are told to keep the
traditions apart (TRADITIONS_NOTE). Bible versions: state["bibles"] (the pastor's choice, in order)
gives the version each language's verses are filled from and the comparison versions the program
sets after them (theoclaw.agent.quotes.comparison_versions keeps the language rule).

Modes (state["mode"]):
- "full":     one whole sermon (like sermon.prepare): research in parallel, an outline by the
              sermon assistant, an optional human review of the outline (state["hitl"], uses
              langgraph interrupt), compose, verify; problems send it back to research with the
              problems, at most max_retries (default 2) times.
- "research": the workspace's start: the two research agents in parallel, then END.
- "turn":     one request in the workspace: sermon assistant, then the verifier (no loop).
- "assemble": the workspace's 組成完整講稿: compose from the board, verify; problems send it
              back to compose, at most max_retries times.

Runtime things that cannot be checkpointed (the model client, the role settings) travel in
config["configurable"]; everything in the state is plain data, so a SQLite checkpointer can save
it after every step and a run can resume by thread_id after a failure or an interrupt.
"""

from __future__ import annotations

import operator
import time
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send, interrupt

from theoclaw.agent import sermon as S
from theoclaw.agent import workspace as W
from theoclaw.agent.loop import run_agent
from theoclaw.agent.tools import build_tool_set

MAX_RETRIES = 2
MAX_TRADITIONS = 3
LETTERS = "BCD"
TRADITIONS_NOTE = """

【多個傳統】研究摘要包含幾個教會傳統的摘要：{legend}。牧者自己的傳統是{primary}。
講到各傳統的看法時，分開寫並標明是哪一個傳統（例如「{example}認為……[{letter}1]」），引用該傳統摘要的編號；
不要把不同傳統的看法混成一個立場，不要說某個傳統主張摘要中沒有寫的事，也不要評斷哪個傳統對。"""
OUTLINE_ASK = "請先擬定講題和大綱（三到四點），每點用一兩句說明並標上依據的摘要要點；不要寫講章正文。"


class SermonState(TypedDict, total=False):
    mode: str                    # full | research | turn | assemble
    fields: dict                 # passage, theme, audience, length, notes, lang
    denomination: str | None    # the pastor's own tradition (the first chosen)
    kb: str | None
    traditions: list[str]        # chosen traditions (keys), the first is the pastor's own
    kbs: dict                    # tradition key -> knowledge base on this server (or None)
    bibles: list[str]            # chosen Bible versions (corpus keys), in order
    hitl: bool                   # pause after the outline for the pastor (mode full)
    max_retries: int
    request: str
    word_study: str
    brief_a: str
    brief_b: str
    briefs: str
    research_scripture: dict
    research_tradition: dict     # the first tradition's run (the old record field)
    tradition_runs: Annotated[dict, _merge]   # key -> {"letter", "brief", "run"}; a retry overwrites
    project: dict                # the workspace project (turn, assemble)
    message: str                 # the pastor's request (turn)
    outline: str
    outline_run: dict
    reply: dict                  # the assistant's run (turn)
    draft: dict                  # the composer's latest run (full, assemble)
    pieces: str                  # the board as text (assemble)
    check: dict                  # the verifier's latest result
    issues: list[str]            # the verifier's latest problems
    retries: int
    # one entry per node run; parallel nodes append in the same step (reducer: list concatenation)
    trace: Annotated[list[dict], operator.add]
    checks: Annotated[list[dict], operator.add]


def _merge(a: dict | None, b: dict | None) -> dict:
    return {**(a or {}), **(b or {})}


def _rt(config) -> tuple[Any, Any]:
    c = config["configurable"]
    return c["rl"], c["client"]


def _entry(node: str, t0: float, cost: float = 0.0, **extra) -> dict:
    return {"node": node, "cost_usd": round(cost or 0.0, 6), "latency_s": round(time.perf_counter() - t0, 3), **extra}


# ------------------------------------------------------------------ nodes

def prep(state: SermonState, config) -> dict:
    """The request text and the program-built word study (no tokens), as sermon.research does."""
    if state.get("mode") not in ("full", "research"):
        return {"retries": state.get("retries", 0)}
    f = state["fields"]
    req = S.request_text(f["passage"], f.get("theme", ""), f.get("audience", ""), f.get("length", ""), f.get("notes", ""))
    from theoclaw.common import original
    lang = f.get("lang") or "zh"
    if lang in ("en", "de") and original.available_en():
        table = original.render(original.word_study_en(f["passage"]), lang="en")
    else:
        table = original.render(original.word_study(f["passage"]) + original.theme_words(f.get("theme", "")), lang=lang)
    return {"request": req, "word_study": table, "retries": 0, "issues": []}


def _lang_extra(state) -> str:
    tx = S.texts(state.get("denomination"))
    lang = (state.get("fields") or {}).get("lang") or "zh"
    return tx["en"] if lang == "en" else (tx["de"] if lang == "de" else "")


def _issues_note(state) -> str:
    if not state.get("issues"):
        return ""
    return ("\n\n【上一版講章查核發現的問題，請針對這些補查，查不到就寫查不到】\n"
            + "\n".join(f"- {i}" for i in state["issues"]))


def traditions_of(state) -> list[str]:
    from theoclaw.common.denominations import get
    out = []
    for t in state.get("traditions") or [state.get("denomination")]:
        k = get(t).key
        if k not in out:
            out.append(k)
    return out[:MAX_TRADITIONS]


def tradition_legend(traditions: list[str]) -> str:
    from theoclaw.common.denominations import get
    return "、".join(f"{LETTERS[i]}＝{get(k).name}" for i, k in enumerate(traditions))


def traditions_note(traditions: list[str]) -> str:
    from theoclaw.common.denominations import get
    if len(traditions) < 2:
        return ""
    return TRADITIONS_NOTE.format(legend=tradition_legend(traditions), primary=get(traditions[0]).name,
                                  example=get(traditions[1]).name, letter=LETTERS[1])


def bible_args(bibles: list[str] | None) -> tuple[dict | None, list[str] | None]:
    """run_agent's bible (each language's first chosen version) and compare (all chosen)."""
    from theoclaw.common.corpus import VERSION_LANG
    if not bibles:
        return None, None
    first: dict = {}
    for v in bibles:
        if v in VERSION_LANG:
            first.setdefault(VERSION_LANG[v], v)
    return first or None, [v for v in bibles if v in VERSION_LANG]


def _versions_line(state) -> str:
    from theoclaw.common.corpus import VERSIONS
    names = [VERSIONS[v] for v in state.get("bibles") or [] if v in VERSIONS]
    return f"\n牧者選用的聖經譯本：{'、'.join(names)}（查經文時可用這些版本）" if names else ""


def scripture_research(state: SermonState, config) -> dict:
    rl, client = _rt(config)
    t0 = time.perf_counter()
    prompt = state["request"] + _versions_line(state) + ("\n\n【原文逐詞表】（程式從帶 Strong's 編號的和合本與 STEPBible 辭典整理）\n" + state["word_study"]
                                 if state.get("word_study") else "") + _issues_note(state)
    from theoclaw.agent import reference
    groups = "scripture,reference" if reference.available() else "scripture"
    run = S._agent(client, rl.model, S.RESEARCH_SCRIPTURE + _lang_extra(state), prompt, groups, None, rl.max_tokens, rl.effort)
    return {"research_scripture": run, "brief_a": run.get("final_text") or "（經文研究沒有結果）",
            "trace": [_entry("scripture_research", t0, run.get("cost_usd"), retry=state.get("retries", 0))]}


def tradition_research(state: dict, config) -> dict:
    """One tradition's research agent (started by Send with "tradition" and "letter")."""
    rl, client = _rt(config)
    t0 = time.perf_counter()
    from theoclaw.common.denominations import get
    key, letter = state["tradition"], state["letter"]
    kb = (state.get("kbs") or {}).get(key, state.get("kb") if key == get(state.get("denomination")).key else None)
    groups = ("scripture,wesley" if get(key).wesley else "scripture") + (",kb,rag" if kb else "")
    tx = S.texts(key)
    lang = (state.get("fields") or {}).get("lang") or "zh"
    extra = tx["en"] if lang == "en" else (tx["de"] if lang == "de" else "")
    system = (tx["research"] + extra).replace("[B", f"[{letter}")
    run = S._agent(client, rl.model, system, state["request"] + _issues_note(state), groups, kb, rl.max_tokens, rl.effort, key)
    brief = run.get("final_text") or "（傳統研究沒有結果）"
    return {"tradition_runs": {key: {"letter": letter, "brief": brief, "run": run}},
            "trace": [_entry("tradition_research", t0, run.get("cost_usd"), retry=state.get("retries", 0), tradition=key)]}


def join_briefs(state: SermonState, config) -> dict:
    trs = traditions_of(state)
    runs = state.get("tradition_runs") or {}
    parts = [state["brief_a"]] + [runs[k]["brief"] for k in trs if k in runs]
    first = runs.get(trs[0], {}) if trs else {}
    return {"briefs": "\n\n".join(parts), "brief_b": first.get("brief", ""), "research_tradition": first.get("run") or {}}


def _assistant_run(project: dict, message: str, rl, client) -> dict:
    """workspace.turn's agent call (its check is the verifier node), plus the traditions note and
    the pastor's Bible versions."""
    from theoclaw.agent.prompt import system_prompt
    denom = project.get("denomination")
    ts = build_tool_set(W._tool_groups(project.get("kb"), denom), kb=project.get("kb"), denomination=denom)
    tool_notes = ts.system[len(system_prompt(ts.groups, denom)):]
    prompt = W.state_text(project) + "\n\n【牧者這一次的要求】\n" + message
    bible, compare = bible_args(project.get("bibles"))
    note = traditions_note(project.get("traditions") or [])
    run = run_agent(client, prompt, model=rl.model, handlers=ts.handlers, tools=ts.defs,
                    system=W.assistant_text(denom) + note + tool_notes, effort=rl.effort, max_tokens=rl.max_tokens,
                    bible=bible, compare=compare).to_dict()
    run["cost_usd"] = S._usage_cost(run, rl.model)
    return run


def sermon_assistant(state: SermonState, config) -> dict:
    rl, client = _rt(config)
    t0 = time.perf_counter()
    if state["mode"] == "turn":
        run = _assistant_run(state["project"], state["message"], rl, client)
        return {"reply": run, "trace": [_entry("sermon_assistant", t0, run["cost_usd"])]}
    # mode full: the outline, from a project made of this sermon's request and briefs
    project = {"request": state["request"], "briefs": state["briefs"], "board": [], "turns": [],
               "kb": state.get("kb"), "denomination": state.get("denomination"),
               "traditions": traditions_of(state), "bibles": state.get("bibles") or []}
    run = _assistant_run(project, OUTLINE_ASK, rl, client)
    return {"outline": run.get("final_text") or "", "outline_run": run,
            "trace": [_entry("sermon_assistant", t0, run["cost_usd"], retry=state.get("retries", 0))]}


def outline_review(state: SermonState, config) -> dict:
    """Human in the loop (state["hitl"]): pause with the outline; resume with Command(resume=...)
    carrying the pastor's edited outline (a string) or anything else to keep it."""
    if not state.get("hitl"):
        return {}
    edited = interrupt({"outline": state.get("outline", ""), "briefs": state.get("briefs", "")})
    return {"outline": edited} if isinstance(edited, str) and edited.strip() else {}


def _writer_handlers():
    return build_tool_set("scripture").handlers  # only to fill scripture placeholders in the draft


def compose(state: SermonState, config) -> dict:
    rl, client = _rt(config)
    t0 = time.perf_counter()
    if state["mode"] == "assemble":
        project = state["project"]
        board = project.get("board", [])
        pieces = "\n\n".join(f"（{i}）{p.get('label') or '段落'}\n{p['text']}" for i, p in enumerate(board, 1))
        prompt = (f"【牧者的要求】\n{project['request']}\n\n【研究摘要】\n{project['briefs']}\n\n"
                  f"【牧者選定的段落】\n{pieces}\n\n{W.ASSEMBLE}")
        system, script = S.texts(project.get("denomination"))["writer"] + traditions_note(project.get("traditions") or []), None
        bibles = project.get("bibles")
    else:
        pieces = ""
        prompt = f"【牧者的要求】\n{state['request']}\n\n【研究摘要】\n{state['briefs']}"
        if state.get("outline"):
            prompt += f"\n\n【講章助手擬定的大綱】\n{state['outline']}"
        system = S.texts(state.get("denomination"))["writer"] + traditions_note(traditions_of(state))
        bibles = state.get("bibles")
        from theoclaw.common import zh
        script = zh.script_of(state["request"]) if zh.available() else None
    prev = state.get("draft")
    if state.get("issues") and prev:  # the old pipeline's revision prompt
        prompt = (f"{prompt}\n\n【你上一版的草稿】\n{prev.get('model_text') or prev.get('final_text')}\n\n"
                  "【查核發現的問題，請逐一修正後重寫全文】\n" + "\n".join(f"- {i}" for i in state["issues"]))
    bible, compare = bible_args(bibles)
    run = run_agent(client, prompt, model=rl.model, handlers=_writer_handlers(), tools=[], system=system,
                    effort=rl.effort, max_tokens=rl.max_tokens, script=script, bible=bible, compare=compare).to_dict()
    run["cost_usd"] = S._usage_cost(run, rl.model)
    return {"draft": run, "pieces": pieces, "trace": [_entry("compose", t0, run["cost_usd"], retry=state.get("retries", 0))]}


def verifier(state: SermonState, config) -> dict:
    """Deterministic checks always, then the model check (未能核實 = unsupported claims)."""
    rl, client = _rt(config)
    t0 = time.perf_counter()
    mode = state["mode"]
    if mode == "turn":
        run = state["reply"]
        writing = bool(W._WRITING_HINT.search(state["message"]))
        check = W._check(state["project"], run, rl, client, force_model=writing and len(run.get("final_text") or "") >= 150)
        issues = S.problems_of(check["deterministic"], check.get("model") or {})
    elif mode == "assemble":
        project = state["project"]
        check = W._check({**project, "briefs": project["briefs"] + "\n\n【牧者選定的段落】\n" + state["pieces"]},
                         state["draft"], rl, client, True)
        issues = S.problems_of(check["deterministic"], check["model"])
    else:
        draft = state["draft"]
        det = S.deterministic_checks(draft, state["briefs"])
        chk, usd = S.model_check(client, rl.model, state["briefs"], draft.get("final_text") or "", rl.max_tokens,
                                 S.texts(state.get("denomination"))["check"])
        check = {"deterministic": det, "model": chk, "cost_usd": usd}
        issues = S.problems_of(det, chk)
    return {"check": check, "issues": issues, "checks": [check],
            "trace": [_entry("verifier", t0, check.get("cost_usd"), retry=state.get("retries", 0), issues=len(issues))]}


def plan_retry(state: SermonState, config) -> dict:
    return {"retries": state.get("retries", 0) + 1}


# ------------------------------------------------------------------ routing

RESEARCH = ["scripture_research", "tradition_research"]


def research_sends(state: SermonState) -> list:
    """The scripture researcher plus one tradition researcher per chosen tradition (Send API)."""
    sends: list = ["scripture_research"]
    for i, key in enumerate(traditions_of(state)):
        sends.append(Send("tradition_research", {**state, "tradition": key, "letter": LETTERS[i]}))
    return sends


def route_start(state: SermonState) -> list | str:
    return {"turn": "sermon_assistant", "assemble": "compose"}.get(state["mode"]) or research_sends(state)


def route_after_research(state: SermonState) -> str:
    return END if state["mode"] == "research" else "sermon_assistant"


def route_after_assistant(state: SermonState) -> str:
    return "verifier" if state["mode"] == "turn" else "outline_review"


def route_after_verify(state: SermonState) -> str:
    cap = state.get("max_retries", MAX_RETRIES)
    if state["mode"] in ("full", "assemble") and state.get("issues") and state.get("retries", 0) < cap:
        return "plan_retry"
    return END


def route_retry(state: SermonState) -> list | str:
    return "compose" if state["mode"] == "assemble" else research_sends(state)


def build(checkpointer=None):
    g = StateGraph(SermonState)
    for name, fn in [("prep", prep), ("scripture_research", scripture_research), ("tradition_research", tradition_research),
                     ("join_briefs", join_briefs), ("sermon_assistant", sermon_assistant),
                     ("outline_review", outline_review), ("compose", compose), ("verifier", verifier),
                     ("plan_retry", plan_retry)]:
        g.add_node(name, fn)
    g.add_edge(START, "prep")
    g.add_conditional_edges("prep", route_start, [*RESEARCH, "sermon_assistant", "compose"])
    g.add_edge(RESEARCH, "join_briefs")       # waits for both research agents
    g.add_conditional_edges("join_briefs", route_after_research, ["sermon_assistant", END])
    g.add_conditional_edges("sermon_assistant", route_after_assistant, ["verifier", "outline_review"])
    g.add_edge("outline_review", "compose")
    g.add_edge("compose", "verifier")
    g.add_conditional_edges("verifier", route_after_verify, ["plan_retry", END])
    g.add_conditional_edges("plan_retry", route_retry, [*RESEARCH, "compose"])
    return g.compile(checkpointer=checkpointer)


def mermaid() -> str:
    return build().get_graph().draw_mermaid()
