"""
字幕檔（.srt／.vtt）→ 可以出題的「段落」。由 app/__init__.py 的 OPTIONAL_MODULES 掛上（init_app）。

上課錄影通常有字幕檔（YouTube、Teams、Zoom、Whisper 都匯得出來），影片本身不用上傳：
只讀字幕文字，依開始時間切成每段約 2 分鐘的「頁」，之後出題、解析、弱點地圖都沿用講義的流程。
每段記下開始秒數（Material.starts），畫面上的「出自講義第 N 頁」換成「出自影片 12:30」。

字幕檔一樣是不可信的輸入：
  - 只接受 UTF-8（可帶 BOM）或 Big5／cp950 文字；有 NUL byte、或找不到任何「-->」時間軸就拒絕
  - HTML 標籤（<i>、<c.colorE5E5E5>、<00:00:01.000>）和 {\\an8} 這類樣式碼拿掉，只留文字
  - 段數不超過 UPLOAD_MAX_PAGES：影片太長時每段自動拉長（以 30 秒為單位），不會拒絕長影片
  - 每段文字一樣受 UPLOAD_MAX_CHARS_PER_PAGE 限制
"""
from __future__ import annotations

import math
import re

from flask import current_app

SEGMENT_SECONDS = 120          # 一段（一「頁」）預設 2 分鐘
SEGMENT_STEP = 30              # 影片太長要拉長時，以 30 秒為單位

_TIME = r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?"
_CUE_LINE = re.compile(rf"^\s*{_TIME}\s*-->\s*{_TIME}")
_TAG = re.compile(r"<[^>]{0,200}>")
_STYLE = re.compile(r"\{\\[^}]{0,50}\}")
_SPACES = re.compile(r"[ \t\r\f\v]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class SubtitleError(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason, self.message = reason, message


def is_subtitle_name(filename: str) -> bool:
    return filename.lower().endswith((".srt", ".vtt"))


def decode(data: bytes) -> str:
    if b"\x00" in data:
        raise SubtitleError("bad_subtitle", "檔案內容不是字幕檔（看起來是二進位檔）")
    for enc in ("utf-8-sig", "cp950"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise SubtitleError("bad_subtitle", "字幕檔的文字編碼讀不懂，請另存成 UTF-8 再上傳")


def _seconds(h, m, s, ms) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + (int((ms or "0").ljust(3, "0")[:3]) / 1000)


def _clean(line: str) -> str:
    line = _STYLE.sub("", _TAG.sub("", line))
    line = line.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return _SPACES.sub(" ", _CONTROL.sub("", line)).strip()


def parse_cues(text: str) -> list[tuple[float, str]]:
    """回傳 [(開始秒數, 文字)]，照時間排序。SRT 和 WebVTT 都吃（序號行、NOTE／STYLE 區塊會被略過）。"""
    cues: list[tuple[float, str]] = []
    start: float | None = None
    lines: list[str] = []
    seen_cue = False

    def flush():
        if start is not None and lines:
            cues.append((start, " ".join(lines)))

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _CUE_LINE.match(raw)
        if m:
            flush()
            seen_cue = True
            start, lines = _seconds(*m.groups()[:4]), []
        elif not raw.strip():
            flush()
            start, lines = None, []
        elif start is not None:
            t = _clean(raw)
            if t:
                lines.append(t)
    flush()
    if not seen_cue:
        raise SubtitleError("bad_subtitle", "找不到字幕時間軸（00:00:01,000 --> 00:00:03,000），這不像 .srt／.vtt 字幕檔")
    cues.sort(key=lambda c: c[0])
    return _dedupe(cues)


def _dedupe(cues: list[tuple[float, str]]) -> list[tuple[float, str]]:
    """自動字幕常把上一句重複一次（逐字捲動），連續重複的句子只留第一次。"""
    out: list[tuple[float, str]] = []
    prev = ""
    for start, t in cues:
        if t == prev or (prev and t.startswith(prev) and len(t) > len(prev)):
            if t != prev:                      # 捲動字幕：這句是上一句再多幾個字，只留多出來的
                out.append((start, t[len(prev):].strip()))
            prev = t
            continue
        out.append((start, t))
        prev = t
    return [(s, t) for s, t in out if t]


def segment(cues: list[tuple[float, str]], max_pages: int, max_chars: int) -> tuple[list[str], list[int]]:
    """把字幕依開始時間切段，回傳 (每段文字, 每段開始秒數)。沒有字的時段不會變成空白頁。"""
    if not cues:
        return [], []
    end = cues[-1][0]
    seg = SEGMENT_SECONDS
    if end / seg >= max_pages:                 # 影片太長：每段拉長，段數才不會超過上限
        seg = math.ceil((end + 1) / max_pages / SEGMENT_STEP) * SEGMENT_STEP
    groups: dict[int, list[str]] = {}
    for start, t in cues:
        groups.setdefault(int(start // seg), []).append(t)
    keys = sorted(groups)
    pages = [" ".join(groups[k])[:max_chars] for k in keys]
    return pages, [k * seg for k in keys]


def subtitle_pages(data: bytes) -> tuple[list[str], list[int]]:
    return subtitle_pages_from_text(decode(data))


def subtitle_pages_from_text(text: str) -> tuple[list[str], list[int]]:
    cfg = current_app.config
    pages, starts = segment(parse_cues(text), cfg["UPLOAD_MAX_PAGES"], cfg["UPLOAD_MAX_CHARS_PER_PAGE"])
    if not any(pages):
        raise SubtitleError("no_text", "字幕檔裡沒有文字")
    return pages, starts


# ---------------- 顯示：「第 N 頁」或「影片 12:30」 ----------------
def clock(seconds: int) -> str:
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def is_video(m) -> bool:
    return getattr(m, "kind", "pdf") == "subtitle"


def page_label(m, page, short: bool = False) -> str:
    """講義：「講義第 3 頁」（short：「第 3 頁」）；字幕：「影片 12:30」。m 可以給 Material 或講義 id。"""
    if isinstance(m, int):
        m = current_app.extensions["store"].materials.get(m)
    starts = getattr(m, "starts", None) or []
    if is_video(m) and isinstance(page, int) and 1 <= page <= len(starts):
        return f"影片 {clock(starts[page - 1])}"
    return f"第 {page} 頁" if short else f"講義第 {page} 頁"


def init_app(app) -> None:
    app.jinja_env.globals.update(page_label=page_label, is_video=is_video)
