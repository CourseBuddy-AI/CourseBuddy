"""貼 YouTube 連結出題：只接受 YouTube 網址、用示範字幕建立影片講義、每段可以跳到影片那一秒。"""
import pytest

from app.youtube import YouTubeError, seek_url, video_id, watch_url
from tests.test_features import answer, app, as_, both_on, flags_file, fstore, wrong_choice  # noqa: F401

VID = "dQw4w9WgXcQ"


@pytest.mark.parametrize("url", [
    f"https://www.youtube.com/watch?v={VID}",
    f"https://www.youtube.com/watch?feature=share&v={VID}&t=30s",
    f"youtube.com/watch?v={VID}",
    f"https://m.youtube.com/watch?v={VID}",
    f"https://youtu.be/{VID}?si=abc",
    f"https://www.youtube.com/shorts/{VID}",
    f"https://www.youtube.com/embed/{VID}",
    f"https://www.youtube.com/live/{VID}",
])
def test_video_id_accepts_youtube_urls(url):
    assert video_id(url) == VID


@pytest.mark.parametrize("url", [
    f"https://evil.com/watch?v={VID}",
    f"https://youtube.com.evil.com/watch?v={VID}",
    f"https://user@www.youtube.com/watch?v={VID}",
    f"https://www.youtube.com:8443/watch?v={VID}",
    f"javascript://www.youtube.com/watch?v={VID}",
    "https://www.youtube.com/watch?v=short",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ<script>",
    "https://www.youtube.com/channel/UC123",
    "http://127.0.0.1/watch?v=" + VID,
    "",
    "https://www.youtube.com/watch?v=" + VID + "x" * 300,
])
def test_video_id_rejects_everything_else(url):
    with pytest.raises(YouTubeError) as e:
        video_id(url)
    assert e.value.reason == "bad_url"


def test_watch_url_is_rebuilt_from_id():
    assert watch_url(VID) == f"https://www.youtube.com/watch?v={VID}"
    assert watch_url(VID, 125) == f"https://www.youtube.com/watch?v={VID}&t=125s"


def test_api_creates_demo_video_material(app, as_):
    alice = as_("alice")
    r = alice.api_post("/api/materials/youtube", json={"url": f"https://youtu.be/{VID}?si=tracking"})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["kind"] == "subtitle" and body["demo"] is True and body["pages"] >= 3
    assert body["source_url"] == f"https://www.youtube.com/watch?v={VID}"     # 追蹤參數不會被存下來
    m = app.extensions["store"].materials[body["id"]]
    assert m.title == f"YouTube 影片 {VID}" and m.owner_id == "alice"
    html = alice.get(f"/materials/{m.id}").get_data(as_text=True)
    assert "示範內容" in html and "在 YouTube 看影片" in html
    assert f"watch?v={VID}&amp;t={m.starts[1]}s" in html and "看這段" in html
    with app.test_request_context():
        assert seek_url(m, 2) == watch_url(VID, m.starts[1]) and seek_url(m, 99) is None


def test_form_bad_url_shows_friendly_error_and_refunds_quota(app, as_):
    alice = as_("alice")
    before = len(app.extensions["store"].materials)
    r = alice.post("/materials/youtube", data={"url": "https://vimeo.com/123"})
    assert r.status_code == 302
    html = alice.get("/").get_data(as_text=True)
    assert 'data-reason="bad_url"' in html and "這不是 YouTube 影片網址" in html
    assert len(app.extensions["store"].materials) == before
    with app.test_request_context():
        from app.upload import today
        assert app.extensions["upload_quota"].used("alice", today()) == 0


def test_form_success_redirects_to_material(app, as_):
    alice = as_("alice")
    r = alice.post("/materials/youtube", data={"url": f"https://www.youtube.com/watch?v={VID}", "title": "第 8 週錄影"})
    assert r.status_code == 302 and "/materials/" in r.headers["Location"]
    html = alice.get(r.headers["Location"]).get_data(as_text=True)
    assert "第 8 週錄影" in html and "示範字幕" in html


def test_dashboard_shows_link_form(app, as_):
    # 欄位改成「課程相關連結」（app/links.py）；YouTube 連結會從那裡轉給這個模組，/materials/youtube 也還在
    html = as_("alice").get("/").get_data(as_text=True)
    assert 'action="/materials/link"' in html and "課程相關連結" in html and "示範模式" in html


def test_unknown_provider_is_unavailable(app, as_):
    app.config["YOUTUBE_CAPTIONS_PROVIDER"] = "youtube_api"
    r = as_("alice").api_post("/api/materials/youtube", json={"url": f"https://youtu.be/{VID}"})
    assert r.status_code == 503 and r.get_json()["error"] == "captions_unavailable"


def test_requires_login_and_csrf(app, as_):
    c = app.test_client()
    assert c.post("/api/materials/youtube", json={"url": f"https://youtu.be/{VID}"}).status_code in (400, 401, 403)
    alice = as_("alice")                                 # 登入了但沒帶 CSRF token
    assert alice.c.post("/api/materials/youtube", json={"url": f"https://youtu.be/{VID}"}).status_code == 400
    assert not app.extensions["store"].materials_of("alice") or all(
        m.source_url is None for m in app.extensions["store"].materials_of("alice"))


def test_quiz_from_youtube_points_to_video_time(app, as_, flags_file):
    both_on(flags_file)
    betty = as_("betty")
    mid = betty.api_post("/api/materials/youtube", json={"url": f"https://youtu.be/{VID}"}).get_json()["id"]
    r = betty.api_post(f"/api/materials/{mid}/quiz")
    assert r.status_code == 201, r.get_data(as_text=True)
    qid = r.get_json()["id"]
    r = answer(betty, qid, 0, wrong_choice(app, qid, 0))
    html = (betty.get(r.headers["Location"]) if r.status_code == 302 else r).get_data(as_text=True)
    assert "出自影片" in html
