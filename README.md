# CourseBuddy
 
> AI 課程複習助手：上傳講義 PDF → 自動出題 → 依遺忘曲線提醒回來複習錯題
 
DevSecOps 課程期末專案（Assignment 10：Hypothesis-Driven Development + Feature Toggles）。Final Demo：**2026/12/15**。
 
- 目前專案進度 board：[CourseBuddy-AI Projects](https://github.com/orgs/CourseBuddy-AI/projects/1)
- 詳細分工與進度：[docs/期末專案分工.md](docs/期末專案分工.md)（本週 A11：PR 與 Review 分工、審查順序都在這份文件最上面）
- 設計、維運、安全文件：見下方「[文件](#文件)」
## 專案目標
 
CourseBuddy 讓修 AI 課的學生上傳講義 PDF，自動產生練習題，並依遺忘曲線提醒回來複習錯題。
 
本專案同時是一個 HDD 實驗：把兩個功能放在 feature toggle 後面，只對實驗組開啟，用數據驗證假設是否成立。
 
## 功能
 
### 核心功能（一直開著，不放 toggle）
 
- 登入與角色權限
- 上傳講義 PDF，或上課影片的字幕檔（.srt／.vtt），出處顯示影片時間
- 貼 YouTube 連結出題，每段可以跳到影片那一秒（目前是示範字幕）
- 上傳上課影片或錄音，轉成逐字稿出題（預設是示範逐字稿；設定 `TRANSCRIBE_PROVIDER=openai` 和 `TRANSCRIBE_API_KEY` 才會呼叫付費的 Whisper API）
- 出題、作答，系統記錄對錯
- 錯題本和講義題目可以匯出到 Anki（純文字匯入檔），帶到手機繼續複習
- 錯題本
- 問這份講義：只根據講義回答並附出自第幾頁，講義沒寫的就說找不到（沒設定 LLM 時顯示講義裡最相關的句子）
### 兩個實驗功能（放在 feature toggle 後面）
 
| Flag | ON | OFF |
| --- | --- | --- |
| `ai_quiz` | 答錯後顯示 AI 解析＋「出自講義第 X 頁」，可回報解析錯誤 | 答錯只顯示正確答案 |
| `spaced_reminder` | 答錯的題在第 1、3、7 天提醒回來重做；之後答對就拉長間隔（加強複習，答錯從第 1 天重來），間隔超過 60 天算熟了 | 錯題只留在錯題本 |
 
| 假設 | 成功指標 | 防護指標（不能變差） |
| --- | --- | --- |
| H1 `spaced_reminder`：提醒會讓更多學生回來複習 | 7 天內回來重做錯題的使用者比例比 OFF 組高 20% | 關閉提醒比例 ≤ 10%、錯誤率不上升 |
| H2 `ai_quiz`：解析＋頁碼會讓學生更理解錯在哪裡 | 同一題第二次作答正確率比 OFF 組高 15% | 解析回應 ≤ 5 秒、「解析錯誤」回報率不上升、LLM 成本不超出預算 |
 
### Toggle 規則
 
- 只有 `beta_tester` 角色會被分流到實驗組。
- 分流方式：`sha256(flag:user_id) % 100 < rollout`，同一個使用者每次都落在同一組。
- 伺服器端也會檢查：flag 為 OFF 時直接呼叫 API 會回 **403**（隱藏按鈕不算存取控制）。
- `flags.json` 存檔即生效（熱重載），不用重啟；把 `enabled` 改成 `false` 就是 kill switch。
- 已排程的提醒在發送前會再檢查一次 flag。
## 成員與分工
 
| 成員 | GitHub | 角色 | Task | 負責範圍 |
| --- | --- | --- | --- | --- |
| Juinn | [@Juinn226](https://github.com/Juinn226) | PM | 1 | 成員與角色、Project board、時程；作答與兩個實驗功能 |
| 陳儀珊 | [@yishan2004931022-glitch](https://github.com/yishan2004931022-glitch) | Developer A | 2 | App 骨架、登入、session、RBAC/ABAC、伺服器端權限檢查 |
| 林 | [@a7654599](https://github.com/a7654599) | Developer B | 2 | CI、Dependabot、pip-audit、密鑰管理、PDF 上傳與 LLM 安全、架構圖 |
| 張 | [@a0966568571-bot](https://github.com/a0966568571-bot) | Designer | 3 | 兩個假設、ON/OFF 畫面、user flow |
| 賴 | [@Cindy5180](https://github.com/Cindy5180) | Operator / QA | 3 | flags、rollout、kill switch、監控、測試 |
 
## 技術與架構
 
- Python 3.12、Flask 3.1；資料先放在記憶體
- 角色：`student`、`beta_tester`、`admin`（RBAC），講義與作答紀錄只有擁有者能讀寫（ABAC）
- 登入：Google OAuth 2.0 / OIDC（Authlib），見下方「Google 登入」；Session 用 Flask 簽章 cookie
### 程式結構（開發中）
 
| 檔案 | 內容 | 負責 |
| --- | --- | --- |
| `app/__init__.py`、`run.py`、`store.py` | App 骨架、示範帳號與講義 | 陳儀珊 |
| `db.py`、`db/schema.sql` | MySQL：開機讀回資料、新增修改同步寫入、`init-db` 指令（見 [db/README.md](db/README.md)） | 陳儀珊 |
| `auth.py`、`google_auth.py` | 登入、session、`g.user`、`login_required`、`role_required`、`can_view_material`、CSRF | 陳儀珊 |
| `flags.json`、`flags.py` | `is_on`、`feature_required`、Admin flag 控制台 | 賴 |
| `metrics.py` | 事件紀錄、structured log、黃金指標與 SLO burn rate 告警、LLM 用量與成本（`record_llm_call`） | 賴 |
| `features.py` | 作答與對錯紀錄、AI 解析＋頁碼、第 1/3/7 天提醒、每日出題上限、`llm-check`／`send-reminders` 指令 | Juinn |
| `quiz_engine.py` | LLM 出題：格式錯誤重試一次、輸出驗證、防 prompt injection 與假頁碼、失敗退回規則式題目 | Juinn |
| `analysis.py` | H1/H2 實驗結果判定（對照門檻與護欄）、`/admin/experiment/report.json`、`experiment-report` 指令 | Juinn |
| `upload.py` | PDF 上傳檢查、每人每日上傳次數上限 | 林 |
| `transcribe.py` | 影音上傳檢查（副檔名＋檔頭＋獨立大小上限）、語音轉文字（示範／Whisper） | Selina |
| `youtube.py` | YouTube 連結驗證、字幕來源（目前只有示範字幕）、跳到影片秒數 | Selina |
| `subtitles.py` | 字幕檔（.srt／.vtt）切成每段約 2 分鐘，出處顯示影片時間 | Selina |
| `templates/`、`static/` | 畫面與兩個功能的 ON/OFF 區塊 | 陳儀珊、張 |
| `routes.py` | 頁面路由、`/admin/users`、`/healthz` | 陳儀珊 |
| `tests/` | pytest（權限、上傳、flags、kill switch、LLM、指標、TC1–TC7） | 各負責人 |
 
## 本機執行
 
```bash
git clone https://github.com/CourseBuddy-AI/CourseBuddy.git
cd CourseBuddy
python -m venv .venv
source .venv/bin/activate        # Windows：.venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env             # 填入 SECRET_KEY 等值，.env 不要 commit
python -m pytest -v
```
 
啟動：`python run.py`。

看 H1/H2 目前的判定結果（成立／不成立／護欄沒過／樣本不足）：

```bash
flask --app run experiment-report            # H1 用 7 天回訪率
flask --app run experiment-report --days 3   # demo 前看 3 天的先行指標
```

admin 登入後也可以看 `/admin/experiment/report.json`（加 `?days=3` 同上）。

其他指令與頁面：

```bash
flask --app run llm-check        # 用示範講義真的打一次 LLM，印出題數、耗時、token、成本（會花一點錢）
flask --app run send-reminders   # 送出今天到期的複習提醒（可用 cron 每天跑）
```

| 路徑 | 誰能看 | 內容 |
| --- | --- | --- |
| `/healthz` | 所有人 | 健康檢查，回 `{"status": "ok"}`（smoke 檢查用） |
| `/admin/metrics.json` | admin | 黃金指標、LLM 用量與成本、SLO、各 flag 分組，見 [docs/slo.md](docs/slo.md) |
| `/admin/flags` | admin | flag 控制台、rollout、kill switch，見 [docs/ops/feature-flags.md](docs/ops/feature-flags.md) |

LLM 相關設定（`LLM_BASE_URL`、逾時、每日預算）見 [docs/ops/llm-rollout.md](docs/ops/llm-rollout.md)。
 
### 環境變數
 
| 變數 | 用途 | 機密 |
| --- | --- | --- |
| `APP_ENV` | 執行環境：`development` 才有示範登入；`staging`、`production` 只能用 Google 登入 | 否 |
| `SECRET_KEY` | Session 簽章金鑰 | 是 |
| `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET` | Google OIDC 登入；沒設定時不會出現 Google 登入按鈕 | Secret 是 |
| `ALLOWED_EMAIL_DOMAIN` | 只允許這個網域登入（台科 Google 帳號是 `gapps.ntust.edu.tw`；`mail.ntust.edu.tw` 不是 Google 帳號），其他網域回 403；production 必填，不限網域要明確填 `*` | 否 |
| `ADMIN_EMAILS` | 第一次用 Google 登入時設為 admin 的 email（逗號分隔） | 否 |
| `BETA_TESTER_EMAILS` | 第一次用 Google 登入時設為 beta_tester 的 email（逗號分隔） | 否 |
| `LLM_API_KEY` | AI 解析用的 LLM 金鑰；沒有時用示範文字 | 是 |
| `LLM_MODEL` | LLM 模型名稱 | 否 |
 
### Google 登入

1. Google Cloud Console → APIs & Services → Credentials → **Create OAuth client ID**（Web application）
2. Authorized redirect URI 填 `http://localhost:5000/auth/callback`（部署後再加正式網址）
3. 把 `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`、`ALLOWED_EMAIL_DOMAIN` 寫進 `.env`，重新啟動
4. 登入頁按「使用 Google 帳戶登入」

| 路由 | 用途 |
| --- | --- |
| `GET /login/google` | 導向 Google（帶 `state`、`nonce`） |
| `GET /auth/callback` | Google 回傳；Authlib 驗 `state`、`nonce`、id_token 簽章／iss／aud／exp |
| `POST /logout` | 登出（要帶 CSRF token），清除整個 session |

- 第一次登入依 `ADMIN_EMAILS`、`BETA_TESTER_EMAILS` 指派角色，其他人是 student；之後改角色用 `/admin/users`
- `email_verified` 不是 `true`、網域不符：403，錯誤頁顯示原因；`state` 不符、按取消、token 無效：401
- 登入成功會換新 session（防 session fixation）
- production 缺 `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`、`ALLOWED_EMAIL_DOMAIN` 任一個就拒絕啟動
- production 信任一層 HTTPS 反向代理（ProxyFix），`redirect_uri` 會是 `https://正式網址/auth/callback`
- 錯誤頁只顯示 `abort_user()` 給的中文說明；一般 `abort(400, "...")` 的說明是給開發者看的，不會顯示

## 安全設計（DevSecOps）
 
- **密鑰管理**：機密只放 GitHub Environment `ci` 的 Secrets，CI 以 `${{ secrets.XXX }}` 注入成環境變數；非機密設定放 Variables。`.env` 列在 `.gitignore`，repo 只放 `.env.example`。
- **Secret scanning＋Push protection**：已開啟，推送含金鑰的 commit 會被擋下。
- **SCA**：Dependabot 每週檢查 pip 與 GitHub Actions 並自動開 PR；CI 每次 push／PR 用 `pip-audit --strict` 把關，有已知漏洞就失敗。
- **SAST**：CI 每次 push／PR 用 `bandit -r app -ll -ii` 掃描我們自己的程式碼，中風險以上（而且中信心以上）的問題就失敗；本機可以跑同一行指令。
- **CI 最小權限**：workflow 預設 `permissions: contents: read`。
- **Smoke 檢查**：CI 的 `smoke` job 用 `APP_ENV=production` 啟動 app，確認 `/healthz`、`/login` 回 200；secret 沒設好 app 會拒絕啟動，job 就失敗。`test`、`smoke` 都不讀真的 `LLM_API_KEY`，測試一律用 stub。
- **伺服器端授權**：每個受保護路由都檢查登入、角色與資源擁有者（防 IDOR）；未登入 401、無權限 403。
- **PDF 上傳**：檢查副檔名與檔頭 `%PDF-`、大小與頁數上限，檔名去除路徑。
- **字幕上傳**：只收文字（拒絕含 NUL 的檔案）、必須有 `-->` 時間軸，去掉標籤與樣式碼；段數與每段字數沿用 PDF 的上限，影片檔本身不上傳。
- **LLM**：講義內容只當資料不當指令（防 prompt injection），輸出用固定 JSON 格式驗證，每人每日呼叫有上限；log 只記模型、token、耗時、成本，不記 prompt、講義與回答。
- **監控**：SLO 99%（AI 解析 5 秒內成功回應），burn rate 三級告警，處理步驟見 [docs/slo.md](docs/slo.md) 與 [kill switch 手冊](docs/ops/kill-switch-runbook.md)。
## 開發流程
 
1. 每件工作對應一張 issue，放在 Project board 上。
2. 從 `main` 開分支，只改自己負責的檔案。
3. 開 PR：照 PR 模板填寫（做了什麼、`Closes #issue`、怎麼測的、需要特別看的地方），並指定一位組員審核。
4. 審核者在 **1 個工作天內**回覆，留具體意見（Blocking／Suggestion／Question），不要只寫 LGTM。
5. 作者回覆意見、推修正；有 approve、CI（`test`、`sca`、`smoke`）通過、討論都 resolved 才合併。
6. 共用介面（`g.user`、`login_required`、`role_required`、`can_view_material`、`is_on`、`feature_required`）的名稱不要自行更改。

`main` 有 ruleset（`protect-main`）保護，以下由 GitHub 強制執行：

- 不能直接 push 到 `main`，一律走 PR；不能 force push、不能刪除 `main`
- 至少 1 個 approve；有新的 push 時舊的 approve 會失效，推修正後要請審核者再按一次
- 必須通過 `test`、`sca`、`smoke` 三個檢查
- 所有 review 討論都要 resolved
## 文件

| 文件 | 內容 | 負責 |
| --- | --- | --- |
| [docs/期末專案分工.md](docs/期末專案分工.md) | 分工、A11 審查順序、進度 | Juinn |
| [docs/design/experiment.md](docs/design/experiment.md) | 兩個假設、事件、ON/OFF 畫面 | 張 |
| [docs/design/user-flow.md](docs/design/user-flow.md) | 改版前後的 user flow | 張 |
| [docs/security/auth.md](docs/security/auth.md) | 認證與授權設計 | 陳儀珊 |
| [docs/CourseBuddy_security_architecture.drawio](docs/CourseBuddy_security_architecture.drawio) | 安全架構圖 | 林 |
| [docs/ops/feature-flags.md](docs/ops/feature-flags.md) | flag 架構、rollout 計畫 | 賴 |
| [docs/ops/kill-switch-runbook.md](docs/ops/kill-switch-runbook.md) | 出事時怎麼關 flag | 賴 |
| [docs/ops/llm-rollout.md](docs/ops/llm-rollout.md) | ai_quiz 串接真實 LLM 與上線檢查 | Juinn |
| [docs/slo.md](docs/slo.md) | SLI／SLO、burn rate 告警與處理 | 賴 |

## 時程
 
| 時間 | 目標 |
| --- | --- |
| 11/22 | CI、Dependabot 合併；App 骨架與登入權限合併 |
| 11/23 | Flag 系統、兩個實驗功能、上傳檢查、ON/OFF 畫面合併；全員截圖 |
| 11/24 | 繳交 A10 個人報告 |
| 11/25 | A11：設定 `main` ruleset、開 issue #18–#22 |
| 11/28 | A11：每人至少開 1 個 PR 並指定審核者 |
| 11/30 | A11：回覆 review、修正、合併 |
| 12/1 | 繳交 A11 個人報告 |
| 11/25–12/8 | Google 登入、LLM 實測、合併 Dependabot PR、補齊指標與測試 |
| 12/9–12/12 | 小規模 rollout，收集 H1、H2 指標 |
| 12/15 | Final Demo |
 
