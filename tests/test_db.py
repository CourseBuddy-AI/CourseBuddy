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
        if not stmt.lstrip().upper().startswith("CREATE TABLE"):
            continue                                   # 觸發程序、DROP TRIGGER 是 MySQL 專用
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
    assert sum(s.startswith("CREATE TABLE") for s in stmts) == 20
    assert sum(s.startswith("CREATE OR REPLACE VIEW") for s in stmts) == 2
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
