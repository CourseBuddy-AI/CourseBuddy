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
   GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, DROP, TRIGGER, REFERENCES
       ON coursebuddy.* TO 'coursebuddy'@'localhost';
   ```

   程式只用到 SELECT／INSERT／UPDATE／DELETE；其他權限是給 `init-db` 建表與觸發程序用的，建好之後可以收回：
   `REVOKE CREATE, ALTER, INDEX, DROP, TRIGGER, REFERENCES ON coursebuddy.* FROM 'coursebuddy'@'localhost';`

2. 在 `.env` 加一行（密碼只放本機 `.env`，不要 commit）：

   ```
   DATABASE_URL=mysql://coursebuddy:你的密碼@127.0.0.1:3306/coursebuddy
   ```

3. 建表與觸發程序（可以重複執行，不會清掉資料）：

   ```
   flask --app run init-db
   ```

   也可以在 MySQL Workbench 開 `db/schema.sql` 直接執行（檔案裡有 `DELIMITER`，用戶端看得懂）。

4. 照平常啟動：`python run.py`。log 會出現 `database connected kind=mysql {...}`，列出讀回幾筆資料。
   資料庫是空的時候，會先寫入內建的示範帳號（alice、bob、betty、ben、admin）和 3 份示範講義。

## 寫進哪些表

| 動作 | 表 |
|---|---|
| Google 登入的新使用者、改角色、登出 | users |
| 上傳 PDF／字幕、YouTube、網頁連結 | materials、material_pages |
| AI 整理講義 | material_summaries |
| 出題（含弱點練習的頁碼） | quizzes、quiz_focus_pages、questions、question_options |
| 作答 | attempts（MySQL 的觸發程序同時更新 wrong_items、review_schedule） |
| 解析的讚／倒讚／回報 | explanation_feedback |
| 複習提醒、關閉提醒 | reminders、users.reminder_enabled |
| 問這份講義 | qa_logs、qa_citations |
| 功能旗標變更、kill switch | feature_flags、flag_allowlist、flag_audit（flags.json 仍是正本） |
| LLM 呼叫、實驗事件 | llm_calls、experiment_events |

Admin 實驗頁產生的模擬使用者與作答（experiment_sim）只放在記憶體，不會寫進資料庫。
