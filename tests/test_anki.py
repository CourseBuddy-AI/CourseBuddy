"""匯出到 Anki：錯題本和講義題目匯成 Anki 純文字匯入檔。"""
from tests.test_features import (ALICE_MAT, BETTY_MAT, answer, answer_of, app, as_, both_on,  # noqa: F401
                                 flags_file, fstore, new_quiz, wrong_choice)


def rows(text):
    lines = text.splitlines()
    assert lines[:3] == ["#separator:tab", "#html:true", "#tags column:3"]
    out = [ln.split("\t") for ln in lines[3:]]
    assert all(len(r) == 3 for r in out)
    return out


def test_wrong_export_has_only_wrong_items(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    answer(betty, qid, 1, answer_of(app, qid, 1))
    r = betty.get("/wrong/anki.txt")
    assert r.status_code == 200 and r.mimetype == "text/plain"
    assert "attachment" in r.headers["Content-Disposition"] and r.headers["X-Content-Type-Options"] == "nosniff"
    out = rows(r.get_data(as_text=True))
    q0 = fstore(app).quizzes[qid].questions[0]
    assert len(out) == 1 and out[0][1].startswith("答案：")
    assert q0["answer"] in out[0][1] and "A. " in out[0][0] and "<br>" in out[0][0]
    assert out[0][2].startswith("CourseBuddy::") and " " in out[0][2]     # 講義標籤＋錯題標籤


def test_explanation_only_for_ai_quiz_on(app, as_, flags_file):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    off = rows(betty.get("/wrong/anki.txt").get_data(as_text=True))
    assert "出處" not in off[0][1]                       # OFF 組看不到解析，匯出檔也不能有
    both_on(flags_file)
    on = rows(betty.get("/wrong/anki.txt").get_data(as_text=True))
    assert "出處" in on[0][1] and "第 " in on[0][1]


def test_material_export_dedupes_and_is_owner_only(app, as_):
    betty = as_("betty")
    a = new_quiz(betty, BETTY_MAT)["id"]
    new_quiz(betty, BETTY_MAT)
    out = rows(betty.get(f"/materials/{BETTY_MAT}/anki.txt").get_data(as_text=True))
    assert len(out) == len({r[0] for r in out}) >= len(fstore(app).quizzes[a].questions)
    assert as_("alice").get(f"/materials/{BETTY_MAT}/anki.txt").status_code == 403
    assert as_("alice").get("/materials/999/anki.txt").status_code == 404


def test_filter_by_material(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    assert rows(betty.get(f"/wrong/anki.txt?m={BETTY_MAT}").get_data(as_text=True))
    assert rows(betty.get(f"/wrong/anki.txt?m={ALICE_MAT}").get_data(as_text=True)) == []


def test_fields_are_escaped(app, as_):
    from app.anki import card, render
    front, back = card({"question": "<script>x</script>\t題", "options": ["a\tb", "c", "d", "e"], "answer": "a\tb"},
                       None, False)
    text = render([(front, back, "t")])
    assert "<script>" not in text and "&lt;script&gt;" in text
    assert all(len(r) == 3 for r in rows(text))


def test_links_show_on_pages(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    answer(betty, qid, 0, wrong_choice(app, qid, 0))
    assert "/wrong/anki.txt" in betty.get("/wrong").get_data(as_text=True)
    assert f"/materials/{BETTY_MAT}/anki.txt" in betty.get(f"/materials/{BETTY_MAT}").get_data(as_text=True)


def test_requires_login(app):
    assert app.test_client().get("/wrong/anki.txt").status_code in (302, 401)
