"""講義頁頁卡、出題題數、整份送出（使用者實測回饋，Developer A）。"""
import re

import pytest

import app.features as features


def fstore(app):
    return app.extensions["features"]


@pytest.fixture
def spy_n(monkeypatch):
    """記下 make_quiz 收到的題數 n（不改變出題結果）。"""
    seen = []
    real = features.make_quiz

    def spy(pages, cfg, **kw):
        seen.append(kw.get("n"))
        return real(pages, cfg, **kw)
    monkeypatch.setattr(features, "make_quiz", spy)
    return seen


def new_quiz(c, n=None):
    data = {} if n is None else {"n": n}
    r = c.post("/materials/1/quiz", data=data)
    assert r.status_code == 302
    return int(re.search(r"/quizzes/(\d+)", r.headers["Location"]).group(1))


# ---------- 題數 ----------
@pytest.mark.parametrize("n,expected", [(None, 5), ("5", 5), ("10", 10), ("15", 15),
                                        ("99", 5), ("0", 5), ("-3", 5), ("abc", 5)])
def test_question_count_only_allows_listed_choices(login, spy_n, n, expected):
    new_quiz(login("alice"), n)
    assert spy_n == [expected]


def test_api_accepts_question_count(login, spy_n):
    alice = login("alice")
    r = alice.api_post("/api/materials/1/quiz", json={"n": 10})
    assert r.status_code == 201 and spy_n == [10]


def test_material_page_offers_question_count(login):
    html = login("alice").get("/materials/1").get_data(as_text=True)
    assert '<select name="n">' in html
    assert all(f'value="{c}"' in html for c in (5, 10, 15))
    assert re.search(r'value="5"\s+selected', html)


# ---------- 整份送出 ----------
def answers_of(app, qid):
    return [q["answer"] for q in fstore(app).quizzes[qid].questions]


def wrong_of(app, qid, i):
    q = fstore(app).quizzes[qid].questions[i]
    return next(o for o in q["options"] if o != q["answer"])


def test_submit_all_records_every_answer(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    ans = answers_of(app, qid)
    assert len(ans) >= 2
    data = {f"choice-{i}": a for i, a in enumerate(ans)}
    data["choice-0"] = wrong_of(app, qid, 0)
    r = alice.post(f"/quizzes/{qid}/submit", data=data)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert f"答對 {len(ans) - 1} / {len(ans)} 題" in body
    mine = [a for a in fstore(app).attempts if a.user_id == "alice" and a.quiz_id == qid]
    assert len(mine) == len(ans)                                  # 每題都記一筆，和一題一題送出一樣
    assert ("alice", qid, 0) in fstore(app).wrong                 # 答錯的進錯題本
    assert not any(k[:2] == ("alice", qid) and k[2] > 0 for k in fstore(app).wrong)


def test_submit_all_partial_lists_unanswered(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    ans = answers_of(app, qid)
    body = alice.post(f"/quizzes/{qid}/submit", data={"choice-1": ans[1]}).get_data(as_text=True)
    assert "答對 1 / 1 題" in body and f"{len(ans) - 1} 題沒有作答" in body and "回去作答" in body
    assert len([a for a in fstore(app).attempts if a.quiz_id == qid]) == 1


def test_submit_all_with_nothing_goes_back_with_message(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    r = alice.post(f"/quizzes/{qid}/submit", data={})
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/quizzes/{qid}")
    assert "還沒有作答任何一題" in alice.get(r.headers["Location"]).get_data(as_text=True)
    assert not [a for a in fstore(app).attempts if a.quiz_id == qid]


def test_submit_all_rejects_choice_not_in_options(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    assert alice.post(f"/quizzes/{qid}/submit", data={"choice-0": "不是選項"}).status_code == 400


def test_submit_all_on_someone_elses_quiz_is_403(app, login):
    qid = new_quiz(login("alice"))
    bob = login("bob")
    ans = answers_of(app, qid)
    assert bob.post(f"/quizzes/{qid}/submit", data={"choice-0": ans[0]}).status_code == 403
    assert not [a for a in fstore(app).attempts if a.quiz_id == qid]


def test_submit_all_needs_csrf(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    r = alice.c.post(f"/quizzes/{qid}/submit", data={"choice-0": answers_of(app, qid)[0]})
    assert r.status_code == 400


def test_submit_all_needs_login(app, login):
    qid = new_quiz(login("alice"))
    r = app.test_client().post(f"/quizzes/{qid}/submit", data={"choice-0": "x"})
    assert r.status_code in (302, 400, 401)
    assert not [a for a in fstore(app).attempts if a.quiz_id == qid]


def test_quiz_page_has_submit_all_and_keeps_single_forms(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    html = alice.get(f"/quizzes/{qid}").get_data(as_text=True)
    assert f'action="/quizzes/{qid}/submit"' in html and 'id="submit-all"' in html and "quiz.js" in html
    assert 'id="q-0"' in html and 'name="choice"' in html            # 一題一題送出照舊
    assert f'action="/quizzes/{qid}/q/0"' in html


# ---------- 講義頁 ----------
def test_material_page_puts_quiz_panel_before_pages(login):
    html = login("alice").get("/materials/1").get_data(as_text=True)
    assert html.index("用這份講義出題") < html.index('id="page-1"')
    assert "<details>" in html and "第 1 頁" in html and "material.js" in html


def test_material_page_removes_spaces_between_chinese(app, login):
    store = app.extensions["store"]
    m = store.add_material("測試", "alice", ["科 技 政 策 期 末 考\nAI Act 與 NIST 風 險 框 架"])
    html = login("alice").get(f"/materials/{m.id}").get_data(as_text=True)
    assert "科技政策期末考" in html
    assert "AI Act 與 NIST 風險框架" in html          # 英文單字之間的空白保留


def test_tidy_filter():
    from app.routes import tidy
    assert tidy("資 料 庫 系 統") == "資料庫系統"
    assert tidy("SELECT 子 句 retrieves rows") == "SELECT 子句 retrieves rows"
    assert tidy("第一行\n第二行") == "第一行\n第二行"
    assert tidy(None) == ""
