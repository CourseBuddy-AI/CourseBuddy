"""複習排程：第 1、3、7 天之後的加強複習，答對拉長間隔、答錯縮短並降低 ease。"""
from datetime import timedelta

from app.features import EASE_MIN, MASTERED_DAYS, WrongItem, next_interval, schedule_extra
from tests.test_features import (DAY0, answer, answer_of, app, as_, both_on, flags_file,  # noqa: F401
                                 fstore, go_to, make_wrong, summary, wrong_choice)


def review(app, c, qid, day, correct=True):
    go_to(app, day)
    choice = answer_of(app, qid, 0) if correct else wrong_choice(app, qid, 0)
    return answer(c, qid, 0, choice).get_data(as_text=True)


def finish_fixed(app, c, qid):
    for d in (1, 3, 7):
        review(app, c, qid, DAY0 + timedelta(days=d))


def test_intervals_grow_until_mastered(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid = make_wrong(app, betty)
    item = fstore(app).wrong[("betty", qid, 0)]
    finish_fixed(app, betty, qid)
    # 第 7 天 → 4 × 2.5 = 10 天後；再 × 2.5 = 25 天後；再來是 62 天 > 60，算熟了
    assert item.next_due() == DAY0 + timedelta(days=17) and item.gap() == 10
    html = review(app, betty, qid, DAY0 + timedelta(days=17))
    assert item.next_due() == DAY0 + timedelta(days=42) and item.gap() == 25
    assert "下次複習：1/4" in html                       # 2026/11/23 + 42 天
    html = review(app, betty, qid, DAY0 + timedelta(days=42))
    assert item.done and "這題已經熟了" in html
    assert betty.get("/api/wrong").get_json() == []


def test_extra_reviews_do_not_count_for_h1(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid = make_wrong(app, betty)
    finish_fixed(app, betty, qid)
    review(app, betty, qid, DAY0 + timedelta(days=17))
    assert summary(app)["spaced_reminder"]["on"]["events"]["review_completed"] == 3


def test_wrong_again_restarts_and_lowers_ease(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid = make_wrong(app, betty)
    finish_fixed(app, betty, qid)
    day = DAY0 + timedelta(days=17)
    review(app, betty, qid, day, correct=False)
    item = fstore(app).wrong[("betty", qid, 0)]
    assert item.due == [day + timedelta(days=d) for d in (1, 3, 7)]     # 答錯：從第 1 天重來
    assert item.lapses == 1 and abs(item.ease - 2.2) < 1e-9
    for d in (1, 3, 7):
        review(app, betty, qid, day + timedelta(days=d))
    assert item.gap() == 9                                             # 4 × 2.2 ≈ 9，比 10 天短


def test_ease_has_a_floor():
    item = WrongItem("u", 1, 0, DAY0, [DAY0 + timedelta(days=d) for d in (1, 3, 7)], ease=EASE_MIN)
    assert next_interval(item) == 5                                    # 4 × 1.3
    item.stage = 3
    assert schedule_extra(item, DAY0 + timedelta(days=7)) and item.due[-1] == DAY0 + timedelta(days=12)


def test_mastered_when_next_gap_too_long():
    item = WrongItem("u", 1, 0, DAY0, [DAY0, DAY0 + timedelta(days=30)], stage=2)
    assert next_interval(item) > MASTERED_DAYS
    assert not schedule_extra(item, DAY0) and len(item.due) == 2


def test_early_correct_answer_does_not_advance(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid = make_wrong(app, betty)
    finish_fixed(app, betty, qid)
    item = fstore(app).wrong[("betty", qid, 0)]
    review(app, betty, qid, DAY0 + timedelta(days=10))                 # 還沒到第 17 天
    assert item.stage == 3 and item.next_due() == DAY0 + timedelta(days=17)


def test_wrong_book_and_reminder_show_extra_stage(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid = make_wrong(app, betty)
    finish_fixed(app, betty, qid)
    html = betty.get("/wrong").get_data(as_text=True)
    assert "加強 1" in html and "（間隔 10 天）" in html
    go_to(app, DAY0 + timedelta(days=17))
    html = betty.get("/wrong").get_data(as_text=True)
    assert "加強複習：重做這題" in html
    d = betty.get("/api/wrong").get_json()[0]
    assert d["extra"] is True and d["stage"] == 3 and d["gap_days"] == 10


def test_off_group_unchanged(app, flags_file, as_):
    betty = as_("betty")                                               # 兩個 flag 都關
    qid = make_wrong(app, betty)
    item = fstore(app).wrong[("betty", qid, 0)]
    for d in (1, 3, 7):
        html = review(app, betty, qid, DAY0 + timedelta(days=d))
        assert "下次複習" not in html and "這題已經熟了" not in html
    assert item.done and len(item.due) == 3                             # OFF：不排加強複習
    assert betty.get("/api/wrong").get_json() == []
