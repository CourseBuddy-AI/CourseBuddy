"""上傳上課影片／錄音轉逐字稿出題：檔頭檢查、示範逐字稿、Whisper API（用假的回應，不花錢）。"""
import io

import pytest
import requests

from app.transcribe import looks_like_media
from tests.test_features import answer, app, as_, both_on, flags_file, wrong_choice  # noqa: F401

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
MP3 = b"ID3\x04\x00" + b"\x00" * 64
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64


def send(user, data, filename, url="/api/materials/media", **form):
    payload = {"file": (io.BytesIO(data), filename), **form}
    if url.startswith("/api/"):
        return user.api_post(url, data=payload, content_type="multipart/form-data")
    return user.post(url, data=payload, content_type="multipart/form-data")


@pytest.mark.parametrize("ext,data,ok", [
    (".mp4", MP4, True), (".mov", MP4, True), (".m4a", MP4, True), (".mp3", MP3, True),
    (".mp3", b"\xff\xfb\x90\x00" + b"\x00" * 8, True), (".wav", WAV, True), (".webm", WEBM, True),
    (".mp4", b"%PDF-1.4 not a video", False), (".wav", MP3, False), (".webm", MP4, False), (".mkv", WEBM, False),
])
def test_magic_bytes(ext, data, ok):
    assert looks_like_media(ext, data) is ok


def test_demo_transcript_becomes_video_material(app, as_):
    alice = as_("alice")
    r = send(alice, MP4, "資料庫第12週.mp4")
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["kind"] == "subtitle" and body["demo"] is True and body["pages"] >= 3
    m = app.extensions["store"].materials[body["id"]]
    assert m.title == "資料庫第12週" and m.starts[0] == 0
    html = alice.get(f"/materials/{m.id}").get_data(as_text=True)
    assert "示範內容" in html and "影片 02:00" in html


@pytest.mark.parametrize("data,name,reason,status", [
    (MP4, "lecture.avi", "bad_media", 415),
    (b"%PDF-1.4 hello", "lecture.mp4", "bad_media", 415),
    (b"", "lecture.mp4", "empty", 400),
])
def test_bad_media_rejected_and_quota_refunded(app, as_, data, name, reason, status):
    alice = as_("alice")
    r = send(alice, data, name)
    assert r.status_code == status and r.get_json()["error"] == reason
    with app.test_request_context():
        from app.upload import today
        assert app.extensions["upload_quota"].used("alice", today()) == 0


def test_media_limit_is_separate_from_pdf_limit(app, as_):
    app.config["UPLOAD_MAX_BYTES"] = 1024             # PDF 上限很小，影音還是可以比它大
    app.config["MAX_CONTENT_LENGTH"] = 1024 + 64 * 1024
    big = MP4 + b"\x00" * (200 * 1024)
    assert send(as_("alice"), big, "big.mp4").status_code == 201
    app.config["MEDIA_MAX_BYTES"] = 100 * 1024
    r = send(as_("alice"), big, "big.mp4")
    assert r.status_code == 413 and r.get_json()["error"] in ("media_too_large", "too_large")


def test_form_errors_use_friendly_box(app, as_):
    alice = as_("alice")
    assert send(alice, MP4, "x.avi", url="/materials/media").status_code == 302
    html = alice.get("/").get_data(as_text=True)
    assert 'data-reason="bad_media"' in html and "這不是影片或錄音檔" in html
    assert 'action="/materials/media"' in html and "示範模式" in html


class FakeResp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def json(self):
        return self.body


def test_whisper_provider_uses_segments(app, as_, monkeypatch):
    app.config.update(TRANSCRIBE_PROVIDER="openai", TRANSCRIBE_API_KEY="test-key", TRANSCRIBE_BASE_URL="https://stt.example/v1")
    seen = {}

    def fake_post(url, **kw):
        seen.update(url=url, **kw)
        return FakeResp({"text": "…", "segments": [
            {"start": 0.0, "text": " 主鍵是唯一識別每一列的欄位。"},
            {"start": 130.5, "text": " 外鍵參照另一張表的主鍵。"}]})
    monkeypatch.setattr(requests, "post", fake_post)
    r = send(as_("alice"), MP3, "week5.mp3")
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["demo"] is False and body["pages"] == 2
    assert seen["url"] == "https://stt.example/v1/audio/transcriptions"
    assert seen["headers"]["Authorization"] == "Bearer test-key" and seen["timeout"] == 120
    assert seen["data"]["response_format"] == "verbose_json"
    m = app.extensions["store"].materials[body["id"]]
    assert m.starts == [0, 120] and "主鍵" in m.pages[0]


def test_whisper_failure_is_503_and_refunded(app, as_, monkeypatch):
    app.config.update(TRANSCRIBE_PROVIDER="openai", TRANSCRIBE_API_KEY="test-key")

    def boom(*a, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(requests, "post", boom)
    alice = as_("alice")
    r = send(alice, WAV, "a.wav")
    assert r.status_code == 503 and r.get_json()["error"] == "transcribe_failed"
    with app.test_request_context():
        from app.upload import today
        assert app.extensions["upload_quota"].used("alice", today()) == 0


def test_whisper_without_key_never_calls_api(app, as_, monkeypatch):
    app.config.update(TRANSCRIBE_PROVIDER="openai", TRANSCRIBE_API_KEY="")
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("不該呼叫付費 API"))
    r = send(as_("alice"), WAV, "a.wav")
    assert r.status_code == 503 and r.get_json()["error"] == "transcribe_failed"


def test_quiz_from_recording_points_to_video_time(app, as_, flags_file):
    both_on(flags_file)
    betty = as_("betty")
    mid = send(betty, MP4, "lecture.mp4").get_json()["id"]
    r = betty.api_post(f"/api/materials/{mid}/quiz")
    assert r.status_code == 201, r.get_data(as_text=True)
    qid = r.get_json()["id"]
    r = answer(betty, qid, 0, wrong_choice(app, qid, 0))
    html = (betty.get(r.headers["Location"]) if r.status_code == 302 else r).get_data(as_text=True)
    assert "出自影片" in html
