"""
上傳上課影片或錄音，轉成逐字稿再出題。由 app/__init__.py 的 OPTIONAL_MODULES 掛上（init_app）。

流程：檢查檔案（副檔名＋檔頭＋大小）→ 語音轉文字（得到每句的開始秒數）→ 沿用 app/subtitles.py 切段
→ 存成影片講義。影片和音檔本身都不落地，轉完就丟。

語音轉文字來源（TRANSCRIBE_PROVIDER）：
  - "demo"（預設）：不呼叫任何服務、不花錢，回傳一份固定的示範逐字稿，講義上標「示範內容」。
  - "openai"：OpenAI 相容的 /audio/transcriptions（Whisper），要設定 TRANSCRIBE_API_KEY 才會用。
    每上傳一次就呼叫一次、要付費，所以預設不開；開之前先確認預算。
    TRANSCRIBE_BASE_URL 沒設時沿用 LLM_BASE_URL，模型是 TRANSCRIBE_MODEL（預設 whisper-1）。

限制：
  - MEDIA_MAX_BYTES（預設 25 MB，和 Whisper API 的單檔上限一樣）；這個路由單獨放寬請求大小，PDF 上傳的上限不變
  - 只收 .mp4 .m4a .mov .mp3 .wav .webm，而且檔頭要對得上（副檔名可以亂改，檔頭才看得出是不是影音）
  - 和上傳共用每人每日次數，失敗退回
"""
from __future__ import annotations

import re

import requests
from flask import (Blueprint, current_app, flash, g, jsonify, redirect, request,
                   url_for)

from .auth import login_required
from .subtitles import segment
from .upload import FORM_OVERHEAD, UploadError, _quota, clean_filename, reserve_quota

bp = Blueprint("transcribe", __name__)

DEFAULTS = {
    "MEDIA_MAX_BYTES": 25 * 1024 * 1024,
    "TRANSCRIBE_PROVIDER": "demo",
    "TRANSCRIBE_MODEL": "whisper-1",
    "TRANSCRIBE_TIMEOUT": 120,
}
MEDIA_EXTS = (".mp4", ".m4a", ".mov", ".mp3", ".wav", ".webm")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def looks_like_media(ext: str, data: bytes) -> bool:
    """依副檔名檢查檔頭。"""
    if ext in (".mp4", ".m4a", ".mov"):
        return data[4:8] == b"ftyp"
    if ext == ".mp3":
        return data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0)
    if ext == ".wav":
        return data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext == ".webm":
        return data[:4] == b"\x1a\x45\xdf\xa3"
    return False


def read_media(file_storage) -> tuple[str, str, bytes]:
    if file_storage is None or not file_storage.filename:
        raise UploadError(400, "no_file", "請選擇要上傳的影片或錄音檔")
    filename = clean_filename(file_storage.filename)
    ext = next((e for e in MEDIA_EXTS if filename.lower().endswith(e)), None)
    if not ext:
        raise UploadError(415, "bad_media", "只接受 .mp4、.m4a、.mov、.mp3、.wav、.webm")
    limit = current_app.config["MEDIA_MAX_BYTES"]
    data = file_storage.stream.read(limit + 1)
    if len(data) > limit:
        raise UploadError(413, "media_too_large", f"影音檔超過 {limit // (1024 * 1024)} MB 上限")
    if not data:
        raise UploadError(400, "empty", "檔案是空的")
    if not looks_like_media(ext, data):
        raise UploadError(415, "bad_media", "檔案內容和副檔名對不上，不像影片或錄音檔")
    return filename, ext, data


# ---------------- 語音轉文字 ----------------
class TranscribeError(Exception):
    pass


DEMO_TRANSCRIPT = [
    (0, "同學好，今天這堂課談資料庫的正規化（normalization）。"),
    (15, "正規化的目的是減少資料重複，避免新增異常、修改異常、刪除異常。"),
    (80, "第一正規化（first normal form）要求每個欄位都是不可分割的單一值，不能在一格裡放多個電話號碼。"),
    (150, "第二正規化（second normal form）要求非主鍵欄位完全相依於整個主鍵（primary key），不能只相依於部分主鍵。"),
    (230, "第三正規化（third normal form）要求非主鍵欄位之間不能有遞移相依（transitive dependency）。"),
    (300, "實務上有時會為了查詢效能刻意反正規化（denormalization），代價是資料一致性。"),
    (360, "下週我們會用 SQL 的 JOIN、子查詢、檢視表把拆開的表重新組合起來。"),
]


def demo_transcriber(data: bytes, filename: str, config) -> list[tuple[float, str]]:
    """示範逐字稿：不呼叫任何服務，內容固定。講義會標「示範內容」。"""
    return list(DEMO_TRANSCRIPT)


def openai_transcriber(data: bytes, filename: str, config) -> list[tuple[float, str]]:
    """OpenAI 相容的 Whisper API。回傳 [(開始秒數, 文字)]。每次呼叫都要付費。"""
    key = config.get("TRANSCRIBE_API_KEY") or ""
    if not key:
        raise TranscribeError("沒有設定 TRANSCRIBE_API_KEY")
    base = (config.get("TRANSCRIBE_BASE_URL") or config.get("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    try:
        r = requests.post(f"{base}/audio/transcriptions",
                          headers={"Authorization": f"Bearer {key}"},
                          files={"file": (filename, data)},
                          data={"model": config["TRANSCRIBE_MODEL"], "response_format": "verbose_json"},
                          timeout=config["TRANSCRIBE_TIMEOUT"])
        r.raise_for_status()
        body = r.json()
    except (requests.RequestException, ValueError) as e:
        raise TranscribeError(type(e).__name__)
    segs = body.get("segments") if isinstance(body, dict) else None
    if isinstance(segs, list) and segs:
        out = [(float(s.get("start", 0) or 0), str(s.get("text", "")).strip())
               for s in segs if isinstance(s, dict)]
    else:
        out = [(0.0, str((body or {}).get("text", "")).strip())]
    return [(s, t) for s, t in out if t]


PROVIDERS = {"demo": demo_transcriber, "openai": openai_transcriber}


def transcribe(data: bytes, filename: str) -> tuple[list[tuple[float, str]], bool]:
    cfg = current_app.config
    name = cfg.get("TRANSCRIBE_PROVIDER", "demo")
    fn = PROVIDERS.get(name)
    if fn is None:
        raise UploadError(503, "transcribe_unavailable", "目前還沒接上語音轉文字服務")
    try:
        cues = fn(data, filename, cfg)
    except TranscribeError as e:
        current_app.logger.warning("transcribe failed provider=%s err=%s", name, e)
        raise UploadError(503, "transcribe_failed", "語音轉文字失敗，請稍後再試")
    return sorted(cues), name == "demo"


def handle_media():
    day = reserve_quota(g.user.id)
    try:
        filename, ext, data = read_media(request.files.get("file"))
        cues, demo = transcribe(data, filename)
        cfg = current_app.config
        pages, starts = segment(cues, cfg["UPLOAD_MAX_PAGES"], cfg["UPLOAD_MAX_CHARS_PER_PAGE"])
        if not any(pages):
            raise UploadError(400, "no_speech", "影片裡聽不到可以轉成文字的內容")
        title = _CONTROL.sub("", request.form.get("title", "")).strip()[:100] or filename[:-len(ext)] or "上課錄影"
        m = current_app.extensions["store"].add_material(title, g.user.id, pages, filename, "subtitle", starts,
                                                         demo=demo)
    except BaseException:
        _quota().release(g.user.id, day)
        raise
    current_app.logger.info("media ok uid=%s material=%s bytes=%d demo=%s pages=%d",
                            g.user.id, m.id, len(data), demo, len(pages))
    return m


MEDIA_ENDPOINTS = ("transcribe.media_form", "transcribe.media_api")


def _allow_big_request() -> None:
    """只有影音上傳放寬請求大小。要在 CSRF 檢查讀表單「之前」設定，所以掛成最前面的 before_request
    （Flask 3.1 起可以每個請求單獨設定 max_content_length；PDF 上傳的上限不變）。"""
    if request.endpoint in MEDIA_ENDPOINTS:
        request.max_content_length = current_app.config["MEDIA_MAX_BYTES"] + FORM_OVERHEAD


@bp.post("/materials/media")
@login_required
def media_form():
    try:
        m = handle_media()
    except UploadError as e:
        current_app.logger.warning("media rejected uid=%s reason=%s", g.user.id, e.reason)
        flash(e.message, f"upload_error:{e.reason}")
        return redirect(url_for("main.dashboard"))
    flash(f"已轉成逐字稿「{m.title}」，切成 {len(m.pages)} 段" + ("（示範逐字稿）" if m.demo else ""))
    return redirect(url_for("main.material", mid=m.id))


@bp.post("/api/materials/media")
@login_required
def media_api():
    try:
        m = handle_media()
    except UploadError as e:
        current_app.logger.warning("media rejected uid=%s reason=%s", g.user.id, e.reason)
        return jsonify(error=e.reason, status=e.status, message=e.message), e.status
    return jsonify(id=m.id, title=m.title, kind=m.kind, pages=len(m.pages), demo=m.demo), 201


def init_app(app) -> None:
    for key, value in DEFAULTS.items():
        app.config.setdefault(key, value)
    app.register_blueprint(bp)
    app.before_request_funcs.setdefault(None, []).insert(0, _allow_big_request)
