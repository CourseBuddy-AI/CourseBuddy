"""
匯出到 Anki。由 app/__init__.py 的 OPTIONAL_MODULES 掛上（init_app）。

ChatGPT 給的題目留在對話裡；CourseBuddy 把你答錯的題目（或整份講義出過的題目）匯成 Anki 可以直接匯入的文字檔，
帶回手機上的閃卡 App 繼續複習。

格式：Anki 2.1.55 以後的「純文字匯入」檔頭（#separator:tab、#html:true、#tags column:3），
每列 正面<TAB>背面<TAB>標籤。內容一律 HTML escape，換行用 <br>，不會被當成 HTML 執行，也不會拆壞欄位。

flag 規則和畫面一樣：AI 解析只匯給 ai_quiz ON 組（不然 OFF 組可以從匯出檔看到解析，H2 會被污染）。
只匯出自己的錯題／自己的講義（講義用 get_material_or_abort 做 ABAC）。
"""
from __future__ import annotations

import html
import re

from flask import Blueprint, Response, current_app, g, request

from .auth import get_material_or_abort, login_required
from .features import fs
from .flags import enabled_for

bp = Blueprint("anki", __name__)

KEYS = "ABCDEFGH"
_TAG_BAD = re.compile(r"[\s\"]+")


def _tag(title: str) -> str:
    """Anki 標籤不能有空白：講義標題的空白換成底線。"""
    return "CourseBuddy::" + (_TAG_BAD.sub("_", title).strip("_")[:60] or "講義")


def card(q: dict, material, with_explanation: bool) -> tuple[str, str]:
    e = html.escape
    front = e(q.get("question", "")) + "<br><br>" + "<br>".join(
        f"{KEYS[i]}. {e(str(o))}" for i, o in enumerate(q.get("options", [])[:len(KEYS)]))
    back = "答案：" + e(str(q.get("answer", "")))
    if with_explanation and q.get("explanation"):
        back += "<br>" + e(q["explanation"])
    if with_explanation and q.get("page"):
        back += "<br>" + e(f"出處：{material.title if material else '講義'} 第 {q['page']} 頁")
    return front, back


def render(rows: list[tuple[str, str, str]]) -> str:
    lines = ["#separator:tab", "#html:true", "#tags column:3"]
    for front, back, tag in rows:
        lines.append("\t".join(x.replace("\t", " ").replace("\r", " ").replace("\n", "<br>")
                               for x in (front, back, tag)))
    return "\n".join(lines) + "\n"


def _download(text: str, name: str) -> Response:
    return Response(text, mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "X-Content-Type-Options": "nosniff"})


@bp.get("/wrong/anki.txt")
@login_required
def export_wrong():
    """錯題本匯出：?m=<講義 id> 只匯那份講義的錯題。"""
    user = g.user
    with_expl = enabled_for("ai_quiz", user)
    try:
        only_mid = int(request.args.get("m", ""))
    except ValueError:
        only_mid = None
    materials = current_app.extensions["store"].materials
    rows, seen = [], set()
    for w in sorted(fs().wrong_of(user.id), key=lambda w: (w.quiz_id, w.qi)):
        quiz = fs().quizzes[w.quiz_id]
        if only_mid is not None and quiz.material_id != only_mid:
            continue
        q = quiz.questions[w.qi]
        if q.get("question") in seen:            # 同一題出現在兩份測驗裡只匯一次
            continue
        seen.add(q.get("question"))
        m = materials.get(quiz.material_id)
        rows.append((*card(q, m, with_expl), _tag(m.title if m else "講義") + " CourseBuddy::錯題"))
    current_app.logger.info("anki export uid=%s kind=wrong cards=%d", user.id, len(rows))
    return _download(render(rows), "coursebuddy-wrong.txt")


@bp.get("/materials/<int:mid>/anki.txt")
@login_required
def export_material(mid: int):
    """這份講義出過的所有題目（自己出的），去掉重複。"""
    m = get_material_or_abort(mid)
    with_expl = enabled_for("ai_quiz", g.user)
    rows, seen = [], set()
    for quiz in fs().quizzes_of(g.user.id, m.id):
        for q in quiz.questions:
            if q.get("question") in seen:
                continue
            seen.add(q.get("question"))
            rows.append((*card(q, m, with_expl), _tag(m.title)))
    current_app.logger.info("anki export uid=%s kind=material material=%s cards=%d", g.user.id, m.id, len(rows))
    return _download(render(rows), f"coursebuddy-material-{m.id}.txt")


def init_app(app) -> None:
    app.register_blueprint(bp)
