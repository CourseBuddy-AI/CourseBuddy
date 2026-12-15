-- CourseBuddy 報告用示範資料（資料庫期末報告第六章的查詢都用這份資料跑）
--
-- 用法（MySQL 8.0.16 以上）：
--   1. 先建好資料庫與資料表：flask --app run init-db（或匯入 db/schema.sql）
--   2. 在「還沒啟動過 app」的空資料庫匯入這個檔案：
--        mysql -u coursebuddy -p coursebuddy < db/seed_report.sql
--      或在 MySQL Workbench／phpMyAdmin 選好資料庫後執行。
--   3. 再執行 db/report_queries.sql（報告第六章的查詢）。
--
-- 注意：
-- - 只新增作答紀錄（attempts）；錯題本（wrong_items）與複習排程（review_schedule）全部由觸發程序
--   trg_attempt_update_wrong_book 產生，所以作答要照日期順序新增。
-- - 內建的 5 個示範帳號與 3 份示範講義用 INSERT IGNORE：app 已經寫過也不會重複。
-- - 啟動 app 時會用 flags.json 覆蓋 feature_flags（flags.json 是正本），所以 6.10 的結果請在啟動 app 前查。
-- - 「今天」固定當作 2026-12-13。

SET NAMES utf8mb4;

-- ---------- 使用者（與 app/store.py 的示範帳號相同） ----------
INSERT IGNORE INTO users (user_id, name, email, role, created_at) VALUES
    ('alice', 'Alice', 'alice@example.edu', 'student',     '2026-11-30 09:00:00'),
    ('bob',   'Bob',   'bob@example.edu',   'student',     '2026-11-30 09:01:00'),
    ('betty', 'Betty', 'betty@example.edu', 'beta_tester', '2026-11-30 09:02:00'),
    ('ben',   'Ben',   'ben@example.edu',   'beta_tester', '2026-11-30 09:03:00'),
    ('admin', 'Admin', 'admin@example.edu', 'admin',       '2026-11-30 09:04:00');

-- ---------- 教材：1～3 與 app 內建示範講義相同，4～5 為報告用 ----------
INSERT IGNORE INTO materials (material_id, owner_id, title, kind, filename, source_url, is_demo, created_at) VALUES
    (1, 'alice', 'AI 導論 第 3 週：學習方式與過擬合', 'pdf', 'AI_week3.pdf', NULL, FALSE, '2026-11-30 10:00:00'),
    (2, 'bob',   'Bob 的私人筆記：梯度下降',          'pdf', NULL,           NULL, FALSE, '2026-11-30 10:01:00'),
    (3, 'betty', '神經網路與反向傳播',                'pdf', 'NN_basics.pdf', NULL, FALSE, '2026-11-30 10:02:00'),
    (4, 'betty', '機器學習期中複習',                  'pdf', 'ML_midterm.pdf', NULL, FALSE, '2026-12-04 20:00:00'),
    (5, 'ben',   '深度學習 第 5 週（影片字幕）',        'subtitle', NULL,     NULL, TRUE,  '2026-12-04 21:00:00');

INSERT IGNORE INTO material_pages (material_id, page_no, content, start_sec) VALUES
    (1, 1, '第 3 週：機器學習的三種學習方式。監督式學習使用有標籤的資料，例如用標好「垃圾信 / 正常信」的郵件訓練分類器。', NULL),
    (1, 2, '非監督式學習沒有標籤，目標是找出資料本身的結構，例如 K-means 分群。強化學習則是代理人透過獎勵與懲罰學習策略。', NULL),
    (1, 3, '過擬合（overfitting）是模型把訓練資料的雜訊也記住，導致在新資料上表現變差。常見對策：更多資料、正規化、交叉驗證。', NULL),
    (2, 1, 'Bob 的私人筆記：梯度下降每次沿著損失函數的負梯度方向更新參數，學習率太大會發散，太小會收斂很慢。', NULL),
    (3, 1, '神經網路由多層神經元組成，每層做線性轉換再經過激活函數（ReLU、sigmoid）。', NULL),
    (3, 2, '反向傳播用連鎖律計算每個權重的梯度，再交給最佳化器（SGD、Adam）更新。', NULL),
    (4, 1, '期中範圍：監督式學習、非監督式學習與模型評估。', NULL),
    (4, 2, '梯度下降的學習率太大會在最低點附近來回震盪甚至發散；訓練誤差低但測試誤差高代表過擬合。', NULL),
    (4, 3, '交叉驗證把資料分成多份輪流當驗證集，用來估計模型在新資料上的表現。', NULL),
    (5, 1, '這週介紹學習率與最佳化：學習率決定每一步走多遠。', 0),
    (5, 2, '學習率太大會發散；過擬合是指模型在訓練資料表現好、在新資料表現差。', 120);

-- ---------- AI 教材整理（app 存的是 JSON） ----------
INSERT INTO material_summaries (material_id, summary, covered_pages, created_at) VALUES
    (1, '{"title": "機器學習的三種學習方式", "overview": ["介紹監督式、非監督式與強化學習，以及過擬合。"], "sections": [{"heading": "三種學習方式", "pages": [1, 2], "points": ["監督式學習使用有標籤的資料", "非監督式學習找出資料本身的結構，例如 K-means 分群"], "table": null}, {"heading": "過擬合", "pages": [3], "points": ["模型把訓練資料的雜訊也記住，新資料表現變差"], "table": null}], "covered_pages": 3, "total_pages": 3}',
     3, '2026-12-01 09:30:00');

-- ---------- 測驗、題目、選項（每題第 1～4 個選項，恰好一個正確） ----------
INSERT INTO quizzes (quiz_id, material_id, source, created_on) VALUES
    (1, 1, 'llm',  '2026-12-01'),
    (2, 3, 'llm',  '2026-12-03'),
    (3, 4, 'llm',  '2026-12-05'),
    (4, 5, 'stub', '2026-12-05'),
    (5, 1, 'stub', '2026-12-13');

-- 測驗 3 是弱點練習：只從第 2、3 頁出題
INSERT INTO quiz_focus_pages (quiz_id, page_no) VALUES (3, 2), (3, 3);

INSERT INTO questions (question_id, quiz_id, qi, stem, explanation, page_no, source_quote) VALUES
    (1,  1, 1, '用標好垃圾信或正常信的信件訓練分類器，屬於哪一種學習方式？', '有標籤的資料是監督式學習。', 1, '監督式學習使用有標籤的資料'),
    (2,  1, 2, 'K-means 分群屬於哪一種學習方式？', 'K-means 沒有標籤，是非監督式學習。', 2, '例如 K-means 分群'),
    (3,  1, 3, '下列何者是減少過擬合的常見方法？', '講義列出的對策是更多資料、正規化、交叉驗證。', 3, '常見對策：更多資料、正規化、交叉驗證'),
    (4,  2, 1, '下列何者是常見的激活函數？', 'ReLU 與 sigmoid 都是激活函數。', 1, '激活函數（ReLU、sigmoid）'),
    (5,  2, 2, '反向傳播用什麼方法計算每個權重的梯度？', '反向傳播用連鎖律計算梯度。', 2, '反向傳播用連鎖律計算每個權重的梯度'),
    (6,  2, 3, '反向傳播計算梯度的方向是？', '從輸出層往輸入層逐層套用連鎖律。', 2, '反向傳播用連鎖律計算每個權重的梯度'),
    (7,  3, 1, '梯度下降的學習率太大，可能造成什麼結果？', '學習率太大會震盪甚至發散。', 2, '學習率太大會在最低點附近來回震盪甚至發散'),
    (8,  3, 2, '訓練誤差低但測試誤差高，代表什麼？', '這是過擬合的典型表現。', 2, '訓練誤差低但測試誤差高代表過擬合'),
    (9,  3, 3, '交叉驗證主要用來做什麼？', '用來估計模型在新資料上的表現。', 3, '用來估計模型在新資料上的表現'),
    (10, 4, 1, '學習率太大，訓練時最可能出現什麼情況？', '學習率太大會發散。', 2, '學習率太大會發散'),
    (11, 4, 2, '過擬合是指模型怎麼了？', '訓練資料表現好、新資料表現差。', 2, '過擬合是指模型在訓練資料表現好、在新資料表現差'),
    (12, 5, 1, '過擬合會讓模型在哪裡表現變差？', '過擬合讓模型在新資料上表現變差。', 3, '導致在新資料上表現變差');

INSERT INTO question_options (question_id, option_no, option_text, is_correct) VALUES
    (1, 1, '監督式學習', TRUE),  (1, 2, '非監督式學習', FALSE), (1, 3, '強化學習', FALSE), (1, 4, '遷移學習', FALSE),
    (2, 1, '監督式學習', FALSE), (2, 2, '非監督式學習', TRUE),  (2, 3, '強化學習', FALSE), (2, 4, '半監督式學習', FALSE),
    (3, 1, '增加更多訓練資料', TRUE), (3, 2, '減少訓練資料', FALSE), (3, 3, '拿掉驗證集', FALSE), (3, 4, '把模型加大', FALSE),
    (4, 1, 'ReLU', TRUE), (4, 2, 'SQL', FALSE), (4, 3, 'TCP', FALSE), (4, 4, 'B-tree', FALSE),
    (5, 1, '連鎖律', TRUE), (5, 2, '二分搜尋', FALSE), (5, 3, '雜湊', FALSE), (5, 4, '窮舉法', FALSE),
    (6, 1, '從輸出層往輸入層', TRUE), (6, 2, '從輸入層往輸出層', FALSE), (6, 3, '隨機順序', FALSE), (6, 4, '只算最後一層', FALSE),
    (7, 1, '震盪甚至發散', TRUE), (7, 2, '一定收斂得更快', FALSE), (7, 3, '參數完全不更新', FALSE), (7, 4, '過擬合自動消失', FALSE),
    (8, 1, '過擬合', TRUE), (8, 2, '欠擬合', FALSE), (8, 3, '模型太簡單', FALSE), (8, 4, '資料太乾淨', FALSE),
    (9, 1, '估計模型在新資料上的表現', TRUE), (9, 2, '加快訓練速度', FALSE), (9, 3, '增加訓練資料', FALSE), (9, 4, '取代測試集', FALSE),
    (10, 1, '發散', TRUE), (10, 2, '收斂變慢', FALSE), (10, 3, '參數不變', FALSE), (10, 4, '準確率一定提高', FALSE),
    (11, 1, '訓練資料好、新資料差', TRUE), (11, 2, '訓練資料差、新資料好', FALSE), (11, 3, '兩者都差', FALSE), (11, 4, '兩者都好', FALSE),
    (12, 1, '新資料', TRUE), (12, 2, '訓練資料', FALSE), (12, 3, '兩者都變好', FALSE), (12, 4, '不受影響', FALSE);

-- ---------- 作答紀錄：20 筆，11 筆答對；照日期順序新增，觸發程序才會排對複習 ----------
-- 分組：Betty 兩個實驗都在實驗組（on）、Ben 都在對照組（off），Alice、Bob 是一般學生（excluded）
INSERT INTO attempts (user_id, question_id, option_no, answered_on, ai_quiz_variant, spaced_reminder_variant) VALUES
    ('alice', 1,  1, '2026-12-01', 'excluded', 'excluded'),   -- 對
    ('alice', 2,  1, '2026-12-01', 'excluded', 'excluded'),   -- 錯：排 12/2、12/4、12/8
    ('alice', 3,  1, '2026-12-01', 'excluded', 'excluded'),   -- 對
    ('alice', 2,  2, '2026-12-02', 'excluded', 'excluded'),   -- 對：完成第 1 次複習
    ('betty', 4,  1, '2026-12-03', 'on', 'on'),               -- 對
    ('betty', 5,  2, '2026-12-03', 'on', 'on'),               -- 錯
    ('betty', 6,  2, '2026-12-03', 'on', 'on'),               -- 錯
    ('alice', 2,  1, '2026-12-04', 'excluded', 'excluded'),   -- 又錯：ease 2.50→2.20、lapses 1，改排 12/5、12/7、12/11
    ('betty', 5,  1, '2026-12-04', 'on', 'on'),               -- 對：完成第 1 次複習
    ('betty', 6,  1, '2026-12-04', 'on', 'on'),               -- 對：完成第 1 次複習
    ('betty', 7,  2, '2026-12-05', 'on', 'on'),               -- 錯
    ('betty', 8,  2, '2026-12-05', 'on', 'on'),               -- 錯
    ('betty', 9,  1, '2026-12-05', 'on', 'on'),               -- 對
    ('ben',   10, 2, '2026-12-05', 'off', 'off'),             -- 錯
    ('ben',   11, 3, '2026-12-05', 'off', 'off'),             -- 錯
    ('betty', 7,  1, '2026-12-06', 'on', 'on'),               -- 對：完成第 1 次複習
    ('betty', 8,  1, '2026-12-06', 'on', 'on'),               -- 對：完成第 1 次複習
    ('ben',   10, 1, '2026-12-06', 'off', 'off'),             -- 對：完成第 1 次複習
    ('ben',   11, 2, '2026-12-06', 'off', 'off'),             -- 又錯：lapses 1，改排 12/7、12/9、12/13
    ('ben',   11, 1, '2026-12-12', 'off', 'off');
-- （最後一筆：Ben 第 11 題 12/12 答對，完成第 1 次複習）

-- ---------- AI 解析回饋（觸發程序會檢查：一定要先作答過） ----------
INSERT INTO explanation_feedback (user_id, question_id, vote, reported) VALUES
    ('betty', 5, 'up',   FALSE),
    ('betty', 7, 'down', TRUE),
    ('alice', 2, 'down', FALSE);

-- ---------- 複習提醒（站內通知，一人一天最多一則） ----------
INSERT INTO reminders (user_id, sent_on, item_count) VALUES
    ('betty', '2026-12-04', 2),
    ('betty', '2026-12-06', 2),
    ('alice', '2026-12-05', 1);

-- ---------- 教材問答與引用頁碼 ----------
INSERT INTO qa_logs (qa_id, user_id, material_id, question, answer, mode, found, asked_at) VALUES
    (1, 'alice', 1, 'K-means 是哪一種學習？', '非監督式學習（第 2 頁）。', 'search', TRUE,  '2026-12-02 21:10:00'),
    (2, 'betty', 4, '交叉驗證是做什麼的？',   '用來估計模型在新資料上的表現（第 3 頁）。', 'llm', TRUE, '2026-12-06 22:00:00'),
    (3, 'betty', 4, '期中考幾點開始？',       NULL, 'search', FALSE, '2026-12-06 22:05:00');
INSERT INTO qa_citations (qa_id, page_no) VALUES (1, 2), (2, 3);

-- ---------- 功能旗標、白名單 ----------
INSERT INTO feature_flags (flag_name, enabled, rollout, owner, expires_on, description, updated_by, updated_at) VALUES
    ('ai_quiz',         TRUE, 50, 'Cindy5180', '2026-12-31', '答錯後顯示 AI 解析＋「出自講義第 X 頁」，可回報解析錯誤', 'admin', '2026-12-01 08:00:00'),
    ('spaced_reminder', TRUE, 50, 'Cindy5180', '2026-12-31', '答錯的題在第 1、3、7 天提醒回來重做', 'admin', '2026-12-01 08:00:00');
INSERT INTO flag_allowlist (flag_name, user_id) VALUES ('ai_quiz', 'betty'), ('spaced_reminder', 'betty');

-- ---------- 實驗事件 ----------
INSERT INTO experiment_events (flag_name, variant, event_name, user_id, value, created_at) VALUES
    ('ai_quiz',         'on',  'explanation_shown', 'betty', NULL, '2026-12-03 20:10:00'),
    ('ai_quiz',         'on',  'explanation_shown', 'betty', NULL, '2026-12-05 20:10:00'),
    ('ai_quiz',         'on',  'explanation_report', 'betty', NULL, '2026-12-05 20:12:00'),
    ('spaced_reminder', 'on',  'review_completed',  'betty', 1,    '2026-12-04 21:00:00'),
    ('spaced_reminder', 'on',  'review_completed',  'betty', 1,    '2026-12-06 21:00:00'),
    ('spaced_reminder', 'off', 'review_completed',  'ben',   1,    '2026-12-06 21:30:00');

-- ---------- AI 呼叫紀錄（失敗的呼叫一樣計費，所以也記） ----------
INSERT INTO llm_calls (user_id, feature, model, input_tokens, output_tokens, latency_ms, cost_usd, success, called_at) VALUES
    ('alice', 'quiz',    'gpt-4o-mini', 1500, 570, 4200,  0.001242, TRUE,  '2026-12-01 09:20:00'),
    ('betty', 'quiz',    'gpt-4o-mini', 1200, 400, 3800,  0.000960, TRUE,  '2026-12-03 20:00:00'),
    ('alice', 'summary', 'gpt-4o-mini', 1100, 350, 3200,  0.000870, TRUE,  '2026-12-03 21:00:00'),
    ('betty', 'quiz',    'gpt-4o-mini',  780, 250, 1800,  0.000618, TRUE,  '2026-12-05 19:50:00'),
    ('betty', 'qa',      'gpt-4o-mini', 1300, 410, 3600,  0.001026, TRUE,  '2026-12-10 22:00:00'),
    ('alice', 'quiz',    'gpt-4o-mini', 1450,   0, 30000, 0.000870, FALSE, '2026-12-13 10:00:00');
