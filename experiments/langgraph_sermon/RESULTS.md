# 新舊講章流程對比（2026-11-17）

同樣 5 題講章（`compare.py` 的 PROMPTS：路加 15、羅馬 5、約翰 3、以弗所 2、詩篇 23），整篇模式（`prepare`），
模型 deepseek-flash，知識庫 methodist.en.deepseek-flash，每題新舊各跑一次（n=1）。
只用確定性評分，沒有用任何模型當評審。原始紀錄：`runs/langgraph-compare/main/`（不進 git）。

| 指標 | 舊流程（plain Python） | LangGraph |
|---|---|---|
| 完成 / 出錯 | 5 / 0 | 5 / 0 |
| 經文逐字無誤（no_misquotes） | 5/5 | 5/5 |
| 沒有內部用語（no_internal_words） | 5/5 | 5/5 |
| 全繁體 | 5/5 | 5/5 |
| 未能核實（平均每篇） | 0 | 0 |
| 查核陳述數（平均） | 15 | 15.6 |
| 不存在的要點 / 查不到的經文標記 | 0 / 0 | 0 / 0 |
| 重試（舊：改寫一次；新：回到研究） | 0 | 0 |
| 講章長度（平均字數） | 3135 | 4183（+33%） |
| 成本（平均 / 5 篇合計） | $0.048 / $0.239 | $0.054 / $0.272（+14%） |
| 時間（平均 / 最長） | 133 s / 142 s | 153 s / 180 s（+15%） |

LangGraph 各節點平均：經文研究 56 s $0.016 ∥ 傳統研究 48 s $0.016（並行）→ 講章助手大綱 12.5 s $0.003 → 組稿 43 s $0.009 → 查核 38 s $0.010。

結論：
- 確定性指標兩邊都滿分，這 5 題分不出品質高下（和 10 月的評分一樣，規則評分已飽和）。
- 新流程多了一步大綱，講章長了約三分之一，成本和時間各多約 15%。
- 10 次真實執行都沒有觸發重試（第一次查核就沒有問題），所以「查核 → 回到研究」的迴圈只在假模型單元測試裡驗證過；
  它的價值要在會產生未能核實的題目上才看得出來。
- LangGraph 的好處在工程面：每個節點的成本與時間自動記錄（`graph_trace`）、SQLite 檢查點可以從失敗處續跑、大綱後可暫停讓牧者修改（`hitl`）。

花費：對比 $0.512（舊 $0.239 + 新 $0.272），測試伺服器驗證 $0.093，合計約 $0.60。

## 流程圖

```mermaid
graph TD;
	__start__([start]) --> prep;
	prep -.-> scripture_research;
	prep -.-> wesley_research;
	prep -.->|turn| sermon_assistant;
	prep -.->|assemble| compose;
	scripture_research --> join_briefs;
	wesley_research --> join_briefs;
	join_briefs -.->|research| __end__([end]);
	join_briefs -.-> sermon_assistant;
	sermon_assistant -.->|turn| verifier;
	sermon_assistant -.-> outline_review;
	outline_review --> compose;
	compose --> verifier;
	verifier -.->|有問題且重試 < 2| plan_retry;
	verifier -.-> __end__;
	plan_retry -.-> scripture_research;
	plan_retry -.-> wesley_research;
	plan_retry -.->|assemble| compose;
```

（`graph.mmd` 是 `graph.get_graph().draw_mermaid()` 的原始輸出。）
