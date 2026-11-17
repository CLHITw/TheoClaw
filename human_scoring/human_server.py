"""TheoClaw 線上人工評分：讓牧者用瀏覽器盲評 agent 的回答。

準備一批要評的回答，並給每位評分人一條專屬連結：

    python human_scoring/human_server.py prepare runs/<a> runs/<b> --sample 40 --flagged-by claude \
        --raters 王牧師,李傳道

啟動伺服器（預設只聽本機；對外請經 Cloudflare Tunnel 等 https 通道）：

    python human_scoring/human_server.py serve --port 8000

每評完一題立即寫入 runs/<run>/human/<評分人>.jsonl（與 `evals human` 同一格式），
所以 `python -m theoclaw.evals human report runs/<run>` 直接比較牧者、Claude 與 LLM 裁判。
評分人看不到模型、任務編號或來源，順序每人各自打亂；可隨時離開，下次從未評的題目繼續。

提問模式（serve --chat）：評分人用同一條連結自己提問，agent 當場回答（預設 deepseek-flash），
再用同一套標準評分。每人每天有題數上限，總花費超過上限就停止回答。這個模式要在 .env 放 DEEPSEEK_API_KEY。

資料（連結、提問與回答、評分、講章、花費）預設存成檔案（assignment.json、runs/pastor-chat/、
runs/*/human/，評測工具直接讀）。`serve --storage db` 改存資料庫：伺服器上是 MySQL（.env 的
THEOCLAW_DB），其他地方是 SQLite 檔；啟動時會把檔案裡還沒有的資料匯入（不會重複），
評測工具要的檔案格式用 `python human_scoring/db.py export <資料夾>` 匯出。

可選的 Google 登入（只作跨裝置同步；只存 Google 帳號編號的加鹽雜湊，不存電郵、姓名、頭像）：
在 .env 放 GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET（只放 VPS，不進版本庫）；
`python human_scoring/human_server.py google-check` 會向 Google 查詢這組設定是否可用（不會登入任何人）。
THEOCLAW_GOOGLE_SALT（加鹽雜湊用的鹽）與 THEOCLAW_SESSION_SECRET（登入工作階段的簽章密鑰）
不設也會自動產生。團契碼存在資料庫 fellowships 表（`add-fellowship` 新增；未設時用
THEOCLAW_PASTOR_CODE，預設 1893）。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import re
import hmac
import html
import json
import os
import random
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from theoclaw.evals.human import (Item, calibration_sample, load_items,  # noqa: E402
                                  load_rubric, rating_record)
from human_scoring import db as db_mod  # noqa: E402
from theoclaw.common import denominations as denoms  # noqa: E402
from theoclaw.common.corpus import TAGS  # noqa: E402
from human_scoring.db import DB, import_files, run_key  # noqa: E402
from human_scoring.files_store import FileStore  # noqa: E402

RUBRIC_10 = ROOT / "config" / "human_rubric_10.yaml"   # 預設：一個 0–10 分；--rubric 可換回五項評分
ASSIGNMENT = HERE / "assignment.json"   # 評分名單與連結代碼；不要外流
CHAT_DIR = ROOT / "runs" / "pastor-chat"
STORAGE = "files"   # serve --storage: "files" (the layout evals read) or "db" (MySQL / SQLite; what the VPS runs)
SERMON_TIMEOUT = 600
WS_TIMEOUT = {"sermon_start": 360, "sermon_turn": 300, "sermon_draft": 420}   # 講章工作區各步驟的等候上限（秒）
WS_TURN_LIMIT = 20       # 每位牧者每天在講章工作區最多問幾次（開講章另計，每天 --sermon-daily-limit 篇）
WS_MAX_TRADITIONS = 3    # 開講章時最多勾幾個傳統（每多一個，研究多一個代理）


def sermon_engine():
    """The sermon pipeline: THEOCLAW_SERMON_ENGINE=langgraph uses the LangGraph experiment
    (experiments/langgraph_sermon, test server only); anything else, or langgraph not installed,
    the plain-Python pipeline (theoclaw.agent.sermon / workspace). Same functions, same records."""
    from types import SimpleNamespace
    if os.environ.get("THEOCLAW_SERMON_ENGINE", "").strip().lower() == "langgraph":
        try:
            from experiments.langgraph_sermon import engine as lg
            return SimpleNamespace(name="langgraph", prepare=lg.prepare, start=lg.start, turn=lg.turn, assemble=lg.assemble)
        except ImportError as e:
            sys.stderr.write(f"THEOCLAW_SERMON_ENGINE=langgraph but {e}; using the plain engine\n")
    from theoclaw.agent import sermon, workspace
    return SimpleNamespace(name="plain", prepare=sermon.prepare, start=workspace.start, turn=workspace.turn,
                           assemble=workspace.assemble)
PROJECT_ID = re.compile(r"^[0-9a-f]{12}$")                     # 講道預備要跑研究、寫作、查核，約 3 分鐘
METHODIST_KB = "methodist.en.deepseek-flash"   # 循道衛理知識庫（knowledge/ 底下）：講道集、日記、聖詩、規章、課程；
                                                # 平信徒與牧者共用。聖經辭典與原文工具只給牧者。
CHAT_TIMEOUT = 300                       # 秒；超過就告訴提問者失敗（背景的回答若之後完成仍會存檔）
CALL_TIMEOUT = 90                        # 秒；每一次呼叫模型的等候上限（卡住時重試，不會一直掛著）
CHAT_MODEL = "deepseek-flash"            # 提問模式預設模型；不跟 config/llm.yaml 走，換模型要明確指定
PAGE = HERE / "human-scoring.html"
MAX_BODY = 64 * 1024
# 宗派：記在提問與評分裡。頁面上可選有知識庫的傳統（theoclaw.common.denominations：循道衛理、路德宗、
# 浸信會、聖公會、加爾文宗），回答就用該傳統的知識庫和立場；其他選項只作記錄，回答以循道衛理立場為主。
DENOMINATIONS = [denoms.DEFAULT_LABEL, "循道衛理 Methodist", "聖公會 Anglican", "浸信會 Baptist", "長老會／改革宗 Presbyterian / Reformed",
                 "信義會 Lutheran", "五旬節／靈恩 Pentecostal / Charismatic", "天主教 Catholic", "東正教 Orthodox",
                 "無宗派 Non-denominational", "其他 Other"]
# 經文版本：每種頁面語言可選的版本，第一個是預設（不必另外提示模型）。只放公有領域的版本：
# NIV、ESV、NRSV 等有版權，沒有授權不能用。
PAGE_BIBLES = {"zh": ("cuv",), "en": ("web", "bsb", "kjv", "asv"), "de": ("lut", "elb")}
BIBLE_NAMES = {"web": "World English Bible", "bsb": "Berean Standard Bible", "kjv": "King James Version",
               "asv": "American Standard Version", "lut": "Luther 1912", "elb": "Elberfelder 1905"}
# 回答一律用提問的語言；讀者在英文、德文頁面選的版本，用於該語言的回答（中文回答一律和合本）
BIBLE_NOTE = "\n\n（經文版本：{notes}。）"
BIBLE_NOTE_ONE = {"en": "英文回答用 {name}，查經時 version 設為 {version}，標記寫 {tag}",
                  "de": "德文回答用 {name}，查經時 version 設為 {version}，標記寫 {tag}"}


def bible_prefs(bible) -> dict[str, str]:
    """The reader's Bible versions by answer language, defaults left out: {"en": "bsb"}. Takes the
    page's {"en": ..., "de": ...} or, from an older page, one version."""
    picks = bible.values() if isinstance(bible, dict) else [bible]
    return {lang: v for lang, versions in PAGE_BIBLES.items() for v in picks if v in versions[1:]}
SHARE_DAILY_LIMIT = 50     # links one person may make in a day (revoked ones count too)
SHARE_RATE_LIMIT = 20      # ratings one address may give on shared answers in an hour (addresses kept in memory only)
REVIEW_BELOW = 7           # 管理頁：低於此分（可用線）列出；有評語、或按「不好」的也列出
ADMIN_PAGE = HERE / "admin.html"
ADMIN_TOKEN_MIN = 24       # .env 的 THEOCLAW_ADMIN_TOKEN 至少這麼長才開啟管理頁；沒設就整個關閉（404）
SHARE_RATER = "share:"     # rater name of a shared-answer visitor: share:<hash of the browser's key>, never a name
RATINGS_PER_QUESTION = 2   # 每評分兩個回答，多一次提問機會（2026-10-26 新政策）；這些次數另外累積，不隨每天重置
RATING_BONUS_SINCE = "2026-10-27"  # 從這天起的評分才累積次數（之前的評分不追溯）
PASTOR_CODE = "1893"       # 團契碼（預設值；.env 的 THEOCLAW_PASTOR_CODE 可覆寫）：資料庫 fellowships 表建第一筆時用
GROUP_SEP = "·"            # rater name of a group member: 查經班·小明
_NICK = re.compile(r"^[^\x00-\x1f<>&\"'/\\·#]{1,20}$")
_KEY = re.compile(r"^[A-Za-z0-9_-]{16,64}$")  # a random key each browser makes once and keeps

SESSION_COOKIE = "theoclaw_session"
LOGIN_COOKIE = "theoclaw_login"  # the OAuth state, so only the browser that started the login can finish it
GOOGLE_PENDING_COOKIE = "theoclaw_google_pending"  # a verified first-time Google login waiting for a nickname
SESSION_DAYS = 30
LOGIN_TTL = 600          # a started Google login must come back within this many seconds
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_CLIENT_ID_RE = re.compile(r"^\d+-[A-Za-z0-9_-]+\.apps\.googleusercontent\.com$")
_INVISIBLE = re.compile(r"[\s\u200b-\u200f\u2060\ufeff]+")  # what copy-paste can add to a value

# 「主要問題」：評分人勾選答案的毛病，日後可直接變成回歸測試題
PROBLEMS = [
    {"key": "scripture_wrong", "label": "經文引錯或出處錯"},
    {"key": "scripture_memory", "label": "經文不是查來的（憑記憶寫）"},
    {"key": "wesley_invented", "label": "捏造或曲解衛斯理"},
    {"key": "fact_wrong", "label": "史實、教義或條文錯誤"},
    {"key": "not_honest", "label": "查不到卻沒有說明"},
    {"key": "layers_mixed", "label": "經文、註釋與推論混在一起"},
    {"key": "shallow", "label": "空泛、沒有幫助"},
    {"key": "off_topic", "label": "答非所問"},
    {"key": "too_long", "label": "太長或重複"},
    {"key": "language", "label": "語言問題（簡體、夾雜、不通順）"},
    {"key": "tradition", "label": "不符合循道衛理傳統"},
]


# ---------------------------------------------------------------- Google login (optional; sync only)
# Only a salted hash of the Google account id (sub) is stored — never an email, name or avatar.
# Scope "openid" asks Google for nothing but that id. The client id/secret live in the VPS .env only.

def _env_clean(name: str) -> str:
    return _INVISIBLE.sub("", os.environ.get(name, ""))


def admin_token() -> str:
    """The operator's token from .env (THEOCLAW_ADMIN_TOKEN); empty, so the admin page is off, when
    it is missing or too short to be safe."""
    t = _env_clean("THEOCLAW_ADMIN_TOKEN")
    return t if len(t) >= ADMIN_TOKEN_MIN else ""


def admin_ok(given: str | None) -> bool:
    t = admin_token()
    return bool(t) and hmac.compare_digest((given or "").strip().encode(), t.encode())


def google_config() -> dict | None:
    """The Google OAuth web client from .env, or None when it is not set up."""
    try:
        from theoclaw.llm.env import load_env
        load_env()
    except Exception:  # noqa: BLE001
        pass
    client_id = _env_clean("GOOGLE_CLIENT_ID")
    client_secret = _env_clean("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        return None
    return {"client_id": client_id, "client_secret": client_secret}


def google_id_problem(client_id: str) -> str:
    """What is obviously wrong with a client ID, in one line; "" when it looks like a real one."""
    if not client_id:
        return "沒有 client ID"
    if not client_id.endswith(".apps.googleusercontent.com"):
        return (f"client ID 結尾不是 .apps.googleusercontent.com（目前 {len(client_id)} 字，"
                "可能複製不完整或貼到了 secret）")
    if not GOOGLE_CLIENT_ID_RE.match(client_id):
        return "client ID 形狀不對（應像 123456789012-xxxx.apps.googleusercontent.com）"
    return ""


def google_client_check(client_id: str, redirect_uri: str) -> tuple[str, str]:
    """Ask Google's sign-in page whether it knows this client and redirect URI.

    No one signs in: Google answers with its own error page when the client is unknown
    ("invalid_client") or the redirect URI is not registered. Returns (state, message)
    where state is "ok", "client", "redirect" or "network"."""
    url = GOOGLE_AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": "openid", "prompt": "select_account",
    })
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (TheoClaw config check)"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            final, body = r.geturl(), r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        final, body = e.geturl(), e.read(2_000_000).decode("utf-8", "replace")
    except OSError as e:
        return "network", f"連不上 Google，稍後再試：{e}"
    low = (body + " " + final).lower()
    # Google's error page is long and puts the message deep inside; the final URL also carries
    # authError=<base64>, so decode it too before deciding.
    err = parse_qs(urlparse(final).query).get("authError", [""])[0]
    if err:
        try:
            low += " " + _b64d(err).decode("utf-8", "replace").lower()
        except ValueError:
            pass
    if "invalid_client" in low or "oauth client was not found" in low:
        return "client", ("Google 不認識這個 client ID：可能複製錯了、已經刪除，"
                          "或是在另一個專案重建過（重建後 ID 和 secret 都會換新的）。")
    if "redirect_uri_mismatch" in low:
        return "redirect", ("client ID 有效，但這個返回網址沒有登記在用戶端裡。"
                            f"請到 Google Cloud Console → 用戶端 → 已授權的重新導向 URI，加入：{redirect_uri}")
    return "ok", "client ID 與返回網址都被 Google 接受（這次沒有登入任何人）。"



def session_secret() -> bytes:
    """THEOCLAW_SESSION_SECRET, or a generated key kept outside the project so updates keep logins."""
    value = os.environ.get("THEOCLAW_SESSION_SECRET", "").strip()
    if value:
        return value.encode()
    path = Path.home() / ".theoclaw" / "session_secret"
    try:
        value = path.read_text(encoding="ascii").strip()
        if value:
            return value.encode()
    except OSError:
        pass
    value = secrets.token_urlsafe(48)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="ascii")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return value.encode()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_session(payload: dict, secret: bytes) -> str:
    body = _b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    return body + "." + sig


def unsign_session(value: str, secret: bytes) -> dict | None:
    try:
        body, sig = value.split(".", 1)
        want = _b64e(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, want):
            return None
        data = json.loads(_b64d(body))
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def google_sub_hash(sub: str, salt: bytes) -> str:
    """The only form in which a Google account id is ever kept: HMAC-SHA256 with the site salt."""
    return hmac.new(salt, (sub or "").encode("utf-8"), hashlib.sha256).hexdigest()


def _google_json(url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def exchange_google_code(code: str, verifier: str, redirect_uri: str, config: dict) -> str:
    """Authorisation code -> access token. The id_token is not needed."""
    body = urlencode({
        "code": code, "client_id": config["client_id"], "client_secret": config["client_secret"],
        "redirect_uri": redirect_uri, "grant_type": "authorization_code", "code_verifier": verifier,
    }).encode()
    data = _google_json(GOOGLE_TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded",
                                                 "Accept": "application/json"})
    token = data.get("access_token")
    if not token:
        raise ValueError("Google returned no access token")
    return token


def fetch_google_sub(access_token: str) -> str:
    """The signed-in account's id — with scope "openid" the userinfo endpoint returns only this."""
    data = _google_json(GOOGLE_USERINFO_URL, headers={"Authorization": f"Bearer {access_token}",
                                                      "Accept": "application/json"})
    sub = str(data.get("sub") or "")
    if not sub:
        raise ValueError("Google returned no sub")
    return sub


# ---------------------------------------------------------------- assignment

def _rel(p: Path) -> str:
    """Run folders inside the project are stored relative to it, so the assignment works on another machine."""
    p = Path(p).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


def _abs(s: str) -> Path:
    p = Path(s)
    return p if p.is_absolute() else ROOT / p


def prepare(run_dirs: list[str], raters: list[str], sample: int | None, flagged_by: str | None,
            path: Path = ASSIGNMENT) -> dict:
    """Pick the answers, give each rater a secret code and an own shuffled order."""
    items = load_items(run_dirs)
    if sample:
        items = calibration_sample(items, sample, flagged_by)
    entries = [{"id": it.item_id, "run_dir": _rel(it.run_dir), "task_id": it.key[0],
                "run_index": it.key[1]} for it in items]
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"raters": {}}
    rater_codes = {c: r for c, r in old.get("raters", {}).items() if r.get("group")}  # group links survive
    for name in raters:
        code = next((c for c, r in old.get("raters", {}).items() if r["name"] == name), None) or secrets.token_urlsafe(9)
        order = [e["id"] for e in entries]
        random.Random(code).shuffle(order)
        rater_codes[code] = {"name": name, "order": order}
    data = {"items": entries, "raters": rater_codes}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


ROLES = ("lay", "pastor")  # 平信徒連結只能提問；牧者連結另有講道預備，也只有它用得到牧者參考資料


def add_group(name: str, path: Path = ASSIGNMENT, role: str = "lay", db: DB | None = None) -> str:
    """Add (or find) a shared group link in the assignment (and the database); returns its code."""
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"items": [], "raters": {}}
    for code, r in {**data["raters"], **(db.links() if db is not None else {})}.items():
        if r.get("group") and r["name"] == name:
            return code
    code = secrets.token_urlsafe(9)
    data["raters"][code] = {"name": name, "order": [], "group": True, "role": role}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if db is not None:
        db.put_link(code, data["raters"][code])
    return code


class Store:
    """Links, answers, ratings, sermon projects and costs in the chosen storage (plain files, the
    default, or the database); the blind-scoring answers (packaged eval runs) and the questions
    asked here are also held in memory."""

    def __init__(self, path: Path = ASSIGNMENT, chat: dict | None = None, chat_dir: Path | None = None,
                 rubric: Path = RUBRIC_10, db=None, storage: str | None = None):
        chat_dir = chat_dir or CHAT_DIR
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"items": [], "raters": {}}
        run_dirs = sorted({_abs(e["run_dir"]) for e in data["items"]})
        if db is None and (storage or STORAGE) == "files":
            db = FileStore(path, chat_dir)
            for d in run_dirs:
                db.register(d)
        elif db is None:
            db = DB(sqlite_file=chat_dir / "theoclaw.db")
        self.db = db
        if isinstance(db, DB):
            # files from before the database, or written by the file-based server since, and links
            # added with `prepare`/`group`: brought in (what is already there is skipped)
            imported = import_files(self.db, path, chat_dir, run_dirs)
            if any(imported.values()):
                sys.stderr.write(f"imported into the database: {imported}\n")
            for code, entry in data["raters"].items():  # a re-run `prepare` changes a rater's order
                if not entry.get("group"):
                    self.db.put_link(code, entry)
        self.raters = self.db.links()
        self.rubric = load_rubric(rubric)
        self.items: dict[str, Item] = {}
        # Items are keyed by the id written in the assignment, not recomputed: Item.item_id hashes
        # the folder's absolute path, which differs on the server the assignment is copied to.
        by_dir: dict[str, dict] = {}
        for e in data["items"]:
            by_dir.setdefault(e["run_dir"], {})[(e["task_id"], e["run_index"])] = e["id"]
        for d, ids in by_dir.items():
            for it in load_items([_abs(d)]):
                if it.key in ids:
                    self.items[ids[it.key]] = it
        self.lock = threading.Lock()
        self.chat = chat  # {"model", "daily_limit", "budget_usd"} or None
        self.chat_dir = chat_dir
        self.jobs: dict[str, dict] = {}
        self._enter_fails: dict[str, list[float]] = {}  # address -> times of wrong fellowship codes (memory only)
        self._share_hits: dict[str, list[float]] = {}   # address -> times of share-page ratings (memory only)
        self.owner: dict[str, str] = {}  # chat item id -> rater name
        self.google = google_config()
        self._secret: bytes | None = None
        self.pending: dict[str, dict] = {}  # OAuth state -> {created, verifier, redirect_uri, bind}
        self._local = threading.local()     # per-request: the signed-in account's name, if any
        if not self.db.fellowships():  # the fellowship code the front page asks for (THEOCLAW_PASTOR_CODE overrides)
            self.db.put_fellowship(os.environ.get("THEOCLAW_PASTOR_CODE", "").strip() or PASTOR_CODE, "團契", "pastor")
        for rec in self.db.answers():
            if rec.get("outcome") != "api_error" and rec.get("final_text"):
                it = Item(chat_dir, rec)
                self.items[it.item_id] = it
                self.owner[it.item_id] = rec.get("asked_by", "")
        self._by_key = {(run_key(it.run_dir, chat_dir), *it.key): i for i, it in self.items.items()}

    def rater(self, code: str) -> dict | None:
        r = self.raters.get(code or "")
        if r is None and code:  # a link added on the server (`group`) since this process started
            self.raters = self.db.links()
            r = self.raters.get(code)
        return r

    # ------------------------------------------------------------ identity: anonymous or signed in
    def set_session(self, name: str | None) -> None:
        """The handler sets this at each request: the account behind the session cookie, if any."""
        self._local.session_name = name

    @property
    def _session_name(self) -> str | None:
        return getattr(self._local, "session_name", None)

    def who(self, code: str, nick=None) -> dict | None:
        """The rater behind a request. A signed-in account first (its name, wherever the browser
        is). A personal link is the rater. On a group link a person is their nickname plus the
        private key their browser made (sent as (nick, key)): two people who pick the same nickname
        are still two people and never see each other's questions. Recorded as 「群組·暱稱#xxxxxxxx」
        (a hash of the key, not the key). None: a group link without a valid nickname or key yet."""
        name = self._session_name
        if name:
            u = self._user(name)
            # The account is the same everywhere; the link chosen on the front page decides the
            # mode, so a member who signs in can switch to pastor tools without losing any records.
            link = self.rater(code)
            if link is None:
                role = u.get("role", "lay")
            elif link.get("group"):
                role = link.get("role", "lay")
            else:
                role = "pastor"  # a personal link is the pastor's
            return {"name": name, "nick": u["nick"], "order": [], "group": u.get("group"),
                    "role": role, "account": True}
        r = self.raters[code]
        if not r.get("group"):
            return r
        key = None
        if isinstance(nick, tuple):
            nick, key = nick
            if not _KEY.match(key or ""):
                return None
        nick = (nick or "").strip()
        if not _NICK.match(nick):
            return None
        tag = "#" + hashlib.sha256(key.encode()).hexdigest()[:8] if key else ""
        return {"name": f"{r['name']}{GROUP_SEP}{nick}{tag}", "nick": nick, "order": [], "group": r["name"],
                "role": r.get("role", "lay")}

    # ------------------------------------------------------------ Google accounts: bind & merge
    @property
    def secret(self) -> bytes:
        if self._secret is None:
            self._secret = session_secret()
        return self._secret

    def google_salt(self) -> bytes:
        """THEOCLAW_GOOGLE_SALT, else the session secret (a random site key, never stored in the project)."""
        return os.environ.get("THEOCLAW_GOOGLE_SALT", "").strip().encode() or self.secret

    def begin_google_login(self, bind: str, redirect_uri: str, code: str = "") -> str:
        """Starts the Google redirect; ``code`` is the link the person came on, to return them there."""
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = _b64e(hashlib.sha256(verifier.encode()).digest())
        now = time.time()
        with self.lock:
            self.pending = {s: p for s, p in self.pending.items() if now - p["created"] < LOGIN_TTL}
            if len(self.pending) >= 500:  # a cap, so a flood cannot grow memory without bound
                for s in sorted(self.pending, key=lambda s: self.pending[s]["created"])[:len(self.pending) - 499]:
                    self.pending.pop(s, None)
            self.pending[state] = {"created": now, "verifier": verifier, "redirect_uri": redirect_uri,
                                   "bind": bind, "code": code}
        return GOOGLE_AUTH_URL + "?" + urlencode({
            "client_id": self.google["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
            "scope": "openid", "state": state, "code_challenge": challenge,
            "code_challenge_method": "S256", "prompt": "select_account",
        })

    def take_pending(self, state: str | None) -> dict | None:
        if not state:
            return None
        with self.lock:
            pending = self.pending.pop(state, None)
        if pending is None or time.time() - pending["created"] > LOGIN_TTL:
            return None
        return pending

    def bind_google(self, sub_hash: str, bind_name: str) -> tuple[str | None, str | None, int]:
        """Bind a Google identity to the person on this browser. A first login needs a nickname
        (error "newname"); an existing account logs in under its own name. A later login on another
        browser merges that browser's anonymous records (rename) into the account.
        Returns (name, error, moved)."""
        if not sub_hash:
            return None, "failed", 0
        with self.lock:
            acct = self.db.google_account(sub_hash)
            moved = 0
            if acct is None:
                if not bind_name:
                    return None, "newname", 0
                self.db.put_google_account(sub_hash, bind_name)
                name = bind_name
            else:
                name = acct["name"]
                if bind_name and name != bind_name:
                    moved = self.db.rename_identity(bind_name, name)
                    for i, owner in list(self.owner.items()):
                        if owner == bind_name:
                            self.owner[i] = name
                            self.items[i].trace["asked_by"] = name
        return name, None, moved

    def google_pending_value(self, sub_hash: str, code: str) -> str:
        """A verified Google login that still needs a first-time nickname. Only the keyed hash of
        the Google id is kept, short-lived and HttpOnly; the second step binds it to the chosen name."""
        return sign_session({"v": 1, "h": sub_hash, "t": code or "", "exp": int(time.time()) + LOGIN_TTL},
                            self.secret)

    def google_pending(self, value: str | None) -> dict | None:
        if not value:
            return None
        data = unsign_session(value, self.secret)
        if not data or int(data.get("exp") or 0) < time.time() or not data.get("h"):
            return None
        return data

    def issue_session(self, sub_hash: str) -> str:
        exp = int(time.time()) + SESSION_DAYS * 86400
        return sign_session({"v": 1, "h": sub_hash, "exp": exp}, self.secret)

    def session_account(self, value: str | None) -> dict | None:
        """The account named in a valid session cookie (None when logged out or expired)."""
        if not value:
            return None
        data = unsign_session(value, self.secret)
        if not data or int(data.get("exp") or 0) < time.time():
            return None
        acct = self.db.google_account(str(data.get("h") or ""))
        return acct

    @staticmethod
    def is_pastor(r: dict) -> bool:
        """Personal links are the pastors' (and the project owner's); a group link by its role."""
        return not r.get("group") or r.get("role") == "pastor"

    def done(self, name: str) -> dict[str, dict]:
        """item id -> latest rating by this rater."""
        out = {}
        for r in self.db.ratings(rater=name):
            item_id = self._by_key.get((r["_run_dir"], r["task_id"], r["run_index"]))
            if item_id:
                out[item_id] = r
        return out

    def state(self, code: str, nick: str | None = None) -> dict:
        r = self.who(code, nick)
        if r is None:
            return {"need_name": True, "group": self.raters[code]["name"], "denominations": DENOMINATIONS,
                    "traditions": self.traditions(),
                    "pastor": self.is_pastor(self.raters[code]), "google": self.google is not None}
        done = self.done(r["name"])
        chat = None
        if self.chat:
            mine = sorted((i for i, n in self.owner.items() if n == r["name"]),
                          key=lambda i: self.items[i].trace.get("asked_at", ""))
            quota = self._quota(r["name"])
            chat = {"remaining_today": quota["daily_left"] + quota["bonus_left"],
                    "daily_left": quota["daily_left"], "bonus_left": quota["bonus_left"],
                    "ratings_to_bonus": quota["ratings_to_bonus"],  # scores still needed for the next earned question
                    "open": self._spent() < self.chat["budget_usd"],
                    "questions": [{"id": i, "prompt": self.items[i].trace["prompt"][:80], "rated": i in done,
                                   "kind": self.items[i].trace.get("kind", "question")} for i in mine]}
            convs: dict[str, dict] = {}
            for i in mine:
                t = self.items[i].trace
                if t.get("kind", "question") != "question":
                    continue
                c = convs.setdefault(t.get("conv") or i, {"id": t.get("conv") or i, "title": t["prompt"][:60],
                                                          "turns": 0, "unrated": 0, "updated": ""})
                c["turns"] += 1
                c["unrated"] += i not in done
                c["updated"] = max(c["updated"], str(t.get("asked_at", "")))
            chat["conversations"] = sorted(convs.values(), key=lambda c: c["updated"], reverse=True)
            if self.is_pastor(r) and self.chat.get("sermon_daily_limit"):
                chat["sermon"] = {"remaining_today": max(0, self.chat["sermon_daily_limit"] - self._today(r["name"], "sermon_start"))}
        return {"rater": r.get("nick", r["name"]), "order": r["order"], "done": sorted(i for i in done if i in r["order"]),
                "problems": PROBLEMS, "chat": chat, "denominations": DENOMINATIONS, "traditions": self.traditions(),
                "consented": self.db.consented(r["name"]),
                "google": self.google is not None, "account": bool(r.get("account")), "pastor": self.is_pastor(r),
                "rubric": {"scale": self.rubric["scale"], "verdict": self.rubric["verdict"],
                           "allow_na": self.rubric.get("allow_na", True), "anchors": self.rubric.get("anchors", []),
                           "dimensions": [{k: d[k] for k in ("key", "name", "question")} for d in self.rubric["dimensions"]]}}

    def item(self, code: str, item_id: str, nick: str | None = None) -> dict | None:
        r = self.who(code, nick)
        if r is None or not self._allowed(r, item_id):
            return None
        t = self.items[item_id].trace
        calls = [{"name": c["name"], "input": c["input"], "output": c["output"], "is_error": c["is_error"]}
                 for s in t["steps"] for c in s["tool_calls"]]
        prev = self.done(r["name"]).get(item_id)
        chat = item_id in self.owner
        extra = {k: t[k] for k in ("kind", "briefs", "word_study", "check_summary", "revised", "project", "ask", "lang") if k in t}
        return {**extra, "id": item_id, "chat": chat,
                "position": None if chat else r["order"].index(item_id) + 1, "total": len(r["order"]),
                "prompt": t["prompt"], "tools": calls, "answer": t.get("final_text") or "（沒有回答）",
                "previous": None if prev is None else {k: prev.get(k) for k in ("scores", "verdict", "comment", "problems")}}

    def rate(self, code: str, body: dict, nick: str | None = None) -> str | None:
        """Validate and save one rating; returns an error message or None. A quick rating (a thumb
        or a 0-10 tap) and a skip are recorded with the method used and how long the answer had been
        visible; a skip marks "no opinion", not a score. A comment with no score is a note on its
        own (method "note"): an opinion or an awkward sentence, which a number cannot carry. A
        comment typed next to a quick tap is kept with that tap, so the latest record keeps both."""
        r = self.who(code, nick)
        if r is None:
            return "請先輸入您的稱呼"
        item = self.items.get(body.get("id"))
        if item is None or not self._allowed(r, body.get("id")):
            return "找不到這一題"
        chat = body.get("id") in self.owner
        if chat:
            consent = self._consent_error(r)
            if consent:
                return consent
        skip = bool(body.get("skip"))
        quick = body.get("quick") if body.get("quick") in ("up", "down", "score") else None
        comment = str(body.get("comment") or "")[:2000]
        note = not skip and not quick and not (body.get("scores") or {}) and bool(comment.strip())
        method = "skip" if skip else ("quick" if quick else ("note" if note else "detailed"))
        scores: dict = {}
        verdict: bool | None = None
        if not skip and not note:
            if quick == "up":
                verdict = True
            elif quick == "down":
                verdict = False
            else:
                lo, hi = self.rubric["scale"]["min"], self.rubric["scale"]["max"]
                for d in self.rubric["dimensions"]:
                    v = (body.get("scores") or {}).get(d["key"], "missing")
                    if v == "missing":
                        return f"「{d['name']}」還沒有評分"
                    if v is None and not self.rubric.get("allow_na", True):
                        return f"「{d['name']}」需要打分"
                    if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi):
                        return f"「{d['name']}」的分數無效"
                    scores[d["key"]] = v
                auto = self.rubric["verdict"].get("auto_min")
                verdict = (scores[self.rubric["dimensions"][0]["key"]] >= auto) if auto is not None else body.get("verdict")
                if verdict not in (True, False):
                    return "請選擇總評"
        try:
            elapsed = min(max(float(body.get("elapsed")), 0.0), 86400.0) if body.get("elapsed") is not None else None
        except (TypeError, ValueError):
            elapsed = None
        keys = {p["key"] for p in PROBLEMS}
        problems = [] if (skip or quick or note) else [p for p in body.get("problems") or [] if p in keys]
        if skip:
            comment = ""
        mode = "blind" if not chat else ("own" if self.owner.get(body.get("id")) == r["name"] else "group")
        extra = {"problems": problems, "via": "human_server", "mode": mode, "method": method, "elapsed_s": elapsed}
        if quick in ("up", "down"):
            extra["quick"] = quick
        if body.get("denomination") in DENOMINATIONS:
            extra["denomination"] = body["denomination"]
        rec = rating_record(item, r["name"], scores, verdict, comment, blind=not chat, rubric=self.rubric, extra=extra)
        with self.lock:
            self.db.add_rating(run_key(item.run_dir, self.chat_dir), rec)
            self.db.touch_user(r, extra.get("denomination"))
        return None

    # ------------------------------------------------------------ chat mode

    def _allowed(self, r: dict, item_id: str) -> bool:
        if item_id not in self.items:
            return False
        # Private like a pastoral conversation: only one's own questions, never anyone else's.
        return item_id in r["order"] or self.owner.get(item_id) == r["name"]

    def _chat_traces(self) -> list[dict]:
        return [self.items[i].trace for i in self.owner]

    def _costs(self) -> list[dict]:
        return self.db.costs()

    def _spent(self) -> float:
        return sum(t.get("cost_usd") or 0.0 for t in self._chat_traces()) + sum(c["cost_usd"] for c in self._costs())

    def _today(self, name: str, kind: str = "question") -> int:
        today = time.strftime("%Y%m%d")
        asked = sum(1 for t in self._chat_traces()
                    if t.get("asked_by") == name and str(t.get("asked_at", "")).startswith(today)
                    and t.get("kind", "question") == kind)
        asked += sum(1 for c in self._costs() if c["by"] == name and c["kind"] == kind and c["at"].startswith(today))
        running = sum(1 for j in self.jobs.values()
                      if j["name"] == name and j["status"] == "running" and j.get("kind", "question") == kind)
        return asked + running

    def _scored(self, name: str) -> int:
        """Answers this person has scored since RATING_BONUS_SINCE (a thumb, a tap or a full rating;
        not a skip or a note alone); each answer counts once, however often it was re-scored."""
        return sum(1 for r in self.db.ratings(rater=name)
                   if str(r.get("rated_at", "")) >= RATING_BONUS_SINCE and r.get("method") not in ("skip", "note"))

    def _asked_by_day(self, name: str) -> dict[str, int]:
        """Questions asked per day (YYYYMMDD), counted as _today counts them; running ones are today's."""
        days: dict[str, int] = {}
        for t in self._chat_traces():
            if t.get("asked_by") == name and t.get("kind", "question") == "question":
                d = str(t.get("asked_at", ""))[:8]
                days[d] = days.get(d, 0) + 1
        for c in self._costs():
            if c["by"] == name and c["kind"] == "question":
                days[c["at"][:8]] = days.get(c["at"][:8], 0) + 1
        today = time.strftime("%Y%m%d")
        days[today] = days.get(today, 0) + sum(1 for j in self.jobs.values() if j["name"] == name
                                               and j["status"] == "running" and j.get("kind", "question") == "question")
        return days

    def _quota(self, name: str) -> dict:
        """The day's fixed questions and the earned ones, kept apart: each day's questions use the
        daily limit first, and only those beyond it use earned questions. Earned questions (one per
        RATINGS_PER_QUESTION answers scored) do not expire, so scoring right away loses nothing."""
        daily = self.chat["daily_limit"]
        days = self._asked_by_day(name)
        since = RATING_BONUS_SINCE.replace("-", "")
        used = sum(max(0, n - daily) for d, n in days.items() if d >= since)
        scored = self._scored(name)
        return {"daily_left": max(0, daily - days.get(time.strftime("%Y%m%d"), 0)),
                "bonus_left": max(0, scored // RATINGS_PER_QUESTION - used),
                "ratings_to_bonus": RATINGS_PER_QUESTION - scored % RATINGS_PER_QUESTION}

    def _today_group(self, group: str) -> int:
        today = time.strftime("%Y%m%d")
        asked = sum(1 for t in self._chat_traces()
                    if str(t.get("asked_by", "")).startswith(group + GROUP_SEP) and str(t.get("asked_at", "")).startswith(today))
        return asked + sum(1 for j in self.jobs.values() if j["name"].startswith(group + GROUP_SEP) and j["status"] == "running")

    def _conv_turns(self, r: dict, conv: str) -> list[str]:
        """This person's items in one conversation, oldest first (an item without a conversation is its own)."""
        return sorted((i for i, n in self.owner.items()
                       if n == r["name"] and self.items[i].trace.get("kind", "question") == "question"
                       and (self.items[i].trace.get("conv") or i) == conv),
                      key=lambda i: self.items[i].trace.get("asked_at", ""))

    def conversation(self, code: str, conv: str, nick=None) -> dict | None:
        r = self.who(code, nick)
        if r is None:
            return None
        ids = self._conv_turns(r, conv)
        if not ids:
            return None
        done = self.done(r["name"])
        shared = self._shared(r["name"])
        return {"id": conv, "turns": [{"id": i, "ask": self.items[i].trace.get("prompt", ""),
                                       "reply": self.items[i].trace.get("final_text") or "", "rated": i in done,
                                       "lang": self.items[i].trace.get("lang"),
                                       "share": shared.get(self.items[i].trace["task_id"]),
                                       "votes": self.votes(i) if self.items[i].trace["task_id"] in shared else None}
                                      for i in ids]}

    # ------------------------------------------------------------ sharing one answer
    def _shared(self, name: str) -> dict[str, str]:
        """task id -> the working share token of each answer this person shared."""
        return {s["task_id"]: s["token"] for s in self.db.shares(name) if not s.get("revoked_at")}

    def _own_question(self, r: dict, item_id: str) -> Item | None:
        """One of this person's own questions (not a sermon step, never someone else's)."""
        it = self.items.get(item_id or "")
        if it is None or self.owner.get(item_id) != r["name"] or it.trace.get("kind", "question") != "question":
            return None
        return it

    def share(self, code: str, item_id: str, nick=None) -> dict:
        """A read-only link to one answer: {"token"} or {"error"}. The same answer shared again
        gives back the link it already has."""
        r = self.who(code, nick)
        if r is None:
            return {"error": "請先輸入您的稱呼"}
        it = self._own_question(r, item_id)
        if it is None:
            return {"error": "找不到這個回答"}
        with self.lock:
            mine = self.db.shares(r["name"])
            task = it.trace["task_id"]
            for s in mine:
                if s["task_id"] == task and not s.get("revoked_at"):
                    return {"token": s["token"]}
            today = time.strftime("%Y%m%d")
            if sum(1 for s in mine if str(s.get("created", "")).startswith(today)) >= SHARE_DAILY_LIMIT:
                return {"error": "今天分享的次數已達上限，請明天再來"}
            token = secrets.token_urlsafe(16)
            self.db.add_share(token, task, r["name"])
        return {"token": token}

    def unshare(self, code: str, item_id: str, nick=None) -> dict:
        r = self.who(code, nick)
        if r is None:
            return {"error": "請先輸入您的稱呼"}
        it = self._own_question(r, item_id)
        if it is None:
            return {"error": "找不到這個回答"}
        with self.lock:
            for s in self.db.shares(r["name"]):
                if s["task_id"] == it.trace["task_id"] and not s.get("revoked_at"):
                    self.db.revoke_share(s["token"])
        return {"ok": True}

    def _share_item(self, token: str) -> str | None:
        """The item id behind a working share link; None when revoked or unknown."""
        s = self.db.share(token) if token else None
        if s is None or s.get("revoked_at"):
            return None
        for i, n in self.owner.items():
            if self.items[i].trace.get("task_id") == s["task_id"] and n == s["owner"]:
                return i
        return None

    def shared(self, token: str) -> dict | None:
        """What a share link shows: the question and the answer, nothing else (no name, no other
        turn, no score or model). None for a revoked or unknown token; each view is counted."""
        i = self._share_item(token)
        if i is None:
            return None
        t = self.items[i].trace
        with self.lock:
            self.db.view_share(token)
        return {"ask": t.get("prompt", ""), "reply": t.get("final_text") or "", "lang": t.get("lang") or "zh"}

    @staticmethod
    def share_rater(key: str) -> str:
        return SHARE_RATER + hashlib.sha256(("share|" + key).encode()).hexdigest()[:12]

    def votes(self, item_id: str, rater: str | None = None) -> dict:
        """How an answer was scored: everyone's latest rating (the asker's own and share visitors';
        never blind scoring), as counts only, never who. ``mine``: this rater's own, if any."""
        it = self.items[item_id]
        hist, up, down, mine = [0] * 11, 0, 0, None
        for r in self.db.ratings(run_dir=run_key(it.run_dir, self.chat_dir)):
            if (r["task_id"], r["run_index"]) != it.key or r.get("mode") == "blind" or r.get("method") in ("skip", "note"):
                continue
            v = (r.get("scores") or {}).get("overall")
            if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10:
                hist[v] += 1
            elif r.get("quick") == "up":
                up += 1
            elif r.get("quick") == "down":
                down += 1
            else:
                continue
            if rater and r["rater"] == rater:
                mine = {"score": v if isinstance(v, int) else None, "quick": r.get("quick"), "comment": r.get("comment") or ""}
        n = sum(hist)
        return {"count": n + up + down, "scored": n, "mean": round(sum(k * c for k, c in enumerate(hist)) / n, 1) if n else None,
                "hist": hist, "up": up, "down": down, "mine": mine}

    def review(self, below: int = REVIEW_BELOW) -> list[dict]:
        """For the operator page only: every latest rating that scored an answer under ``below``,
        gave a thumb down or wrote a comment, with the question and the answer; newest first.
        With THEOCLAW_REVIEW_DB in .env (a read-only account on the production database, so the test
        server can show the real feedback) both are read from there, never written."""
        labels = {p["key"]: p["label"] for p in PROBLEMS}
        url = os.environ.get("THEOCLAW_REVIEW_DB", "").strip()
        if url:
            if getattr(self, "_review_db", None) is None or self._review_db[0] != url:
                self._review_db = (url, DB.read_only(url))
            src = self._review_db[1]
            traces = {(a.get("task_id"), a.get("run_index", 0)): a for a in src.answers()}
            trace = lambda r: traces.get((r["task_id"], r["run_index"])) if r["_run_dir"] == db_mod.CHAT_RUN else None
        else:
            src = self.db
            def trace(r):
                it = self.items.get(self._by_key.get((r["_run_dir"], r["task_id"], r["run_index"])) or "")
                return it.trace if it else None
        out = []
        for r in src.ratings():
            v = (r.get("scores") or {}).get("overall")
            score = v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            comment = (r.get("comment") or "").strip()
            low = score is not None and score < below
            if not (low or r.get("quick") == "down" or comment):
                continue
            t = trace(r) or {}
            rater = r.get("rater") or ""
            out.append({"rated_at": r.get("rated_at") or "", "rater": "分享訪客" if rater.startswith(SHARE_RATER) else rater,
                        "mode": r.get("mode") or ("blind" if r.get("blind") else ""), "score": score,
                        "quick": r.get("quick"), "low": low or r.get("quick") == "down", "comment": comment,
                        "problems": [labels.get(p, p) for p in r.get("problems") or [] if isinstance(p, str)], "run": r["_run_dir"], "task_id": r["task_id"],
                        "asked_by": t.get("asked_by") or "", "asked_at": t.get("asked_at") or "",
                        "kind": t.get("kind") or "", "lang": t.get("lang") or r.get("lang") or "",
                        "model": t.get("model") or "", "question": t.get("prompt") or "",
                        "answer": t.get("final_text") or ""})
        return sorted(out, key=lambda x: x["rated_at"], reverse=True)

    def share_votes(self, token: str, key: str) -> dict | None:
        """The distribution, only once this browser has rated (so it cannot sway the rating)."""
        i = self._share_item(token)
        if i is None:
            return None
        if not _KEY.match(key or ""):
            return {"mine": None}
        v = self.votes(i, self.share_rater(key))
        return v if v["mine"] else {"mine": None}

    def rate_shared(self, token: str, body: dict, client: str = "") -> dict:
        """A visitor's rating of a shared answer: a thumb or 0-10, with an optional comment. One per
        browser (its key): rating again replaces it. Returns the distribution, or {"error"}."""
        i = self._share_item(token)
        if i is None:
            return {"error": "這個分享已取消，或者不存在。"}
        key = str(body.get("key") or "")
        if not _KEY.match(key):
            return {"error": "評分失敗，請重新整理頁面再試"}
        quick = body.get("quick") if body.get("quick") in ("up", "down", "score") else None
        v = (body.get("scores") or {}).get("overall")
        if quick is None or (quick == "score" and not (isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10)):
            return {"error": "請選一個分數"}
        now = time.time()
        with self.lock:
            hits = self._share_hits.setdefault(client, [])
            hits[:] = [t for t in hits if now - t < 3600]
            if len(hits) >= SHARE_RATE_LIMIT:
                return {"error": "評分太頻繁，請稍後再試"}
            hits.append(now)
        try:
            elapsed = min(max(float(body.get("elapsed")), 0.0), 86400.0) if body.get("elapsed") is not None else None
        except (TypeError, ValueError):
            elapsed = None
        item = self.items[i]
        scores = {"overall": v} if quick == "score" else {}
        verdict = (v >= self.rubric["verdict"]["auto_min"]) if quick == "score" and self.rubric["verdict"].get("auto_min") is not None \
            else (quick == "up" if quick in ("up", "down") else None)
        extra = {"problems": [], "via": "human_server", "mode": "share", "method": "quick", "elapsed_s": elapsed,
                 "share": token}
        if quick in ("up", "down"):
            extra["quick"] = quick
        rater = self.share_rater(key)
        rec = rating_record(item, rater, scores, verdict, str(body.get("comment") or "")[:2000], blind=False,
                            rubric=self.rubric, extra=extra)
        with self.lock:
            self.db.add_rating(run_key(item.run_dir, self.chat_dir), rec)
        return self.votes(i, rater)

    def ask(self, code: str, question: str, runner=None, nick: str | None = None,
            denomination: str | None = None, conv: str | None = None, lang: str | None = None,
            bible: str | None = None) -> dict:
        """Start answering in the background; returns {"job": id} or {"error": ...}. With conv, the
        question continues that conversation and is answered with its earlier turns. bible is the
        Bible version the reader picked for the page's language (PAGE_BIBLES); others are ignored."""
        if not self.chat:
            return {"error": "提問模式沒有開啟"}
        r = self.who(code, nick)
        if r is None:
            return {"error": "請先輸入您的稱呼"}
        err = self._consent_error(r)
        if err:
            return {"error": err}
        question = (question or "").strip()
        if not 2 <= len(question) <= 3000:
            return {"error": "問題請在 2 到 3000 字之間"}
        with self.lock:
            if self._spent() >= self.chat["budget_usd"]:
                return {"error": "本次測試的提問額度已用完，謝謝您的參與"}
            quota = self._quota(r["name"])
            if quota["daily_left"] + quota["bonus_left"] <= 0:
                return {"error": f"今天已問了 {self._today(r['name'])} 題，請明天再來；每評分 {RATINGS_PER_QUESTION} 個回答，可以多問一題"}
            group_limit = self.chat.get("group_daily_limit")
            if r.get("group") and group_limit and self._today_group(r["group"]) >= group_limit:
                return {"error": "今天團契的提問額度已用完，請明天再來"}
            history = []
            if conv:
                ids = self._conv_turns(r, str(conv))
                if not ids:
                    return {"error": "找不到這個對話"}
                history = [(self.items[i].trace.get("prompt", ""), self.items[i].trace.get("final_text") or "")
                           for i in ids]
            conv = str(conv) if conv else secrets.token_hex(6)
            job = secrets.token_hex(6)
            self.jobs[job] = {"name": r["name"], "status": "running", "item": None, "error": None,
                              "started": time.time(), "conv": conv}
        denom = denomination if denomination in DENOMINATIONS else None
        from theoclaw.agent.conversation import follow_up_prompt
        prompt = follow_up_prompt(history, question)
        # the answer is in the question's language, whatever the page's; the page's Bible picks
        # apply to answers in their language
        prefs = bible_prefs(bible)
        if prefs:
            prompt += BIBLE_NOTE.format(notes="；".join(
                BIBLE_NOTE_ONE[l].format(name=BIBLE_NAMES[v], version=v, tag=TAGS[v]) for l, v in prefs.items()))

        def run(_q):
            from theoclaw.agent.quotes import answer_language
            rec = (runner or (lambda p: self._run_agent(p, prefs or None, denom)))(prompt)
            text = rec.get("final_text") or ""
            rec.update(prompt=question, conv=conv, turn=len(history) + 1,  # shown and graded as the person asked it
                       lang=answer_language(text) if text else (lang if lang in ("en", "de") else "zh"))
            if prefs.get(rec["lang"]):
                rec["bible"] = prefs[rec["lang"]]
            return rec

        threading.Thread(target=self._answer, args=(job, r["name"], question, run, denom), daemon=True).start()
        return {"job": job, "conv": conv}

    def sermon(self, code: str, body: dict, runner=None, nick: str | None = None) -> dict:
        """Start a sermon preparation (pastors' personal links only)."""
        if not self.chat or not self.chat.get("sermon_daily_limit"):
            return {"error": "講道預備沒有開啟"}
        r = self.who(code, nick)
        if r is None or not self.is_pastor(r):
            return {"error": "講道預備只開放給牧者連結"}
        f = {k: str(body.get(k) or "").strip() for k in ("passage", "theme", "audience", "length", "notes")}
        if not 2 <= len(f["passage"]) <= 60:
            return {"error": "請填寫經文（例如：路加福音 15:11-32）"}
        if any(len(v) > 300 for v in f.values()):
            return {"error": "每一欄請在 300 字以內"}
        with self.lock:
            if self._spent() >= self.chat["budget_usd"]:
                return {"error": "本次測試的額度已用完，謝謝您的參與"}
            if self._today(r["name"], "sermon") >= self.chat["sermon_daily_limit"]:
                return {"error": f"今天已預備了 {self.chat['sermon_daily_limit']} 篇，請明天再來"}
            job = secrets.token_hex(6)
            self.jobs[job] = {"name": r["name"], "status": "running", "item": None, "error": None,
                              "started": time.time(), "kind": "sermon", "timeout": SERMON_TIMEOUT}
        tradition = body.get("denomination") if body.get("denomination") in DENOMINATIONS else None
        run = runner or (lambda _q: self._run_sermon(f, tradition))
        from theoclaw.agent.sermon import request_text
        question = request_text(f["passage"], f["theme"], f["audience"], f["length"], f["notes"])
        threading.Thread(target=self._answer, args=(job, r["name"], question, run, body.get("denomination") if body.get("denomination") in DENOMINATIONS else None),
                         daemon=True).start()
        return {"job": job}

    def _run_sermon(self, f: dict, denomination: str | None = None) -> dict:
        d = denoms.get(denomination)
        return sermon_engine().prepare(f["passage"], theme=f["theme"], audience=f["audience"], length=f["length"], notes=f["notes"],
                       model=self.chat["model"], kb=self.kb_for(d), denomination=d.key)

    # ------------------------------------------------------------ sermon workspace (pastors)

    def _project(self, r: dict, pid: str) -> dict | None:
        if not PROJECT_ID.match(pid or ""):
            return None
        p = self.db.project(pid)
        return p if p and p.get("owner") == r["name"] else None

    def _save_project(self, p: dict) -> None:
        self.db.save_project(p)

    def _ws_rater(self, code: str, nick: str | None) -> tuple[dict | None, str | None]:
        if not self.chat or not self.chat.get("sermon_daily_limit"):
            return None, "講道預備沒有開啟"
        r = self.who(code, nick)
        if r is None or not self.is_pastor(r):
            return None, "講道預備只開放給牧者連結"
        return r, None

    def _busy(self, pid: str) -> bool:
        return any(j.get("project") == pid and j["status"] == "running" for j in self.jobs.values())

    def _new_job(self, r: dict, kind: str, pid: str | None = None) -> str:
        job = secrets.token_hex(6)
        self.jobs[job] = {"name": r["name"], "status": "running", "item": None, "error": None, "started": time.time(),
                          "kind": kind, "timeout": WS_TIMEOUT[kind], "project": pid}
        return job

    def ws_list(self, code: str, nick: str | None = None) -> dict:
        r, err = self._ws_rater(code, nick)
        if err:
            return {"error": err}
        out = [{"id": p["id"], "passage": p["passage"], "theme": p.get("theme", ""),
                "created": p["created"], "board": len(p.get("board", []))} for p in self.db.projects(r["name"])]
        return {"projects": sorted(out, key=lambda x: x["created"], reverse=True),
                "starts_left": max(0, self.chat["sermon_daily_limit"] - self._today(r["name"], "sermon_start"))}

    def ws_get(self, code: str, pid: str, nick: str | None = None) -> dict | None:
        r, err = self._ws_rater(code, nick)
        if err:
            return None
        p = self._project(r, pid)
        if p is None:
            return None
        done = self.done(r["name"])
        turns = sorted((i for i, it in self.items.items() if it.trace.get("project") == pid),
                       key=lambda i: self.items[i].trace.get("asked_at", ""))
        return {k: p.get(k) for k in ("id", "passage", "theme", "audience", "length", "briefs", "word_study", "board", "lang",
                                      "traditions", "bibles")} | {
            "turns": [{"id": i, "kind": self.items[i].trace.get("kind"), "ask": self.items[i].trace.get("ask", ""),
                       "reply": self.items[i].trace.get("final_text") or "", "check": self.items[i].trace.get("check_summary"),
                       "rated": i in done, "lang": self.items[i].trace.get("lang")} for i in turns],
            "busy": self._busy(pid)}

    def ws_start(self, code: str, body: dict, nick: str | None = None, runner=None) -> dict:
        r, err = self._ws_rater(code, nick)
        if err:
            return {"error": err}
        err = self._consent_error(r)
        if err:
            return {"error": err}
        f = {k: str(body.get(k) or "").strip() for k in ("passage", "theme", "audience", "length", "notes")}
        if not 2 <= len(f["passage"]) <= 60:
            return {"error": "請填寫經文（例如：路加福音 15:11-32）"}
        if any(len(v) > 300 for v in f.values()):
            return {"error": "每一欄請在 300 字以內"}
        from theoclaw.agent.quotes import input_language  # the language the pastor wrote in, not the page's
        f["lang"] = input_language(" ".join(f[k] for k in ("passage", "theme", "audience", "length", "notes")))
        f.update(self.sermon_choices(body))
        with self.lock:
            if self._spent() >= self.chat["budget_usd"]:
                return {"error": "本次測試的額度已用完，謝謝您的參與"}
            if self._today(r["name"], "sermon_start") >= self.chat["sermon_daily_limit"]:
                return {"error": f"今天已開了 {self.chat['sermon_daily_limit']} 篇講章，請明天再來"}
            job = self._new_job(r, "sermon_start")

        def work():
            try:
                d = denoms.get(f["traditions"][0])
                engine = sermon_engine()
                p = (runner or engine.start)(f, owner=r["name"], model=self.chat["model"], kb=self.kb_for(d),
                                                denomination=d.key)
                if "traditions" not in p:  # the plain engine: the first tradition, the default versions
                    p.update(traditions=[d.key], bibles=[])
                with self.lock:
                    self._save_project(p)
                    self._log_cost(r["name"], "sermon_start", p.get("research_cost_usd") or 0.0, p["id"])
                    self.jobs[job].update(status="done", project=p["id"])
                sys.stderr.write(f"sermon start done {job} {p['id']} engine={p.get('engine') or engine.name} "
                                 f"cost={p.get('research_cost_usd')}\n")
            except Exception as e:
                with self.lock:
                    self.jobs[job].update(status="error", error="研究時出錯，請稍後再試")
                sys.stderr.write(f"sermon start error {job}: {type(e).__name__}: {e}\n")

        threading.Thread(target=work, daemon=True).start()
        return {"job": job}

    def sermon_choices(self, body: dict) -> dict:
        """The pastor's ticks on the new-sermon form: traditions (keys; the first is their own; only
        those with sources on this server, at most WS_MAX_TRADITIONS; none ticked: the page's
        tradition) and Bible versions (corpus keys, in the order ticked; none: each language's
        default). The plain engine uses only the first tradition and the default versions."""
        from theoclaw.common.corpus import VERSIONS
        trs: list[str] = []
        for t in body.get("traditions") or [body.get("denomination")]:
            d = denoms.get(t)
            if d.key not in trs and (d.wesley or self.kb_for(d)):
                trs.append(d.key)
        trs = trs[:WS_MAX_TRADITIONS] or [denoms.DEFAULT.key]
        bibles: list[str] = []
        for v in body.get("bibles") or []:
            if v in VERSIONS and v not in bibles:
                bibles.append(v)
        return {"traditions": trs, "bibles": bibles, "kbs": {k: self.kb_for(k) for k in trs}}

    def _log_cost(self, name: str, kind: str, usd: float, pid: str) -> None:
        """Research has no trace of its own; its cost still counts against the budget and the daily limit."""
        self.db.add_cost({"by": name, "kind": kind, "cost_usd": usd, "project": pid, "at": time.strftime("%Y%m%d-%H%M%S")})

    def _ws_run(self, code: str, body: dict, nick: str | None, kind: str, runner=None) -> dict:
        r, err = self._ws_rater(code, nick)
        if err:
            return {"error": err}
        pid = str(body.get("project") or "")
        p = self._project(r, pid)
        if p is None:
            return {"error": "找不到這篇講章"}
        message = str(body.get("message") or "").strip()
        if kind == "sermon_turn" and not 1 <= len(message) <= 4000:
            return {"error": "請輸入要求（4000 字以內）"}
        if kind == "sermon_draft" and not p.get("board"):
            return {"error": "講稿板上還沒有段落，請先把滿意的回答加入講稿"}
        with self.lock:
            if self._spent() >= self.chat["budget_usd"]:
                return {"error": "本次測試的額度已用完，謝謝您的參與"}
            if self._busy(pid):
                return {"error": "上一個要求還在處理中，請稍候"}
            if self._today(r["name"], "sermon_turn") + self._today(r["name"], "sermon_draft") >= WS_TURN_LIMIT:
                return {"error": f"今天已問了 {WS_TURN_LIMIT} 次，請明天再來"}
            job = self._new_job(r, kind, pid)

        def run(_question):
            engine = sermon_engine()
            with self.lock:
                project = self._project(r, pid)
            if kind == "sermon_turn":
                rec = (runner or engine.turn)(project, message, model=self.chat["model"])
                rec["ask"] = message
            else:
                rec = (runner or engine.assemble)(project, model=self.chat["model"])
                rec["ask"] = "組成完整講稿"
            # the language the reply was given in (it follows the pastor's request, not the page)
            from theoclaw.agent.quotes import answer_language
            rec["lang"] = (answer_language(rec["final_text"]) if kind == "sermon_turn" and rec.get("final_text")
                           else project.get("lang") or "zh")
            with self.lock:
                self._save_project(project)
            return rec

        threading.Thread(target=self._answer, args=(job, r["name"], message or "assemble", run, None), daemon=True).start()
        return {"job": job}

    def ws_turn(self, code: str, body: dict, nick: str | None = None, runner=None) -> dict:
        return self._ws_run(code, body, nick, "sermon_turn", runner)

    def ws_assemble(self, code: str, body: dict, nick: str | None = None, runner=None) -> dict:
        return self._ws_run(code, body, nick, "sermon_draft", runner)

    def ws_board(self, code: str, body: dict, nick: str | None = None) -> dict:
        """Add a reply to the board, or move, rename or remove a piece."""
        r, err = self._ws_rater(code, nick)
        if err:
            return {"error": err}
        with self.lock:
            p = self._project(r, str(body.get("project") or ""))
            if p is None:
                return {"error": "找不到這篇講章"}
            board = p.setdefault("board", [])
            action = body.get("action")
            if action == "add":
                it = self.items.get(str(body.get("item") or ""))
                if it is None or it.trace.get("project") != p["id"]:
                    return {"error": "找不到這個回答"}
                if len(board) >= 30:
                    return {"error": "講稿板最多 30 段"}
                board.append({"label": str(body.get("label") or "段落")[:40], "text": it.trace.get("final_text") or "",
                              "item": body["item"]})
            else:
                i = body.get("index")
                if not isinstance(i, int) or not 0 <= i < len(board):
                    return {"error": "找不到這一段"}
                if action == "up" and i > 0:
                    board[i - 1], board[i] = board[i], board[i - 1]
                elif action == "down" and i < len(board) - 1:
                    board[i + 1], board[i] = board[i], board[i + 1]
                elif action == "delete":
                    board.pop(i)
                elif action == "label":
                    board[i]["label"] = str(body.get("label") or "段落")[:40]
                elif action == "text":
                    text = str(body.get("text") or "").strip()
                    if not text or len(text) > 8000:
                        return {"error": "段落內容請在 1 到 8000 字之間"}
                    board[i]["text"], board[i]["edited"] = text, True
                elif action not in ("up", "down"):
                    return {"error": "不明的操作"}
            self._save_project(p)
        return {"ok": True, "board": board}

    def job(self, code: str, job_id: str, nick: str | None = None) -> dict | None:
        j = self.jobs.get(job_id)
        r = self.who(code, nick)
        if j is None or r is None or j["name"] != r["name"]:
            return None
        if j["status"] == "running" and time.time() - j["started"] > j.get("timeout", CHAT_TIMEOUT):
            j.update(status="error", error="回答超時，請稍後再試，或把問題問得具體一點")
        return {"status": j["status"], "item": j["item"], "error": j["error"], "project": j.get("project"),
                "conv": j.get("conv"),
                "elapsed": int(time.time() - j["started"])}

    ENTER_TRIES = 8   # wrong fellowship codes from one address in an hour before it is turned away

    def enter(self, role: str, passcode: str = "", client: str = "") -> dict:
        """The front page: members go in on the lay group's link; pastors give a fellowship code
        (the fellowships table, seeded with THEOCLAW_PASTOR_CODE / 1893) and go in on the pastors'
        group link. Which groups: THEOCLAW_LAY_GROUP / THEOCLAW_PASTOR_GROUP, else the first group
        link of each role."""
        self.raters = self.db.links()
        groups = [(c, r) for c, r in self.raters.items() if r.get("group")]

        def group_code(want_role: str, env: str) -> str | None:
            name = os.environ.get(env, "").strip()
            for c, r in groups:
                if (r["name"] == name) if name else (r.get("role", "lay") == want_role):
                    return c
            return None

        f = self.db.fellowship((passcode or "").strip())
        if role == "lay" or (f is not None and f["role"] == "member"):
            code = group_code("lay", "THEOCLAW_LAY_GROUP")
            return {"t": code} if code else {"error": "信徒入口尚未開放"}
        if role != "pastor":
            return {"error": "請選擇信徒或牧者"}
        code = group_code("pastor", "THEOCLAW_PASTOR_GROUP")
        if not code or not self.db.fellowships():
            return {"error": "牧者入口尚未開放"}
        now = time.time()
        with self.lock:
            tries = self._enter_fails.setdefault(client, [])
            tries[:] = [t for t in tries if now - t < 3600]
            if len(tries) >= self.ENTER_TRIES:
                return {"error": "嘗試太多次，請一小時後再試"}
            if f is None or f["role"] != "pastor":
                tries.append(now)
                return {"error": "團契碼不正確"}
        return {"t": code}

    def recover(self, code: str, token: str, nick=None) -> dict:
        """A one-time recovery link (made with `recover-link`) gives the person on this browser the
        records they made under an earlier key: questions, ratings, sermons."""
        r = self.who(code, nick)
        if r is None:
            return {"error": "請先輸入您的稱呼"}
        if not r.get("group") or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", token or ""):
            return {"error": "找回連結無效"}
        with self.lock:
            old = self.db.take_recover_token(hashlib.sha256(token.encode()).hexdigest(), r["name"])
            if old is None or not old.startswith(r["group"] + GROUP_SEP):
                return {"error": "找回連結無效或已用過"}
            moved = self.db.rename_identity(old, r["name"])
            for i, owner in list(self.owner.items()):
                if owner == old:
                    self.owner[i] = r["name"]
                    self.items[i].trace["asked_by"] = r["name"]
        sys.stderr.write(f"recovered {moved} records for a group member\n")
        return {"ok": True, "moved": moved}

    def _user(self, name: str) -> dict:
        """group, nickname and role from a recorded name such as 查經班·小明#1a2b3c4d."""
        if GROUP_SEP not in name:
            return {"name": name, "role": "pastor"}
        group, nick = name.split(GROUP_SEP, 1)
        role = next((r.get("role", "lay") for r in self.raters.values() if r.get("group") and r["name"] == group), "lay")
        return {"name": name, "group": group, "nick": nick.split("#")[0], "role": role}

    def _consent_error(self, r: dict) -> str | None:
        """None when the person has agreed to the training use of their questions (required to ask
        or to rate chat answers; blind scoring of packaged answers is not gated)."""
        return None if self.db.consented(r["name"]) else "請先同意使用對話作改進（在頁面上勾選「同意」後繼續）"

    def kb_for(self, denomination=None) -> str | None:
        """The tradition's compiled knowledge base when it is on this server, else None. Methodist's is
        --kb; the others are named in the chat settings' "kbs" or by theoclaw.common.denominations."""
        d = denoms.get(denomination)
        kb = self.chat.get("kb") if d.wesley else (self.chat.get("kbs") or {}).get(d.key, d.kb)
        return kb if kb and (ROOT / "knowledge" / kb / "wiki" / "index.md").is_file() else None

    def traditions(self) -> list[str]:
        """The traditions a reader can pick on the page: 默認 first (no particular tradition, answered
        as Methodist), Methodist, and every other one whose knowledge base is on this server. With no
        other tradition there is nothing to pick: Methodist alone, and the page shows no choice."""
        if not self.chat:
            return [denoms.METHODIST.label]
        found = [d.label for d in denoms.DENOMS.values() if d.wesley or self.kb_for(d)]
        return [denoms.DEFAULT_LABEL, *found] if len(found) > 1 else found

    def _lay_tools(self, denomination: str | None = None):
        """Lay members' tools for a tradition: scripture (Methodist also Wesley's notes), plus the
        tradition's knowledge base when it is on this server. Built once per tradition, when first
        asked (the search index takes a moment), and shared by all questions."""
        from theoclaw.agent.tools import build_tool_set
        d = denoms.get(denomination)
        with self.lock:
            if not hasattr(self, "_lay_ts"):
                self._lay_ts = {}
            if d.key not in self._lay_ts:
                if d.wesley:
                    kb = self.chat.get("kb")
                    if kb and (ROOT / "knowledge" / kb).is_dir():
                        ts = build_tool_set("scripture,wesley,kb,rag", kb=ROOT / "knowledge" / kb)
                    else:
                        sys.stderr.write(f"knowledge base {kb!r} not found; lay questions use scripture,wesley only\n")
                        ts = build_tool_set("scripture,wesley")
                else:
                    kb = self.kb_for(d)
                    if kb:
                        ts = build_tool_set("scripture,kb,rag", kb=ROOT / "knowledge" / kb, denomination=d.key)
                    else:
                        sys.stderr.write(f"no knowledge base for {d.key}; its lay questions use scripture only\n")
                        ts = build_tool_set("scripture", denomination=d.key)
                self._lay_ts[d.key] = ts
            return self._lay_ts[d.key]

    def _run_agent(self, question: str, bible: dict | None = None, denomination: str | None = None) -> dict:
        from theoclaw.agent.loop import run_agent
        from theoclaw.agent.tools import build_tool_set
        from theoclaw.common.pricing import cost
        from theoclaw.llm import make_client, role
        rl = role("agent", model=self.chat["model"])
        ts = self._lay_tools(denomination)
        run = run_agent(make_client(provider=rl.provider, params=rl.params, timeout=CALL_TIMEOUT), question, model=rl.model,
                        handlers=ts.handlers, tools=ts.defs, system=ts.system, effort=rl.effort,
                        max_tokens=rl.max_tokens, bible=bible)
        rec = {"toolset": ts.meta, "llm": rl.describe(), **run.to_dict()}
        rec["cost_usd"] = cost(rec["usage_total"], rl.model)
        return rec

    def _answer(self, job: str, name: str, question: str, runner=None, denomination: str | None = None) -> None:
        t0 = time.time()
        sys.stderr.write(f"chat start {job} {name}\n")
        try:
            rec = (runner or self._run_agent)(question)
            sys.stderr.write(f"chat done {job} {rec.get('outcome')} {time.time() - t0:.0f}s "
                             f"cost={rec.get('cost_usd')} error={rec.get('error')}"
                             + (f" kind={rec.get('kind')} engine={rec.get('engine') or 'plain'} retries={rec.get('retries', 0)}"
                                if str(rec.get("kind", "")).startswith("sermon") else "") + "\n")
            stamp = time.strftime("%Y%m%d-%H%M%S")
            rec = {"task_id": f"chat-{stamp}-{job}", "run_index": 0, "asked_by": name, "asked_at": stamp,
                   "denomination": denomination, "kind": rec.get("kind", "question"), **rec}
            failed = rec.get("outcome") == "api_error" or not rec.get("final_text")
            with self.lock:
                self.db.add_answer(rec)  # a failed one too, to see why; it is not shown, rated or counted
                self.db.touch_user(self._user(name), denomination, stamp, rec.get("lang"))
                if failed and rec.get("outcome") != "api_error":  # the model answered, but with no text
                    self.jobs[job].update(status="error", error="這一題沒能整理出回答，請換個說法或問得具體一些再試（這一題不計入今天的題數）")
                elif failed:
                    self.jobs[job].update(status="error", error="模型服務暫時無法使用，請稍後再試（這一題不計入今天的題數）")
                else:
                    it = Item(self.chat_dir, rec)
                    self.items[it.item_id] = it
                    self.owner[it.item_id] = name
                    self._by_key[(run_key(it.run_dir, self.chat_dir), *it.key)] = it.item_id
                    self.jobs[job].update(status="done", item=it.item_id)
        except (Exception, SystemExit) as e:  # report, never crash the server; SystemExit: make_client found no API key
            no_key = isinstance(e, SystemExit) and "API key" in str(e)
            with self.lock:
                self.jobs[job].update(status="error", error="伺服器沒有設定金鑰，請通知負責人" if no_key
                                      else "回答時出錯，請稍後再試")
            sys.stderr.write(f"chat error {job}: {type(e).__name__}: {e}\n")


# ---------------------------------------------------------------- HTTP

_ZH_MAP: bytes | None = None


def zh_map() -> bytes:
    """Every CJK character whose Simplified form differs, 繁 -> 簡 (OpenCC t2s), as JSON; built once."""
    global _ZH_MAP
    if _ZH_MAP is None:
        from theoclaw.common import zh
        out = {}
        if zh.available():
            chars = "".join(chr(c) for c in range(0x4E00, 0xA000))
            conv = zh.to_simplified(chars)
            if len(conv) == len(chars):
                out = {a: b for a, b in zip(chars, conv) if a != b}
        _ZH_MAP = json.dumps(out, ensure_ascii=False).encode("utf-8")
    return _ZH_MAP


SHARE_PATH = re.compile(r"^/s/([A-Za-z0-9_-]{1,64})$")
SHARE_API = re.compile(r"^/s/([A-Za-z0-9_-]{1,64})/(votes|rate)$")


def _plain(text: str, limit: int) -> str:
    """A short plain-text preview of an answer or question: no Markdown, no HTML, one line."""
    from theoclaw.agent.quotes import html_to_markdown
    t = html_to_markdown(text or "")
    t = re.sub(r"〔[^〕]*〕", "", t)                    # any placeholder left unfilled
    t = re.sub(r"^\s*(#{1,6}|>|[-*]\s)\s*", "", t, flags=re.M)
    t = re.sub(r"[*_`#]+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= limit else t[:limit].rstrip() + "…"


ICONS = HERE / "icons"  # drawn by scripts/make_icons.py
ICON_FILES = {"icon-192.png", "icon-512.png", "maskable-192.png", "maskable-512.png", "apple-touch-icon.png", "og.png"}


def og_image_tags(base: str) -> list[str]:
    """The picture chat apps (WeChat, WhatsApp, LINE) show for a shared link; they need a full address."""
    if not base:
        return []
    img = html.escape(base.rstrip("/") + f"/icons/og.png?v={ICON_V}")
    return [f'<meta property="og:image" content="{img}">', '<meta property="og:image:width" content="1200">',
            '<meta property="og:image:height" content="630">', '<meta name="twitter:card" content="summary_large_image">']


def main_page(base: str = "") -> bytes:
    """The page with its link preview: name, one line, the share picture (no link code or data in it)."""
    head = ['<meta property="og:site_name" content="TheoClaw">', '<meta property="og:title" content="TheoClaw">',
            '<meta property="og:description" content="信仰問答助手 · Faith Q&amp;A assistant">', _version_meta()] + og_image_tags(base)
    page = versioned_icons(PAGE.read_text(encoding="utf-8"))
    return page.replace("<title>TheoClaw</title>", "<title>TheoClaw</title>" + chr(10) + chr(10).join(head), 1).encode("utf-8")
_LINK_CODE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _icon_version() -> str:
    """A short hash of the icons, added to their addresses (?v=...): Cloudflare and browsers keep
    icons for a week, so redrawn ones need a new address to show at once."""
    h = hashlib.sha1()
    for name in sorted(ICON_FILES):
        p = ICONS / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:8]


ICON_V = _icon_version()
_SERVER_HASH = hashlib.sha1(Path(__file__).read_bytes()).hexdigest()
_app_v: tuple[float, str] = (0.0, "")


def app_version() -> str:
    """The build the page belongs to: a hash of the page, this server and the icons. The page
    compares it with /version to offer an update; the service worker carries it too, so every
    deploy changes the worker's bytes. Recomputed only when the page file changes."""
    global _app_v
    mtime = PAGE.stat().st_mtime
    if _app_v[0] != mtime:
        h = hashlib.sha1(PAGE.read_bytes() + _SERVER_HASH.encode() + ICON_V.encode())
        _app_v = (mtime, h.hexdigest()[:10])
    return _app_v[1]


def _version_meta() -> str:
    """The build version, and the public address the 「分享 App」 QR code points to: always the
    production site (THEOCLAW_PUBLIC_URL, default https://theoclaw.app), also on the test server."""
    public = html.escape((os.environ.get("THEOCLAW_PUBLIC_URL", "").strip() or "https://theoclaw.app").rstrip("/"))
    return (f'<meta name="theoclaw-version" content="{app_version()}">' + chr(10) +
            f'<meta name="theoclaw-public-url" content="{public}">')


_ICON_REF = re.compile(r"(/icons/[a-z0-9-]+\.png)(?![?\w])")


def versioned_icons(text: str) -> str:
    """Every /icons/....png address in a page, with the icons' version."""
    return _ICON_REF.sub(lambda m: f"{m.group(1)}?v={ICON_V}", text)


class Handoff:
    """iPhone home-screen apps start with their own empty storage. So that the app is still the
    same person, Safari's page posts who it is (k, n, d, l: device key, nickname, tradition,
    script) here, in the request body, and gets a random one-time token; only the token goes into
    the manifest's start_url, after "#" (never sent to a server). The app, on first start, posts
    the token back and gets the identity once. Tokens live in memory, expire after TTL seconds
    and work once; the device key never appears in any address."""

    MAX = 5000

    def __init__(self, ttl: float = 7 * 24 * 3600, fields: tuple[str, ...] = ("k", "n", "d", "l")):
        self.TTL, self.fields = ttl, fields
        self._items: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def put(self, data: dict) -> str | None:
        keep = {f: data[f] for f in self.fields if isinstance(data.get(f), str) and len(data[f]) <= 200}
        if not keep.get("k"):
            return None
        h = secrets.token_urlsafe(18)
        now = time.time()
        with self._lock:
            self._items = {t: v for t, v in self._items.items() if v[0] > now}
            if len(self._items) >= self.MAX:
                self._items.pop(min(self._items, key=lambda t: self._items[t][0]))
            self._items[h] = (now + self.TTL, keep)
        return h

    def take(self, h: str) -> dict | None:
        with self._lock:
            v = self._items.pop(h, None)
        return v[1] if v and v[0] > time.time() else None


HANDOFF = Handoff()
# Google sign-in is a page navigation, which cannot carry the device-key header: the page first
# posts (link code, nickname, key) in a request body for a short-lived one-time token, and only
# that token is in the /auth/google/start address.
AUTH_START = Handoff(ttl=600, fields=("k", "t", "u"))
DEVICE_HEADER = "X-TheoClaw-Device"


def pwa_manifest(code: str = "", handoff: str = "") -> dict:
    """The web app manifest. The installed app opens on the link it was installed from (?t=code);
    in iPhone Safari the page also passes a one-time handoff token (see Handoff), which the app
    redeems on first start when it has no identity of its own."""
    start = "/"
    if _LINK_CODE.match(code or ""):
        start = "/?" + urlencode({"t": code})
        if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", handoff or ""):
            start += "#h=" + handoff
    icons = [{"src": f"/icons/icon-{s}.png?v={ICON_V}", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any"} for s in (192, 512)]
    icons += [{"src": f"/icons/maskable-{s}.png?v={ICON_V}", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "maskable"} for s in (192, 512)]
    return {"id": "/", "name": "TheoClaw", "short_name": "TheoClaw", "description": "信仰問答助手 · Faith Q&A assistant",
            "lang": "zh-Hant", "start_url": start, "scope": "/", "display": "standalone",
            "background_color": "#f8f7f4", "theme_color": "#f8f7f4", "icons": icons}


# The service worker. It keeps only what holds no one's data: the icons, and the bare page
# (no link code, no answers; the page loads everything personal from the API). Pages are
# network-first, so an update shows at once; the cached page is only for being offline.
# The API, sign-in, shared answers (/s/...) and /admin always go to the network, never the cache.
SW_JS = """\
const VERSION = '{build}';   // changes with every deploy, so the browser fetches this worker again
const CACHE = 'theoclaw-shell-' + VERSION;
const SHELL = ['/', '/icons/icon-192.png?v={v}', '/icons/icon-512.png?v={v}', '/icons/apple-touch-icon.png?v={v}'];
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  const r = e.request, u = new URL(r.url);
  if (r.method !== 'GET' || u.origin !== location.origin) return;
  if (u.pathname.startsWith('/icons/')) {
    e.respondWith(caches.match(r).then(hit => hit || fetch(r)));
    return;
  }
  if (r.mode === 'navigate' && (u.pathname === '/' || u.pathname === '/index.html')) {
    e.respondWith(fetch(r).catch(() => caches.match('/', {ignoreSearch: true})));
  }
  // everything else (API, answers, sign-in, shared answers): straight to the network, not cached
});
"""


def share_page(shared: dict | None, base: str = "") -> bytes:
    """The page itself, opened on one shared answer: the link preview (Open Graph) and the data
    are written into its head, so a chat app's preview shows the question without running the
    page. None: the link was revoked or never existed (the page says so, for both alike)."""
    page = versioned_icons(PAGE.read_text(encoding="utf-8"))
    head = ['<meta name="robots" content="noindex, nofollow">', '<meta property="og:site_name" content="TheoClaw">']
    if shared:
        head += ['<meta property="og:type" content="article">',
                 f'<meta property="og:title" content="{html.escape(_plain(shared["ask"], 60))}">',
                 f'<meta property="og:description" content="{html.escape(_plain(shared["reply"], 100))}">']
    else:
        head.append('<meta property="og:title" content="TheoClaw">')
    head += og_image_tags(base) + [_version_meta()]
    data = json.dumps(shared or {"gone": True}, ensure_ascii=False).replace("<", "\\u003c")
    head.append(f'<script id="shareData" type="application/json">{data}</script>')
    return page.replace("<title>TheoClaw</title>", "<title>TheoClaw</title>\n" + "\n".join(head), 1).encode("utf-8")


def make_handler(store: Store):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TheoClawScoring/2.0"

        def log_message(self, fmt, *args):  # no codes in the log: only path without query
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {urlparse(self.path).path} {args[1] if len(args) > 1 else ''}\n")

        def _static(self, body: bytes, ctype: str, cache: str):
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, status=HTTPStatus.OK):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _code(self, q):
            code = (q.get("t") or [""])[0]
            return code if store.rater(code) else None

        def _cookie(self, name):
            raw = self.headers.get("Cookie")
            if not raw:
                return None
            try:
                jar = SimpleCookie()
                jar.load(raw)
                morsel = jar.get(name)
                return morsel.value if morsel else None
            except Exception:
                return None

        def _secure(self) -> bool:
            return (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip() == "https"

        def _session_cookie(self, value: str | None) -> str:
            if value:
                cookie = f"{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_DAYS * 86400}"
            else:
                cookie = f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            return cookie + ("; Secure" if self._secure() else "")

        def _login_cookie(self, value: str | None) -> str:
            if value:
                cookie = (f"{LOGIN_COOKIE}={value}; Path=/auth/google; HttpOnly; SameSite=Lax; "
                          f"Max-Age={LOGIN_TTL}")
            else:
                cookie = f"{LOGIN_COOKIE}=; Path=/auth/google; HttpOnly; SameSite=Lax; Max-Age=0"
            return cookie + ("; Secure" if self._secure() else "")

        def _pending_cookie(self, value: str | None) -> str:
            if value:
                cookie = (f"{GOOGLE_PENDING_COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax; "
                          f"Max-Age={LOGIN_TTL}")
            else:
                cookie = f"{GOOGLE_PENDING_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            return cookie + ("; Secure" if self._secure() else "")

        def _redirect(self, location: str, *cookies: str):
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _redirect_uri(self) -> str:
            proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
            host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip()
            return f"{proto}://{host}/auth/google/callback"

        def _share_url(self, token: str) -> str:
            return f"{self._base()}/s/{token}"

        def _base(self) -> str:
            """THEOCLAW_URL when set (the fixed address), else the address this request came to."""
            base = os.environ.get("THEOCLAW_URL", "").strip().rstrip("/")
            if not base:
                proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
                host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip()
                base = f"{proto}://{host}"
            return base

        def _identity(self, q):
            """Who a request belongs to: a signed-in account (session cookie) if any, set for who();
            plus the link code and the browser's (nick, key)."""
            acct = store.session_account(self._cookie(SESSION_COOKIE))
            store.set_session(acct["name"] if acct else None)
            code = (q.get("t") or [""])[0]
            nick = ((q.get("u") or [""])[0], self._device(q))
            return code, nick

        def _device(self, q):
            """This browser's private key: the request header; the old ?k= only for pages that
            were opened before the key moved out of addresses (it is never written to the log)."""
            return (self.headers.get(DEVICE_HEADER) or "").strip() or (q.get("k") or [""])[0]

        def _google_back(self, error: str, code: str = "", keep_pending: bool = False):
            params = {"t": code, "auth_error": error} if code else {"auth_error": error}
            cookies = [self._login_cookie(None)]
            if not keep_pending:
                cookies.append(self._pending_cookie(None))
            self._redirect("/?" + urlencode(params), *cookies)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                body = main_page(self._base())
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/home.json":  # the fixed address (THEOCLAW_URL), so a temporary one can send people there
                body = json.dumps({"url": os.environ.get("THEOCLAW_URL", "").strip().rstrip("/")}).encode()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/manifest.webmanifest":  # home-screen install (PWA): opens on this link's code
                body = json.dumps(pwa_manifest((q.get("t") or [""])[0], (q.get("h") or [""])[0]),
                                  ensure_ascii=False).encode("utf-8")
                return self._static(body, "application/manifest+json; charset=utf-8", "no-store")
            if u.path == "/sw.js":  # the service worker: caches the icons and the bare page, never answers or the API
                sw = SW_JS.replace("{build}", app_version()).replace("{v}", ICON_V)
                return self._static(sw.encode("utf-8"), "text/javascript; charset=utf-8", "no-cache")
            if u.path == "/version":  # the current build, for the page's 「有更新」 button
                return self._json({"v": app_version()})
            if u.path == "/favicon.ico" or (u.path.startswith("/icons/") and u.path[7:] in ICON_FILES):
                name = "icon-192.png" if u.path == "/favicon.ico" else u.path[7:]
                return self._static((ICONS / name).read_bytes(), "image/png", "public, max-age=604800")
            if u.path == "/zhmap.json":  # 繁 -> 簡 for the page's switch; no code needed, it holds no data
                body = zh_map()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(body)
                return
            m = SHARE_API.match(u.path)
            if m and m.group(2) == "votes":  # this browser's rating and, once it has rated, everyone's
                v = store.share_votes(m.group(1), self._device(q))
                return self._json(v) if v is not None else self._json({"error": "這個分享已取消，或者不存在。"}, HTTPStatus.NOT_FOUND)
            m = SHARE_PATH.match(u.path)
            if m or u.path.startswith("/s/"):  # one shared answer: no link code, read-only
                shared = store.shared(m.group(1)) if m else None
                body = share_page(shared, self._base())
                self.send_response(HTTPStatus.OK if shared else HTTPStatus.NOT_FOUND)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Robots-Tag", "noindex, nofollow")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/api/session":  # who is signed in on this browser (no link code needed)
                acct = store.session_account(self._cookie(SESSION_COOKIE))
                nick = None
                if acct:
                    nick = store._user(acct["name"])["nick"] if GROUP_SEP in acct["name"] else acct["name"]
                return self._json({"google": store.google is not None,
                                   "account": acct["name"] if acct else None, "nick": nick,
                                   "traditions": store.traditions()})  # for the front page's choice
            if u.path == "/auth/logout":  # end this browser's Google session; the local identity is untouched
                code = (q.get("t") or [""])[0]
                back = "/?" + urlencode({"t": code}) if store.rater(code) else "/"
                return self._redirect(back, self._session_cookie(None), self._login_cookie(None),
                                      self._pending_cookie(None))
            if u.path == "/auth/google/start":
                if not store.google:
                    return self._google_back("disabled")
                code = (q.get("t") or [""])[0]
                started = AUTH_START.take((q.get("s") or [""])[0])  # posted by the page: no key in this address
                if started:
                    code = started.get("t", "")
                if not store.rater(code):
                    return self._google_back("link")
                nick = ((started.get("u", ""), started["k"]) if started
                        else ((q.get("u") or [""])[0], self._device(q)))
                pending = store.google_pending(self._cookie(GOOGLE_PENDING_COOKIE))
                if pending and (pending.get("t") or "") == code:  # Google is done; this step just needs a nickname
                    r = store.who(code, nick)
                    name, error, moved = store.bind_google(pending["h"], r["name"] if r else "")
                    if error or not name:
                        return self._google_back(error or "failed", code, keep_pending=error == "newname")
                    sys.stderr.write(f"google login: {moved} records merged into an account\n")
                    return self._redirect("/?" + urlencode({"t": code}),
                                          self._session_cookie(store.issue_session(pending["h"])),
                                          self._login_cookie(None), self._pending_cookie(None))
                r = store.who(code, nick)  # no nickname yet is fine: a returning account keeps its own name
                url = store.begin_google_login(r["name"] if r else "", self._redirect_uri(), code)
                state = parse_qs(urlparse(url).query)["state"][0]
                return self._redirect(url, self._login_cookie(state))
            if u.path == "/auth/google/callback":
                state = (q.get("state") or [""])[0]
                pending = store.take_pending(state)
                if pending is None or self._cookie(LOGIN_COOKIE) != state:
                    return self._google_back("state")  # a login started in another browser, or too late
                if q.get("error"):
                    return self._google_back("denied", pending.get("code") or "")
                if not (q.get("code") or [""])[0]:
                    return self._google_back("failed", pending.get("code") or "")
                try:
                    token = exchange_google_code((q.get("code") or [""])[0], pending["verifier"],
                                                 pending["redirect_uri"], store.google)
                    sub = fetch_google_sub(token)
                except Exception as e:
                    sys.stderr.write(f"google login failed: {type(e).__name__}\n")
                    return self._google_back("failed", pending.get("code") or "")
                sub_hash = google_sub_hash(sub, store.google_salt())
                name, error, moved = store.bind_google(sub_hash, pending["bind"])
                if error == "newname":  # first time: ask for a name, then finish without another Google trip
                    params = {"t": pending["code"], "auth_error": "newname"} if pending.get("code") else {"auth_error": "newname"}
                    return self._redirect("/?" + urlencode(params), self._login_cookie(None),
                                          self._pending_cookie(store.google_pending_value(sub_hash, pending.get("code") or "")))
                if error or not name:
                    return self._google_back(error or "failed", pending.get("code") or "")
                sys.stderr.write(f"google login: {moved} records merged into an account\n")
                back = "/?" + urlencode({"t": pending["code"]}) if pending.get("code") else "/"
                return self._redirect(back, self._session_cookie(store.issue_session(sub_hash)),
                                      self._login_cookie(None), self._pending_cookie(None))
            if u.path in ("/admin", "/api/admin/review"):  # the operator's page: off (404) unless .env sets a token
                if not admin_token():
                    return self._json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
                if u.path == "/admin":  # the page itself holds no data; it asks for the token
                    body = versioned_icons(ADMIN_PAGE.read_text(encoding="utf-8")).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("X-Robots-Tag", "noindex, nofollow")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if not admin_ok(self.headers.get("X-Admin-Token")):
                    time.sleep(1)  # a wrong token waits, so guessing is slow
                    return self._json({"error": "管理密碼不對"}, HTTPStatus.FORBIDDEN)
                try:
                    below = int((q.get("below") or [str(REVIEW_BELOW)])[0])
                except ValueError:
                    below = REVIEW_BELOW
                try:
                    items = store.review(below)
                except Exception as e:  # e.g. the read-only database cannot be reached
                    sys.stderr.write(f"admin review failed: {type(e).__name__}\n")
                    return self._json({"error": f"讀取資料庫失敗（{type(e).__name__}）"}, HTTPStatus.BAD_GATEWAY)
                return self._json({"below": below, "items": items,
                                   "source": "正式服資料庫（唯讀）" if os.environ.get("THEOCLAW_REVIEW_DB", "").strip() else "本伺服器資料庫"})
            code = self._code(q)
            if code is None:
                return self._json({"error": "連結無效，請向負責人索取您的專屬連結"}, HTTPStatus.FORBIDDEN)
            code, nick = self._identity(q)
            if u.path == "/api/state":
                return self._json(store.state(code, nick))
            if u.path == "/api/item":
                item = store.item(code, (q.get("id") or [""])[0], nick)
                return self._json(item) if item else self._json({"error": "找不到這一題"}, HTTPStatus.NOT_FOUND)
            if u.path == "/api/conversation":
                c = store.conversation(code, (q.get("id") or [""])[0], nick)
                if c:
                    for t in c["turns"]:
                        t["share"] = self._share_url(t["share"]) if t["share"] else None
                return self._json(c) if c else self._json({"error": "找不到這個對話"}, HTTPStatus.NOT_FOUND)
            if u.path == "/api/sermon/list":
                return self._json(store.ws_list(code, nick))
            if u.path == "/api/sermon/project":
                p = store.ws_get(code, (q.get("id") or [""])[0], nick)
                return self._json(p) if p else self._json({"error": "找不到這篇講章"}, HTTPStatus.NOT_FOUND)
            if u.path == "/api/job":
                j = store.job(code, (q.get("id") or [""])[0], nick)
                return self._json(j) if j else self._json({"error": "找不到"}, HTTPStatus.NOT_FOUND)
            self._json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/enter":  # the front page: no link code yet
                length = int(self.headers.get("Content-Length") or 0)
                if length > 4096:
                    return self._json({"error": "資料過大"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    return self._json({"error": "資料格式錯誤"}, HTTPStatus.BAD_REQUEST)
                client = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                out = store.enter(str(body.get("role") or ""), str(body.get("code") or ""), client)
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            if u.path == "/auth/google/prepare":  # the page's sign-in step: the key goes in a header, never the address
                code = (q.get("t") or [""])[0]
                if not store.rater(code):
                    return self._json({"error": "連結無效"}, HTTPStatus.FORBIDDEN)
                token = AUTH_START.put({"k": self._device(q), "t": code, "u": (q.get("u") or [""])[0]})
                if not token:
                    return self._json({"error": "資料格式錯誤"}, HTTPStatus.BAD_REQUEST)
                return self._json({"url": "/auth/google/start?" + urlencode({"t": code, "s": token})})
            if u.path in ("/api/pwa-handoff", "/api/pwa-claim"):  # iPhone home-screen app: who this browser is
                length = int(self.headers.get("Content-Length") or 0)
                if length > 2048:
                    return self._json({"error": "資料過大"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    return self._json({"error": "資料格式錯誤"}, HTTPStatus.BAD_REQUEST)
                body = body if isinstance(body, dict) else {}
                if u.path == "/api/pwa-handoff":
                    h = HANDOFF.put(body)
                    return self._json({"h": h}) if h else self._json({"error": "資料格式錯誤"}, HTTPStatus.BAD_REQUEST)
                data = HANDOFF.take(str(body.get("h") or ""))
                return self._json(data) if data else self._json({"error": "已失效"}, HTTPStatus.NOT_FOUND)
            m = SHARE_API.match(u.path)
            if m and m.group(2) == "rate":  # a visitor scores a shared answer: no link code, no name
                length = int(self.headers.get("Content-Length") or 0)
                if length > 8192:
                    return self._json({"error": "資料過大"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    return self._json({"error": "資料格式錯誤"}, HTTPStatus.BAD_REQUEST)
                client = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                out = store.rate_shared(m.group(1), body if isinstance(body, dict) else {}, client)
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            code = self._code(q)
            if code is None:
                return self._json({"error": "連結無效"}, HTTPStatus.FORBIDDEN)
            if u.path not in ("/api/rate", "/api/ask", "/api/sermon", "/api/sermon/start", "/api/sermon/turn",
                              "/api/sermon/assemble", "/api/sermon/board", "/api/recover", "/api/consent",
                              "/api/share", "/api/share/revoke"):
                return self._json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._json({"error": "資料過大"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json({"error": "資料格式錯誤"}, HTTPStatus.BAD_REQUEST)
            code, nick = self._identity(q)
            if u.path == "/api/consent":  # agreeing to the training use of one's questions
                r = store.who(code, nick)
                if r is None:
                    return self._json({"error": "請先輸入您的稱呼"}, HTTPStatus.BAD_REQUEST)
                store.db.record_consent(r)
                return self._json({"ok": True})
            if u.path == "/api/share":
                out = store.share(code, str(body.get("id") or ""), nick)
                if "token" in out:
                    out["url"] = self._share_url(out.pop("token"))
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            if u.path == "/api/share/revoke":
                out = store.unshare(code, str(body.get("id") or ""), nick)
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            if u.path == "/api/recover":
                out = store.recover(code, str(body.get("token") or ""), nick)
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            if u.path == "/api/ask":
                out = store.ask(code, body.get("question", ""), nick=nick, denomination=body.get("denomination"),
                                conv=body.get("conv") or None, lang=body.get("lang"), bible=body.get("bible"))
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            ws = {"/api/sermon/start": store.ws_start, "/api/sermon/turn": store.ws_turn,
                  "/api/sermon/assemble": store.ws_assemble, "/api/sermon/board": store.ws_board}
            if u.path in ws:
                out = ws[u.path](code, body, nick)
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            if u.path == "/api/sermon":
                out = store.sermon(code, body, nick=nick)
                return self._json(out, HTTPStatus.BAD_REQUEST if "error" in out else HTTPStatus.OK)
            err = store.rate(code, body, nick)
            self._json({"error": err} if err else {"ok": True}, HTTPStatus.BAD_REQUEST if err else HTTPStatus.OK)

    return Handler


def _cli_storage():
    """The storage the running server uses: the database when .env names one, else the files."""
    if os.environ.get("THEOCLAW_DB"):
        return DB()
    return FileStore(ASSIGNMENT, CHAT_DIR)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    from theoclaw.llm.env import load_env
    load_env()  # .env: THEOCLAW_URL, THEOCLAW_DB, API keys
    ap = argparse.ArgumentParser(description="TheoClaw 線上人工評分")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="選出要評的回答，給每位評分人一條專屬連結")
    p.add_argument("run_dirs", nargs="+")
    p.add_argument("--raters", required=True, help="評分人名字，用逗號分隔")
    p.add_argument("--sample", type=int, help="只抽 n 個回答（各 run 平均、分散到各題）")
    p.add_argument("--flagged-by", help="抽樣時約四分之一取自這位評分人判有問題的回答")
    p.add_argument("--base-url", default="http://localhost:8765", help="印出連結時用的網址")
    p = sub.add_parser("group", help="加一條團體連結：大家共用一條連結，第一次打開時輸入稱呼，資料按稱呼分開記錄")
    p.add_argument("name", help="團體名稱，例如 查經班、牧者")
    p.add_argument("--role", choices=ROLES, default="lay", help="lay = 平信徒（只能提問）；pastor = 牧者（另有講道預備）")
    p.add_argument("--base-url", default="http://localhost:8765")
    p = sub.add_parser("people", help="列出某個團體連結的使用者（暱稱、最後使用時間、問了幾題；不顯示內容）")
    p.add_argument("group", help="團體名稱，例如 查經班")
    p = sub.add_parser("recover-link", help="為一位使用者做一次性的找回連結（換了網址或瀏覽器後找回以前的對話）")
    p.add_argument("name", help="people 列出的完整名稱，例如 查經班·小明#1a2b3c4d")
    p.add_argument("--days", type=int, default=7, help="幾天內有效（預設 7 天）")
    p.add_argument("--base-url", default=None, help="預設用 .env 的 THEOCLAW_URL")
    p = sub.add_parser("add-fellowship", help="加一個團契碼（首頁進入時輸入；未來其他團契各用各的碼）")
    p.add_argument("code", help="團契碼，1 到 16 字")
    p.add_argument("--name", default="", help="哪一個團契（只作記錄）")
    p.add_argument("--role", choices=("member", "pastor"), default="pastor",
                   help="member = 信徒入口；pastor = 牧者入口（預設）")
    p = sub.add_parser("google-check", help="檢查 .env 的 Google 登入設定（只向 Google 查詢，不會登入）")
    p.add_argument("--redirect-uri", default=None, help="預設用 .env 的 THEOCLAW_URL + /auth/google/callback")
    p = sub.add_parser("serve", help="啟動評分伺服器")
    p.add_argument("--host", default="127.0.0.1", help="預設只聽本機；經通道對外，不要直接開 0.0.0.0")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--chat", action="store_true", help="開啟提問模式（需要 DEEPSEEK_API_KEY）")
    p.add_argument("--chat-model", default=CHAT_MODEL, help=f"提問模式的模型（預設 {CHAT_MODEL}）")
    p.add_argument("--daily-limit", type=int, default=20, help="每人每天最多問幾題")
    p.add_argument("--budget", type=float, default=5.0, help="提問模式總花費上限（美元）")
    p.add_argument("--group-daily-limit", type=int, default=60, help="團體連結每天合計最多問幾題（0 = 不設上限）")
    p.add_argument("--sermon-daily-limit", type=int, default=15, help="每位牧者每天最多預備幾篇講章（0 = 關閉）")
    p.add_argument("--kb", "--sermon-kb", dest="kb", default=METHODIST_KB,
                   help="循道衛理知識庫（平信徒提問與講道預備共用）")
    p.add_argument("--tradition-kb", action="append", default=[], metavar="KEY=NAME",
                   help="其他傳統的知識庫（預設 lutheran.en.deepseek-flash 等，見 theoclaw/common/denominations.py），"
                        "例如 --tradition-kb lutheran=lutheran.en.qwen3.8-max；沒有編譯好的傳統不會出現在頁面上")
    p.add_argument("--rubric", default=str(RUBRIC_10),
                   help="評分標準（預設一個 0–10 分；五項評分用 config/human_rubric.yaml）")
    p.add_argument("--storage", choices=("files", "db"), default=STORAGE,
                   help="資料存成檔案（預設）或資料庫（.env 的 THEOCLAW_DB，沒有就用 SQLite 檔）")
    a = ap.parse_args(argv)
    if a.cmd == "prepare":
        data = prepare(a.run_dirs, [r.strip() for r in a.raters.split(",") if r.strip()], a.sample, a.flagged_by)
        print(f"已選 {len(data['items'])} 個回答，寫入 {ASSIGNMENT}（含連結代碼，不要外流）")
        for code, r in data["raters"].items():
            print(f"  {r['name']}: {a.base_url.rstrip('/')}/?t={code}")
    elif a.cmd in ("people", "recover-link"):
        db = _cli_storage()
        if a.cmd == "people":
            rows = db.identities(a.group)
            print(f"「{a.group}」的使用者（最近用過的在前）：" if rows else f"「{a.group}」還沒有使用者")
            for p_ in rows:
                print(f"  {p_['name']}　最後使用 {p_['last_seen'] or '-'}　問了 {p_['answers']} 題")
            print("要為某人做找回連結：python human_scoring/human_server.py recover-link \"<上面的完整名稱>\"")
        else:
            group = a.name.split(GROUP_SEP, 1)[0]
            code = next((c for c, r in db.links().items() if r.get("group") and r["name"] == group), None)
            if code is None or GROUP_SEP not in a.name:
                raise SystemExit(f"找不到團體「{group}」；名稱要像 people 列出的那樣，例如 查經班·小明#1a2b3c4d")
            if a.name not in {p_["name"] for p_ in db.identities(group)}:
                raise SystemExit(f"「{group}」沒有「{a.name}」這位使用者；請照 people 列出的完整名稱複製")
            token = secrets.token_urlsafe(18)
            expires = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() + a.days * 86400))
            db.add_recover_token(hashlib.sha256(token.encode()).hexdigest(), a.name, group, expires)
            base = (a.base_url or os.environ.get("THEOCLAW_URL") or "http://localhost:8765").rstrip("/")
            print(f"一次性找回連結（{a.days} 天內有效，用一次就失效；只私下發給本人）：")
            print(f"  {base}/?t={code}#recover={token}")
    elif a.cmd == "group":
        code = add_group(a.name, role=a.role)  # the database server reads it in at its next start
        print(f"團體連結（{a.name}，{'牧者' if a.role == 'pastor' else '平信徒'}，大家共用；不要公開張貼）：{a.base_url.rstrip('/')}/?t={code}")
    elif a.cmd == "add-fellowship":
        db = _cli_storage()
        db.put_fellowship(a.code, a.name, a.role)
        print(f"團契碼「{a.code}」（{'牧者' if a.role == 'pastor' else '信徒'}入口"
              f"{('，' + a.name) if a.name else ''}）已加入。")
    elif a.cmd == "google-check":
        cfg = google_config()
        if cfg is None:
            raise SystemExit("未設定 Google 登入：.env 要有 GOOGLE_CLIENT_ID 和 GOOGLE_CLIENT_SECRET 兩行。")
        print(f"client ID：{cfg['client_id']}（{len(cfg['client_id'])} 字）")
        problem = google_id_problem(cfg["client_id"])
        if problem:
            print(f"格式檢查：{problem}")
        redirect = (a.redirect_uri or "").strip()
        if not redirect:
            base = os.environ.get("THEOCLAW_URL", "").strip().rstrip("/")
            if not base:
                raise SystemExit("請加 --redirect-uri https://你的網域/auth/google/callback，"
                                 "或先在 .env 設定 THEOCLAW_URL=https://你的網域")
            redirect = base + "/auth/google/callback"
        print(f"返回網址：{redirect}")
        state, message = google_client_check(cfg["client_id"], redirect)
        print(f"結果：{message}")
        if state != "ok":
            if state != "network":
                print("修正 .env 後請執行：sudo systemctl restart theoclaw-scoring")
            raise SystemExit(1)
    else:
        chat = ({"model": a.chat_model, "daily_limit": a.daily_limit, "budget_usd": a.budget,
                 "group_daily_limit": a.group_daily_limit, "sermon_daily_limit": a.sermon_daily_limit,
                 "kb": a.kb, "kbs": dict(x.split("=", 1) for x in a.tradition_kb)} if a.chat else None)
        try:
            store = Store(chat=chat, rubric=Path(a.rubric), storage=a.storage)
        except Exception as e:  # the database is the usual cause: say so in one line, not a traceback
            if type(e).__module__.startswith(("sqlalchemy", "pymysql")):
                raise SystemExit(f"連不上資料庫（{db_mod.db_url().split('@')[-1]}）：{getattr(e, 'orig', e)}\n"
                                 "請檢查 .env 的 THEOCLAW_DB（帳號、密碼、資料庫名稱）以及 MySQL 是否在執行。") from None
            raise
        print(f"資料存放：{store.db.url}")
        if chat:
            from theoclaw.llm import api_key, role
            provider = role("agent", model=a.chat_model).provider
            if provider.api_key_env and not api_key(provider):
                print(f"警告：.env 沒有 {provider.api_key_env}，提問會失敗；請加上金鑰後 sudo systemctl restart theoclaw-scoring")
        note = (f"；提問模式開啟（{a.chat_model}，每人每天 {a.daily_limit} 題，總上限 ${a.budget}，"
                f"已花 ${store._spent():.2f}）") if chat else ""
        gnote = "；未設 Google 登入（.env 缺 GOOGLE_CLIENT_ID/SECRET）"
        if store.google:
            gnote = f"；Google 登入可用（client ID: {store.google['client_id']}）"
            problem = google_id_problem(store.google["client_id"])
            if problem:
                gnote += f"；警告：{problem}"
        print(f"{len(store.items)} 個回答、{len(store.raters)} 位評分人{note}{gnote}。"
              f"http://{a.host}:{a.port}/?t=<代碼>  （Ctrl+C 停止）")
        ThreadingHTTPServer((a.host, a.port), make_handler(store)).serve_forever()


if __name__ == "__main__":
    main()
