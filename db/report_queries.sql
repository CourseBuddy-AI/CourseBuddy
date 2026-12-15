-- CourseBuddy 資料庫期末報告第六章的 SQL 應用（MySQL 8.0.16 以上）
-- 先執行 db/schema.sql 與 db/seed_report.sql；「今天」固定當作 2026-12-13。
-- 每一段開頭的編號對應報告的小節。

-- 6.2 多表 JOIN：Alice 在測驗 1 每一題最後一次的作答與對錯
--     子查詢找出每題最後一次作答；條件 m.owner_id = 'alice' 同時確保只看得到自己的教材
SELECT q.qi AS 題號, q.stem AS 題目, o.option_text AS 最後選擇,
       CASE WHEN o.is_correct THEN '對' ELSE '錯' END AS 結果,
       q.page_no AS 出處頁
  FROM materials m
  JOIN quizzes z   ON z.material_id = m.material_id
  JOIN questions q ON q.quiz_id     = z.quiz_id
  JOIN attempts a  ON a.attempt_id  = (SELECT a2.attempt_id FROM attempts a2
                                        WHERE a2.user_id = m.owner_id AND a2.question_id = q.question_id
                                        ORDER BY a2.answered_on DESC, a2.attempt_id DESC LIMIT 1)
  JOIN question_options o ON o.question_id = a.question_id AND o.option_no = a.option_no
 WHERE m.owner_id = 'alice' AND z.quiz_id = 1
 ORDER BY q.qi;

-- 6.3 GROUP BY 與 HAVING：最常答錯的教材頁面（答錯 2 次以上）
SELECT m.title AS 教材, q.page_no AS 頁碼, COUNT(*) AS 答錯次數
  FROM attempts a
  JOIN question_options o ON o.question_id = a.question_id AND o.option_no = a.option_no
  JOIN questions q ON q.question_id = a.question_id
  JOIN quizzes z   ON z.quiz_id     = q.quiz_id
  JOIN materials m ON m.material_id = z.material_id
 WHERE NOT o.is_correct
 GROUP BY m.title, q.page_no
HAVING COUNT(*) >= 2
 ORDER BY 答錯次數 DESC, 教材;

-- 6.4 子查詢：答對率低於全部作答平均的題目（is_correct 是 0/1，AVG 就是答對率）
SELECT q.question_id AS 題目編號, q.stem AS 題目,
       ROUND(AVG(o.is_correct) * 100) AS 答對率
  FROM attempts a
  JOIN question_options o ON o.question_id = a.question_id AND o.option_no = a.option_no
  JOIN questions q ON q.question_id = a.question_id
 GROUP BY q.question_id, q.stem
HAVING AVG(o.is_correct) < (SELECT AVG(o2.is_correct)
                              FROM attempts a2
                              JOIN question_options o2 ON o2.question_id = a2.question_id
                                                      AND o2.option_no   = a2.option_no)
 ORDER BY 答對率, q.question_id;

-- 6.5 視圖 v_next_review：今天（含逾期）要複習的錯題
SELECT user_id AS 使用者, stem AS 題目, seq AS 第幾次複習, due_date AS 到期日,
       DATEDIFF('2026-12-13', due_date) AS 逾期天數
  FROM v_next_review
 WHERE due_date <= '2026-12-13'
 ORDER BY due_date, user_id;

-- 6.6 視圖 v_quiz_quota：今天每個人還能出幾份測驗（LEFT JOIN 讓今天沒出題的人也列出來）
SELECT u.user_id AS 使用者,
       COALESCE(v.quizzes_made, 0)  AS 今天已出,
       COALESCE(v.quizzes_left, 20) AS 今天還能出
  FROM users u
  LEFT JOIN v_quiz_quota v ON v.user_id = u.user_id AND v.day = '2026-12-13'
 WHERE u.role <> 'admin'
 ORDER BY u.user_id;

-- 6.7 視窗函數：ai_quiz 實驗，第 1 次答錯的題目，第 2 次有沒有答對
WITH ordered AS (
    SELECT a.user_id, a.question_id, a.ai_quiz_variant, o.is_correct,
           ROW_NUMBER() OVER (PARTITION BY a.user_id, a.question_id
                              ORDER BY a.answered_on, a.attempt_id) AS n
      FROM attempts a
      JOIN question_options o ON o.question_id = a.question_id AND o.option_no = a.option_no
),
first_wrong AS (
    SELECT f.user_id, f.question_id, f.ai_quiz_variant, s.is_correct AS second_correct
      FROM ordered f
      JOIN ordered s ON s.user_id = f.user_id AND s.question_id = f.question_id AND s.n = 2
     WHERE f.n = 1 AND NOT f.is_correct
)
SELECT ai_quiz_variant AS 分組,
       COUNT(*) AS 先答錯又重做的題數,
       SUM(second_correct) AS 第二次答對,
       ROUND(AVG(second_correct) * 100, 1) AS 第二次答對率
  FROM first_wrong
 WHERE ai_quiz_variant IN ('on', 'off')
 GROUP BY ai_quiz_variant
 ORDER BY ai_quiz_variant DESC;

-- 6.8 聚合與累計：每日 AI 成本（SUM 搭配 OVER 算累計；失敗的呼叫一樣計費）
SELECT DATE(called_at) AS 日期,
       COUNT(*) AS 呼叫次數,
       SUM(NOT success) AS 失敗次數,
       ROUND(AVG(latency_ms)) AS 平均延遲ms,
       ROUND(SUM(cost_usd), 6) AS 當日成本USD,
       ROUND(SUM(SUM(cost_usd)) OVER (ORDER BY DATE(called_at)), 6) AS 累計成本USD
  FROM llm_calls
 GROUP BY DATE(called_at)
 ORDER BY 日期;

-- 6.9 觸發程序：示範資料只新增作答，錯題本與排程都是 trg_attempt_update_wrong_book 產生的
--     Alice 第 2 題：12/1 答錯、12/2 答對完成第 1 次、12/4 又答錯 → ease 2.20、lapses 1、排程改為 12/5、12/7、12/11
SELECT w.user_id, w.question_id, w.wrong_on, w.ease, w.lapses, r.seq, r.due_date, r.done_on
  FROM wrong_items w
  JOIN review_schedule r ON r.wrong_item_id = w.wrong_item_id
 WHERE w.user_id = 'alice' AND w.question_id = 2
 ORDER BY r.seq;

--     沒作答過就給回饋，會被 trg_feedback_requires_attempt_ins 擋下（這行預期會失敗）：
--     ERROR 1644 (45000): 使用者 alice 尚未作答第 4 題，不能給回饋
INSERT INTO explanation_feedback (user_id, question_id, vote) VALUES ('alice', 4, 'up');

-- 6.10 交易：緊急關閉 ai_quiz，旗標更新與稽核紀錄（trg_flag_audit）一起成功或一起失敗
START TRANSACTION;
SET @change_reason = '解析回報錯誤偏多，先關閉';
UPDATE feature_flags
   SET enabled = FALSE, rollout = 0, updated_by = 'admin'
 WHERE flag_name = 'ai_quiz';
COMMIT;

SELECT flag_name, actor_id, reason, old_enabled, new_enabled, old_rollout, new_rollout
  FROM flag_audit
 ORDER BY audit_id;

-- 6.11 串聯刪除：在交易裡刪除 Ben 的教材 5 再 ROLLBACK，看頁面與錯題跟著被刪
SELECT (SELECT COUNT(*) FROM material_pages WHERE material_id = 5) AS 刪除前頁數,
       (SELECT COUNT(*) FROM attempts a JOIN questions q ON q.question_id = a.question_id
                                         JOIN quizzes z ON z.quiz_id = q.quiz_id
         WHERE z.material_id = 5) AS 刪除前作答數,
       (SELECT COUNT(*) FROM wrong_items WHERE user_id = 'ben') AS 刪除前ben的錯題;
START TRANSACTION;
DELETE FROM materials WHERE material_id = 5 AND owner_id = 'ben';
SELECT (SELECT COUNT(*) FROM material_pages WHERE material_id = 5) AS 刪除後頁數,
       (SELECT COUNT(*) FROM wrong_items WHERE user_id = 'ben') AS 刪除後ben的錯題;
ROLLBACK;

--      權限：讀取教材一律加上擁有者條件，管理者查 Betty 的教材 3 會得到 0 筆
SELECT material_id, title FROM materials WHERE material_id = 3 AND owner_id = 'admin';

-- 6.12 索引：找到期且未完成的複習，確認用到 idx_review_due_open (done_on, due_date)
EXPLAIN
SELECT wrong_item_id, seq
  FROM review_schedule
 WHERE done_on IS NULL AND due_date <= '2026-12-13';

-- 6.13 並行控制：每日上傳次數（上限設 2 做示範）。檢查與加一在同一句 UPDATE，
--      影響 1 列 = 可以上傳，0 列 = 已達上限；兩個請求同時進來時第二個會等這一列的鎖
START TRANSACTION;
INSERT IGNORE INTO upload_usage (user_id, used_on, used) VALUES ('alice', '2026-12-13', 0);
UPDATE upload_usage SET used = used + 1 WHERE user_id = 'alice' AND used_on = '2026-12-13' AND used < 2;
SELECT ROW_COUNT() AS 第1次可以上傳;
UPDATE upload_usage SET used = used + 1 WHERE user_id = 'alice' AND used_on = '2026-12-13' AND used < 2;
SELECT ROW_COUNT() AS 第2次可以上傳;
UPDATE upload_usage SET used = used + 1 WHERE user_id = 'alice' AND used_on = '2026-12-13' AND used < 2;
SELECT ROW_COUNT() AS 第3次可以上傳;
SELECT user_id, used_on, used FROM upload_usage WHERE user_id = 'alice';
ROLLBACK;

-- 6.14 預存程序：Alice 到 12/13 為止每份講義的學習報告
CALL sp_learning_report('alice', '2026-12-13');

-- 6.15 刪除帳號：在交易裡刪除 Ben 再 ROLLBACK。自己的資料 CASCADE 一起刪，
--      實驗事件與 AI 呼叫紀錄 SET NULL 留下（實驗統計不會因為有人刪帳號就變少）
SELECT (SELECT COUNT(*) FROM materials WHERE owner_id = 'ben') AS 刪除前ben的教材,
       (SELECT COUNT(*) FROM experiment_events WHERE user_id = 'ben') AS 刪除前ben的實驗事件,
       (SELECT COUNT(*) FROM experiment_events)                  AS 刪除前實驗事件總數;
START TRANSACTION;
DELETE FROM users WHERE user_id = 'ben';
SELECT (SELECT COUNT(*) FROM materials WHERE owner_id = 'ben') AS 刪除後ben的教材,
       (SELECT COUNT(*) FROM experiment_events WHERE user_id IS NULL) AS 刪除後匿名實驗事件,
       (SELECT COUNT(*) FROM experiment_events)                  AS 刪除後實驗事件總數;
ROLLBACK;
