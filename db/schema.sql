-- CourseBuddy 資料庫結構（MySQL 8.0.16 以上；XAMPP 的 MariaDB 10.2 以上應該也可以，未實測。InnoDB，utf8mb4）
-- 用法：先建資料庫與帳號（見 db/README.md），再執行 `flask --app run init-db`，
--       或在 phpMyAdmin／mysql 用戶端匯入這個檔案（選好資料庫之後）。
-- 可以重複執行：表格用 IF NOT EXISTS，觸發程序先刪再建，不會清掉既有資料。

-- 1. 使用者
CREATE TABLE IF NOT EXISTS users (
    user_id          VARCHAR(32)  NOT NULL,
    name             VARCHAR(50)  NOT NULL,
    email            VARCHAR(254) NOT NULL,
    role             VARCHAR(16)  NOT NULL DEFAULT 'student',
    session_epoch    INT          NOT NULL DEFAULT 0,
    reminder_enabled BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id),
    UNIQUE KEY uq_users_email (email),
    CONSTRAINT ck_users_role  CHECK (role IN ('student', 'beta_tester', 'admin')),
    CONSTRAINT ck_users_epoch CHECK (session_epoch >= 0)
) ENGINE = InnoDB;

-- 2. 教材
CREATE TABLE IF NOT EXISTS materials (
    material_id  INT           NOT NULL AUTO_INCREMENT,
    owner_id     VARCHAR(32)   NOT NULL,
    title        VARCHAR(200)  NOT NULL,
    kind         VARCHAR(10)   NOT NULL,
    filename     VARCHAR(255),
    source_url   VARCHAR(2048),
    is_demo      BOOLEAN       NOT NULL DEFAULT FALSE,
    created_at   DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (material_id),
    KEY idx_materials_owner (owner_id),
    CONSTRAINT fk_materials_owner FOREIGN KEY (owner_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT ck_materials_kind  CHECK (kind IN ('pdf', 'subtitle'))
) ENGINE = InnoDB;

-- 3. 教材頁面（PDF 的一頁，或字幕的一段）
CREATE TABLE IF NOT EXISTS material_pages (
    material_id  INT   NOT NULL,
    page_no      INT   NOT NULL,
    content      TEXT  NOT NULL,
    start_sec    INT,
    PRIMARY KEY (material_id, page_no),
    CONSTRAINT fk_pages_material FOREIGN KEY (material_id) REFERENCES materials (material_id) ON DELETE CASCADE,
    CONSTRAINT ck_pages_page_no  CHECK (page_no >= 1),
    CONSTRAINT ck_pages_start    CHECK (start_sec >= 0)
) ENGINE = InnoDB;

-- 4. AI 教材整理（每份教材整理一次後保存）
CREATE TABLE IF NOT EXISTS material_summaries (
    material_id    INT       NOT NULL,
    summary        TEXT      NOT NULL,
    covered_pages  INT       NOT NULL,
    created_at     DATETIME  NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (material_id),
    CONSTRAINT fk_summary_material FOREIGN KEY (material_id) REFERENCES materials (material_id) ON DELETE CASCADE,
    CONSTRAINT ck_summary_pages    CHECK (covered_pages >= 0)
) ENGINE = InnoDB;

-- 5. 測驗
CREATE TABLE IF NOT EXISTS quizzes (
    quiz_id      INT         NOT NULL AUTO_INCREMENT,
    material_id  INT         NOT NULL,
    source       VARCHAR(4)  NOT NULL,
    created_on   DATE        NOT NULL DEFAULT (CURRENT_DATE),
    PRIMARY KEY (quiz_id),
    KEY idx_quizzes_material (material_id, created_on),
    CONSTRAINT fk_quizzes_material FOREIGN KEY (material_id) REFERENCES materials (material_id) ON DELETE CASCADE,
    CONSTRAINT ck_quizzes_source   CHECK (source IN ('llm', 'stub'))
) ENGINE = InnoDB;

-- 5-1. 弱點練習只從哪幾頁出題（一份測驗可以有多頁，拆成獨立的表才符合 1NF）
CREATE TABLE IF NOT EXISTS quiz_focus_pages (
    quiz_id  INT  NOT NULL,
    page_no  INT  NOT NULL,
    PRIMARY KEY (quiz_id, page_no),
    CONSTRAINT fk_focus_quiz FOREIGN KEY (quiz_id) REFERENCES quizzes (quiz_id) ON DELETE CASCADE,
    CONSTRAINT ck_focus_page CHECK (page_no >= 1)
) ENGINE = InnoDB;

-- 6. 題目
CREATE TABLE IF NOT EXISTS questions (
    question_id   INT       NOT NULL AUTO_INCREMENT,
    quiz_id       INT       NOT NULL,
    qi            SMALLINT  NOT NULL,
    stem          TEXT      NOT NULL,
    explanation   TEXT,
    page_no       INT,
    source_quote  TEXT,
    PRIMARY KEY (question_id),
    UNIQUE KEY uq_questions_quiz_qi (quiz_id, qi),
    CONSTRAINT fk_questions_quiz FOREIGN KEY (quiz_id) REFERENCES quizzes (quiz_id) ON DELETE CASCADE,
    CONSTRAINT ck_questions_qi   CHECK (qi BETWEEN 1 AND 30),
    CONSTRAINT ck_questions_page CHECK (page_no >= 1)
) ENGINE = InnoDB;

-- 7. 選項
CREATE TABLE IF NOT EXISTS question_options (
    question_id  INT       NOT NULL,
    option_no    SMALLINT  NOT NULL,
    option_text  TEXT      NOT NULL,
    is_correct   BOOLEAN   NOT NULL DEFAULT FALSE,
    PRIMARY KEY (question_id, option_no),
    CONSTRAINT fk_options_question FOREIGN KEY (question_id) REFERENCES questions (question_id) ON DELETE CASCADE,
    CONSTRAINT ck_options_no       CHECK (option_no BETWEEN 1 AND 6)
) ENGINE = InnoDB;

-- 8. 作答紀錄
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id               BIGINT       NOT NULL AUTO_INCREMENT,
    user_id                  VARCHAR(32)  NOT NULL,
    question_id              INT          NOT NULL,
    option_no                SMALLINT     NOT NULL,
    answered_on              DATE         NOT NULL DEFAULT (CURRENT_DATE),
    ai_quiz_variant          VARCHAR(8)   NOT NULL,
    spaced_reminder_variant  VARCHAR(8)   NOT NULL,
    PRIMARY KEY (attempt_id),
    KEY idx_attempts_user_question (user_id, question_id, answered_on),
    CONSTRAINT fk_attempts_user   FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT fk_attempts_option FOREIGN KEY (question_id, option_no)
        REFERENCES question_options (question_id, option_no) ON DELETE CASCADE,
    CONSTRAINT ck_attempts_ai     CHECK (ai_quiz_variant IN ('on', 'off', 'excluded')),
    CONSTRAINT ck_attempts_sr     CHECK (spaced_reminder_variant IN ('on', 'off', 'excluded'))
) ENGINE = InnoDB;

-- 9. 錯題本
CREATE TABLE IF NOT EXISTS wrong_items (
    wrong_item_id  INT           NOT NULL AUTO_INCREMENT,
    user_id        VARCHAR(32)   NOT NULL,
    question_id    INT           NOT NULL,
    wrong_on       DATE          NOT NULL,
    ease           DECIMAL(3,2)  NOT NULL DEFAULT 2.50,
    lapses         INT           NOT NULL DEFAULT 0,
    PRIMARY KEY (wrong_item_id),
    UNIQUE KEY uq_wrong_user_question (user_id, question_id),
    CONSTRAINT fk_wrong_user     FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT fk_wrong_question FOREIGN KEY (question_id) REFERENCES questions (question_id) ON DELETE CASCADE,
    CONSTRAINT ck_wrong_ease     CHECK (ease >= 1.30),
    CONSTRAINT ck_wrong_lapses   CHECK (lapses >= 0)
) ENGINE = InnoDB;

-- 10. 複習排程（第 1、3、7 天，及之後的加強複習）
CREATE TABLE IF NOT EXISTS review_schedule (
    wrong_item_id  INT       NOT NULL,
    seq            SMALLINT  NOT NULL,
    due_date       DATE      NOT NULL,
    reminded_on    DATE,
    done_on        DATE,
    PRIMARY KEY (wrong_item_id, seq),
    KEY idx_review_due_open (done_on, due_date),
    CONSTRAINT fk_review_wrong FOREIGN KEY (wrong_item_id) REFERENCES wrong_items (wrong_item_id) ON DELETE CASCADE,
    CONSTRAINT ck_review_seq   CHECK (seq >= 1),
    CONSTRAINT ck_review_done  CHECK (done_on IS NULL OR done_on >= due_date)
) ENGINE = InnoDB;

-- 11. 複習提醒（站內通知）
CREATE TABLE IF NOT EXISTS reminders (
    reminder_id  INT          NOT NULL AUTO_INCREMENT,
    user_id      VARCHAR(32)  NOT NULL,
    sent_on      DATE         NOT NULL,
    item_count   INT          NOT NULL,
    PRIMARY KEY (reminder_id),
    UNIQUE KEY uq_reminders_user_day (user_id, sent_on),
    CONSTRAINT fk_reminders_user FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT ck_reminders_count CHECK (item_count > 0)
) ENGINE = InnoDB;

-- 12. AI 解析回饋（讚／倒讚、回報錯誤）
CREATE TABLE IF NOT EXISTS explanation_feedback (
    user_id      VARCHAR(32)  NOT NULL,
    question_id  INT          NOT NULL,
    vote         VARCHAR(4),
    reported     BOOLEAN      NOT NULL DEFAULT FALSE,
    updated_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, question_id),
    CONSTRAINT fk_feedback_user     FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT fk_feedback_question FOREIGN KEY (question_id) REFERENCES questions (question_id) ON DELETE CASCADE,
    CONSTRAINT ck_feedback_vote     CHECK (vote IN ('up', 'down')),
    CONSTRAINT ck_feedback_any      CHECK (vote IS NOT NULL OR reported)
) ENGINE = InnoDB;

-- 13. 教材問答紀錄
CREATE TABLE IF NOT EXISTS qa_logs (
    qa_id        BIGINT        NOT NULL AUTO_INCREMENT,
    user_id      VARCHAR(32)   NOT NULL,
    material_id  INT           NOT NULL,
    question     VARCHAR(500)  NOT NULL,
    answer       TEXT,
    mode         VARCHAR(6)    NOT NULL,
    found        BOOLEAN       NOT NULL,
    asked_at     DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (qa_id),
    KEY idx_qa_user_material (user_id, material_id, asked_at DESC),
    CONSTRAINT fk_qa_user     FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT fk_qa_material FOREIGN KEY (material_id) REFERENCES materials (material_id) ON DELETE CASCADE,
    CONSTRAINT ck_qa_mode     CHECK (mode IN ('llm', 'search'))
) ENGINE = InnoDB;

-- 14. 問答引用的頁碼
CREATE TABLE IF NOT EXISTS qa_citations (
    qa_id    BIGINT  NOT NULL,
    page_no  INT     NOT NULL,
    PRIMARY KEY (qa_id, page_no),
    CONSTRAINT fk_citations_qa FOREIGN KEY (qa_id) REFERENCES qa_logs (qa_id) ON DELETE CASCADE,
    CONSTRAINT ck_citations_page CHECK (page_no >= 1)
) ENGINE = InnoDB;

-- 15. 功能旗標
CREATE TABLE IF NOT EXISTS feature_flags (
    flag_name    VARCHAR(40)  NOT NULL,
    enabled      BOOLEAN      NOT NULL DEFAULT FALSE,
    rollout      SMALLINT     NOT NULL DEFAULT 0,
    owner        VARCHAR(50)  NOT NULL,
    expires_on   DATE,
    description  TEXT,
    updated_by   VARCHAR(32),
    updated_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (flag_name),
    CONSTRAINT fk_flags_updated_by FOREIGN KEY (updated_by) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_flags_rollout    CHECK (rollout BETWEEN 0 AND 100)
) ENGINE = InnoDB;

-- 16. 旗標白名單（指定使用者一定進實驗組）
CREATE TABLE IF NOT EXISTS flag_allowlist (
    flag_name  VARCHAR(40)  NOT NULL,
    user_id    VARCHAR(32)  NOT NULL,
    PRIMARY KEY (flag_name, user_id),
    CONSTRAINT fk_allow_flag FOREIGN KEY (flag_name) REFERENCES feature_flags (flag_name) ON DELETE CASCADE,
    CONSTRAINT fk_allow_user FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
) ENGINE = InnoDB;

-- 17. 旗標變更稽核紀錄
CREATE TABLE IF NOT EXISTS flag_audit (
    audit_id     BIGINT       NOT NULL AUTO_INCREMENT,
    flag_name    VARCHAR(40)  NOT NULL,
    actor_id     VARCHAR(32),
    reason       VARCHAR(200),
    old_enabled  BOOLEAN      NOT NULL,
    new_enabled  BOOLEAN      NOT NULL,
    old_rollout  SMALLINT     NOT NULL,
    new_rollout  SMALLINT     NOT NULL,
    changed_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (audit_id),
    CONSTRAINT fk_audit_flag  FOREIGN KEY (flag_name) REFERENCES feature_flags (flag_name) ON DELETE CASCADE,
    CONSTRAINT fk_audit_actor FOREIGN KEY (actor_id) REFERENCES users (user_id) ON DELETE SET NULL
) ENGINE = InnoDB;

-- 18. 實驗事件
CREATE TABLE IF NOT EXISTS experiment_events (
    event_id    BIGINT         NOT NULL AUTO_INCREMENT,
    flag_name   VARCHAR(40)    NOT NULL,
    variant     VARCHAR(8)     NOT NULL,
    event_name  VARCHAR(40)    NOT NULL,
    user_id     VARCHAR(32),
    value       DECIMAL(10,2),
    created_at  DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (event_id),
    KEY idx_events_flag_variant (flag_name, variant, event_name),
    CONSTRAINT fk_events_flag FOREIGN KEY (flag_name) REFERENCES feature_flags (flag_name) ON DELETE CASCADE,
    CONSTRAINT fk_events_user FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_events_variant CHECK (variant IN ('on', 'off', 'excluded'))
) ENGINE = InnoDB;

-- 19. LLM 呼叫紀錄（不存 prompt 與回答）
CREATE TABLE IF NOT EXISTS llm_calls (
    call_id        BIGINT         NOT NULL AUTO_INCREMENT,
    user_id        VARCHAR(32),
    feature        VARCHAR(10)    NOT NULL,
    model          VARCHAR(80),
    input_tokens   INT            NOT NULL DEFAULT 0,
    output_tokens  INT            NOT NULL DEFAULT 0,
    latency_ms     INT,
    cost_usd       DECIMAL(10,6)  NOT NULL DEFAULT 0,
    success        BOOLEAN        NOT NULL,
    called_at      DATETIME       NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (call_id),
    KEY idx_llm_calls_day (called_at),
    CONSTRAINT fk_llm_user      FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE SET NULL,
    CONSTRAINT ck_llm_feature   CHECK (feature IN ('quiz', 'qa', 'summary')),
    CONSTRAINT ck_llm_in        CHECK (input_tokens >= 0),
    CONSTRAINT ck_llm_out       CHECK (output_tokens >= 0),
    CONSTRAINT ck_llm_latency   CHECK (latency_ms >= 0),
    CONSTRAINT ck_llm_cost      CHECK (cost_usd >= 0)
) ENGINE = InnoDB;

-- 20. 每人每天上傳次數（上傳、YouTube、網頁連結、轉逐字稿共用，每人每天上限見 UPLOAD_DAILY_LIMIT）
--     用「UPDATE … WHERE used < 上限」一次完成檢查與加一，兩個請求同時上傳也不會超過上限（報告 6.13）
CREATE TABLE IF NOT EXISTS upload_usage (
    user_id  VARCHAR(32)  NOT NULL,
    used_on  DATE         NOT NULL,
    used     INT          NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, used_on),
    CONSTRAINT fk_upload_user FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    CONSTRAINT ck_upload_used CHECK (used >= 0)
) ENGINE = InnoDB;

-- 視圖 1：每筆錯題「下一次還沒完成的複習」（提醒功能每天查這個就知道要通知誰；報告 6.5）
CREATE OR REPLACE VIEW v_next_review AS
SELECT w.wrong_item_id, w.user_id, m.title AS material_title, q.stem,
       r.seq, r.due_date, r.reminded_on
  FROM wrong_items w
  JOIN review_schedule r ON r.wrong_item_id = w.wrong_item_id
  JOIN questions q       ON q.question_id   = w.question_id
  JOIN quizzes z         ON z.quiz_id       = q.quiz_id
  JOIN materials m       ON m.material_id   = z.material_id
 WHERE r.done_on IS NULL
   AND r.seq = (SELECT MIN(r2.seq) FROM review_schedule r2
                 WHERE r2.wrong_item_id = w.wrong_item_id AND r2.done_on IS NULL);

-- 視圖 2：每人每天已經出了幾份測驗、還能出幾份（每人每天上限 20 份；不另存計數器，報告 6.6）
CREATE OR REPLACE VIEW v_quiz_quota AS
SELECT m.owner_id AS user_id, z.created_on AS day,
       COUNT(*) AS quizzes_made, 20 - COUNT(*) AS quizzes_left
  FROM quizzes z
  JOIN materials m ON m.material_id = z.material_id
 GROUP BY m.owner_id, z.created_on;

DROP TRIGGER IF EXISTS trg_attempt_update_wrong_book;
DROP TRIGGER IF EXISTS trg_feedback_requires_attempt_ins;
DROP TRIGGER IF EXISTS trg_feedback_requires_attempt_upd;
DROP TRIGGER IF EXISTS trg_flag_audit;
DROP TRIGGER IF EXISTS trg_one_correct_option_ins;
DROP TRIGGER IF EXISTS trg_one_correct_option_upd;
DROP PROCEDURE IF EXISTS sp_learning_report;

DELIMITER //

-- 觸發程序 1：作答後自動更新錯題本與複習排程
CREATE TRIGGER trg_attempt_update_wrong_book
AFTER INSERT ON attempts
FOR EACH ROW
BEGIN
    DECLARE ok       BOOLEAN;
    DECLARE wid      INT DEFAULT NULL;
    DECLARE next_seq SMALLINT DEFAULT NULL;

    SELECT is_correct INTO ok
      FROM question_options
     WHERE question_id = NEW.question_id AND option_no = NEW.option_no;

    SELECT wrong_item_id INTO wid
      FROM wrong_items
     WHERE user_id = NEW.user_id AND question_id = NEW.question_id;

    IF NOT ok THEN
        IF wid IS NULL THEN
            INSERT INTO wrong_items (user_id, question_id, wrong_on)
            VALUES (NEW.user_id, NEW.question_id, NEW.answered_on);
            SET wid = LAST_INSERT_ID();
        ELSE
            -- 複習時又答錯：ease 降 0.3（最低 1.3）、lapses 加 1，排程從今天重來
            UPDATE wrong_items
               SET wrong_on = NEW.answered_on,
                   ease     = GREATEST(1.30, ease - 0.30),
                   lapses   = lapses + 1
             WHERE wrong_item_id = wid;
            DELETE FROM review_schedule WHERE wrong_item_id = wid;
        END IF;
        INSERT INTO review_schedule (wrong_item_id, seq, due_date) VALUES
            (wid, 1, DATE_ADD(NEW.answered_on, INTERVAL 1 DAY)),
            (wid, 2, DATE_ADD(NEW.answered_on, INTERVAL 3 DAY)),
            (wid, 3, DATE_ADD(NEW.answered_on, INTERVAL 7 DAY));
    ELSEIF wid IS NOT NULL THEN
        -- 答對且有到期的複習：完成最早一次到期的複習
        -- （MySQL 不能在 UPDATE 同一張表的子查詢裡讀它，所以先查出序號）
        SELECT MIN(seq) INTO next_seq
          FROM review_schedule
         WHERE wrong_item_id = wid AND done_on IS NULL AND due_date <= NEW.answered_on;
        IF next_seq IS NOT NULL THEN
            UPDATE review_schedule
               SET done_on = NEW.answered_on
             WHERE wrong_item_id = wid AND seq = next_seq;
        END IF;
    END IF;
END//

-- 觸發程序 2：要先作答過該題，才能對解析按讚或回報（MySQL 新增與修改要各寫一個）
CREATE TRIGGER trg_feedback_requires_attempt_ins
BEFORE INSERT ON explanation_feedback
FOR EACH ROW
BEGIN
    DECLARE msg VARCHAR(200);
    IF NOT EXISTS (SELECT 1 FROM attempts
                    WHERE user_id = NEW.user_id AND question_id = NEW.question_id) THEN
        SET msg = CONCAT('使用者 ', NEW.user_id, ' 尚未作答第 ', NEW.question_id, ' 題，不能給回饋');
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = msg;
    END IF;
    SET NEW.updated_at = CURRENT_TIMESTAMP;
END//

CREATE TRIGGER trg_feedback_requires_attempt_upd
BEFORE UPDATE ON explanation_feedback
FOR EACH ROW
BEGIN
    DECLARE msg VARCHAR(200);
    IF NOT EXISTS (SELECT 1 FROM attempts
                    WHERE user_id = NEW.user_id AND question_id = NEW.question_id) THEN
        SET msg = CONCAT('使用者 ', NEW.user_id, ' 尚未作答第 ', NEW.question_id, ' 題，不能給回饋');
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = msg;
    END IF;
    SET NEW.updated_at = CURRENT_TIMESTAMP;
END//

-- 觸發程序 3：旗標開關或比例改變時自動寫稽核紀錄（原因由連線變數 @change_reason 帶入）
CREATE TRIGGER trg_flag_audit
AFTER UPDATE ON feature_flags
FOR EACH ROW
BEGIN
    IF NOT (OLD.enabled <=> NEW.enabled) OR NOT (OLD.rollout <=> NEW.rollout) THEN
        INSERT INTO flag_audit (flag_name, actor_id, reason,
                                old_enabled, new_enabled, old_rollout, new_rollout)
        VALUES (NEW.flag_name, NEW.updated_by, @change_reason,
                OLD.enabled, NEW.enabled, OLD.rollout, NEW.rollout);
    END IF;
END//

-- 觸發程序 4：每題最多只能有一個正確選項（新增與修改各一個）
CREATE TRIGGER trg_one_correct_option_ins
BEFORE INSERT ON question_options
FOR EACH ROW
BEGIN
    IF NEW.is_correct AND EXISTS (SELECT 1 FROM question_options
                                   WHERE question_id = NEW.question_id AND is_correct) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '每題只能有一個正確選項';
    END IF;
END//

CREATE TRIGGER trg_one_correct_option_upd
BEFORE UPDATE ON question_options
FOR EACH ROW
BEGIN
    IF NEW.is_correct AND EXISTS (SELECT 1 FROM question_options
                                   WHERE question_id = NEW.question_id AND option_no <> NEW.option_no
                                     AND is_correct) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '每題只能有一個正確選項';
    END IF;
END//

-- 預存程序 1：某位使用者到某一天為止的學習報告，每份講義一列（報告 6.14）
--   用法：CALL sp_learning_report('alice', '2026-12-13');
CREATE PROCEDURE sp_learning_report(IN p_user VARCHAR(32), IN p_today DATE)
READS SQL DATA
BEGIN
    SELECT m.material_id,
           m.title,
           COUNT(DISTINCT z.quiz_id)                                    AS 測驗數,
           COUNT(a.attempt_id)                                          AS 作答數,
           ROUND(100 * AVG(o.is_correct), 1)                            AS 答對率,
           (SELECT COUNT(*) FROM wrong_items w
              JOIN questions q2 ON q2.question_id = w.question_id
              JOIN quizzes z2   ON z2.quiz_id     = q2.quiz_id
             WHERE w.user_id = p_user AND z2.material_id = m.material_id) AS 錯題數,
           (SELECT COUNT(*) FROM v_next_review v
              JOIN wrong_items w ON w.wrong_item_id = v.wrong_item_id
              JOIN questions q3  ON q3.question_id  = w.question_id
              JOIN quizzes z3    ON z3.quiz_id      = q3.quiz_id
             WHERE v.user_id = p_user AND z3.material_id = m.material_id
               AND v.due_date <= p_today)                               AS 今天該複習
      FROM materials m
      LEFT JOIN quizzes z          ON z.material_id  = m.material_id
      LEFT JOIN questions q        ON q.quiz_id      = z.quiz_id
      LEFT JOIN attempts a         ON a.question_id  = q.question_id
                                  AND a.user_id      = p_user
                                  AND a.answered_on <= p_today
      LEFT JOIN question_options o ON o.question_id  = a.question_id
                                  AND o.option_no    = a.option_no
     WHERE m.owner_id = p_user
     GROUP BY m.material_id, m.title
     ORDER BY m.material_id;
END //

DELIMITER ;
