"""錯題本題卡版：你選的 vs 正確答案、flag 分組、篩選、測驗模式。"""
from tests.test_features import (BETTY_MAT, answer, app, as_, both_on, flags_file, fstore,  # noqa: F401
                                 go_to, make_wrong, new_quiz, wrong_choice)


def html(c, url="/wrong"):
    r = c.get(url)
    assert r.status_code == 200
    return r.get_data(as_text=True)


def test_card_shows_my_choice_and_right_answer(app, as_):
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    q = fstore(app).quizzes[qid].questions[0]
    wrong = wrong_choice(app, qid, 0)
    answer(betty, qid, 0, wrong)
    page = html(betty)
    assert q["question"] in page
    assert "你選的" in page and "正確答案" in page
    assert wrong in page.split("你選的")[0].rsplit("wb-opt", 1)[1]   # 「你選的」標在你選的那個選項上
    assert "神經網路與反向傳播" in page           # 依講義分組


def test_ai_explanation_only_for_ai_quiz_on(app, flags_file, as_, monkeypatch):
    betty = as_("betty")
    make_wrong(app, betty)
    assert "AI 解析" not in html(betty)           # 兩個 flag 預設關
    both_on(flags_file)
    from app import metrics
    seen = []
    real = metrics.record
    monkeypatch.setattr(metrics, "record", lambda name, *a, **k: (seen.append(name), real(name, *a, **k))[1])
    page = html(betty)
    assert "AI 解析" in page and "出自講義第" in page
    # 錯題本不呼叫 explanation_for()，不會灌 H2 的 explanation_shown
    assert "explanation_shown" not in seen


def test_due_filter_and_stages_only_for_spaced_reminder_on(app, flags_file, as_):
    betty = as_("betty")
    make_wrong(app, betty)
    page = html(betty)
    assert "該複習" not in page and "第 1 天" not in page    # OFF 組看不到複習排程
    both_on(flags_file)
    assert "第 1 天" in html(betty)
    go_to(app, app.config["FEATURES_TODAY"].__class__.fromordinal(app.config["FEATURES_TODAY"].toordinal() + 1))
    page = html(betty, "/wrong?f=due")
    assert "該複習了" in page and "第 1 次複習：重做這題" in page


def test_quiz_mode_hides_answers_until_reveal(app, as_):
    betty = as_("betty")
    make_wrong(app, betty)
    page = html(betty, "/wrong?hide=1")
    head, _, revealed = page.partition("<details")
    assert "你選的" not in head and "正確答案" not in head.split("wb-card", 1)[1]
    assert "看答案" in page and "你選的" in revealed


def test_material_filter_and_bad_param(app, as_):
    betty = as_("betty")
    make_wrong(app, betty)
    assert "這個篩選沒有錯題" in html(betty, "/wrong?m=999")
    assert "神經網路" in html(betty, "/wrong?m=abc")       # 不是數字就當沒篩選


def test_only_my_own_wrong_items(app, as_):
    betty, alice = as_("betty"), as_("alice")
    make_wrong(app, betty)
    assert "目前沒有錯題" in html(alice)
