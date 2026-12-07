"""#34 前端畫面的測試（Designer：張）：AI 解析回饋、登入頁、實驗結果頁、空白／錯誤狀態。
fixture 和 helper 沿用 test_features.py（每個測試自己一份 flags.json，LLM 關掉）。
"""
from __future__ import annotations

import pytest

from app import create_app
from tests.test_features import (BETTY_MAT, DAY0, answer, both_on, flags_file, new_quiz,  # noqa: F401
                                 summary, wrong_choice)
from tests.conftest import As


@pytest.fixture
def app(flags_file):  # noqa: F811
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "FLAGS_FILE": str(flags_file), "FEATURES_TODAY": DAY0,
                       "LLM_API_KEY": "", "LLM_MODEL": ""})


@pytest.fixture
def as_(app):
    return lambda uid: As(app.test_client(), uid)


def wrong_answer_page(app, c):
    qid = new_quiz(c, BETTY_MAT)["id"]
    html = answer(c, qid, 0, wrong_choice(app, qid, 0)).get_data(as_text=True)
    return qid, html


def events(app, variant="on"):
    return summary(app)["ai_quiz"][variant]["events"]


# ---------------- AI 解析回饋 ----------------
def test_feedback_buttons_only_when_ai_quiz_on(app, flags_file, as_):
    betty = as_("betty")
    _, off_html = wrong_answer_page(app, betty)
    assert "data-feedback" not in off_html and "有幫助" not in off_html

    both_on(flags_file)
    _, on_html = wrong_answer_page(app, betty)
    assert "data-feedback" in on_html
    assert "👍" in on_html and "👎" in on_html and "回報解析錯誤" in on_html


def test_feedback_api_is_blocked_when_flag_off(app, as_):
    betty = as_("betty")
    qid, _ = wrong_answer_page(app, betty)
    r = betty.api_post(f"/api/quizzes/{qid}/q/0/feedback", json={"kind": "up"})
    assert r.status_code == 403     # 藏按鈕不算存取控制，API 也要擋


def test_vote_records_once_and_cannot_repeat(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid, _ = wrong_answer_page(app, betty)
    url = f"/api/quizzes/{qid}/q/0/feedback"

    first = betty.api_post(url, json={"kind": "up"}).get_json()
    assert first == {"ok": True, "recorded": True, "vote": "up", "reported": False}
    again = betty.api_post(url, json={"kind": "down"}).get_json()   # 改按 👎 也不行
    assert again["recorded"] is False and again["vote"] == "up"

    ev = events(app)
    assert ev["ai_feedback_up"] == 1 and ev["ai_feedback_down"] == 0


def test_report_counts_for_h2_guardrail_and_can_go_with_vote(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid, _ = wrong_answer_page(app, betty)
    url = f"/api/quizzes/{qid}/q/0/feedback"
    betty.api_post(url, json={"kind": "down"})
    r = betty.api_post(url, json={"kind": "report"}).get_json()
    assert r["recorded"] is True and r["vote"] == "down" and r["reported"] is True
    assert betty.api_post(url, json={"kind": "report"}).get_json()["recorded"] is False

    ev = events(app)
    assert ev["ai_report_error"] == 1
    assert ev["explanation_reported"] == 1      # H2 護欄的回報率讀這個
    assert ev["ai_feedback_down"] == 1


def test_form_fallback_flashes_and_page_shows_done_state(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid, _ = wrong_answer_page(app, betty)
    r = betty.post(f"/quizzes/{qid}/q/0/feedback", data={"kind": "up"})
    assert r.status_code == 302
    assert "已收到回饋" in betty.get(r.headers["Location"]).get_data(as_text=True)

    # 同一題再答錯一次：按鈕不再出現，改顯示已收到
    html = answer(betty, qid, 0, wrong_choice(app, qid, 0)).get_data(as_text=True)
    assert "已收到回饋：👍 有幫助" in html
    assert 'value="up"' not in html and 'value="down"' not in html
    assert "回報解析錯誤" in html          # 回報是另外一個，還能送


@pytest.mark.parametrize("body,code", [({"kind": "love"}, 400), ({}, 400)])
def test_feedback_rejects_unknown_kind(app, flags_file, as_, body, code):
    both_on(flags_file)
    betty = as_("betty")
    qid, _ = wrong_answer_page(app, betty)
    assert betty.api_post(f"/api/quizzes/{qid}/q/0/feedback", json=body).status_code == code


def test_feedback_needs_answer_first(app, flags_file, as_):
    both_on(flags_file)
    betty = as_("betty")
    qid = new_quiz(betty, BETTY_MAT)["id"]
    assert betty.api_post(f"/api/quizzes/{qid}/q/1/feedback", json={"kind": "up"}).status_code == 409


def test_cannot_give_feedback_on_someone_elses_quiz(app, flags_file, as_):
    both_on(flags_file)
    qid, _ = wrong_answer_page(app, as_("betty"))
    ben = as_("ben")
    assert ben.api_post(f"/api/quizzes/{qid}/q/0/feedback", json={"kind": "up"}).status_code in (403, 404)


# ---------------- 登入頁 ----------------
def google_app(domain="gapps.ntust.edu.tw", env="development", client_id="cid.apps.googleusercontent.com"):
    return create_app({"TESTING": True, "SECRET_KEY": "x", "APP_ENV": env,
                       "GOOGLE_CLIENT_ID": client_id, "GOOGLE_CLIENT_SECRET": "s",
                       "ALLOWED_EMAIL_DOMAIN": domain})


def test_login_page_has_branded_google_button_and_domain_note():
    html = google_app().test_client().get("/login").get_data(as_text=True)
    assert 'class="gsi-btn"' in html and 'href="/login/google"' in html
    assert "使用 Google 帳戶登入" in html
    assert "@gapps.ntust.edu.tw" in html
    assert "開發模式" in html and "或" in html


def test_login_page_without_domain_limit_has_no_note():
    html = google_app(domain="*").test_client().get("/login").get_data(as_text=True)
    assert "只開放" not in html


def test_production_login_page_only_google():
    html = google_app(env="production").test_client().get("/login").get_data(as_text=True)
    assert "使用 Google 帳戶登入" in html and "開發模式" not in html


def test_login_error_page_points_back_to_login():
    c = google_app().test_client()
    html = c.get("/auth/callback?state=bad&code=x").get_data(as_text=True)
    assert "回登入頁" in html and "使用 Google 帳戶登入" in html
    assert "Google 登入沒有完成" in html and "請先登入" not in html


# ---------------- 實驗結果頁 ----------------
def test_experiment_page_admin_only(app, as_):
    assert as_("betty").get("/admin/experiment").status_code == 403
    assert app.test_client().get("/admin/experiment").status_code in (302, 401)


def test_experiment_page_shows_both_hypotheses_and_insufficient_sample(app, as_):
    html = as_("admin").get("/admin/experiment").get_data(as_text=True)
    assert "H1" in html and "H2" in html
    assert html.count('data-verdict="insufficient_data"') == 2      # 剛啟動沒有資料
    assert "樣本不足" in html and "還差" in html
    assert "report.json" in html


@pytest.mark.parametrize("days,code", [("3", 200), ("7", 200), ("5", 400)])
def test_experiment_page_days(app, as_, days, code):
    r = as_("admin").get(f"/admin/experiment?days={days}")
    assert r.status_code == code
    if code == 200:
        assert f"{days} 天內回來重做錯題的人" in r.get_data(as_text=True)


def test_experiment_page_colors_follow_verdict(app, monkeypatch, as_):
    from app import analysis
    fake = analysis.evaluate(
        {"h1_spaced_reminder": {"on": {"users_with_wrong": 10, "rate": 0.6},
                                "off": {"users_with_wrong": 10, "rate": 0.4}},
         "h2_ai_quiz": {"on": {"retried_after_wrong": 10, "rate": 0.5},
                        "off": {"retried_after_wrong": 10, "rate": 0.5}}},
        {"spaced_reminder": {"on": {"unique_users": {"reminder_disabled": 0}, "error_rate": 0.0},
                             "off": {"error_rate": None}},
         "ai_quiz": {"on": {"latency_ms_p95": 1200, "events": {"explanation_reported": 0, "explanation_shown": 10}}}},
        0.01, {}, h1_days=7)
    monkeypatch.setattr(analysis, "report", lambda h1_days=7: fake)
    html = as_("admin").get("/admin/experiment").get_data(as_text=True)
    assert 'data-verdict="supported"' in html and "假設成立" in html
    assert 'data-verdict="not_supported"' in html and "假設不成立" in html
    assert "1200 ms" in html and "$0.0100" in html


def test_admin_nav_links(app, as_):
    html = as_("admin").get("/").get_data(as_text=True)
    assert 'href="/admin/experiment"' in html and 'href="/admin/flags"' in html
    assert 'href="/admin/experiment"' not in as_("alice").get("/").get_data(as_text=True)


# ---------------- 空白、載入、錯誤狀態 ----------------
def test_empty_states(app, as_):
    admin = as_("admin")                # admin 沒有講義、也沒有錯題
    assert "還沒有講義" in admin.get("/").get_data(as_text=True)
    wrong = admin.get("/wrong").get_data(as_text=True)
    assert "目前沒有錯題" in wrong and "去我的講義出題" in wrong


def test_loading_state_hooks(app, flags_file, as_):
    betty = as_("betty")
    assert 'data-busy="正在出題' in betty.get(f"/materials/{BETTY_MAT}").get_data(as_text=True)
    qid = new_quiz(betty, BETTY_MAT)["id"]
    assert 'data-busy="批改中…"' in betty.get(f"/quizzes/{qid}").get_data(as_text=True)
    both_on(flags_file)
    assert "答錯會附上 AI 解析" in betty.get(f"/quizzes/{qid}").get_data(as_text=True)
    assert "busy.js" in betty.get("/").get_data(as_text=True)


def test_quiz_quota_shows_error_flash(app, as_):
    app.config["QUIZ_DAILY_LIMIT"] = 0
    betty = as_("betty")
    r = betty.post(f"/materials/{BETTY_MAT}/quiz")
    html = betty.get(r.headers["Location"]).get_data(as_text=True)
    assert 'class="flash flash-error" role="alert"' in html and "明天就能再出題" in html


@pytest.mark.parametrize("url,code", [("/materials/2", 403), ("/materials/999", 404)])
def test_error_pages(app, as_, url, code):
    r = as_("alice").get(url)
    html = r.get_data(as_text=True)
    assert r.status_code == code and f"err-{code}" in html and "回到我的講義" in html


def test_wrong_domain_page_has_login_title_and_switch_account_tip(monkeypatch):
    from tests.test_google_oidc import CLIENT_ID, FakeGoogle, callback
    gapp = google_app(domain="mail.ntust.edu.tw", client_id=CLIENT_ID)
    g = FakeGoogle(gapp, monkeypatch)
    g.claims = {"email": "someone@gmail.com"}
    c = gapp.test_client()
    html = callback(c, g.start(c)).get_data(as_text=True)
    assert "這個帳號不能登入" in html and "使用其他帳戶" in html and "回登入頁" in html
