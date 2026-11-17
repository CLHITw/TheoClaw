# 實驗：講章流程改用 LangGraph（分支 langgraph-sermon）

同一組角色、提示詞和工具（`theoclaw.agent.sermon`、`theoclaw.agent.workspace`），只把編排改成 LangGraph 狀態圖：

- `graph.py`：`SermonState`（TypedDict；`trace`、`checks` 用 `operator.add` 累加）、各節點、條件邊。
  START → prep → 經文研究 ∥ 衛斯理傳統研究（並行）→ join_briefs → 講章助手（大綱）→ outline_review（`hitl=True` 時用 `interrupt` 暫停給牧者改大綱）→ 組稿 → 查核；
  查核有問題（未能核實、查不到的經文、引錯經文、不存在的要點）且重試次數 < 2：帶著問題回到研究（整篇模式）或回到組稿（講稿板組稿），否則結束。
- `engine.py`：和舊流程同名同格式的入口 `prepare`、`start`、`turn`、`assemble`（網頁不用改），每筆紀錄多了 `engine="langgraph"`、`thread_id`、`graph_trace`、`retries`。
  檢查點：SQLite（`THEOCLAW_LG_CHECKPOINTS`，預設 `runs/langgraph/checkpoints.sqlite`），以 thread_id 區分；`resume(thread_id)` 從失敗或暫停處繼續。
- `compare.py`：新舊流程跑同樣的講章題目，只用確定性評分（經文逐字、內部用語、繁體、未能核實數、成本、時間、重試次數）。結果見 `RESULTS.md`。
- `graph.mmd`：`graph.get_graph().draw_mermaid()` 的輸出。

網頁伺服器：環境變數 `THEOCLAW_SERMON_ENGINE=langgraph` 才用這裡的流程（只在測試伺服器設定）；沒設或沒裝 langgraph 時用原來的流程。
`human_scoring/deploy/pack.py` 只打包 theoclaw/、config/、data/、human_scoring/，正式版不含這個資料夾。

安裝（只給這個實驗和測試伺服器）：

    python -m pip install -r experiments/langgraph_sermon/requirements.txt
    python -m pytest tests/test_langgraph_sermon.py      # 假模型，不花錢
    python -m experiments.langgraph_sermon.compare --model deepseek-flash

## 2026-11-17 增補：譯本與傳統可多選

- 開講章表單可勾選聖經譯本（和合本、WEB、BSB、KJV、ASV、Luther 1912、Elberfelder 1905）與教會傳統（最多 3 個）；勾選順序有意義：第一個譯本是主要經文，第一個傳統是牧者自己的傳統。
- 傳統研究改用 Send API：每個勾選的傳統一個 `tradition_research` 節點（各用自己的知識庫，要點編號 B、C、D），與經文研究並行，在大綱前匯合；多於一個傳統時，講章助手和組稿收到 `TRADITIONS_NOTE`，要分開陳述、標明是哪個傳統。
- 其他譯本由程式在每處經文後附上（`theoclaw.agent.quotes.comparison_versions`）；語言規則不變：中文講章可附其他語言譯本，英文、德文只附同語言譯本。
- 舊流程（沒設 THEOCLAW_SERMON_ENGINE）只用第一個傳統、預設譯本。
- 首頁按鈕改為「我是牧者／神學生」：神學生走牧者入口，需要團契碼（可用 `add-fellowship` 另發一個）。
