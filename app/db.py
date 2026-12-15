"""MySQL 資料庫（負責：陳儀珊）。

設定環境變數 DATABASE_URL 才會啟用，例如（本機 XAMPP 的 MySQL）：
    DATABASE_URL=mysql://coursebuddy:密碼@127.0.0.1:3306/coursebuddy
沒設定時照舊全部放在記憶體（測試、示範都不用裝 MySQL）。

啟用後的做法：
- 開機時把資料庫裡的資料讀回記憶體（使用者、講義、測驗、作答、錯題本、回饋、提醒、問答、AI 整理），
  所以重開伺服器資料還在。資料庫是空的時候，先把內建的示範帳號與講義寫進去。
- 之後每次新增、修改或刪除（上傳講義、刪除講義、出題、作答、回饋、改角色、登出、提醒、問答、旗標變更、
  LLM 呼叫、實驗事件）都同步寫進資料庫（write-through）。畫面照舊讀記憶體，速度不變。
  刪除講義只刪 materials 一列，其他資料由外鍵 ON DELETE CASCADE 一起刪掉。
- 錯題本與複習排程：開機時程式依作答紀錄重算（和線上一樣的規則，含加強複習）。
  作答時 MySQL 的觸發程序 trg_attempt_update_wrong_book 處理第 1、3、7 天，程式在同一個 transaction
  補上加強複習與對照組的提前訂正，所以 wrong_items／review_schedule 和畫面上的錯題本一致。
- 功能旗標仍以 flags.json 為準（多個 worker 熱重載要用），資料庫存一份副本與變更稽核（flag_audit）。

SQL 一律用 %s 參數，不拼字串（防 SQL injection）。測試用 sqlite:// 跑同一套 SQL（見 tests/test_db.py）。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

import click

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "db" / "schema.sql"
log = logging.getLogger(__name__)


# ---------------- 連線 ----------------
class Database:
    """很薄的一層：每個 transaction 開一個連線（MySQL），結束時 commit，出錯 rollback。"""

    def __init__(self, url: str) -> None:
        self.url = url
        u = urlparse(url)
        if u.scheme in ("mysql", "mysql+pymysql"):
            self.kind = "mysql"
            self._params = dict(host=u.hostname or "127.0.0.1", port=u.port or 3306,
                                user=unquote(u.username or ""), password=unquote(u.password or ""),
                                database=u.path.lstrip("/") or "coursebuddy", charset="utf8mb4",
                                autocommit=False)
            self._pool: list = []                   # 用完的連線放回來重用，不用每次都重新連線
            self._pool_lock = threading.Lock()
        elif u.scheme == "sqlite":
            # 只給測試與沒有 MySQL 的本機用：sqlite:// 是記憶體資料庫，sqlite:///檔案路徑 是檔案
            self.kind = "sqlite"
            path = url[len("sqlite:///"):] if url.startswith("sqlite:///") else ":memory:"
            self._sqlite = sqlite3.connect(path or ":memory:", check_same_thread=False)
            self._sqlite.execute("PRAGMA foreign_keys = ON")
            self._lock = threading.RLock()
        else:
            raise ValueError("DATABASE_URL 只支援 mysql://… 或 sqlite://…")

    @contextmanager
    def tx(self):
        if self.kind == "mysql":
            conn = self._checkout()
            try:
                yield _Cursor(conn.cursor(), "mysql")
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                finally:
                    conn.close()                    # 出過錯的連線不放回池子
                raise
            self._checkin(conn)
        else:
            with self._lock:
                try:
                    yield _Cursor(self._sqlite.cursor(), "sqlite")
                    self._sqlite.commit()
                except BaseException:
                    self._sqlite.rollback()
                    raise

    # 連線池（只有 MySQL）：最多留 POOL_SIZE 條閒置連線。借出前 ping 一下，
    # MySQL 因為 wait_timeout 斷掉的連線會自動重連；出錯的連線直接關掉、不放回。
    POOL_SIZE = 5

    def _checkout(self):
        import pymysql      # 只有用 MySQL 時才需要安裝
        with self._pool_lock:
            conn = self._pool.pop() if self._pool else None
        if conn is not None:
            try:
                conn.ping(reconnect=True)
                return conn
            except Exception:   # noqa: BLE001 - 壞掉的連線就丟掉，改開新的
                try:
                    conn.close()
                except Exception:   # noqa: BLE001
                    pass
        return pymysql.connect(**self._params)

    def _checkin(self, conn) -> None:
        with self._pool_lock:
            if len(self._pool) < self.POOL_SIZE:
                self._pool.append(conn)
                return
        conn.close()

    def run_script(self, sql: str) -> int:
        """執行整個 .sql 檔（看得懂 mysql 用戶端的 DELIMITER），回傳執行了幾個敘述。"""
        stmts = split_sql(sql)
        with self.tx() as cur:
            for s in stmts:
                cur.raw(s)
        return len(stmts)


class _Cursor:
    def __init__(self, cur, kind: str) -> None:
        self.cur, self.kind = cur, kind

    def raw(self, sql: str) -> None:
        self.cur.execute(sql)

    def run(self, sql: str, params=()):
        if self.kind == "sqlite":
            sql = sql.replace("%s", "?")
        self.cur.execute(sql, tuple(params))
        return self.cur

    def one(self, sql: str, params=()):
        return self.run(sql, params).fetchone()

    def all(self, sql: str, params=()):
        return list(self.run(sql, params).fetchall())

    def insert(self, sql: str, params=()) -> int:
        return self.run(sql, params).lastrowid

    def insert_ignore(self, sql: str, params=()):
        """INSERT IGNORE（主鍵已存在就略過）。SQLite 的寫法是 INSERT OR IGNORE。"""
        prefix = "INSERT OR IGNORE INTO " if self.kind == "sqlite" else "INSERT IGNORE INTO "
        return self.run(prefix + sql, params)


def split_sql(sql: str) -> list[str]:
    """把 .sql 檔切成一個一個敘述。DELIMITER // … // 之間（觸發程序）整段算一個。"""
    out, buf, delim = [], [], ";"
    for line in sql.splitlines():
        s = line.strip()
        if not buf and (not s or s.startswith("--")):
            continue
        m = re.match(r"(?i)^DELIMITER\s+(\S+)\s*$", s)
        if m and not buf:
            delim = m.group(1)
            continue
        buf.append(line)
        if s.endswith(delim):
            text = "\n".join(buf).rstrip()
            out.append(text[: -len(delim)].rstrip())
            buf = []
    if "".join(buf).strip():
        out.append("\n".join(buf).strip())
    return out


# ---------------- 型別轉換 ----------------
def _b(v) -> int:
    return 1 if v else 0


def _date(v) -> date | None:
    if v is None or isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    return date.fromisoformat(str(v)[:10])


def _dt(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v)).replace(tzinfo=timezone.utc)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _dt_str(v: datetime | None) -> str:
    if v is None:
        return _now()
    if v.tzinfo:
        v = v.astimezone(timezone.utc)
    return v.strftime("%Y-%m-%d %H:%M:%S")


# ---------------- 寫入（write-through） ----------------
class Repo:
    """每個方法對應一個使用情境，SQL 都寫在這裡，方便報告第六章對照。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    # 使用者
    def save_user(self, u) -> None:
        with self.db.tx() as c:
            if c.one("SELECT 1 FROM users WHERE user_id = %s", (u.id,)):
                c.run("UPDATE users SET name = %s, email = %s, role = %s, session_epoch = %s "
                      "WHERE user_id = %s", (u.name, u.email or f"{u.id}@unknown.invalid", u.role,
                                             u.session_epoch, u.id))
            else:
                c.run("INSERT INTO users (user_id, name, email, role, session_epoch) VALUES (%s, %s, %s, %s, %s)",
                      (u.id, u.name, u.email or f"{u.id}@unknown.invalid", u.role, u.session_epoch))

    def set_reminders(self, user_id: str, enabled: bool) -> None:
        with self.db.tx() as c:
            c.run("UPDATE users SET reminder_enabled = %s WHERE user_id = %s", (_b(enabled), user_id))

    # 講義
    def insert_material(self, m) -> int:
        with self.db.tx() as c:
            mid = c.insert(
                "INSERT INTO materials (owner_id, title, kind, filename, source_url, is_demo, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (m.owner_id, m.title, m.kind, m.filename, m.source_url, _b(m.demo), _dt_str(m.created_at)))
            for no, text in enumerate(m.pages, start=1):
                start = m.starts[no - 1] if no - 1 < len(m.starts) else None
                c.run("INSERT INTO material_pages (material_id, page_no, content, start_sec) VALUES (%s, %s, %s, %s)",
                      (mid, no, text, start))
        return mid

    def save_summary(self, material_id: int, summary: dict) -> None:
        covered = summary.get("covered_pages")
        covered = len(covered) if isinstance(covered, (list, tuple, set)) else int(covered or 0)
        text = json.dumps(summary, ensure_ascii=False, default=str)
        with self.db.tx() as c:
            c.run("DELETE FROM material_summaries WHERE material_id = %s", (material_id,))
            c.run("INSERT INTO material_summaries (material_id, summary, covered_pages) VALUES (%s, %s, %s)",
                  (material_id, text, covered))

    # 測驗
    def insert_quiz(self, material_id: int, source: str, on: date, questions: list[dict],
                    focus_pages: list[int]) -> int:
        with self.db.tx() as c:
            qid = c.insert("INSERT INTO quizzes (material_id, source, created_on) VALUES (%s, %s, %s)",
                           (material_id, source, on.isoformat()))
            for p in sorted(set(focus_pages or [])):
                c.run("INSERT INTO quiz_focus_pages (quiz_id, page_no) VALUES (%s, %s)", (qid, p))
            for qi, q in enumerate(questions, start=1):
                question_id = c.insert(
                    "INSERT INTO questions (quiz_id, qi, stem, explanation, page_no, source_quote) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (qid, qi, q["question"], q.get("explanation"), q.get("page") or None, q.get("source") or None))
                marked = False
                for no, opt in enumerate(q["options"], start=1):
                    right = not marked and opt == q["answer"]
                    marked = marked or right
                    c.run("INSERT INTO question_options (question_id, option_no, option_text, is_correct) "
                          "VALUES (%s, %s, %s, %s)", (question_id, no, opt, _b(right)))
        return qid

    def insert_attempt(self, a, option_no: int, wrong_item=None) -> None:
        """寫一筆作答；有給 wrong_item（這筆作答之後這題的錯題狀態）就在同一個 transaction 同步錯題本。"""
        # 題目在資料庫的主鍵是 question_id，程式裡用（測驗, 第幾題）找，所以用 INSERT … SELECT
        with self.db.tx() as c:
            c.run("INSERT INTO attempts (user_id, question_id, option_no, answered_on, "
                  "ai_quiz_variant, spaced_reminder_variant) "
                  "SELECT %s, question_id, %s, %s, %s, %s FROM questions WHERE quiz_id = %s AND qi = %s",
                  (a.user_id, option_no, a.on.isoformat(), a.ai_quiz, a.spaced_reminder, a.quiz_id, a.qi + 1))
            if wrong_item is not None:
                self._sync_wrong_item(c, wrong_item, a.on)

    def _sync_wrong_item(self, c, item, day: date) -> None:
        """把程式算出的錯題狀態寫進 wrong_items／review_schedule。

        MySQL 的觸發程序 trg_attempt_update_wrong_book 在 INSERT attempts 時已經處理第 1、3、7 天；
        這裡在同一個 transaction 裡補上觸發程序不管的部分，結果和畫面上的錯題本一樣：
        - 第 7 天之後的加強複習（review_schedule 第 4 筆以後）
        - 對照組在錯題本提前重做答對：還沒到期的排程不能填 done_on（CHECK done_on >= due_date），直接刪掉
        已經一致的列不會再寫；沒有觸發程序的資料庫（測試用的 SQLite）也會得到同樣的結果。
        """
        row = c.one("SELECT question_id FROM questions WHERE quiz_id = %s AND qi = %s", (item.quiz_id, item.qi + 1))
        if row is None:
            return
        question_id = row[0]
        found = c.one("SELECT wrong_item_id FROM wrong_items WHERE user_id = %s AND question_id = %s",
                      (item.user_id, question_id))
        ease = round(item.ease, 2)
        if found is None:
            wid = c.insert("INSERT INTO wrong_items (user_id, question_id, wrong_on, ease, lapses) "
                           "VALUES (%s, %s, %s, %s, %s)",
                           (item.user_id, question_id, item.wrong_on.isoformat(), ease, item.lapses))
        else:
            wid = found[0]
            c.run("UPDATE wrong_items SET wrong_on = %s, ease = %s, lapses = %s WHERE wrong_item_id = %s",
                  (item.wrong_on.isoformat(), ease, item.lapses, wid))
        existing = {seq: (_date(due), _date(done)) for seq, due, done in
                    c.all("SELECT seq, due_date, done_on FROM review_schedule WHERE wrong_item_id = %s", (wid,))}
        c.run("DELETE FROM review_schedule WHERE wrong_item_id = %s AND seq > %s", (wid, len(item.due)))
        for seq, due in enumerate(item.due, start=1):
            old = existing.get(seq)
            done_on = None
            if seq <= item.stage:                       # 這一次已經完成
                if old is not None and old[0] == due and old[1] is not None:
                    done_on = old[1]                    # 之前就完成了，保留原本的完成日
                elif day >= due:
                    done_on = day                       # 這次作答完成的
                else:                                   # 對照組提前訂正：沒有到期的排程可以完成
                    if old is not None:
                        c.run("DELETE FROM review_schedule WHERE wrong_item_id = %s AND seq = %s", (wid, seq))
                    continue
            if old is None:
                c.run("INSERT INTO review_schedule (wrong_item_id, seq, due_date, done_on) VALUES (%s, %s, %s, %s)",
                      (wid, seq, due.isoformat(), done_on and done_on.isoformat()))
            elif old != (due, done_on):
                c.run("UPDATE review_schedule SET due_date = %s, done_on = %s WHERE wrong_item_id = %s AND seq = %s",
                      (due.isoformat(), done_on and done_on.isoformat(), wid, seq))

    def delete_material(self, material_id: int, owner_id: str) -> int:
        """刪除一份講義。頁面、AI 整理、測驗、題目、選項、作答、錯題、複習排程、回饋、問答
        都由外鍵的 ON DELETE CASCADE 一起刪掉（報告 3.2、6.11）。回傳刪掉幾份講義（0 或 1）。"""
        with self.db.tx() as c:
            return c.run("DELETE FROM materials WHERE material_id = %s AND owner_id = %s",
                         (material_id, owner_id)).rowcount

    def delete_user(self, user_id: str) -> int:
        """刪除帳號。自己的講義、測驗、作答、錯題、提醒、回饋、問答、上傳次數由 ON DELETE CASCADE 一起刪；
        旗標稽核、實驗事件、LLM 呼叫紀錄保留，使用者欄位由 ON DELETE SET NULL 設成空值（報告 3.2）。"""
        with self.db.tx() as c:
            return c.run("DELETE FROM users WHERE user_id = %s", (user_id,)).rowcount

    # 每日上傳次數（多個 worker 共用資料庫裡的同一個計數）
    def reserve_upload(self, user_id: str, day: date, limit: int) -> bool:
        """檢查＋預扣 1 次。UPDATE … WHERE used < 上限 是一個原子動作：
        同時送出的上傳會在這一列排隊（InnoDB 列鎖），不會一起穿過上限。"""
        with self.db.tx() as c:
            c.insert_ignore("upload_usage (user_id, used_on, used) VALUES (%s, %s, 0)", (user_id, day.isoformat()))
            return c.run("UPDATE upload_usage SET used = used + 1 WHERE user_id = %s AND used_on = %s AND used < %s",
                         (user_id, day.isoformat(), limit)).rowcount == 1

    def release_upload(self, user_id: str, day: date) -> None:
        with self.db.tx() as c:
            c.run("UPDATE upload_usage SET used = used - 1 WHERE user_id = %s AND used_on = %s AND used > 0",
                  (user_id, day.isoformat()))

    def uploads_used(self, user_id: str, day: date) -> int:
        with self.db.tx() as c:
            row = c.one("SELECT used FROM upload_usage WHERE user_id = %s AND used_on = %s",
                        (user_id, day.isoformat()))
            return row[0] if row else 0

    # 錯題本畫面讀視圖 v_next_review（報告 6.5）
    def due_reviews(self, user_id: str, day: date) -> set[tuple[int, int]]:
        """今天（含逾期）該複習的錯題，回傳 {(測驗編號, 第幾題 0 起算)}。"""
        with self.db.tx() as c:
            return {(quiz_id, qi - 1) for quiz_id, qi in c.all(
                "SELECT q.quiz_id, q.qi FROM v_next_review v "
                "JOIN wrong_items w ON w.wrong_item_id = v.wrong_item_id "
                "JOIN questions q ON q.question_id = w.question_id "
                "WHERE v.user_id = %s AND v.due_date <= %s", (user_id, day.isoformat()))}

    def save_feedback(self, user_id: str, quiz_id: int, qi: int, state: dict) -> None:
        with self.db.tx() as c:
            row = c.one("SELECT question_id FROM questions WHERE quiz_id = %s AND qi = %s", (quiz_id, qi + 1))
            if row is None:
                return
            qid = row[0]
            if c.one("SELECT 1 FROM explanation_feedback WHERE user_id = %s AND question_id = %s", (user_id, qid)):
                c.run("UPDATE explanation_feedback SET vote = %s, reported = %s, updated_at = %s "
                      "WHERE user_id = %s AND question_id = %s",
                      (state.get("vote"), _b(state.get("reported")), _now(), user_id, qid))
            else:
                c.run("INSERT INTO explanation_feedback (user_id, question_id, vote, reported, updated_at) "
                      "VALUES (%s, %s, %s, %s, %s)", (user_id, qid, state.get("vote"), _b(state.get("reported")), _now()))

    def insert_reminder(self, user_id: str, day: date, count: int) -> None:
        with self.db.tx() as c:
            if c.one("SELECT 1 FROM reminders WHERE user_id = %s AND sent_on = %s", (user_id, day.isoformat())):
                c.run("UPDATE reminders SET item_count = %s WHERE user_id = %s AND sent_on = %s",
                      (count, user_id, day.isoformat()))
            else:
                c.run("INSERT INTO reminders (user_id, sent_on, item_count) VALUES (%s, %s, %s)",
                      (user_id, day.isoformat(), count))

    # 問答
    def insert_qa(self, user_id: str, material_id: int, result: dict) -> None:
        with self.db.tx() as c:
            qa_id = c.insert(
                "INSERT INTO qa_logs (user_id, material_id, question, answer, mode, found, asked_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (user_id, material_id, result["question"][:500], result.get("answer"), result["mode"],
                 _b(result.get("found")), _now()))
            for p in sorted(set(result.get("pages") or [])):
                c.run("INSERT INTO qa_citations (qa_id, page_no) VALUES (%s, %s)", (qa_id, p))

    # 旗標（flags.json 仍是正本，這裡存副本與稽核）
    SYNC_REASON = "[開機同步] 依 flags.json 更新"

    def sync_flags(self, flags: dict) -> None:
        """開機時把 flags.json 寫進資料庫。伺服器關著時有人改了 flags.json，稽核紀錄會寫明是開機同步；
        沒有變的旗標不會多一筆稽核（MySQL 的 trg_flag_audit 只在 enabled／rollout 改變時記錄）。"""
        with self.db.tx() as c:
            users = {r[0] for r in c.all("SELECT user_id FROM users")}
            if c.kind == "mysql":
                c.run("SET @change_reason = %s", (self.SYNC_REASON,))
            for name, f in flags.items():
                by = f.extra.get("updated_by")
                by = by if by in users else None
                params = (_b(f.enabled), f.rollout, f.owner, f.expires.isoformat(), f.description, by)
                old = c.one("SELECT enabled, rollout FROM feature_flags WHERE flag_name = %s", (name,))
                if old:
                    c.run("UPDATE feature_flags SET enabled = %s, rollout = %s, owner = %s, expires_on = %s, "
                          "description = %s, updated_by = %s WHERE flag_name = %s", params + (name,))
                    changed = (bool(old[0]), int(old[1])) != (bool(f.enabled), int(f.rollout))
                    if changed and c.kind != "mysql":
                        c.run("INSERT INTO flag_audit (flag_name, actor_id, reason, old_enabled, new_enabled, "
                              "old_rollout, new_rollout, changed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                              (name, by, self.SYNC_REASON, _b(old[0]), _b(f.enabled), old[1], f.rollout, _now()))
                else:
                    c.run("INSERT INTO feature_flags (enabled, rollout, owner, expires_on, description, updated_by, "
                          "flag_name) VALUES (%s, %s, %s, %s, %s, %s, %s)", params + (name,))
                c.run("DELETE FROM flag_allowlist WHERE flag_name = %s", (name,))
                for uid in f.allow:
                    if uid in users:
                        c.run("INSERT INTO flag_allowlist (flag_name, user_id) VALUES (%s, %s)", (name, uid))
            if c.kind == "mysql":
                c.run("SET @change_reason = NULL")    # 連線會放回連線池，不能把原因留給下一個人

    def record_flag_change(self, entry: dict) -> None:
        """MySQL 由觸發程序 trg_flag_audit 寫稽核；其他資料庫（測試用 SQLite）沒有觸發程序，由程式寫。"""
        with self.db.tx() as c:
            actor = entry["actor"] if c.one("SELECT 1 FROM users WHERE user_id = %s", (entry["actor"],)) else None
            reason = entry.get("reason") or ""
            if actor is None:
                reason = f"[{entry['actor']}] {reason}".strip()
            if c.kind == "mysql":
                c.run("SET @change_reason = %s", (reason[:200],))
            c.run("UPDATE feature_flags SET enabled = %s, rollout = %s, updated_by = %s, updated_at = %s "
                  "WHERE flag_name = %s", (_b(entry["after"]["enabled"]), entry["after"]["rollout"], actor, _now(),
                                           entry["flag"]))
            if c.kind == "mysql":
                c.run("SET @change_reason = NULL")    # 連線會放回連線池，不能把原因留給下一個人
            else:
                c.run("INSERT INTO flag_audit (flag_name, actor_id, reason, old_enabled, new_enabled, "
                      "old_rollout, new_rollout, changed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                      (entry["flag"], actor, reason[:200], _b(entry["before"]["enabled"]),
                       _b(entry["after"]["enabled"]), entry["before"]["rollout"], entry["after"]["rollout"], _now()))

    # 監控（失敗不影響使用者，只記 log）
    def insert_llm_call(self, user_id, feature, model, input_tokens, output_tokens, latency_ms, cost_usd,
                        success) -> None:
        with self.db.tx() as c:
            if user_id and not c.one("SELECT 1 FROM users WHERE user_id = %s", (user_id,)):
                user_id = None
            c.run("INSERT INTO llm_calls (user_id, feature, model, input_tokens, output_tokens, latency_ms, "
                  "cost_usd, success, called_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                  (user_id, feature, model, int(input_tokens or 0), int(output_tokens or 0),
                   None if latency_ms is None else int(latency_ms), float(cost_usd or 0), _b(success), _now()))

    def insert_event(self, flag, variant, event, user_id, value) -> None:
        with self.db.tx() as c:
            if not c.one("SELECT 1 FROM feature_flags WHERE flag_name = %s", (flag,)):
                return
            if user_id and not c.one("SELECT 1 FROM users WHERE user_id = %s", (user_id,)):
                user_id = None
            c.run("INSERT INTO experiment_events (flag_name, variant, event_name, user_id, value, created_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s)", (flag, variant, event[:40], user_id, value, _now()))

    # ---------------- 讀取（開機時） ----------------
    def is_empty(self) -> bool:
        with self.db.tx() as c:
            return c.one("SELECT COUNT(*) FROM users")[0] == 0

    def load_into(self, app) -> dict:
        """把資料庫的內容讀回各模組的記憶體結構。回傳各類筆數（log 用）。"""
        from .features import Attempt, Quiz, apply_answer
        from .store import Material, User

        store = app.extensions["store"]
        fs = app.extensions.get("features")
        counts = {}
        with self.db.tx() as c:
            store.users.clear()
            off = set()
            for uid, name, email, role, epoch, rem in c.all(
                    "SELECT user_id, name, email, role, session_epoch, reminder_enabled FROM users ORDER BY created_at, user_id"):
                store.users[uid] = User(uid, name, role, email, session_epoch=epoch)
                if not rem:
                    off.add(uid)
            counts["users"] = len(store.users)

            pages: dict[int, list] = {}
            for mid, no, text, start in c.all(
                    "SELECT material_id, page_no, content, start_sec FROM material_pages ORDER BY material_id, page_no"):
                pages.setdefault(mid, []).append((text, start))
            store.materials.clear()
            for mid, owner, title, kind, filename, url, demo, created in c.all(
                    "SELECT material_id, owner_id, title, kind, filename, source_url, is_demo, created_at "
                    "FROM materials ORDER BY material_id"):
                ps = pages.get(mid, [])
                store.materials[mid] = Material(
                    mid, title, owner, [t for t, _ in ps], filename, created_at=_dt(created), kind=kind,
                    starts=[s for _, s in ps if s is not None], source_url=url, demo=bool(demo))
            counts["materials"] = len(store.materials)

            summaries = app.extensions.setdefault("material_ai", {"cache": {}, "quota": {}})["cache"]
            summaries.clear()
            for mid, text in c.all("SELECT material_id, summary FROM material_summaries"):
                try:
                    summaries[mid] = json.loads(text)
                except ValueError:
                    log.warning("material_summaries %s is not JSON, skipped", mid)

            qa = app.extensions.setdefault("qa", {"history": {}, "quota": {}})["history"]
            qa.clear()
            cites: dict[int, list] = {}
            for qa_id, page in c.all("SELECT qa_id, page_no FROM qa_citations ORDER BY qa_id, page_no"):
                cites.setdefault(qa_id, []).append(page)
            for qa_id, uid, mid, q, ans, mode, found in c.all(
                    "SELECT qa_id, user_id, material_id, question, answer, mode, found FROM qa_logs ORDER BY qa_id DESC"):
                qa.setdefault((uid, mid), []).append(
                    {"question": q, "found": bool(found), "mode": mode, "answer": ans,
                     "pages": cites.get(qa_id, []), "quotes": [], "note": None})

            if fs is None:
                return counts
            fs.reminders_off = off
            focus: dict[int, list] = {}
            for qid, p in c.all("SELECT quiz_id, page_no FROM quiz_focus_pages ORDER BY quiz_id, page_no"):
                focus.setdefault(qid, []).append(p)
            options: dict[int, list] = {}
            for question_id, text, right in c.all(
                    "SELECT question_id, option_text, is_correct FROM question_options ORDER BY question_id, option_no"):
                options.setdefault(question_id, []).append((text, bool(right)))
            questions: dict[int, list] = {}
            for question_id, qid, stem, expl, page, src in c.all(
                    "SELECT question_id, quiz_id, stem, explanation, page_no, source_quote FROM questions "
                    "ORDER BY quiz_id, qi"):
                opts = options.get(question_id, [])
                questions.setdefault(qid, []).append(
                    {"question": stem, "options": [t for t, _ in opts],
                     "answer": next((t for t, r in opts if r), None), "explanation": expl or "",
                     "page": page, "source": src or ""})
            fs.quizzes.clear()
            fs.quota.clear()
            for qid, mid, owner, source, created in c.all(
                    "SELECT q.quiz_id, q.material_id, m.owner_id, q.source, q.created_on "
                    "FROM quizzes q JOIN materials m ON m.material_id = q.material_id ORDER BY q.quiz_id"):
                on = _date(created)
                fs.quizzes[qid] = Quiz(qid, mid, owner, questions.get(qid, []), source, on, focus.get(qid, []))
                fs.quota[(owner, on)] += 1
            counts["quizzes"] = len(fs.quizzes)

            fs.attempts.clear()
            fs.wrong.clear()
            for uid, qid, qi, opt_text, right, on, ai, sr in c.all(
                    "SELECT a.user_id, q.quiz_id, q.qi, o.option_text, o.is_correct, a.answered_on, "
                    "a.ai_quiz_variant, a.spaced_reminder_variant "
                    "FROM attempts a JOIN questions q ON q.question_id = a.question_id "
                    "JOIN question_options o ON o.question_id = a.question_id AND o.option_no = a.option_no "
                    "ORDER BY a.attempt_id"):
                a = Attempt(uid, qid, qi - 1, opt_text, bool(right), _date(on), ai, sr)
                fs.attempts.append(a)
                apply_answer(fs, a, spaced_on=(sr == "on"))      # 錯題本照同樣的規則重算
            counts["attempts"] = len(fs.attempts)

            fs.feedback.clear()
            for uid, qid, qi, vote, reported in c.all(
                    "SELECT f.user_id, q.quiz_id, q.qi, f.vote, f.reported FROM explanation_feedback f "
                    "JOIN questions q ON q.question_id = f.question_id"):
                fs.feedback[(uid, qid, qi - 1)] = {"vote": vote, "reported": bool(reported)}

            fs.inbox.clear()
            for uid, sent, n in c.all("SELECT user_id, sent_on, item_count FROM reminders ORDER BY sent_on, reminder_id"):
                fs.inbox.setdefault(uid, []).append({"on": _date(sent).isoformat(), "count": n})
        return counts


class DbUploadQuota:
    """和 app/upload.py 的 UploadQuota 一樣的介面（reserve／release／used），計數放在 upload_usage 表。"""

    def __init__(self, repo: Repo) -> None:
        self.repo = repo

    def reserve(self, user_id: str, day: date, limit: int) -> bool:
        return self.repo.reserve_upload(user_id, day, limit)

    def release(self, user_id: str, day: date) -> None:
        self.repo.release_upload(user_id, day)

    def used(self, user_id: str, day: date) -> int:
        return self.repo.uploads_used(user_id, day)


# ---------------- 給其他模組用的入口 ----------------
def get(app=None) -> Repo | None:
    """有接資料庫時回傳 Repo，沒有就回傳 None（呼叫端就只寫記憶體）。"""
    if app is None:
        from flask import current_app, has_app_context
        if not has_app_context():
            return None
        app = current_app
    return app.extensions.get("db")


def best_effort(fn, *args, **kwargs) -> None:
    """監控資料（事件、LLM 呼叫）寫失敗不影響使用者，只記 log。"""
    try:
        fn(*args, **kwargs)
    except Exception as e:     # noqa: BLE001 - 監控寫入失敗不能讓請求失敗
        log.warning("db write skipped: %s: %s", type(e).__name__, e)


def connect(app, url: str) -> Repo:
    """接上資料庫：資料庫是空的就先寫入示範資料，再把全部資料讀回記憶體。"""
    repo = Repo(Database(url))
    store = app.extensions["store"]
    try:
        empty = repo.is_empty()
    except Exception as e:
        # 連不上或還沒建表：直接停下來，不要默默退回記憶體模式（資料會在重開時不見）
        raise RuntimeError(f"資料庫無法使用（{type(e).__name__}）：請確認 DATABASE_URL，"
                           "並先執行 flask --app run init-db 建立資料表") from e
    if empty:
        demo_users, demo_materials = list(store.users.values()), list(store.materials.values())
        for u in demo_users:
            repo.save_user(u)
        for m in demo_materials:
            repo.insert_material(m)
    app.extensions["db"] = repo
    store.db = repo
    if "features" in app.extensions:
        app.extensions["features"].db = repo
    if "upload_quota" in app.extensions:
        app.extensions["upload_quota"] = DbUploadQuota(repo)   # 上傳次數改存資料庫，重開不歸零、多個 worker 共用
    if "flags" in app.extensions:
        flags = app.extensions["flags"]
        repo.sync_flags(flags.all())
        flags.listeners.append(lambda entry: repo.record_flag_change(entry))
    counts = repo.load_into(app)
    app.logger.info("database connected kind=%s %s", repo.db.kind, counts)
    return repo


# ---------------- init-db 的檢查與錯誤說明 ----------------
_BINLOG_FIX = ("解法（擇一）：\n"
               "  1. 用 root 建一次：mysql -u root -p coursebuddy < db/schema.sql\n"
               "  2. 用 root 執行 SET GLOBAL log_bin_trust_function_creators = 1; 再跑一次 flask --app run init-db\n"
               "詳見 db/README.md 的「init-db 失敗時」。")


def expected_programs(sql: str) -> tuple[list[str], list[str]]:
    """schema.sql 裡要建的觸發程序與預存程序名稱。"""
    triggers, procs = [], []
    for s in split_sql(sql):
        m = re.match(r"(?is)^CREATE\s+(TRIGGER|PROCEDURE)\s+`?(\w+)", s.lstrip())
        if m:
            (triggers if m.group(1).upper() == "TRIGGER" else procs).append(m.group(2))
    return triggers, procs


def missing_programs(database: "Database", sql: str) -> list[str]:
    """MySQL 上實際查 information_schema，回傳沒建成功的觸發程序／預存程序。"""
    triggers, procs = expected_programs(sql)
    with database.tx() as c:
        have_t = {r[0] for r in c.all("SELECT TRIGGER_NAME FROM information_schema.TRIGGERS "
                                       "WHERE TRIGGER_SCHEMA = DATABASE()")}
        have_p = {r[0] for r in c.all("SELECT ROUTINE_NAME FROM information_schema.ROUTINES "
                                       "WHERE ROUTINE_SCHEMA = DATABASE() AND ROUTINE_TYPE = 'PROCEDURE'")}
    return [t for t in triggers if t not in have_t] + [p for p in procs if p not in have_p]


def init_db_hint(e: Exception) -> str:
    """init-db 失敗時，把 MySQL 錯誤碼換成中文說明與解法。"""
    code = e.args[0] if e.args and isinstance(e.args[0], int) else None
    msg = f"init-db 沒有完成：{e}"
    if code == 1419:
        return (msg + "\nMySQL 開著二進位日誌（binary log），沒有 SUPER 權限的帳號不能建觸發程序。"
                "資料表可能已經建好，但觸發程序和預存程序沒有建。\n" + _BINLOG_FIX)
    if code in (1044, 1142, 1227, 1370):
        return (msg + "\n帳號權限不夠。用 root 補上 db/README.md「第一次設定」裡的 GRANT，"
                "再跑一次 flask --app run init-db。")
    return msg


def init_app(app) -> None:
    import os
    import sys
    url = app.config.get("DATABASE_URL") or os.environ.get("DATABASE_URL")

    @app.cli.command("init-db")
    def init_db_cmd():
        """建立資料表與觸發程序（db/schema.sql，可重複執行，不會清掉資料）。"""
        if not url:
            raise click.ClickException("請先設定 DATABASE_URL，例如 mysql://coursebuddy:密碼@127.0.0.1:3306/coursebuddy")
        database = Database(url)
        sql = SCHEMA_FILE.read_text(encoding="utf-8")
        try:
            n = database.run_script(sql)
        except Exception as e:  # noqa: BLE001 - 換成看得懂的說明再丟出去
            raise click.ClickException(init_db_hint(e)) from e
        if database.kind == "mysql":
            missing = missing_programs(database, sql)
            if missing:
                raise click.ClickException(
                    "init-db 跑完了，但資料庫裡少了這些觸發程序／預存程序：" + "、".join(missing)
                    + "\n" + _BINLOG_FIX)
        click.echo(f"OK：執行了 {n} 個 SQL 敘述")

    # init-db 本身就是要建表，這時候資料表還不存在，不能先連線讀資料
    if url and not app.config.get("DB_SKIP_CONNECT") and "init-db" not in sys.argv[1:]:
        connect(app, url)
