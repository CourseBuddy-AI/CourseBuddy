"""弱點練習：只從弱點地圖「最需要加強」的那幾頁出題（ChatGPT 不記得你哪幾頁常錯，CourseBuddy 記得）。"""
from app.quiz_engine import build_document
from tests.test_features import (ALICE_MAT, BETTY_MAT, answer, app, as_, flags_file, fstore,  # noqa: F401
                                 new_quiz, wrong_choice)


def miss_all(app, c, qid):
    """整份答錯，回傳答錯的頁（弱點地圖最多列 3 頁）。"""
    pages = set()
    for i, q in enumerate(fstore(app).quizzes[qid].questions):
        answer(c, qid, i, wrong_choice(app, qid, i))
        pages.add(q["page"])
    return pages


def weak_quiz_api(c, mid=BETTY_MAT, **extra):
    return c.api_post(f"/api/materials/{mid}/quiz", json={"focus": "weak", **extra})


def test_no_wrong_answers_yet_is_refused(app, as_):
    betty = as_("betty")
    r = weak_quiz_api(betty)
    assert r.status_code == 409 and r.get_json()["error"] == "no_weak_pages"
    r = betty.post(f"/materials/{BETTY_MAT}/quiz", data={"focus": "weak", "n": "5"}, follow_redirects=True)
    assert "你還沒有答錯過的頁" in r.get_data(as_text=True)
    assert not fstore(app).quizzes                      # 沒有多出一份空的測驗


def test_weak_quiz_only_uses_weak_pages(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    wrong_pages = miss_all(app, betty, qid)
    r = weak_quiz_api(betty, n=5)
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    focus = body["focus_pages"]
    assert focus and focus == sorted(focus) and set(focus) <= wrong_pages and len(focus) <= 3
    weak = fstore(app).quizzes[body["id"]]
    assert weak.focus_pages == focus and weak.questions
    assert all(q["page"] in focus for q in weak.questions)


def test_normal_quiz_has_no_focus(app, as_):
    betty = as_("betty")
    body = new_quiz(betty, BETTY_MAT)
    assert body["focus_pages"] == [] and fstore(app).quizzes[body["id"]].focus_pages == []


def test_weak_map_offers_the_button_and_quiz_is_labelled(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    miss_all(app, betty, qid)
    html = betty.get(f"/materials/{BETTY_MAT}").get_data(as_text=True)
    assert 'name="focus" value="weak"' in html and "只考這" in html

    r = betty.post(f"/materials/{BETTY_MAT}/quiz", data={"focus": "weak", "n": "3"})
    assert r.status_code == 302 and "/quizzes/" in r.headers["Location"]
    weak = max(fstore(app).quizzes.values(), key=lambda q: q.id)
    assert weak.focus_pages
    quiz_html = betty.get(r.headers["Location"]).get_data(as_text=True)
    assert f"弱點練習：第 {'、'.join(map(str, weak.focus_pages))} 頁" in quiz_html
    assert "弱點練習" in betty.get(f"/materials/{BETTY_MAT}").get_data(as_text=True)   # 出題紀錄也標出來


def test_weak_pages_are_per_user_and_per_material(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    miss_all(app, betty, qid)
    assert weak_quiz_api(as_("alice"), ALICE_MAT).status_code == 409    # 別人答錯不算到 alice 頭上
    assert weak_quiz_api(as_("alice"), BETTY_MAT).status_code in (403, 404)   # 也不能拿別人的講義出題


def test_document_skips_blank_pages_but_keeps_page_numbers():
    doc = build_document(["", "第二頁內容", "   ", "第四頁內容"])
    assert "[第 1 頁]" not in doc and "[第 3 頁]" not in doc
    assert "[第 2 頁]" in doc and "[第 4 頁]" in doc
