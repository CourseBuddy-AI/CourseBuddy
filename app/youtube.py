"""
貼 YouTube 連結出題。由 app/__init__.py 的 OPTIONAL_MODULES 掛上（init_app）。

流程：驗證網址 → 取出影片 id → 向「字幕來源」拿字幕（WebVTT 文字）→ 沿用 app/subtitles.py 切段 → 存成影片講義。
之後出題、解析、弱點地圖都和字幕檔一樣，而且每段可以直接跳到 YouTube 的那一秒。

字幕來源（YOUTUBE_CAPTIONS_PROVIDER）：
  - "web"（正式預設）：讀公開的影片頁面，找出頁面上列出的字幕軌（captionTracks），下載成 WebVTT。
    不用 API key、不花錢；網路連線一律經過 app/linkfetch.py（擋 SSRF、逾時、大小上限）。
    這是讀 YouTube 網頁公開提供的資料，不是官方 API，YouTube 改版時可能要跟著調整。
    影片沒有字幕時丟 no_captions；貼連結的流程（app/links.py）會改用影片標題和說明出題。
  - "demo"（TESTING 時的預設）：不連網，回傳一份固定的示範字幕，講義上標「示範內容」。測試和離線 demo 用。

安全：
  - 只接受 youtube.com／www／m／music 和 youtu.be 這幾個 host，id 必須是 11 碼 [A-Za-z0-9_-]。
    伺服器不會照使用者給的網址去連線（只用 id 重組標準網址）；字幕網址也只接受 www.youtube.com/api/timedtext。
  - 和上傳共用每人每日次數（UPLOAD_DAILY_LIMIT），失敗退回。
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from flask import (Blueprint, current_app, flash, g, jsonify, redirect, request,
                   url_for)

from .auth import login_required
from .subtitles import SubtitleError, subtitle_pages_from_text
from .upload import UploadError, _quota, reserve_quota

bp = Blueprint("youtube", __name__)

HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class YouTubeError(Exception):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status, self.reason, self.message = status, reason, message


def video_id(url: str) -> str:
    """從各種 YouTube 網址取出 11 碼影片 id；不是 YouTube 影片網址就丟 YouTubeError。"""
    url = (url or "").strip()
    if len(url) > 300:
        raise YouTubeError(400, "bad_url", "網址太長了")
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        raise YouTubeError(400, "bad_url", "這不是 YouTube 影片網址")
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or host not in HOSTS or parts.username or parts.port:
        raise YouTubeError(400, "bad_url", "只接受 YouTube 影片網址（youtube.com 或 youtu.be）")
    segs = [s for s in parts.path.split("/") if s]
    vid = None
    if host.endswith("youtu.be"):
        vid = segs[0] if segs else None
    elif segs[:1] == ["watch"]:
        vid = (parse_qs(parts.query).get("v") or [None])[0]
    elif len(segs) >= 2 and segs[0] in ("shorts", "embed", "live", "v"):
        vid = segs[1]
    if not vid or not _ID.match(vid):
        raise YouTubeError(400, "bad_url", "網址裡找不到影片 id，請貼影片頁面的網址")
    return vid


def watch_url(vid: str, seconds: int | None = None) -> str:
    """用驗證過的 id 重組標準網址（不沿用使用者貼的網址）。"""
    return f"https://www.youtube.com/watch?v={vid}" + (f"&t={int(seconds)}s" if seconds else "")


def id_from_watch_url(url: str | None) -> str | None:
    m = re.fullmatch(r"https://www\.youtube\.com/watch\?v=([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


# ---------------- 字幕來源 ----------------
DEMO_LINES = [
    (0, "歡迎回到機器學習導論，今天的主題是神經網路怎麼學習。"),
    (20, "神經網路由多層神經元組成，每一層先做線性轉換，再經過激活函數，例如 ReLU 或 sigmoid。"),
    (95, "訓練的目標是讓損失函數變小，常用的損失函數有均方誤差和交叉熵。"),
    (140, "反向傳播用連鎖律計算每個權重的梯度，從輸出層一路往回算。"),
    (200, "算出梯度之後交給最佳化器更新權重，常見的最佳化器有 SGD 和 Adam。"),
    (260, "學習率太大會發散，太小會收斂很慢，所以通常會搭配學習率排程。"),
    (330, "如果模型把訓練資料的雜訊也記住，就叫做過擬合，可以用正規化、Dropout 或提早停止來改善。"),
    (390, "最後提醒大家，驗證集要和測試集分開，才能公平評估模型。"),
]


def demo_captions(vid: str) -> str:
    """示範字幕：不連網，內容固定。講義會標「示範內容」，demo 時不要說成真的抓到字幕。"""
    out = ["WEBVTT", ""]
    for i, (start, text) in enumerate(DEMO_LINES):
        end = DEMO_LINES[i + 1][0] if i + 1 < len(DEMO_LINES) else start + 30
        out += [f"{start // 3600:02d}:{start % 3600 // 60:02d}:{start % 60:02d}.000 --> "
                f"{end // 3600:02d}:{end % 3600 // 60:02d}:{end % 60:02d}.000", text, ""]
    return "\n".join(out)


CAPTION_LANGS = ("zh-TW", "zh-Hant", "zh-HK", "zh", "zh-Hans", "zh-CN", "en")
WATCH_PAGE_MAX_BYTES = 6 * 1024 * 1024
CAPTION_MAX_BYTES = 2 * 1024 * 1024


def _json_after(html: str, key: str):
    """找出頁面裡 "key": 後面那一段 JSON（陣列或物件），解析失敗回 None。"""
    i = html.find(f'"{key}":')
    if i < 0:
        return None
    j = i + len(key) + 3
    while j < len(html) and html[j] in " \t":
        j += 1
    try:
        return json.JSONDecoder().raw_decode(html, j)[0]
    except ValueError:
        return None


def parse_watch_page(html: str) -> dict:
    """從影片頁面取出字幕軌、標題、說明。"""
    tracks = _json_after(html, "captionTracks")
    details = _json_after(html, "videoDetails")
    details = details if isinstance(details, dict) else {}
    return {
        "tracks": [t for t in (tracks if isinstance(tracks, list) else []) if isinstance(t, dict)],
        "title": str(details.get("title") or "").strip(),
        "description": str(details.get("shortDescription") or "").strip(),
    }


def pick_track(tracks: list[dict]) -> dict | None:
    """優先選中文、人工上的字幕；都沒有才用自動產生（kind=asr）或其他語言。"""
    def rank(t):
        lang = str(t.get("languageCode") or "")
        li = next((i for i, l in enumerate(CAPTION_LANGS) if lang == l or lang.startswith(l + "-")), len(CAPTION_LANGS))
        return (t.get("kind") == "asr", li)
    usable = [t for t in tracks if _timedtext_url(t.get("baseUrl"))]
    return min(usable, key=rank) if usable else None


def _timedtext_url(url) -> str | None:
    if not isinstance(url, str):
        return None
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    if p.scheme != "https" or p.hostname != "www.youtube.com" or p.path != "/api/timedtext" or p.username or p.port:
        return None
    query = "&".join(q for q in p.query.split("&") if q and not q.startswith("fmt="))
    return f"https://www.youtube.com/api/timedtext?{query}&fmt=vtt"


def youtube_page(vid: str) -> dict:
    """抓公開影片頁面（經過 linkfetch 的 SSRF 防護）並解析。"""
    from .linkfetch import LinkError, fetch
    try:
        page = fetch(watch_url(vid) + "&hl=zh-TW", WATCH_PAGE_MAX_BYTES)
    except LinkError as e:
        raise YouTubeError(502, "captions_unavailable", e.message)
    return parse_watch_page(page.data.decode("utf-8", "replace"))


def captions_from_tracks(tracks: list[dict]) -> str:
    from .linkfetch import LinkError, fetch
    track = pick_track(tracks)
    if track is None:
        raise YouTubeError(404, "no_captions", "這部影片沒有字幕")
    try:
        f = fetch(_timedtext_url(track["baseUrl"]), CAPTION_MAX_BYTES)
    except LinkError as e:
        raise YouTubeError(502, "captions_unavailable", e.message)
    text = f.data.decode("utf-8", "replace")
    if "-->" not in text:
        raise YouTubeError(404, "no_captions", "這部影片的字幕讀不到內容")
    return text


def web_captions(vid: str) -> str:
    return captions_from_tracks(youtube_page(vid)["tracks"])


PROVIDERS = {"demo": demo_captions, "web": web_captions}


def fetch_captions(vid: str) -> tuple[str, bool]:
    """回傳 (字幕文字, 是不是示範資料)。"""
    name = current_app.config.get("YOUTUBE_CAPTIONS_PROVIDER", "demo")
    fetch = PROVIDERS.get(name)
    if fetch is None:
        raise YouTubeError(503, "captions_unavailable", "目前還沒接上 YouTube 字幕服務")
    return fetch(vid), name == "demo"


# ---------------- 建立講義 ----------------
def handle_youtube(url: str, title: str = ""):
    day = reserve_quota(g.user.id)
    try:
        vid = video_id(url)
        text, demo = fetch_captions(vid)
        try:
            pages, starts = subtitle_pages_from_text(text)
        except SubtitleError as e:
            raise YouTubeError(400, "no_captions" if e.reason == "no_text" else e.reason,
                               "這部影片沒有可以用的字幕" if e.reason == "no_text" else e.message)
        title = _CONTROL.sub("", title or "").strip()[:100] or f"YouTube 影片 {vid}"
        m = current_app.extensions["store"].add_material(
            title, g.user.id, pages, f"YouTube：{vid}", "subtitle", starts,
            source_url=watch_url(vid), demo=demo)
    except BaseException:
        _quota().release(g.user.id, day)
        raise
    current_app.logger.info("youtube ok uid=%s material=%s video=%s demo=%s pages=%d",
                            g.user.id, m.id, vid, demo, len(pages))
    return m


@bp.post("/materials/youtube")
@login_required
def youtube_form():
    try:
        m = handle_youtube(request.form.get("url", ""), request.form.get("title", ""))
    except (YouTubeError, UploadError) as e:
        current_app.logger.warning("youtube rejected uid=%s reason=%s", g.user.id, e.reason)
        flash(e.message, f"upload_error:{e.reason}")
        return redirect(url_for("main.dashboard"))
    flash(f"已加入「{m.title}」，字幕切成 {len(m.pages)} 段" + ("（示範字幕）" if m.demo else ""))
    return redirect(url_for("main.material", mid=m.id))


@bp.post("/api/materials/youtube")
@login_required
def youtube_api():
    body = request.get_json(silent=True) or {}
    try:
        m = handle_youtube(str(body.get("url", "")), str(body.get("title", "")))
    except (YouTubeError, UploadError) as e:
        current_app.logger.warning("youtube rejected uid=%s reason=%s", g.user.id, e.reason)
        return jsonify(error=e.reason, status=e.status, message=e.message), e.status
    return jsonify(id=m.id, title=m.title, kind=m.kind, pages=len(m.pages),
                   source_url=m.source_url, demo=m.demo), 201


def seek_url(m, page) -> str | None:
    """YouTube 來源的講義：第 page 段在 YouTube 上從哪一秒開始看。"""
    vid = id_from_watch_url(getattr(m, "source_url", None))
    starts = getattr(m, "starts", None) or []
    if not vid or not isinstance(page, int) or not 1 <= page <= len(starts):
        return None
    return watch_url(vid, starts[page - 1])


def init_app(app) -> None:
    # 正式環境讀真的字幕；測試預設不連網
    app.config.setdefault("YOUTUBE_CAPTIONS_PROVIDER", "demo" if app.config.get("TESTING") else "web")
    app.jinja_env.globals["seek_url"] = seek_url
    app.register_blueprint(bp)
