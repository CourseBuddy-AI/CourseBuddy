"""
貼「課程相關連結」出題：不只 YouTube。由 app/__init__.py 的 OPTIONAL_MODULES 掛上（init_app）。

依網址分流：
  - YouTube（youtube.com／youtu.be）：讀影片頁面上的字幕軌（app/youtube.py 的 "web" 字幕來源），
    每段可以跳到影片那一秒。影片沒有字幕時，改用影片標題和說明文字出題（講義上會寫清楚）。
    YOUTUBE_CAPTIONS_PROVIDER 是 "demo"（測試）時照舊交給 app/youtube.py 放示範字幕。
  - 其他影片網站或任何網頁：下載 HTML，依序找
      1. 頁面上 <video> 的字幕軌 <track src="…vtt">
      2. Vimeo 播放器設定裡的字幕軌（text_tracks）
      3. 都沒有字幕時，讀頁面正文（拿掉選單、頁尾、script 等），切成每頁約 PAGE_CHARS 字。
  - 直接指向 PDF 或字幕檔（.srt／.vtt）的連結：走和「上傳講義」一樣的解析流程。
  - 直接指向影片或錄音檔（.mp4、.mp3…）：走 app/transcribe.py 的語音轉文字（TRANSCRIBE_PROVIDER；
    預設 demo 會標「示範內容」，設定 openai 才會真的轉）。

伺服器去抓網址的部分在 app/linkfetch.py（擋 SSRF：只連公開網路、每次轉址都重新檢查、逾時與大小上限）。
和上傳、YouTube 共用每人每日次數（UPLOAD_DAILY_LIMIT），失敗退回。
"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from flask import (Blueprint, current_app, flash, g, jsonify, redirect, request,
                   url_for)

from . import linkfetch
from .auth import login_required
from .linkfetch import LinkError
from .subtitles import SubtitleError, decode, segment, subtitle_pages_from_text
from .upload import UploadError, _quota, extract_pages, reserve_quota
from . import youtube
from .youtube import HOSTS as YOUTUBE_HOSTS
from .youtube import YouTubeError, handle_youtube, video_id, watch_url

bp = Blueprint("links", __name__)

PAGE_CHARS = 1500
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SPACES = re.compile(r"[ \t\r\f\v 　]+")

# 影片網站：host → 顯示名稱（講義頁「在 Vimeo 看影片」這類文字用）
VIDEO_HOSTS = {
    "vimeo.com": "Vimeo", "www.vimeo.com": "Vimeo", "player.vimeo.com": "Vimeo",
    "bilibili.com": "bilibili", "www.bilibili.com": "bilibili", "m.bilibili.com": "bilibili", "b23.tv": "bilibili",
    "dailymotion.com": "Dailymotion", "www.dailymotion.com": "Dailymotion", "dai.ly": "Dailymotion",
    "ted.com": "TED", "www.ted.com": "TED",
}
PDF_TYPES = {"application/pdf", "application/x-pdf"}
SUBTITLE_TYPES = {"text/vtt", "application/x-subrip", "text/srt", "application/x-srt"}
HTML_TYPES = {"text/html", "application/xhtml+xml"}
MEDIA_EXTS = (".mp4", ".m4a", ".mov", ".mp3", ".wav", ".webm")
_VIMEO_ID = re.compile(r"^/(?:video/)?(\d{3,12})(?:/|$)")


# ---------------- 網頁 → 純文字 ----------------
class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "nav", "header", "footer", "aside",
            "form", "iframe", "button", "select", "head"}
    BLOCK = {"p", "div", "li", "br", "tr", "section", "article", "main", "h1", "h2", "h3", "h4", "h5", "h6",
             "pre", "blockquote", "table", "ul", "ol", "dd", "dt", "figcaption"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.tracks: list[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "track":
            a = dict(attrs)
            if (a.get("kind") or "subtitles").lower() in ("subtitles", "captions") and a.get("src"):
                self.tracks.append(a["src"])
        if tag == "title":
            self._in_title = True
        elif tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag == "track":
            self.handle_starttag(tag, attrs)
        elif tag == "br":
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title_parts.append(data)
        elif not self._skip:
            self.parts.append(data)


def _decode_text(data: bytes, charset: str | None) -> str:
    head = data[:2048].decode("ascii", "ignore").lower()
    m = re.search(r"<meta[^>]+charset=[\"']?([a-z0-9_-]+)", head)
    for enc in [charset, m.group(1) if m else None, "utf-8"]:
        if not enc:
            continue
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def parse_html(html: str) -> tuple[str, str, list[str]]:
    """回傳 (正文, 網頁標題, 字幕軌網址)。"""
    p = _TextExtractor()
    p.feed(html)
    p.close()
    title = _SPACES.sub(" ", "".join(p.title_parts)).strip()
    return "".join(p.parts), title, p.tracks


def html_to_text(html: str) -> tuple[str, str]:
    text, title, _ = parse_html(html)
    return text, title


def text_to_pages(text: str) -> list[str]:
    """把一段長文字依段落切成每頁約 PAGE_CHARS 字，頁數不超過 UPLOAD_MAX_PAGES。"""
    cfg = current_app.config
    max_pages, max_chars = cfg["UPLOAD_MAX_PAGES"], cfg["UPLOAD_MAX_CHARS_PER_PAGE"]
    size = min(PAGE_CHARS, max_chars)
    paras = [_SPACES.sub(" ", line).strip() for line in text.splitlines()]
    paras = [p for p in paras if p]
    pages: list[str] = []
    cur = ""
    for para in paras:
        while len(para) > size:                    # 一段太長：硬切
            if cur:
                pages.append(cur)
                cur = ""
            pages.append(para[:size])
            para = para[size:]
        if cur and len(cur) + 1 + len(para) > size:
            pages.append(cur)
            cur = para
        else:
            cur = f"{cur}\n{para}" if cur else para
    if cur:
        pages.append(cur)
    return pages[:max_pages]


# ---------------- 依網址分流 ----------------
def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _clean_title(title: str) -> str:
    return _CONTROL.sub("", title or "").strip()[:100]


def _limit() -> int:
    cfg = current_app.config
    return max(cfg["UPLOAD_MAX_BYTES"], cfg.get("MEDIA_MAX_BYTES", 0))


def _too_large(data: bytes) -> None:
    limit = current_app.config["UPLOAD_MAX_BYTES"]
    if len(data) > limit:
        raise LinkError(413, "too_large", f"內容超過 {limit // (1024 * 1024) or 1} MB 上限")


def _subtitle_info(text: str, title: str, filename: str) -> dict:
    try:
        pages, starts = subtitle_pages_from_text(text)
    except SubtitleError as e:
        raise LinkError(400, e.reason, e.message)
    return dict(title=title, pages=pages, filename=filename, kind="subtitle", starts=starts, demo=False)


def _fetch_captions(url: str) -> str | None:
    """下載一個字幕檔網址（也經過 SSRF 防護）；失敗或不是字幕就回 None，讓呼叫的人改用別的方法。"""
    try:
        f = linkfetch.fetch(url, 2 * 1024 * 1024)
        text = decode(f.data)
    except (LinkError, SubtitleError):
        return None
    return text if "-->" in text else None


def _vimeo_captions(url: str) -> str | None:
    p = urlsplit(url)
    if VIDEO_HOSTS.get((p.hostname or "").lower()) != "Vimeo":
        return None
    m = _VIMEO_ID.match(p.path or "")
    if not m:
        return None
    try:
        f = linkfetch.fetch(f"https://player.vimeo.com/video/{m.group(1)}/config", 2 * 1024 * 1024)
        cfg = json.loads(f.data.decode("utf-8", "replace"))
        tracks = (cfg.get("request") or {}).get("text_tracks") or []
    except (LinkError, ValueError, AttributeError):
        return None
    tracks = [t for t in tracks if isinstance(t, dict) and isinstance(t.get("url"), str)]
    tracks.sort(key=lambda t: not str(t.get("lang", "")).startswith("zh"))
    for t in tracks:
        text = _fetch_captions(urljoin("https://player.vimeo.com/", t["url"]))
        if text:
            return text
    return None


def _from_html(f: linkfetch.Fetched, title: str) -> dict:
    html = _decode_text(f.data, f.charset)
    text, page_title, tracks = parse_html(html)
    host = (urlsplit(f.url).hostname or "").lower()
    site = VIDEO_HOSTS.get(host)
    name = _clean_title(title) or _clean_title(page_title) or host or "網頁"
    # 1＋2. 影片字幕
    captions = None
    for src in tracks[:5]:
        captions = _fetch_captions(urljoin(f.url, src))
        if captions:
            break
    if not captions:
        captions = _vimeo_captions(f.url)
    if captions:
        return _subtitle_info(captions, name, f"{site or host} 影片字幕")
    # 3. 頁面正文
    _too_large(f.data)
    pages = text_to_pages(text)
    if not any(pages):
        raise LinkError(400, "no_text", "這個網頁讀不到文字（可能要登入，或內容是用程式產生的）")
    label = f"{site} 影片頁面的文字（沒有找到字幕）" if site else f"網頁：{host}"
    return dict(title=name, pages=pages, filename=label, kind="pdf", starts=None, demo=False)


def _from_media(f: linkfetch.Fetched, title: str, path: str) -> dict:
    from .transcribe import looks_like_media, transcribe
    ext = next((e for e in MEDIA_EXTS if path.endswith(e)), None) or {
        "video/mp4": ".mp4", "audio/mp4": ".m4a", "video/quicktime": ".mov", "audio/mpeg": ".mp3",
        "audio/wav": ".wav", "audio/x-wav": ".wav", "video/webm": ".webm", "audio/webm": ".webm"}.get(f.content_type)
    if not ext or not looks_like_media(ext, f.data):
        raise LinkError(415, "unsupported_link", "這個連結說是影音檔，但內容對不上")
    filename = _name_from_path(path, "網路上的影音檔")
    cues, demo = transcribe(f.data, filename)
    cfg = current_app.config
    pages, starts = segment(cues, cfg["UPLOAD_MAX_PAGES"], cfg["UPLOAD_MAX_CHARS_PER_PAGE"])
    if not any(pages):
        raise LinkError(400, "no_speech", "這個影音檔聽不到內容")
    return dict(title=_clean_title(title) or filename, pages=pages, filename=filename, kind="subtitle",
                starts=starts, demo=demo)


def _from_fetched(f: linkfetch.Fetched, title: str) -> dict:
    path = urlsplit(f.url).path.lower()
    data = f.data
    if not data:
        raise LinkError(400, "no_text", "這個網址沒有內容")
    if f.content_type.startswith(("video/", "audio/")) or path.endswith(MEDIA_EXTS):
        return _from_media(f, title, path)
    if f.content_type not in HTML_TYPES:
        _too_large(data)
    if f.content_type in PDF_TYPES or data.startswith(b"%PDF-") or path.endswith(".pdf"):
        if not data.startswith(b"%PDF-"):
            raise LinkError(415, "unsupported_link", "這個連結說是 PDF，但內容不是 PDF")
        pages = extract_pages(data)
        return dict(title=_clean_title(title) or _name_from_path(path, "網路上的 PDF"), pages=pages,
                    filename="網路上的 PDF", kind="pdf", starts=None, demo=False)
    if f.content_type in SUBTITLE_TYPES or path.endswith((".srt", ".vtt")):
        try:
            text = decode(data)
        except SubtitleError as e:
            raise LinkError(400, e.reason, e.message)
        return _subtitle_info(text, _clean_title(title) or _name_from_path(path, "網路上的字幕檔"), "網路上的字幕檔")
    if f.content_type in HTML_TYPES:
        return _from_html(f, title)
    if f.content_type == "text/plain":
        pages = text_to_pages(_decode_text(data, f.charset))
        if not any(pages):
            raise LinkError(400, "no_text", "這個網址讀不到文字")
        host = urlsplit(f.url).hostname or "網頁"
        return dict(title=_clean_title(title) or _name_from_path(path, host), pages=pages,
                    filename=f"網頁：{host}", kind="pdf", starts=None, demo=False)
    raise LinkError(415, "unsupported_link", "這種連結還不支援，請貼網頁、影片、PDF、字幕檔或影音檔的連結")


def _from_youtube(url: str, title: str) -> dict:
    """真的讀 YouTube：有字幕用字幕；沒有字幕改用影片標題和說明。"""
    vid = video_id(url)
    page = youtube.youtube_page(vid)
    name = _clean_title(title) or _clean_title(page["title"]) or f"YouTube 影片 {vid}"
    info = None
    try:
        text = youtube.captions_from_tracks(page["tracks"])
        info = _subtitle_info(text, name, f"YouTube：{vid}")
    except (YouTubeError, LinkError) as e:
        if getattr(e, "reason", "") not in ("no_captions", "no_text"):
            raise
    if info is None:
        desc = "\n".join(x for x in (page["title"], page["description"]) if x)
        pages = text_to_pages(desc) if len(page["description"]) >= 40 else []
        if not pages:
            raise YouTubeError(404, "no_captions", "這部影片沒有字幕，影片說明也太短，沒辦法出題")
        info = dict(title=name, pages=pages, filename="YouTube 影片說明（這部影片沒有字幕）", kind="pdf",
                    starts=None, demo=False)
    info["source_url"] = watch_url(vid)
    return info


def _name_from_path(path: str, default: str) -> str:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    return _clean_title(name) or default


def handle_link(url: str, title: str = ""):
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url                     # 使用者常常只貼 example.com/...
    host = _host(url)
    real_youtube = current_app.config.get("YOUTUBE_CAPTIONS_PROVIDER") == "web"
    if host in YOUTUBE_HOSTS and not real_youtube:
        return handle_youtube(url, title)          # 示範模式：照舊（自己管每日次數）
    day = reserve_quota(g.user.id)
    try:
        if host in YOUTUBE_HOSTS:
            info = _from_youtube(url, title)
        else:
            source = linkfetch.normalize(url)
            info = _from_fetched(linkfetch.fetch(source, _limit()), title)
            info["source_url"] = source
        m = current_app.extensions["store"].add_material(
            info["title"], g.user.id, info["pages"], info["filename"], info["kind"], info["starts"],
            source_url=info["source_url"], demo=info["demo"])
    except BaseException:
        _quota().release(g.user.id, day)
        raise
    current_app.logger.info("link ok uid=%s material=%s host=%s kind=%s demo=%s pages=%d",
                            g.user.id, m.id, host, m.kind, m.demo, len(m.pages))
    return m


ERRORS = (LinkError, YouTubeError, UploadError)


@bp.post("/materials/link")
@login_required
def link_form():
    try:
        m = handle_link(request.form.get("url", ""), request.form.get("title", ""))
    except ERRORS as e:
        current_app.logger.warning("link rejected uid=%s reason=%s", g.user.id, e.reason)
        flash(e.message, f"upload_error:{e.reason}")
        return redirect(url_for("main.dashboard"))
    unit = "段" if m.kind == "subtitle" else "頁"
    note = "（示範內容）" if m.demo else ("（這部影片沒有字幕，改用影片頁面的文字）" if "沒有" in (m.filename or "") else "")
    flash(f"已加入「{m.title}」，共 {len(m.pages)} {unit}{note}")
    return redirect(url_for("main.material", mid=m.id))


@bp.post("/api/materials/link")
@login_required
def link_api():
    body = request.get_json(silent=True) or {}
    try:
        m = handle_link(str(body.get("url", "")), str(body.get("title", "")))
    except ERRORS as e:
        current_app.logger.warning("link rejected uid=%s reason=%s", g.user.id, e.reason)
        return jsonify(error=e.reason, status=e.status, message=e.message), e.status
    return jsonify(id=m.id, title=m.title, kind=m.kind, pages=len(m.pages),
                   source_url=m.source_url, demo=m.demo), 201


def source_label(m) -> str:
    """講義頁「來源：」連結的文字。"""
    url = getattr(m, "source_url", None) or ""
    host = (urlsplit(url).hostname or "") if url else ""
    if host in YOUTUBE_HOSTS:
        return "在 YouTube 看影片"
    if host in VIDEO_HOSTS:
        return f"在 {VIDEO_HOSTS[host]} 看影片"
    return f"打開原始連結（{host}）" if host else "打開原始連結"


def init_app(app) -> None:
    app.jinja_env.globals["source_label"] = source_label
    app.register_blueprint(bp)
