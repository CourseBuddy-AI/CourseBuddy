"""登入、首頁、講義頁、管理員角色指派（負責：陳儀珊）。

其他組員的路由放在自己的檔案（flags.py、features.py、upload.py），用 init_app(app) 掛上來，
不用改這個檔案。
"""
from __future__ import annotations

import re

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)

from .auth import (end_session, get_material_or_abort, login_required, role_required,
                   safe_next, start_session)
from .store import ROLES

bp = Blueprint("main", __name__)


def store():
    return current_app.extensions["store"]


# ---------------- 登入 / 登出 ----------------
@bp.get("/login")
def login():
    if g.user is not None:
        return redirect(url_for("main.dashboard"))
    return render_template("login.html",
                           demo=current_app.config["DEMO_LOGIN"],
                           google=current_app.config["GOOGLE_ENABLED"],
                           users=store().users.values() if current_app.config["DEMO_LOGIN"] else [])


@bp.post("/login")
def login_post():
    """示範登入：只在開發 / 測試環境開放，正式環境 404，一律走 Google OIDC。"""
    if not current_app.config["DEMO_LOGIN"]:
        abort(404)
    user = store().users.get(request.form.get("uid", ""))
    if user is None:
        abort(400)
    start_session(user)
    return redirect(safe_next(request.args.get("next")))


@bp.post("/logout")
def logout():
    end_session()
    return redirect(url_for("main.login"))


# ---------------- 首頁、講義 ----------------
@bp.get("/")
@login_required
def dashboard():
    return render_template("dashboard.html", materials=store().materials_of(g.user.id))


_CJK = r"[\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]"
_CJK_GAP = re.compile(rf"(?<={_CJK})[ \t]+(?={_CJK})")


@bp.app_template_filter("tidy")
def tidy(text: str) -> str:
    """講義頁顯示用：拿掉 PDF 擷取時中文字之間多出來的空白（「科 技 政 策」→「科技政策」），英文單字間的空白不動。"""
    return _CJK_GAP.sub("", text or "")


# ---------------- 講義頁排版（只影響顯示，講義原文與出題都不變） ----------------
_NOISE_LINE = re.compile(
    r"^(?:\d{1,4}|\d{2,4}\s*[/.\-]\s*\d{1,2}(?:\s*[/.\-]\s*\d{1,2})?|第\s*\d+\s*頁"
    r"|(?:page|slide|p\.?)\s*\d+(?:\s*(?:/|of)\s*\d+)?|\d+\s*/\s*\d+|\d+(?:-\d+)+)$", re.I)
_BULLET = re.compile(r"^(?:[■□●○•◦▪▫◆◇▶►✓✔\-\*・]\s*"
                     r"|(\d{1,2}[.)、]|\(\d{1,2}\)|[①-⑳]|\d{1,2}[-.]\d{1,2}(?![-.\d]))\s+)")   # 6-1、6.2 章節編號也算編號
_ENDS_SENTENCE = re.compile(r"[。！？.!?；;:：,，、]$")
# 中英對照的術語表一列：「projection 投影運算」「selection (filtering) 篩選」「Key term 中文」
_TERM_ROW = re.compile(r"^([A-Za-z][A-Za-z0-9 ()\-/'’.,&+]*?[A-Za-z0-9)])\s+([\u3400-\u9fff][^A-Za-z]{0,30})$")
_TERM_HEADERS = {"中文", "中文名稱", "中譯", "說明", "意義"}
_CJK_END = re.compile(r"[\u3400-\u9fff]$")
_CJK_START = re.compile(r"^[\u3400-\u9fff]")
TITLE_MAX = 60       # 第一行短於這個長度又不是句子 → 這頁的標題
SUBHEAD_MAX = 32     # 內文中的短行（Definition、Advantages）→ 小標
TABLE_MIN_ROWS = 3   # 連續幾列中英對照才當成表格


def _norm(line: str) -> str:
    return re.sub(r"\s+", "", re.sub(r"\d+", "#", line)).lower()


def _repeated_lines(pages: list[list[str]]) -> set[str]:
    """頁首頁尾：在 3 頁以上出現，而且含有數字（「Chapter 6 · SQL Queries 25」）或出現在一半以上的頁。"""
    if len(pages) < 3:
        return set()
    count: dict[str, int] = {}
    for lines in pages:
        for k in {_norm(ln) for ln in lines}:
            count[k] = count.get(k, 0) + 1
    return {k for k, c in count.items() if c >= 3 and ("#" in k or c >= len(pages) / 2)}


def _is_subhead(line: str) -> bool:
    return (len(line) <= SUBHEAD_MAX and not _ENDS_SENTENCE.search(line)
            and not any(ch in line for ch in "=<>→←|") and len(line.split()) <= 6)


def _continues(cur: str, nxt: str) -> bool:
    """PDF 把一句話斷成兩行：上一行夠長、沒有句尾標點，下一行接著寫（英文小寫開頭／中文接中文）。"""
    if _BULLET.match(nxt) or _TERM_ROW.match(cur) or re.search(r"[。！？.!?；;]$", cur):
        return False
    if len(cur) >= 30 and not _CJK_END.search(cur) and re.match(r"^[a-z(]", nxt):
        return True
    return len(cur) >= 18 and bool(_CJK_END.search(cur)) and bool(_CJK_START.search(nxt))


def _body_lines(lines: list[str], repeated: set[str]) -> list[list]:
    """拿掉頁首頁尾、頁碼、日期，接回被斷開的句子。回傳 [[文字, 是否為投影片標題], ...]。

    投影片（尤其一頁印兩張的講義）每張的頁尾「Chapter 6 · SQL Queries 25」緊接在那張的標題後面，
    所以被拿掉的頁尾前一行如果像標題，就當成一張投影片的開頭。
    """
    kept: list[list] = []
    for ln in lines:
        if _NOISE_LINE.match(ln):
            continue
        if _norm(ln) in repeated:
            if "#" in _norm(ln) and kept and not kept[-1][1] and _is_subhead(kept[-1][0]):
                kept[-1][1] = True
            continue
        if kept and not kept[-1][1] and _continues(kept[-1][0], ln):
            kept[-1][0] += ("" if _CJK_START.search(ln) else " ") + ln
            continue
        kept.append([ln, False])
    return kept


def _blocks(body: list[list]) -> list[dict]:
    kinds = []
    for text, slide in body:
        if slide:
            kinds.append("slide")
        elif _BULLET.match(text):
            kinds.append("bullet")
        elif _TERM_ROW.match(text):
            kinds.append("row")
        else:
            kinds.append("cand" if _is_subhead(text) else "text")
    # 中英對照列要連續夠多列才算表格，不然當一般文字
    i = 0
    while i < len(kinds):
        if kinds[i] == "row":
            j = i
            while j < len(kinds) and kinds[j] == "row":
                j += 1
            if j - i < TABLE_MIN_ROWS:
                for k in range(i, j):
                    kinds[k] = "cand" if _is_subhead(body[k][0]) else "text"
            i = j
        else:
            i += 1

    blocks: list[dict] = []
    for i, ((text, _), kind) in enumerate(zip(body, kinds)):
        nxt = kinds[i + 1] if i + 1 < len(kinds) else None
        if kind == "slide":
            blocks.append({"type": "slide", "text": text})
        elif kind == "bullet":
            m = _BULLET.match(text)
            k = "num" if m.group(1) else "sym"     # 「1.」「6-1」編號保留原文；「■」符號拿掉
            item = text if k == "num" else text[m.end():].strip()
            if blocks and blocks[-1]["type"] == "ul" and blocks[-1]["kind"] == k:
                blocks[-1]["items"].append(item)
            else:
                blocks.append({"type": "ul", "kind": k, "items": [item]})
        elif kind == "row":
            en, zh = _TERM_ROW.match(text).groups()
            if blocks and blocks[-1]["type"] == "table" and kinds[i - 1] == "row":
                blocks[-1]["rows"].append([en, zh])
            elif zh in _TERM_HEADERS:
                blocks.append({"type": "table", "header": [en, zh], "rows": []})
            else:
                blocks.append({"type": "table", "header": None, "rows": [[en, zh]]})
        elif kind == "cand" and nxt in ("text", "bullet", "row"):
            # 短行後面接著內文／條列／表格才是小標；連續好幾個短行（封面的講者、時間）當一般文字
            blocks.append({"type": "sub", "text": text})
        else:
            blocks.append({"type": "p", "text": text})
    return blocks


def format_pages(pages: list[str]) -> list[dict]:
    """把每頁擷取出來的文字整理成 標題／投影片標題／小標／條列／表格／段落，並拿掉頁首頁尾、頁碼、日期。

    回傳 [{"title", "blocks": [{"type": "slide"|"sub"|"p", "text"} | {"type": "ul", "kind", "items"}
                              | {"type": "table", "header", "rows"}], "preview", "raw"}]。
    規則只用來顯示；判斷錯了也不會少任何內容，頁面上可以點「原始文字」看擷取結果。
    """
    split = [[ln.strip() for ln in tidy(p).splitlines() if ln.strip()] for p in pages]
    repeated = _repeated_lines(split)
    out = []
    for raw, lines in zip(pages, split):
        body = _body_lines(lines, repeated)
        if not body:   # 整頁都被當成頁首頁尾（例如每頁內容幾乎一樣）→ 寧可全部顯示
            body = [[ln, False] for ln in ([ln for ln in lines if not _NOISE_LINE.match(ln)] or lines)]
        title = None
        if body and len(body[0][0]) <= TITLE_MAX and not _ENDS_SENTENCE.search(body[0][0]) and not _BULLET.match(body[0][0]):
            title, body = body[0][0], body[1:]
        blocks = _blocks(body)
        first = next((b.get("text") or (b["items"][0] if b["type"] == "ul" else "") for b in blocks), "")
        preview = " — ".join(x for x in (title, first) if x)
        out.append({"title": title, "blocks": blocks, "preview": preview, "raw": tidy(raw)})
    return out


@bp.get("/materials/<int:mid>")
@login_required
def material(mid: int):
    m = get_material_or_abort(mid)
    return render_template("material.html", m=m, pages=format_pages(m.pages))


@bp.post("/materials/<int:mid>/delete")
@login_required
def delete_material(mid: int):
    """刪除自己的講義（連同測驗、作答、錯題本、回饋、問答）。別人的講義 403、不存在 404（同講義頁）。
    有資料庫時先刪資料庫，外鍵 ON DELETE CASCADE 會刪掉所有相關資料；成功後才清記憶體。"""
    m = get_material_or_abort(mid)
    if store().db:
        store().db.delete_material(m.id, m.owner_id)
    from .features import remove_material_data    # features 也 import 本模組的東西，放這裡避免循環 import
    quizzes = remove_material_data(m.id)
    current_app.extensions.get("material_ai", {}).get("cache", {}).pop(m.id, None)
    current_app.extensions.get("qa", {}).get("history", {}).pop((m.owner_id, m.id), None)
    del store().materials[m.id]
    current_app.logger.warning("material deleted uid=%s material=%s quizzes=%s", g.user.id, m.id, quizzes)
    flash(f"已刪除「{m.title}」和它的 {len(quizzes)} 份測驗、作答紀錄與錯題。")
    return redirect(url_for("main.dashboard"))


@bp.post("/account/delete")
@login_required
def delete_account():
    """刪除自己的帳號：講義、測驗、作答、錯題本、問答、上傳次數全部一起刪掉，刪除後無法復原。
    有資料庫時只要 DELETE users 一列，其他表由外鍵 ON DELETE CASCADE 刪掉；
    稽核紀錄、實驗事件、LLM 呼叫紀錄是 ON DELETE SET NULL，留下統計但不再對應到這個人。
    管理者不能刪自己（避免系統裡沒有管理者）。"""
    user = g.user
    if user.role == "admin":
        flash("管理者帳號不能在這裡刪除。")
        return redirect(url_for("main.dashboard"))
    if store().db:
        store().db.delete_user(user.id)
    from .features import remove_material_data, remove_user_data   # 放這裡避免循環 import
    material_ai = current_app.extensions.get("material_ai", {})
    qa = current_app.extensions.get("qa", {})
    for m in store().materials_of(user.id):
        remove_material_data(m.id)
        material_ai.get("cache", {}).pop(m.id, None)
        del store().materials[m.id]
    for ext in (material_ai.get("quota", {}), qa.get("quota", {}), qa.get("history", {})):
        for key in [k for k in ext if k[0] == user.id]:
            del ext[key]
    remove_user_data(user.id)
    del store().users[user.id]
    current_app.logger.warning("account deleted uid=%s", user.id)
    session.clear()      # 不用 end_session()：它會把使用者寫回資料庫
    flash("你的帳號和所有資料都已刪除。")
    return redirect(url_for("main.login"))


# ---------------- JSON API ----------------
@bp.get("/api/me")
@login_required
def api_me():
    return jsonify(id=g.user.id, name=g.user.name, role=g.user.role)


@bp.get("/api/materials/<int:mid>")
@login_required
def api_material(mid: int):
    m = get_material_or_abort(mid)
    return jsonify(id=m.id, title=m.title, owner_id=m.owner_id, pages=len(m.pages))


# ---------------- 管理員：指派角色（RBAC） ----------------
@bp.get("/admin/users")
@role_required("admin")
def admin_users():
    return render_template("admin_users.html", users=store().users.values(), roles=ROLES)


@bp.post("/admin/users/<uid>/role")
@role_required("admin")
def admin_set_role(uid: str):
    role = request.form.get("role", "")
    if uid not in store().users:
        abort(404)
    if role not in ROLES:
        abort(400)
    if uid == g.user.id and role != "admin":
        abort(400, "admin cannot demote themselves")  # 避免系統沒有任何 admin
    old = store().users[uid].role
    store().set_role(uid, role)
    current_app.logger.warning("role change uid=%s %s -> %s by %s", uid, old, role, g.user.id)
    return redirect(url_for("main.admin_users"))


@bp.get("/healthz")
def healthz():
    return {"status": "ok"}
