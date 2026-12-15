# CourseBuddy 的 MySQL 資料庫

沒設定 `DATABASE_URL` 時，CourseBuddy 照舊把資料放在記憶體（重開伺服器就清空），測試與 CI 都不需要 MySQL。
設定之後，所有新增與修改都會同步寫進 MySQL，重開伺服器時再讀回來。

## 需要

- MySQL 8.0.16 以上（CHECK 限制從 8.0.16 才會真的檢查；`DEFAULT (CURRENT_DATE)` 需要 8.0.13 以上）。
  XAMPP 內建的 MariaDB（10.2 以上）語法上應該也可以，但還沒有實測過。
- `pip install -r requirements.txt`（裡面有 PyMySQL）

## 第一次設定

1. 用 root 建資料庫與專用帳號（mysql 用戶端或 MySQL Workbench 都可以）：

   ```sql
   CREATE DATABASE coursebuddy CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
   CREATE USER 'coursebuddy'@'localhost' IDENTIFIED BY '自己設一個密碼';
   GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, DROP, TRIGGER, REFERENCES,
         CREATE VIEW, SHOW VIEW, CREATE ROUTINE, ALTER ROUTINE, EXECUTE
       ON coursebuddy.* TO 'coursebuddy'@'localhost';
   ```

   程式只用到 SELECT／INSERT／UPDATE／DELETE；其他權限是給 `init-db` 建表、視圖、觸發程序與預存程序用的，建好之後可以收回：
   `REVOKE CREATE, ALTER, INDEX, DROP, TRIGGER, REFERENCES, CREATE VIEW, CREATE ROUTINE, ALTER ROUTINE ON coursebuddy.* FROM 'coursebuddy'@'localhost';`

   已經照舊版說明建好帳號的話，補上新的權限再執行一次 `init-db`（會建立新的 `upload_usage` 表和預存程序）：
   `GRANT CREATE VIEW, SHOW VIEW, CREATE ROUTINE, ALTER ROUTINE, EXECUTE ON coursebuddy.* TO 'coursebuddy'@'localhost';`

2. 在 `.env` 加一行（密碼只放本機 `.env`，不要 commit）：

   ```
   DATABASE_URL=mysql://coursebuddy:你的密碼@127.0.0.1:3306/coursebuddy
   ```

3. 建表與觸發程序（可以重複執行，不會清掉資料）：

   ```
   flask --app run init-db
   ```

   跑完會檢查 6 個觸發程序和預存程序是不是真的建好了；沒建好會直接報錯，並說明原因與解法。

   也可以在 MySQL Workbench 開 `db/schema.sql` 直接執行（檔案裡有 `DELIMITER`，用戶端看得懂）。

4. 照平常啟動：`python run.py`。log 會出現 `database connected kind=mysql {...}`，列出讀回幾筆資料。
   資料庫是空的時候，會先寫入內建的示範帳號（alice、bob、betty、ben、admin）和 3 份示範講義。

## init-db 失敗時

MySQL 8 預設開著二進位日誌（binary log），這時沒有 SUPER 權限的帳號（例如 `coursebuddy`）建觸發程序會被擋下：
`ERROR 1419: You do not have the SUPER privilege and binary logging is enabled`。
資料表會先建好，但觸發程序和預存程序都沒建，之後 `CALL sp_learning_report` 會說不存在、錯題本也不會自動產生。解法擇一：

- 用 root 建一次（觸發程序與預存程序的擁有者會是 root，程式照常可以用）：

  ```
  mysql -u root -p coursebuddy < db/schema.sql
  ```

- 或用 root 允許一般帳號建，再跑一次 `flask --app run init-db`（只建議本機開發用）：

  ```sql
  SET GLOBAL log_bin_trust_function_creators = 1;
  ```

確認有建好：`SHOW TRIGGERS FROM coursebuddy;` 應該有 6 個，`SHOW PROCEDURE STATUS WHERE Db = 'coursebuddy';` 應該有 `sp_learning_report`。
如果示範資料（`seed_report.sql`）是在觸發程序建好之前灌的，錯題本與複習排程會是空的：刪掉資料庫重建、重新灌一次。

## 寫進哪些表

| 動作 | 表 |
|---|---|
| Google 登入的新使用者、改角色、登出 | users |
| 上傳 PDF／字幕、YouTube、網頁連結 | materials、material_pages，以及當天的上傳次數 upload_usage |
| AI 整理講義 | material_summaries |
| 出題（含弱點練習的頁碼） | quizzes、quiz_focus_pages、questions、question_options |
| 作答 | attempts、wrong_items、review_schedule（同一個 transaction；見下面「錯題本」） |
| 解析的讚／倒讚／回報 | explanation_feedback |
| 複習提醒、關閉提醒 | reminders、users.reminder_enabled |
| 問這份講義 | qa_logs、qa_citations |
| 刪除講義（講義頁的「刪除這份講義」） | `DELETE FROM materials`，其他表由外鍵 `ON DELETE CASCADE` 一起刪掉 |
| 刪除帳號（首頁最下面的「刪除我的帳號」） | `DELETE FROM users`，自己的資料由 `ON DELETE CASCADE` 刪掉；flag_audit、experiment_events、llm_calls 由 `ON DELETE SET NULL` 留下匿名紀錄 |
| 功能旗標變更、kill switch | feature_flags、flag_allowlist、flag_audit（flags.json 仍是正本） |
| LLM 呼叫、實驗事件 | llm_calls、experiment_events |

Admin 實驗頁產生的模擬使用者與作答（experiment_sim）只放在記憶體，不會寫進資料庫。

## 視圖

`schema.sql` 另外建兩個視圖（`CREATE OR REPLACE VIEW`，重複執行 `init-db` 也沒關係）：

| 視圖 | 用途 |
|---|---|
| `v_next_review` | 每筆錯題下一次還沒完成的複習。錯題本頁面的「該複習」直接查這個視圖（`Repo.due_reviews`） |
| `v_quiz_quota` | 每人每天已出幾份測驗、還能出幾份（上限 20；不另存計數器） |

## 預存程序

`sp_learning_report(使用者, 日期)`：某位使用者到某一天為止的學習報告，每份講義一列（測驗數、作答數、答對率、錯題數、今天該複習幾題）。
app 本身不呼叫它（CI 的 SQLite 沒有預存程序），是給報告與管理者查詢用的：

```sql
CALL sp_learning_report('alice', '2026-12-13');
```

## 每日上傳次數（upload_usage）

每人每天最多上傳 `UPLOAD_DAILY_LIMIT` 次（預設 10）。接資料庫後計數放在 `upload_usage`，重開伺服器不會歸零，
開多個 worker 也共用同一個計數。檢查和加一是同一句：

```sql
UPDATE upload_usage SET used = used + 1
 WHERE user_id = ? AND used_on = ? AND used < 上限;   -- 影響 1 列 = 可以上傳；0 列 = 已達上限
```

兩個上傳同時進來時，InnoDB 會鎖住這一列讓第二個等第一個做完，所以不會兩個都看到「還沒滿」而一起超過上限。
上傳失敗會把次數退回（`used = used - 1`）。舊日期的列不會自動刪，一人一天一列，量很小。

## 連線池與開機同步

- MySQL 連線用完放回連線池（最多 5 條）重複使用，下次拿出來先 `ping` 確認還連著；交易出錯的連線直接關掉不放回去。
  不用每個請求都重新連線，速度快很多。
- 開機時用 `flags.json` 同步 `feature_flags`。如果兩次開機之間有人改了 `flags.json`，
  稽核紀錄會寫一筆，原因是「[開機同步] 依 flags.json 更新」，看得出是哪次開機改的。
  連線放回池子前會把 `@change_reason` 清掉，不會讓下一個請求沿用上一個原因。

## 唯讀報表帳號與備份

給助教或做報表的人一個只能讀的帳號，看不到也改不到其他東西：

```sql
CREATE USER 'cb_report'@'localhost' IDENTIFIED BY '自己設一個密碼';
GRANT SELECT ON coursebuddy.v_next_review  TO 'cb_report'@'localhost';
GRANT SELECT ON coursebuddy.v_quiz_quota   TO 'cb_report'@'localhost';
GRANT EXECUTE ON PROCEDURE coursebuddy.sp_learning_report TO 'cb_report'@'localhost';
```

備份與還原（`--routines --triggers` 才會連預存程序與觸發程序一起備份；`--single-transaction` 不鎖表）：

```
mysqldump -u root -p --single-transaction --routines --triggers coursebuddy > coursebuddy_backup.sql
mysql -u root -p coursebuddy < coursebuddy_backup.sql
```

## 報告第六章的示範資料與查詢

- `db/seed_report.sql`：5 位使用者、5 份教材、5 份測驗、12 題、20 筆作答（11 筆答對）、回饋、提醒、問答、旗標、實驗事件、AI 呼叫紀錄。
  只新增作答；錯題本與複習排程由觸發程序產生。「今天」固定當作 2026-12-13。
- `db/report_queries.sql`：報告 6.2～6.15 的查詢（MySQL 語法），每段開頭的編號對應報告小節。

在一個新的資料庫上：

```
flask --app run init-db
mysql -u coursebuddy -p coursebuddy < db/seed_report.sql
mysql -u coursebuddy -p --force coursebuddy < db/report_queries.sql
```

`report_queries.sql` 裡有一行故意會失敗（6.9：沒作答就給回饋，被觸發程序擋下），所以要加 `--force`；
用 MySQL Workbench 的話，一段一段選起來執行（Ctrl+Enter）。

順序要注意：

1. **先查詢、再啟動 app。** app 開機時會用 `flags.json` 覆蓋 `feature_flags`（`flags.json` 是正本），
   旗標值不同就會觸發 `trg_flag_audit` 多寫稽核紀錄，6.10 的結果會不一樣。
2. 想在畫面上看到這份資料：匯入 seed 後再啟動 app，log 會出現 `{'users': 5, 'materials': 5, 'quizzes': 5, 'attempts': 20}`。
   seed 的日期在 2026-12-01～12-13，要看複習到期的樣子，用 admin 的示範時鐘（`/admin/demo-clock`）把日期調到 2026-12-13。

`tests/test_db.py::test_report_seed_loads_into_app` 會在 CI 用 SQLite 確認 seed 放得進現在的資料表、app 讀得回來。

## 錯題本：觸發程序和程式各管什麼

| | 觸發程序 `trg_attempt_update_wrong_book`（MySQL） | 程式 `features.apply_answer` → `Repo._sync_wrong_item` |
|---|---|---|
| 答錯 | 建立錯題，排第 1、3、7 天；又答錯就 ease −0.3、lapses +1、從當天重排 | 相同（已經一致就不再寫） |
| 答對且有到期的複習 | 完成最早到期的一次 | 相同 |
| 第 7 天之後 | 不處理 | 依 ease 繼續排「加強複習」，寫成 review_schedule 第 4 筆以後；間隔夠長就算熟了 |
| 對照組（spaced_reminder 不是 on）提前重做答對 | 不處理（`done_on` 不能早於 `due_date`） | 算訂正完成，刪掉這題還沒到期的排程 |

作答時程式先算出這題的新狀態，和 `INSERT INTO attempts` 放在同一個 transaction：
觸發程序處理第 1、3、7 天，程式補上加強複習和對照組的提前訂正，所以 `wrong_items`／`review_schedule`
和畫面上的錯題本一致，報表與 SQL 查詢（例如 `v_next_review`）看到的就是使用者看到的。
沒有觸發程序的資料庫（CI 的 SQLite）由程式寫出同樣的結果，見 `tests/test_db.py`。

注意：這個同步從這版開始，之前已經寫進資料庫的錯題不會回頭補上加強複習；下一次作答那一題時就會補齊。
