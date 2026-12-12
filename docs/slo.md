# SLO 與告警（Operator / QA：賴，issue #32）

程式：`app/metrics.py`；測試：`tests/test_metrics.py`；數字看 `GET /admin/metrics.json`（admin）。
flag 怎麼關、關完怎麼確認，見 [kill-switch-runbook.md](ops/kill-switch-runbook.md)。

## 1. 資料怎麼流

```mermaid
flowchart LR
  U[使用者請求] --> H[計時＋記狀態碼]
  U --> F["features.py<br/>解析、LLM 出題"]
  H --> M[(metrics.py 記憶體)]
  F --> M
  H --> L["JSON log<br/>一行一筆"]
  F --> L
  M --> A["/admin/metrics.json"]
  M --> S{burn rate<br/>超過門檻?}
  S -- 是 --> E["slo_alert log（ERROR）"]
  E --> O["Operator：看 runbook<br/>關 ai_quiz flag"]
```

## 2. SLI 與 SLO

| 項目 | 定義 |
| --- | --- |
| SLI | AI 解析在 5 秒內成功回應的次數 ÷ AI 解析總次數 |
| 好事件 | `explanation_latency_ms` ≤ 5000 |
| 壞事件 | `explanation_latency_ms` > 5000，或解析 API 回 5xx，或作答結果頁（單題、整份送出）在使用者有開 `ai_quiz` 時回 5xx |
| 不算 | 出題耗時（LLM 呼叫，另外看 `llm_latency_ms_p50`／`p95`）；4xx（沒權限、還沒作答） |
| SLO | 99% |
| 錯誤預算 | 1%（每 1000 次解析最多 10 次壞事件） |

## 3. 告警規則（burn rate）

burn rate = 壞事件比例 ÷ 錯誤預算 1%。burn rate 1 代表剛好用完預算的速度。
長、短兩個窗格**都**超過門檻才告警：長窗格避免一瞬間的抖動，短窗格讓問題解決後告警很快停止。
長窗格少於 10 筆不告警。

| 等級 | burn rate | 壞事件比例 | 長／短窗格 | 觸發後的處理 | 時限 |
| --- | --- | --- | --- | --- | --- |
| critical | ≥ 14.4 | ≥ 14.4% | 1 小時／5 分鐘 | 立刻關閉 `ai_quiz` flag | 馬上 |
| high | ≥ 6 | ≥ 6% | 6 小時／30 分鐘 | 查原因，查不到就關閉 `ai_quiz` | 30 分鐘 |
| ticket | ≥ 1 | ≥ 1% | 3 天／6 小時 | 開 issue | 下一個工作天 |

負責人：賴（備援：PM Juinn；LLM 問題找林）。

### 收到告警後

1. 打開 `/admin/metrics.json`，看 `slo.alerts` 哪一級 `firing`，再看 `http` 裡解析路由的 5xx 與 p95。
2. critical：到 `/admin/flags` 對 `ai_quiz` 按「只關這個 flag」，照 runbook 做 4 項確認。
3. 在 issue 記下時間、等級、burn rate、處理方式。
4. 修好後重新開啟，rollout 填回原本的值。

告警本身**不會**自動關 flag。自動 kill switch 仍是原本兩條（錯誤率 ≥ 20%、LLM 成本超過預算）。

## 4. 四大黃金指標

| 指標 | `/admin/metrics.json` 欄位 |
| --- | --- |
| Latency | `http.<路由>.latency_ms_p50`／`p95` |
| Traffic | `http.<路由>.requests` |
| Errors | `http.<路由>.errors_4xx`／`errors_5xx`（比例：`error_rate_4xx`／`error_rate_5xx`） |
| Saturation | `saturation.llm_budget_used_ratio`（今日 LLM 成本 ÷ 每日預算） |

靜態檔與 `/healthz` 不算進黃金指標，避免稀釋延遲與請求數。

## 5. Log 格式與隱私

logger `coursebuddy.metrics`，一行一筆 JSON，`type` = `request`／`event`／`llm_call`／`slo_alert`。

```json
{"time": "2026-12-05T10:00:00.000+00:00", "type": "request", "method": "GET", "route": "/api/quizzes/<int:qid>", "status": 200, "duration_ms": 3.1, "user_hash": "9f2c1a7b4e0d8c53", "variants": {"ai_quiz": "on", "spaced_reminder": "off"}}
```

| 會記 | 不會記 |
| --- | --- |
| 路由樣板、狀態碼、耗時、flag 分組 | 實際網址、查詢參數 |
| `user_hash`（HMAC-SHA256，金鑰是 `SECRET_KEY`） | user id、email |
| 模型名稱、token 數、成本、成功與否 | prompt、講義、LLM 回答、API key |

## 6. 給組員的接法

```python
# features.py（出題）：成功和失敗都記一次；和 record("llm_call", ...) 二選一
metrics.record_llm_call(user=g.user, success=True, model=..., input_tokens=...,
                        output_tokens=..., latency_ms=..., cost_usd=...)

# 回饋按鈕（#34）
metrics.record("ai_feedback_up", "ai_quiz", user=g.user)     # 或 ai_feedback_down、ai_report_error
```

## 7. 目前的限制

- 資料在記憶體：重啟歸零，3 天窗格實際上只涵蓋這次啟動之後；多個 worker 各算各的。
- 沒有外部通知（Email、Slack）：告警寫在 ERROR log 和 `/admin/metrics.json`，要有人看。
- 解析是出題時就產生好的，顯示延遲是毫秒級，所以現階段 SLI 主要反映解析 API 與作答結果頁的失敗。
- 告警狀態只在有新的 SLI 事件，或有人打開 `/admin/metrics.json` 時重新判斷；解析沒人用、或錯誤都發生在其他路由時，狀態不會自己更新。
- `H2` 護欄的回報率讀 `explanation_reported`。解析下方的「回報解析錯誤」按鈕（#34）會同時記 `ai_report_error` 和 `explanation_reported`，所以不會漏算；直接呼叫 `metrics.record("ai_report_error", ...)` 則不會算進去。
