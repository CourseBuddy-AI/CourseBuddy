"""資料庫層（app/db.py，負責：陳儀珊）。

CI 沒有 MySQL，所以用 SQLite 跑同一份 db/schema.sql（把 MySQL 專用的語法換掉）和同一套 SQL。
重點是：寫進去的資料，重開伺服器（新的 create_app）之後讀得回來，而且和沒接資料庫時的行為一樣。
MySQL 專用的部分（觸發程序、函數索引）要在真的 MySQL 上跑：見 db/README.md。
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app import create_app
from app.db import SCHEMA_FILE, Database, Repo, split_sql
from tests.conftest import As
from tests.test_features import (ALICE_MAT, BETTY_MAT, DAY0, answer, answer_of, both_on, flags_file,  # noqa: F401
                                 go_to, new_quiz, wrong_choice)


def sqlite_schema() -> list[str]:
    """db/schema.sql 的建表敘述換成 SQLite 看得懂的樣子（只給測試用）。"""
    out = []
    for stmt in split_sql(SCHEMA_FILE.read_text(encoding="utf-8")):
        head = stmt.lstrip().upper()
        if head.startswith("CREATE OR REPLACE VIEW"):
            out.append("CREATE VIEW" + stmt.lstrip()[len("CREATE OR REPLACE VIEW"):])   # 視圖語法兩邊一樣
            continue
        if not head.startswith("CREATE TABLE"):
            continue                                   # 觸發程序、預存程序、DROP 敘述是 MySQL 專用
        s = stmt.replace("ENGINE = InnoDB", "")
        s = re.sub(r"\b(BIG)?INT\s+NOT NULL AUTO_INCREMENT", "INTEGER NOT NULL", s)   # 單欄主鍵 INTEGER = 自動編號
        s = s.replace("DEFAULT (CURRENT_DATE)", "DEFAULT CURRENT_DATE")
        s = re.sub(r"(?m)^\s*KEY \w+ \(.*\),?\s*\n", "", s)                          # 一般索引在 SQLite 另外建，這裡不需要
        s = re.sub(r"UNIQUE KEY (\w+) \(", r"CONSTRAINT \1 UNIQUE (", s)
        s = re.sub(r",(\s*(--[^\n]*\n\s*)*)\)\s*$", r"\1)", s)
        out.append(s)
    return out


@pytest.fixture
def db_url(tmp_path):
    url = f"sqlite:///{tmp_path / 'cb.sqlite'}"
    database = Database(url)
    with database.tx() as c:
        for s in sqlite_schema():
            c.raw(s)
    return url


@pytest.fixture
def make_app(flags_file, db_url):
    """每呼叫一次就是「重開一次伺服器」：新的 app，同一個資料庫。"""
    def make():
        return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                           "FLAGS_FILE": str(flags_file), "FEATURES_TODAY": DAY0,
                           "LLM_API_KEY": "", "LLM_MODEL": "", "DATABASE_URL": db_url})
    return make


def rows(app, sql, params=()):
    with app.extensions["db"].db.tx() as c:
        return c.all(sql, params)


def test_split_sql_keeps_trigger_bodies_whole():
    stmts = split_sql(SCHEMA_FILE.read_text(encoding="utf-8"))
    triggers = [s for s in stmts if s.startswith("CREATE TRIGGER")]
    assert len(triggers) == 6
    assert all(t.rstrip().endswith("END") for t in triggers)
    assert sum(s.startswith("CREATE TABLE") for s in stmts) == 21
    assert sum(s.startswith("CREATE OR REPLACE VIEW") for s in stmts) == 2
    procs = [s for s in stmts if s.startswith("CREATE PROCEDURE")]
    assert len(procs) == 1 and procs[0].rstrip().endswith("END")
    assert "DROP PROCEDURE IF EXISTS sp_learning_report" in stmts
    assert not any("DELIMITER" in s for s in stmts)


def test_report_seed_loads_into_app(db_url, make_app):
    """db/seed_report.sql（報告第六章的示範資料）要能放進現在的資料表，app 開機讀得回來。
    SQLite 沒有 MySQL 的觸發程序，所以這裡只檢查 app 依作答紀錄重算的錯題本。"""
    seed = (SCHEMA_FILE.parent / "seed_report.sql").read_text(encoding="utf-8")
    database = Database(db_url)
    with database.tx() as c:
        for s in split_sql(seed):
            if not s.startswith("SET "):
                c.raw(s.replace("INSERT IGNORE", "INSERT OR IGNORE"))
    app = make_app()
    assert rows(app, "SELECT COUNT(*) FROM attempts") == [(20,)]
    assert rows(app, "SELECT SUM(o.is_correct) FROM attempts a JOIN question_options o "
                     "ON o.question_id = a.question_id AND o.option_no = a.option_no") == [(11,)]
    fs = app.extensions["features"]
    assert (len(fs.quizzes), len(fs.attempts)) == (5, 20)
    alice_q2 = fs.wrong[("alice", 1, 1)]               # 12/1 錯、12/2 對、12/4 又錯
    assert alice_q2.ease == pytest.approx(2.2)
    assert (alice_q2.lapses, [d.isoformat() for d in alice_q2.due]) == (1, ["2026-12-05", "2026-12-07", "2026-12-11"])
    assert app.extensions["store"].materials[5].starts == [0, 120]
    assert len(split_sql((SCHEMA_FILE.parent / "report_queries.sql").read_text(encoding="utf-8"))) >= 12


def test_without_database_url_nothing_changes(app):
    assert app.extensions["store"].db is None
    assert "db" not in app.extensions


def test_missing_tables_stop_startup(flags_file, tmp_path):
    with pytest.raises(RuntimeError, match="init-db"):
        create_app({"TESTING": True, "SECRET_KEY": "x", "APP_ENV": "development", "FLAGS_FILE": str(flags_file),
                    "DATABASE_URL": f"sqlite:///{tmp_path / 'empty.sqlite'}"})


def test_empty_database_gets_demo_data(make_app):
    app = make_app()
    assert {r[0] for r in rows(app, "SELECT user_id FROM users")} == {"alice", "bob", "betty", "ben", "admin"}
    assert rows(app, "SELECT material_id, owner_id FROM materials ORDER BY material_id") == [
        (1, "alice"), (2, "bob"), (3, "betty")]
    assert rows(app, "SELECT COUNT(*) FROM material_pages WHERE material_id = 1") == [(3,)]
    make_app()                                         # 第二次開機不會再寫一次
    assert rows(app, "SELECT COUNT(*) FROM users") == [(5,)]


def test_material_survives_restart(make_app):
    app = make_app()
    with app.app_context():
        m = app.extensions["store"].add_material("字幕", "alice", ["第一段", "第二段"], "a.srt", "subtitle", [0, 120],
                                                 source_url="https://www.youtube.com/watch?v=x", demo=True)
    assert m.id == 4                                   # 編號來自 AUTO_INCREMENT
    again = make_app().extensions["store"].materials[4]
    assert (again.title, again.owner_id, again.pages, again.starts, again.kind, again.demo) == (
        "字幕", "alice", ["第一段", "第二段"], [0, 120], "subtitle", True)
    assert again.source_url == "https://www.youtube.com/watch?v=x"


def test_role_and_logout_epoch_survive_restart(make_app):
    app = make_app()
    c = As(app.test_client(), "alice")
    assert c.post("/logout").status_code == 302
    with app.app_context():
        app.extensions["store"].set_role("bob", "beta_tester")
    users = make_app().extensions["store"].users
    assert users["alice"].session_epoch == 1          # 登出前被複製的 cookie，重開後一樣無效
    assert users["bob"].role == "beta_tester"


def test_quiz_answers_and_wrong_book_survive_restart(make_app, flags_file):
    both_on(flags_file)
    app = make_app()
    betty = As(app.test_client(), "betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    answer(betty, qid, 1, answer_of(app, qid, 1))
    go_to(app, DAY0 + timedelta(days=1))
    answer(betty, qid, 0, answer_of(app, qid, 0))      # 第 1 天的複習答對
    live = app.extensions["features"]

    q = rows(app, "SELECT COUNT(*) FROM questions WHERE quiz_id = %s", (qid,))[0][0]
    assert q == len(live.quizzes[qid].questions)
    assert rows(app, "SELECT COUNT(*) FROM question_options o JOIN questions q ON q.question_id = o.question_id "
                     "WHERE q.quiz_id = %s AND o.is_correct = 1", (qid,)) == [(q,)]   # 每題剛好一個正確選項
    assert rows(app, "SELECT COUNT(*) FROM attempts") == [(3,)]

    back = make_app().extensions["features"]
    assert back.quizzes[qid].questions == live.quizzes[qid].questions
    assert [(a.user_id, a.quiz_id, a.qi, a.chosen, a.correct, a.on, a.ai_quiz, a.spaced_reminder)
            for a in back.attempts] == [(a.user_id, a.quiz_id, a.qi, a.chosen, a.correct, a.on, a.ai_quiz,
                                         a.spaced_reminder) for a in live.attempts]
    key = ("betty", qid, 0)
    assert (back.wrong[key].due, back.wrong[key].stage, back.wrong[key].ease) == (
        live.wrong[key].due, live.wrong[key].stage, live.wrong[key].ease)
    assert back.quota[("betty", DAY0)] == 1


def test_focus_pages_and_feedback_survive_restart(make_app, flags_file):
    both_on(flags_file)
    app = make_app()
    with app.app_context():
        fs = app.extensions["features"]
        quiz = fs.add_quiz(BETTY_MAT, "betty", [{"question": "Q?", "options": ["a", "b", "c", "d"], "answer": "b",
                                                 "explanation": "因為", "page": 2, "source": "原文"}],
                           "stub", DAY0, focus_pages=[2])
    betty = As(app.test_client(), "betty")
    answer(betty, quiz.id, 0, "a")
    r = betty.post(f"/quizzes/{quiz.id}/q/0/feedback", data={"kind": "down"})
    assert r.status_code == 302
    back = make_app().extensions["features"]
    assert back.quizzes[quiz.id].focus_pages == [2]
    assert back.feedback[("betty", quiz.id, 0)] == {"vote": "down", "reported": False}
    assert rows(app, "SELECT option_no FROM attempts") == [(1,)]


def test_reminders_survive_restart(make_app, flags_file):
    both_on(flags_file)
    app = make_app()
    betty = As(app.test_client(), "betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    go_to(app, DAY0 + timedelta(days=1))
    with app.app_context():
        from app.features import send_due_reminders
        assert send_due_reminders()["sent"] == 1
    assert betty.post("/reminders/off").status_code in (302, 200)
    back = make_app().extensions["features"]
    assert back.inbox["betty"] == [{"on": (DAY0 + timedelta(days=1)).isoformat(), "count": 1}]
    assert "betty" in back.reminders_off


def test_qa_and_summary_survive_restart(make_app):
    app = make_app()
    repo = app.extensions["db"]
    repo.insert_qa("alice", ALICE_MAT, {"question": "什麼是過擬合？", "answer": None, "mode": "search",
                                        "found": True, "pages": [3, 1]})
    repo.save_summary(ALICE_MAT, {"overview": "三種學習方式", "covered_pages": [1, 2, 3]})
    back = make_app()
    hist = back.extensions["qa"]["history"][("alice", ALICE_MAT)]
    assert hist[0]["question"] == "什麼是過擬合？" and hist[0]["pages"] == [1, 3]
    assert back.extensions["material_ai"]["cache"][ALICE_MAT]["overview"] == "三種學習方式"
    assert rows(back, "SELECT covered_pages FROM material_summaries") == [(3,)]


def test_flag_change_is_copied_with_audit(make_app):
    app = make_app()
    assert rows(app, "SELECT flag_name, enabled FROM feature_flags ORDER BY flag_name") == [
        ("ai_quiz", 0), ("spaced_reminder", 0)]
    app.extensions["flags"].update("ai_quiz", "admin", "demo", enabled=True, rollout=50)
    app.extensions["flags"].kill("ai_quiz", "auto-guard", "錯誤率過高")
    assert rows(app, "SELECT enabled, rollout FROM feature_flags WHERE flag_name = 'ai_quiz'") == [(0, 50)]
    assert rows(app, "SELECT actor_id, reason, old_enabled, new_enabled, new_rollout FROM flag_audit "
                     "ORDER BY audit_id") == [("admin", "demo", 0, 1, 50), (None, "[auto-guard] 錯誤率過高", 1, 0, 50)]


def test_llm_calls_and_events_are_logged(make_app, flags_file):
    both_on(flags_file)
    app = make_app()
    with app.test_request_context():
        from flask import g

        from app import metrics
        g.user = app.extensions["store"].users["betty"]
        metrics.record_llm_call(user=g.user, model="m", input_tokens=10, output_tokens=5, latency_ms=12.5,
                                cost_usd=0.001, feature="qa")
    assert rows(app, "SELECT user_id, feature, model, input_tokens, success FROM llm_calls") == [
        ("betty", "qa", "m", 10, 1)]
    assert rows(app, "SELECT flag_name, variant, event_name FROM experiment_events") == [("ai_quiz", "on", "llm_call")]


def test_sql_uses_parameters_not_string_formatting():
    """防 SQL injection：app/db.py 的 SQL 只能用 %s 參數，不能用 f-string 或 % 拼字串。"""
    src = (SCHEMA_FILE.parent.parent / "app" / "db.py").read_text(encoding="utf-8")
    for call in re.findall(r"c\.(?:run|one|all|insert)\(\s*(f?\"[^\"]*\")", src):
        assert not call.startswith("f"), call


def test_repo_rejects_unknown_url():
    with pytest.raises(ValueError):
        Repo(Database("postgres://x"))


def schedule(app, user, qid, qi=0):
    """這題在資料庫的複習排程：[(seq, 到期日, 完成日)]，日期轉成字串比較。"""
    return [(seq, str(due)[:10], done and str(done)[:10]) for seq, due, done in rows(
        app, "SELECT r.seq, r.due_date, r.done_on FROM review_schedule r "
             "JOIN wrong_items w ON w.wrong_item_id = r.wrong_item_id "
             "JOIN questions q ON q.question_id = w.question_id "
             "WHERE w.user_id = %s AND q.quiz_id = %s AND q.qi = %s ORDER BY r.seq", (user, qid, qi + 1))]


def iso(offset):
    return (DAY0 + timedelta(days=offset)).isoformat()


def test_wrong_book_tables_match_app_including_extra_review(make_app, flags_file):
    """實驗組做完第 1、3、7 天之後的加強複習也寫進 review_schedule，和畫面上的錯題本一樣。"""
    both_on(flags_file)
    app = make_app()
    betty = As(app.test_client(), "betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    assert schedule(app, "betty", qid) == [(1, iso(1), None), (2, iso(3), None), (3, iso(7), None)]
    for offset in (1, 3, 7):
        go_to(app, DAY0 + timedelta(days=offset))
        answer(betty, qid, 0, answer_of(app, qid, 0))
    item = app.extensions["features"].wrong[("betty", qid, 0)]
    assert item.next_due() == DAY0 + timedelta(days=17)
    assert schedule(app, "betty", qid) == [(1, iso(1), iso(1)), (2, iso(3), iso(3)), (3, iso(7), iso(7)),
                                           (4, iso(17), None)]
    assert rows(app, "SELECT ease, lapses FROM wrong_items") == [(round(item.ease, 2), item.lapses)]

    back = make_app()                                   # 重開後從作答紀錄重算，結果和資料表一致
    again = back.extensions["features"].wrong[("betty", qid, 0)]
    assert (again.due, again.stage) == (item.due, item.stage)
    assert schedule(back, "betty", qid)[-1] == (4, iso(17), None)


def test_wrong_again_restarts_schedule_in_db(make_app, flags_file):
    both_on(flags_file)
    app = make_app()
    betty = As(app.test_client(), "betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    go_to(app, DAY0 + timedelta(days=1))
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    assert schedule(app, "betty", qid) == [(1, iso(2), None), (2, iso(4), None), (3, iso(8), None)]
    assert rows(app, "SELECT ease, lapses FROM wrong_items") == [(2.2, 1)]          # 第一次進錯題本不算 lapse


def test_off_group_early_fix_clears_open_reviews_in_db(make_app, flags_file):
    """對照組在錯題本提前重做答對：畫面上這題已訂正，資料庫也不能再留著沒完成的排程。"""
    app = make_app()                                    # spaced_reminder 關閉 = 對照組
    alice = As(app.test_client(), "alice")
    qid = new_quiz(alice, ALICE_MAT)["id"]
    answer(alice, qid, 0, wrong_choice(app, qid, 0))
    assert len(schedule(app, "alice", qid)) == 3
    answer(alice, qid, 0, answer_of(app, qid, 0))       # 同一天答對：還沒到期，算提前訂正
    assert app.extensions["features"].wrong[("alice", qid, 0)].done
    assert schedule(app, "alice", qid) == []
    assert rows(app, "SELECT COUNT(*) FROM wrong_items") == [(1,)]      # 錯題紀錄本身保留


def test_delete_material_cascades_in_db_and_memory(make_app, flags_file):
    both_on(flags_file)
    app = make_app()
    betty = As(app.test_client(), "betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    betty.post(f"/quizzes/{qid}/q/0/feedback", data={"kind": "down"})
    r = betty.c.post(f"/api/materials/{BETTY_MAT}/ask", json={"question": "這份講義在講什麼"},
                     headers={"X-CSRF-Token": betty.token})
    assert r.status_code == 200
    assert rows(app, "SELECT COUNT(*) FROM qa_logs WHERE material_id = %s", (BETTY_MAT,)) == [(1,)]

    assert As(app.test_client(), "alice").post(f"/materials/{BETTY_MAT}/delete").status_code == 403
    assert betty.post("/materials/999/delete").status_code == 404
    assert betty.c.post(f"/materials/{BETTY_MAT}/delete").status_code in (400, 403)   # 沒有 CSRF token
    r = betty.post(f"/materials/{BETTY_MAT}/delete")
    assert r.status_code == 302 and r.headers["Location"].endswith("/")
    assert "已刪除" in betty.get("/").get_data(as_text=True)

    for table in ("materials", "material_pages", "quizzes", "qa_logs"):
        assert rows(app, f"SELECT COUNT(*) FROM {table} WHERE material_id = %s",  # noqa: S608 - 表名是固定清單
                    (BETTY_MAT,)) == [(0,)], table
    for table in ("questions", "question_options", "attempts", "wrong_items", "review_schedule",
                  "explanation_feedback", "qa_citations"):
        assert rows(app, f"SELECT COUNT(*) FROM {table}") == [(0,)], table   # noqa: S608 - 只有這份講義有這些資料
    fs = app.extensions["features"]
    assert qid not in fs.quizzes and not fs.attempts and not fs.wrong and not fs.feedback
    assert BETTY_MAT not in app.extensions["store"].materials
    assert betty.get(f"/materials/{BETTY_MAT}").status_code == 404
    assert BETTY_MAT not in make_app().extensions["store"].materials          # 重開後也不會回來
    assert ALICE_MAT in make_app().extensions["store"].materials              # 別人的講義不受影響


# ---------------- 錯題本讀視圖、上傳次數、刪除帳號、開機同步、連線池 ----------------
def test_wrong_page_due_list_comes_from_view(make_app, flags_file, monkeypatch):
    """錯題本的「該複習」是查視圖 v_next_review，結果要和記憶體算的一樣。"""
    both_on(flags_file)
    app = make_app()
    betty = As(app.test_client(), "betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    answer(betty, qid, 1, wrong_choice(app, qid, 1))
    day1 = DAY0 + timedelta(days=1)
    go_to(app, day1)
    answer(betty, qid, 0, answer_of(app, qid, 0))        # 第 1 題做完第 1 天的複習，第 2 題還沒
    repo, fs = app.extensions["db"], app.extensions["features"]
    assert repo.due_reviews("betty", DAY0) == set()
    assert repo.due_reviews("betty", day1) == {(qid, 1)} == {
        (w.quiz_id, w.qi) for w in fs.wrong_of("betty") if w.is_due(day1)}
    html = betty.get("/wrong?f=due").get_data(as_text=True)
    assert 'id="w-%d-1"' % qid in html and 'id="w-%d-0"' % qid not in html
    assert "今天有 <strong class=\"wb-due-n\">1</strong> 題該複習" in html
    assert "wb-badge due" in html

    seen = []
    monkeypatch.setattr(repo, "due_reviews", lambda uid, day: seen.append((uid, day)) or set())
    assert "wb-badge due" not in betty.get("/wrong").get_data(as_text=True)   # 畫面只看視圖的結果
    assert seen == [("betty", day1)]


def test_upload_quota_is_kept_in_db(make_app):
    """上傳次數存在 upload_usage：失敗會退回、達上限擋下、重開伺服器不歸零、每人分開算。"""
    from app.db import DbUploadQuota
    from tests.test_upload import GOOD, upload
    app = make_app()
    app.config["UPLOAD_DAILY_LIMIT"] = 2
    assert isinstance(app.extensions["upload_quota"], DbUploadQuota)
    alice = As(app.test_client(), "alice")
    assert upload(alice, b"not a pdf").status_code == 415
    assert rows(app, "SELECT used FROM upload_usage WHERE user_id = 'alice'") == [(0,)]   # 失敗退回
    assert upload(alice, GOOD).status_code == 201
    assert upload(alice, GOOD).status_code == 201
    assert upload(alice, GOOD).status_code == 429
    assert rows(app, "SELECT used_on, used FROM upload_usage WHERE user_id = 'alice'") == [(DAY0.isoformat(), 2)]

    back = make_app()                                  # 重開：還是 2 次，不會歸零
    back.config["UPLOAD_DAILY_LIMIT"] = 2
    assert upload(As(back.test_client(), "alice"), GOOD).status_code == 429
    assert upload(As(back.test_client(), "bob"), GOOD).status_code == 201
    go_to(back, DAY0 + timedelta(days=1))              # 換日就是新的一列
    assert upload(As(back.test_client(), "alice"), GOOD).status_code == 201


def test_upload_quota_never_goes_past_limit():
    """直接測資料庫那一句 UPDATE：上限 3，連續搶 5 次只有 3 次成功，退回不會變負數。"""
    from app.db import Repo as R
    database = Database("sqlite://")
    with database.tx() as c:
        for s in sqlite_schema():
            c.raw(s)
        c.run("INSERT INTO users (user_id, name, email, role) VALUES (%s, %s, %s, %s)",
              ("u1", "U", "u1@example.edu", "student"))
    repo = R(database)
    assert [repo.reserve_upload("u1", DAY0, 3) for _ in range(5)] == [True, True, True, False, False]
    for _ in range(5):
        repo.release_upload("u1", DAY0)
    assert repo.uploads_used("u1", DAY0) == 0


def test_delete_account_cascades_and_keeps_anonymous_logs(make_app, flags_file):
    both_on(flags_file)
    app = make_app()
    betty = As(app.test_client(), "betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    betty.post(f"/quizzes/{qid}/q/0/feedback", data={"kind": "down"})
    betty.c.post(f"/api/materials/{BETTY_MAT}/ask", json={"question": "這份講義在講什麼"},
                 headers={"X-CSRF-Token": betty.token})
    app.extensions["flags"].update("ai_quiz", "betty", "測試", enabled=True, rollout=60)
    with app.test_request_context():
        from flask import g

        from app import metrics
        g.user = app.extensions["store"].users["betty"]
        metrics.record_llm_call(user=g.user, model="m", input_tokens=1, output_tokens=1, latency_ms=1,
                                cost_usd=0.0, feature="qa")

    admin = As(app.test_client(), "admin")
    assert admin.post("/account/delete").status_code == 302
    assert "admin" in app.extensions["store"].users                  # 管理者不能刪
    assert betty.c.post("/account/delete").status_code in (400, 403)  # 沒有 CSRF token
    r = betty.post("/account/delete")
    assert r.status_code == 302 and "/login" in r.headers["Location"]

    for table in ("users", "materials", "attempts", "wrong_items", "explanation_feedback", "qa_logs",
                  "reminders", "upload_usage"):
        col = "owner_id" if table == "materials" else "user_id"
        assert rows(app, f"SELECT COUNT(*) FROM {table} WHERE {col} = 'betty'") == [(0,)], table  # noqa: S608
    for table in ("quizzes", "questions", "review_schedule", "qa_citations"):
        assert rows(app, f"SELECT COUNT(*) FROM {table}") == [(0,)], table   # noqa: S608 - 只有 betty 有測驗
    # 稽核與統計紀錄留下來，但不再對應到 betty（ON DELETE SET NULL）
    assert rows(app, "SELECT actor_id, reason FROM flag_audit") == [(None, "測試")]
    assert rows(app, "SELECT user_id, feature FROM llm_calls") == [(None, "qa")]
    assert rows(app, "SELECT COUNT(*) FROM experiment_events WHERE user_id IS NULL")[0][0] >= 1

    fs, st = app.extensions["features"], app.extensions["store"]
    assert "betty" not in st.users and BETTY_MAT not in st.materials
    assert not fs.attempts and not fs.wrong and not fs.feedback and qid not in fs.quizzes
    assert betty.get("/").status_code == 302                          # 舊的登入已失效
    back = make_app()
    assert "betty" not in back.extensions["store"].users and ALICE_MAT in back.extensions["store"].materials


def test_startup_flag_sync_writes_audit_with_reason(make_app, flags_file):
    """flags.json 在兩次開機之間被改：開機同步時寫一筆稽核，原因標明是開機同步；沒改就不寫。"""
    from app.db import Repo as R
    make_app()
    app = make_app()                                   # 沒改：不寫
    assert rows(app, "SELECT COUNT(*) FROM flag_audit") == [(0,)]
    both_on(flags_file)
    app = make_app()
    assert rows(app, "SELECT flag_name, reason, old_enabled, new_enabled, new_rollout FROM flag_audit "
                     "ORDER BY flag_name") == [("ai_quiz", R.SYNC_REASON, 0, 1, 100),
                                               ("spaced_reminder", R.SYNC_REASON, 0, 1, 100)]


def test_mysql_connections_are_reused_from_pool(monkeypatch):
    """MySQL 連線用完放回連線池，下一次先 ping 再拿來用；出錯的連線關掉不放回去。用假的 pymysql 測。"""
    import sys
    import types

    made = []

    class FakeCursor:
        rowcount, lastrowid = 0, None

        def execute(self, sql, params=()):
            if "boom" in sql:
                raise RuntimeError("boom")

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakeConn:
        def __init__(self, **kw):
            self.pings, self.closed, self.commits = 0, False, 0
            made.append(self)

        def cursor(self):
            return FakeCursor()

        def ping(self, reconnect=False):
            self.pings += 1

        def commit(self):
            self.commits += 1

        def rollback(self):
            pass

        def close(self):
            self.closed = True

    monkeypatch.setitem(sys.modules, "pymysql", types.SimpleNamespace(connect=lambda **kw: FakeConn(**kw)))
    database = Database("mysql://u:p@127.0.0.1:3306/cb")
    for _ in range(3):
        with database.tx() as c:
            c.run("SELECT 1")
    assert len(made) == 1 and made[0].pings == 2 and made[0].commits == 3      # 同一條連線用了 3 次
    with pytest.raises(RuntimeError):
        with database.tx() as c:
            c.run("SELECT boom")
    assert made[0].closed                                                     # 出錯的連線不放回池子
    with database.tx() as c:
        c.run("SELECT 1")
    assert len(made) == 2 and not made[1].closed


# ---------------- init-db：沒建成功要講清楚 ----------------
class _FakeCursor:
    def __init__(self, triggers, procs):
        self.triggers, self.procs = triggers, procs

    def all(self, sql, params=()):
        return [(n,) for n in (self.triggers if "TRIGGERS" in sql else self.procs)]


class _FakeMySQL:
    """假的 MySQL：run_script 可以設定成成功或丟錯，information_schema 回傳指定的名稱。"""
    triggers: list[str] = []
    procs: list[str] = []
    error: Exception | None = None

    def __init__(self, url):
        self.kind = "mysql"

    def run_script(self, sql):
        if self.error:
            raise self.error
        return 99

    def tx(self):
        from contextlib import nullcontext
        return nullcontext(_FakeCursor(self.triggers, self.procs))


def _init_db(monkeypatch, flags_file, **fake):
    import app.db as dbmod
    monkeypatch.setattr(dbmod, "Database", type("Fake", (_FakeMySQL,), fake))
    app = create_app({"TESTING": True, "SECRET_KEY": "x", "APP_ENV": "development", "FLAGS_FILE": str(flags_file),
                      "DATABASE_URL": "mysql://u:p@127.0.0.1/coursebuddy", "DB_SKIP_CONNECT": True})
    return app.test_cli_runner().invoke(args=["init-db"])


def test_expected_programs_lists_six_triggers_and_the_procedure():
    from app.db import expected_programs
    triggers, procs = expected_programs(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert len(triggers) == 6 and "trg_attempt_update_wrong_book" in triggers
    assert procs == ["sp_learning_report"]


def test_init_db_ok_when_everything_exists(monkeypatch, flags_file):
    from app.db import expected_programs
    triggers, procs = expected_programs(SCHEMA_FILE.read_text(encoding="utf-8"))
    r = _init_db(monkeypatch, flags_file, triggers=triggers, procs=procs)
    assert r.exit_code == 0 and "OK：執行了 99 個 SQL 敘述" in r.output


def test_init_db_fails_loudly_when_programs_are_missing(monkeypatch, flags_file):
    r = _init_db(monkeypatch, flags_file, triggers=[], procs=[])
    assert r.exit_code != 0
    assert "sp_learning_report" in r.output and "trg_flag_audit" in r.output
    assert "mysql -u root -p coursebuddy < db/schema.sql" in r.output


def test_init_db_explains_binlog_error(monkeypatch, flags_file):
    err = Exception(1419, "You do not have the SUPER privilege and binary logging is enabled")
    r = _init_db(monkeypatch, flags_file, error=err)
    assert r.exit_code != 0
    assert "二進位日誌" in r.output and "log_bin_trust_function_creators" in r.output


def test_init_db_explains_missing_grant(monkeypatch, flags_file):
    r = _init_db(monkeypatch, flags_file, error=Exception(1044, "Access denied"))
    assert r.exit_code != 0 and "GRANT" in r.output
