"""上傳頁、測驗頁、錯誤頁的畫面文字（Designer：張，A11 #21）。

重點不是排版，是「使用者看到的是不是好懂的中文、會不會重複出現、錯誤代碼有沒有漏對照」。
"""
import re
from pathlib import Path

import pytest

from app import create_app
from tests.conftest import As
from tests.test_upload import GOOD, upload

UPLOAD_PY = Path(__file__).resolve().parents[1] / "app" / "upload.py"


@pytest.fixture
def app():
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "UPLOAD_DAILY_LIMIT": 1})


def login(app, uid):
    return As(app.test_client(), uid)


def error_texts(app):
    """把 _errors.html 當成模組載入，拿到 UPLOAD_ERRORS / HTTP_ERRORS 兩張對照表。"""
    with app.test_request_context():
        mod = app.jinja_env.get_template("_errors.html").make_module({"config": app.config})
        return mod.UPLOAD_ERRORS, mod.HTTP_ERRORS


# ---------------- 錯誤代碼對照表 ----------------
def test_every_upload_error_code_has_friendly_text(app):
    """upload.py 新增錯誤代碼時，這裡會提醒要補中文說明。"""
    codes = set(re.findall(r'UploadError\(\d+,\s*"([a-z_]+)"', UPLOAD_PY.read_text(encoding="utf-8")))
    codes.add("too_large")                                   # 整個請求太大時由 _request_too_large 處理
    upload_errors, _ = error_texts(app)
    assert codes and codes <= set(upload_errors), f"缺少對照：{sorted(codes - set(upload_errors))}"
    for code, e in upload_errors.items():
        assert e["title"] and e["hint"] and e["title"] != e["hint"], code


def test_limits_in_text_follow_config(app):
    upload_errors, http_errors = error_texts(app)
    assert upload_errors["too_large"]["title"] == "檔案超過 10 MB"
    assert upload_errors["too_many_pages"]["title"] == "頁數超過 50 頁"
    assert "每天 1 次" in upload_errors["daily_limit"]["hint"]      # fixture 把上限設成 1
    assert 413 not in http_errors                                  # 413 走上傳卡片的 flash，不會到錯誤頁
    assert "上傳" in http_errors[429]["hint"] and "出題" in http_errors[429]["hint"]   # 429 上傳、出題都會用到


# ---------------- 上傳失敗：訊息在上傳卡片裡，只出現一次 ----------------
def test_bad_extension_shows_friendly_box_once(app):
    alice = login(app, "alice")
    r = upload(alice, b"not a pdf", filename="slides.pptx", url="/materials/upload")
    assert r.status_code == 302
    html = alice.get("/").get_data(as_text=True)
    assert 'data-reason="bad_extension"' in html
    assert "只能上傳 PDF 或字幕檔" in html and "另存新檔" in html
    assert html.count("只接受 .pdf 講義") == 1                     # upload.py 的原始訊息只出現在卡片裡
    assert 'class="flash"' not in html                           # 頁面頂端的黃色提示不重複顯示


def test_daily_limit_shows_title_detail_and_next_step(app):
    alice = login(app, "alice")
    assert upload(alice, GOOD, url="/materials/upload").status_code == 302
    upload(alice, GOOD, url="/materials/upload")
    html = alice.get("/").get_data(as_text=True)
    assert 'data-reason="daily_limit"' in html
    assert "今天上傳次數已用完" in html                         # 標題
    assert "今天的上傳次數已達上限（1 次）" in html              # 林的原始訊息（有數字）
    assert "已經上傳的講義還是可以出題" in html                  # 下一步


def test_successful_upload_still_uses_top_flash(app):
    alice = login(app, "alice")
    r = upload(alice, GOOD, url="/materials/upload")
    html = alice.get(r.headers["Location"]).get_data(as_text=True)
    assert 'class="flash flash-' in html and "已上傳" in html and "upload-error" not in html


def test_message_is_consumed_after_one_view(app):
    alice = login(app, "alice")
    upload(alice, b"not a pdf", filename="a.txt", url="/materials/upload")
    assert "只能上傳 PDF" in alice.get("/").get_data(as_text=True)
    assert "只能上傳 PDF" not in alice.get("/").get_data(as_text=True)   # 重新整理後就消失


def test_upload_form_lists_limits(app):
    html = login(app, "alice").get("/").get_data(as_text=True)
    for text in ("最大 10 MB", "最多 50 頁", "每天 1 次", "要有文字層"):
        assert text in html
    assert 'data-max-bytes="10485760"' in html and "upload.js" in html


# ---------------- 錯誤頁 ----------------
@pytest.mark.parametrize("uid,url,code,title", [
    ("alice", "/admin/flags", 403, "你沒有權限看這個頁面"),
    ("alice", "/no-such-page", 404, "找不到這個頁面"),
])
def test_error_page_is_plain_chinese(app, uid, url, code, title):
    r = login(app, uid).get(url)
    html = r.get_data(as_text=True)
    assert r.status_code == code
    assert f"<h1>{title}</h1>" in html and f"錯誤代碼 {code}" in html
    assert "回到我的講義" in html


def test_error_page_for_logged_out_user_offers_login(app):
    r = app.test_client().get("/no-such-page")
    html = r.get_data(as_text=True)
    assert r.status_code == 404 and "找不到這個頁面" in html and "/login" in html


def test_api_errors_stay_json(app):
    r = app.test_client().get("/api/flags")
    assert r.status_code == 401 and r.is_json


# ---------------- 測驗頁 ----------------
def test_quiz_options_are_lettered_and_form_fields_unchanged(app):
    alice = login(app, "alice")
    r = alice.post("/materials/1/quiz")
    html = alice.get(r.headers["Location"]).get_data(as_text=True)
    assert 'id="q-0"' in html and 'name="choice"' in html and "required" in html
    assert '<span class="opt-key" aria-hidden="true">A</span>' in html
    assert '<span class="opt-key" aria-hidden="true">D</span>' in html
    assert "第 1 題" in html and "練習題" in html


# ---------------- 403／404 要跟 ABAC 的設計一致（Juinn review #29） ----------------
def test_other_users_material_is_403_and_says_not_yours(app):
    """get_material_or_abort：不是自己的講義 → 403。說明要講「不屬於你」，不能讓人以為找管理員就能看。"""
    r = login(app, "bob").get("/materials/1")                    # 講義 1 是 alice 的
    html = r.get_data(as_text=True)
    assert r.status_code == 403
    assert "這份講義或作答紀錄不屬於你" in html and "管理員也看不到" in html


def test_missing_material_is_404_and_does_not_say_not_yours(app):
    r = login(app, "alice").get("/materials/999")
    html = r.get_data(as_text=True)
    assert r.status_code == 404
    assert "這份講義已經刪除" in html and "不是你的" not in html and "不屬於你" not in html
