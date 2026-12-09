"""弱點地圖：依自己的作答標出講義哪幾頁最常錯（ChatGPT 做不到：它不記得你答錯過什麼）。"""
from tests.test_features import (BETTY_MAT, answer, answer_of, app, as_, flags_file, fstore,  # noqa: F401
                                 new_quiz, wrong_choice)


def page(c, mid=BETTY_MAT):
    r = c.get(f"/materials/{mid}")
    assert r.status_code == 200
    return r.get_data(as_text=True)


def test_hidden_until_first_answer(app, as_):
    betty = as_("betty")
    assert "你的弱點地圖" not in page(betty)
    new_quiz(betty, BETTY_MAT)
    assert "你的弱點地圖" not in page(betty)        # 出了題但還沒作答


def test_wrong_page_is_highlighted_and_listed(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    q0 = fstore(app).quizzes[qid].questions[0]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    html = page(betty)
    assert "你的弱點地圖" in html and "最需要加強" in html
    assert f"<strong>第 {q0['page']} 頁</strong>" in html
    assert "錯題本還有 1 題" in html
    assert f"/wrong?m={BETTY_MAT}" in html            # 直接去這份講義的錯題
    assert 'class="weak-badge' in html                # 講義頁卡上也標出「錯 1」


def test_all_correct_shows_encouragement(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, answer_of(app, qid, 0))
    html = page(betty)
    assert "你的弱點地圖" in html and "都答對了" in html and "最需要加強" not in html


def test_ranking_prefers_pages_with_open_wrong_items(app, as_):
    from app.features import weak_map
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    qs = fstore(app).quizzes[qid].questions
    for i in range(len(qs)):
        answer(betty, qid, i, wrong_choice(app, qid, i))
    m = app.extensions["store"].materials[BETTY_MAT]
    with app.test_request_context():
        from flask import g
        g.user = app.extensions["store"].users["betty"]
        wm = weak_map(m)
    assert wm["wrong"] == len(qs) and len(wm["weak"]) <= 3
    opens = [p["open"] for p in wm["weak"]]
    assert opens == sorted(opens, reverse=True)


def test_only_my_own_attempts(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    # 別人看不到這份講義（ABAC），也不會共用作答紀錄
    assert as_("alice").get(f"/materials/{BETTY_MAT}").status_code in (403, 404)
