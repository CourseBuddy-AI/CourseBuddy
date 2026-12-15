"""作答、錯題本，以及兩個實驗功能的路由（負責：Juinn）。

由 app/__init__.py 的 OPTIONAL_MODULES 自動掛上（init_app）。出題邏輯在 quiz_engine.py。

核心功能（一直開著，不放 toggle）
- 出題：POST /materials/<mid>/quiz（LLM 或規則式題目，每人每天有次數上限）
- 作答：POST /quizzes/<qid>/q/<i>，系統記錄對錯；答錯的題進「錯題本」/wrong

ai_quiz（H2）
- ON ：答錯時顯示 AI 解析＋「出自講義第 X 頁」，可「回報解析錯誤」
- OFF：答錯只顯示正確答案
- API：GET  /api/quizzes/<qid>/q/<i>/explanation、POST …/report → @feature_required("ai_quiz")

spaced_reminder（H1）
- ON ：答錯的題排在第 1、3、7 天複習；到期時收到「你有 N 題該複習了」，點進去重做
       第 7 天也答對之後接著「加強複習」：間隔照這題的難易度（ease）拉長（4 天 × ease、再 × ease…），
       超過 MASTERED_DAYS 天就算熟了、離開錯題本；答錯就從第 1 天重來，ease 也降低，之後的間隔拉長得比較慢。
       加強複習不記 review_completed（H1 只看第 1、3、7 天，而且都在第 7 天之後，不影響 7 天回訪率）。
- OFF：錯題只留在錯題本，沒有排程、沒有提醒
- 發送：send_due_reminders()（`flask --app run send-reminders`，或 admin 按 /admin/reminders/run）
  每一則提醒在「發送前」都用 still_on() 再檢查一次 flag，OFF 就不送（TC5）

所有讀寫都在伺服器端檢查：講義用 get_material_or_abort（ABAC），題目與作答紀錄只有出題的人能讀寫。
事件名稱依張的清單，記在賴的 metrics.py（依 flag × on/off/excluded 分組）。
"""
from __future__ import annotations

import copy
import itertools
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from types import SimpleNamespace

import click
from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template,
                   request, url_for)

from . import metrics
from .auth import get_material_or_abort, login_required, role_required
from .flags import enabled_for, feature_required, still_on, variant_of
from .quiz_engine import REVIEW_OFFSETS, llm_configured, make_quiz, review_schedule

bp = Blueprint("features", __name__)

CONFIG_DEFAULTS = {
    "QUIZ_QUESTIONS": 5,          # 每次出幾題（預設值）
    "QUIZ_MAX_QUESTIONS": 30,     # 使用者最多可以選幾題；LLM 要在 LLM_TIMEOUT 內一次回完，太多會超時退回規則式
    "QUIZ_QUESTION_PRESETS": (5, 10, 15, 20, 30),   # 題數輸入框的快速選項
    "QUIZ_DAILY_LIMIT": 20,       # 每人每天最多出題幾次（控制 LLM 成本、防濫用）
    "LLM_BASE_URL": "",           # 空白 = OpenAI；Gemini / Groq 等 OpenAI 相容 API 填自己的網址
    "LLM_USD_PER_1K_TOKENS": 0.0006,
}
# 密鑰與模型只從環境變數讀（本機 .env，CI 由 GitHub Secrets / Variables 注入）
ENV_KEYS = ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL")

# `flask --app run llm-check` 用的兩頁示範講義：實測 LLM 時不需要先上傳 PDF
LLM_CHECK_PAGES = [
    "機器學習分成監督式學習、非監督式學習與強化學習。監督式學習（supervised learning）使用有標籤的資料訓練模型，"
    "例如分類與迴歸。過擬合（overfitting）是指模型把訓練資料的雜訊也記住，導致在新資料上表現變差。",
    "常見避免過擬合的方法有正規化（regularization）、交叉驗證（cross-validation）與 Dropout。"
    "神經網路透過反向傳播（backpropagation）計算梯度，再交給最佳化器（例如 SGD、Adam）更新權重。",
]


# ---------------- 資料（放記憶體；有 DATABASE_URL 時同步寫進 MySQL，見 app/db.py） ----------------
@dataclass
class Quiz:
    id: int
    material_id: int
    owner_id: str
    questions: list[dict]          # question, options, answer, explanation, page, source
    source: str                    # "llm" / "stub"
    created_on: date
    focus_pages: list[int] = field(default_factory=list)   # 弱點練習：只從這幾頁出題（空 = 整份講義）


@dataclass
class Attempt:
    user_id: str
    quiz_id: int
    qi: int
    chosen: str
    correct: bool
    on: date
    ai_quiz: str                   # 作答當下 ai_quiz 的分組（on / off / excluded），H2 用
    spaced_reminder: str           # 作答當下 spaced_reminder 的分組，H1 用


@dataclass
class WrongItem:
    """錯題本的一題。due = 第 1、3、7 天（之後的加強複習會一個一個接在後面）；stage = 已經完成幾次複習。
    ease = 間隔拉長的倍數，每答錯一次少 EASE_LAPSE；lapses = 答錯過幾次（第一次進錯題本不算）。"""
    user_id: str
    quiz_id: int
    qi: int
    wrong_on: date
    due: list[date]
    stage: int = 0
    reminded_on: set[date] = field(default_factory=set)
    ease: float = 2.5
    lapses: int = 0

    @property
    def extra(self) -> bool:
        """第 1、3、7 天的固定複習已經做完，現在是加強複習。"""
        return self.stage >= len(REVIEW_OFFSETS)

    def gap(self) -> int | None:
        """下一次複習和上一次排定日期隔幾天（第 1 次複習回傳 None）。"""
        if self.done or self.stage == 0:
            return None
        return (self.due[self.stage] - self.due[self.stage - 1]).days

    @property
    def done(self) -> bool:
        return self.stage >= len(self.due)

    def next_due(self) -> date | None:
        return None if self.done else self.due[self.stage]

    def is_due(self, today: date) -> bool:
        return not self.done and today >= self.due[self.stage]


EASE_START = 2.5      # 新錯題的 ease
EASE_LAPSE = 0.3      # 每答錯一次 ease 少這麼多
EASE_MIN = 1.3        # ease 最低
MASTERED_DAYS = 60    # 下一次間隔超過這麼多天就算熟了，不再排


def next_interval(item: WrongItem) -> int:
    """加強複習的間隔：上一段間隔 × ease（第一次是第 3→7 天的 4 天）。"""
    last = (item.due[-1] - item.due[-2]).days if len(item.due) >= 2 else REVIEW_OFFSETS[-1]
    return max(1, round(last * item.ease))


def schedule_extra(item: WrongItem, day: date) -> bool:
    """排下一次加強複習（從今天算）。間隔超過 MASTERED_DAYS 就不排，回傳 False（熟了）。"""
    interval = next_interval(item)
    if interval > MASTERED_DAYS:
        return False
    item.due.append(day + timedelta(days=interval))
    return True


class FeatureStore:
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self.quizzes: dict[int, Quiz] = {}
        self.attempts: list[Attempt] = []
        self.wrong: dict[tuple[str, int, int], WrongItem] = {}
        self.reminders_off: set[str] = set()       # 自己按了「關閉提醒」的使用者
        self.inbox: dict[str, list[dict]] = {}     # 已送出的站內提醒（之後可以改成 Email）
        self.quota: Counter = Counter()            # (user_id, date) -> 今天出題次數
        self.feedback: dict[tuple[str, int, int], dict] = {}   # (user_id, quiz_id, qi) -> {"vote": up/down, "reported": bool}（#34）
        self.db = None                             # app/db.py 接上 MySQL 後會設定

    def add_quiz(self, material_id, owner_id, questions, source, on, focus_pages=None) -> Quiz:
        focus = list(focus_pages or [])
        qid = self.db.insert_quiz(material_id, source, on, questions, focus) if self.db else next(self._ids)
        q = Quiz(qid, material_id, owner_id, questions, source, on, focus)
        self.quizzes[q.id] = q
        return q

    def quizzes_of(self, user_id: str, material_id: int | None = None) -> list[Quiz]:
        return [q for q in self.quizzes.values() if q.owner_id == user_id
                and (material_id is None or q.material_id == material_id)]

    def wrong_of(self, user_id: str) -> list[WrongItem]:
        return [w for w in self.wrong.values() if w.user_id == user_id and not w.done]

    def due_of(self, user_id: str, today: date) -> list[WrongItem]:
        return [w for w in self.wrong_of(user_id) if w.is_due(today)]


def fs() -> FeatureStore:
    return current_app.extensions["features"]


def today() -> date:
    """測試可以用 FEATURES_TODAY 模擬「過了幾天」。"""
    return current_app.config.get("FEATURES_TODAY") or date.today()


def users():
    return current_app.extensions["store"].users


# ---------------- 權限 ----------------
def get_quiz_or_abort(qid: int) -> Quiz:
    """題目不存在 404，不是自己的 403（和講義一樣防 IDOR）。"""
    q = fs().quizzes.get(qid)
    if q is None:
        abort(404)
    if g.user is None or q.owner_id != g.user.id:
        current_app.logger.warning("403 IDOR uid=%s quiz=%s owner=%s",
                                   getattr(g.user, "id", None), qid, q.owner_id)
        abort(403)
    return q


def get_question_or_abort(quiz: Quiz, qi: int) -> dict:
    if not 0 <= qi < len(quiz.questions):
        abort(404)
    return quiz.questions[qi]


def has_answered(user_id: str, quiz_id: int, qi: int) -> bool:
    return any(a.user_id == user_id and a.quiz_id == quiz_id and a.qi == qi for a in fs().attempts)


# ---------------- 出題 ----------------
class QuotaExceeded(Exception):
    pass


def question_count(raw) -> int:
    """使用者輸入的題數：1 到 QUIZ_MAX_QUESTIONS 之間；太大就用上限，沒填、亂填、0 或負數用預設值。"""
    cfg = current_app.config
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return cfg["QUIZ_QUESTIONS"]
    if n < 1:
        return cfg["QUIZ_QUESTIONS"]
    return min(n, cfg["QUIZ_MAX_QUESTIONS"])


def create_quiz(material, n: int | None = None, focus_pages: list[int] | None = None) -> Quiz:
    """focus_pages 有給時只從那幾頁出題（弱點練習）。其他頁換成空字串而不是拿掉，頁碼才對得上。"""
    cfg = current_app.config
    n = n or cfg["QUIZ_QUESTIONS"]
    key = (g.user.id, today())
    if fs().quota[key] >= cfg["QUIZ_DAILY_LIMIT"]:
        raise QuotaExceeded
    budget_left = metrics.get().cost_today("ai_quiz") <= cfg["LLM_DAILY_BUDGET_USD"]
    seed = len(fs().quizzes_of(g.user.id, material.id))   # 同一份講義再出一次，選項順序不同
    pages = material.pages
    if focus_pages:
        keep = set(focus_pages)
        pages = [text if no in keep else "" for no, text in enumerate(material.pages, start=1)]
    questions, source, usage = make_quiz(pages, cfg, seed=seed,
                                         n=n, budget_left=budget_left)
    if getattr(material, "kind", "pdf") == "subtitle":     # 影片字幕：解析裡的「講義第 N 頁」換成「影片 12:30」
        from .subtitles import page_label
        for q in questions:
            if q.get("page"):
                q["explanation"] = q.get("explanation", "").replace(f"講義第 {q['page']} 頁",
                                                                     page_label(material, q["page"]))
    fs().quota[key] += 1
    if usage:      # 成功或失敗都記：失敗的呼叫一樣花錢（#35 review）
        metrics.record_llm_call(user=g.user, success=usage["success"],
                                model=usage["gen_ai.request.model"],
                                input_tokens=usage["gen_ai.usage.input_tokens"],
                                output_tokens=usage["gen_ai.usage.output_tokens"],
                                latency_ms=usage["latency_ms"], cost_usd=usage["cost_usd"])
    quiz = fs().add_quiz(material.id, g.user.id, questions, source, today(), focus_pages)
    current_app.logger.info("quiz created uid=%s material=%s quiz=%s source=%s n=%d focus=%s",
                            g.user.id, material.id, quiz.id, source, len(questions), focus_pages or "all")
    return quiz


# ---------------- 作答 ----------------
def apply_answer(store: FeatureStore, a: Attempt, spaced_on: bool) -> tuple[WrongItem | None, bool, bool, bool]:
    """依一筆作答更新錯題本與複習排程。record_answer 和 app/db.py（開機時用作答紀錄重算錯題本）共用。

    回傳 (這題的錯題, 這次是否完成一次複習, 完成的是不是第 1/3/7 天的固定複習, 是否已經熟了)。
    """
    key = (a.user_id, a.quiz_id, a.qi)
    item = store.wrong.get(key)
    review_completed = fixed = mastered = False
    if not a.correct:
        # 新的錯題，或複習時又答錯：從今天重新排第 1、3、7 天；答錯過的題 ease 降低，之後的間隔拉長得比較慢
        new = WrongItem(a.user_id, a.quiz_id, a.qi, a.on, review_schedule(a.on))
        if item is not None:
            new.ease, new.lapses = max(EASE_MIN, item.ease - EASE_LAPSE), item.lapses + 1
        store.wrong[key] = new
        item = new
    elif item is not None and item.is_due(a.on):
        fixed = not item.extra
        item.stage += 1
        review_completed = True
        if item.done and spaced_on:
            mastered = not schedule_extra(item, a.on)
    elif item is not None and not item.done and not spaced_on:
        # OFF 組沒有排程，在錯題本自己重做答對就算訂正完成
        item.stage = len(item.due)
    return item, review_completed, fixed, mastered


def preview_answer(store: FeatureStore, a: Attempt, spaced_on: bool) -> WrongItem | None:
    """這筆作答「之後」這題的錯題狀態，不改 store（給資料庫先寫入用；規則和 apply_answer 完全一樣）。"""
    key = (a.user_id, a.quiz_id, a.qi)
    current = store.wrong.get(key)
    scratch = SimpleNamespace(wrong={key: copy.deepcopy(current)} if current is not None else {})
    item, _, _, _ = apply_answer(scratch, a, spaced_on)
    return item


def remove_material_data(material_id: int) -> list[int]:
    """講義被刪除時，清掉記憶體裡跟它有關的測驗、作答、錯題與回饋（資料庫那邊由 ON DELETE CASCADE 處理）。
    回傳被刪掉的測驗編號。出題次數（quota）不退：刪講義不能換到更多出題次數。"""
    gone = [qid for qid, quiz in fs().quizzes.items() if quiz.material_id == material_id]
    dead = set(gone)
    for qid in gone:
        del fs().quizzes[qid]
    fs().attempts[:] = [a for a in fs().attempts if a.quiz_id not in dead]
    for store_dict in (fs().wrong, fs().feedback):
        for key in [k for k in store_dict if k[1] in dead]:
            del store_dict[key]
    return gone


def remove_user_data(user_id: str) -> None:
    """帳號被刪除時，清掉記憶體裡這個人的作答、錯題、回饋、提醒與出題次數
    （他自己講義的測驗由 remove_material_data 處理；資料庫那邊由 ON DELETE CASCADE 處理）。"""
    fs().attempts[:] = [a for a in fs().attempts if a.user_id != user_id]
    for store_dict in (fs().wrong, fs().feedback):
        for key in [k for k in store_dict if k[0] == user_id]:
            del store_dict[key]
    for key in [k for k in fs().quota if k[0] == user_id]:
        del fs().quota[key]
    fs().inbox.pop(user_id, None)
    fs().reminders_off.discard(user_id)


def record_answer(quiz: Quiz, qi: int, chosen: str) -> dict:
    """記錄對錯、更新錯題本與複習排程，回傳結果（不含解析：解析要看 ai_quiz）。"""
    q = get_question_or_abort(quiz, qi)
    if chosen not in q["options"]:
        abort(400, "choice must be one of the options")
    user, day = g.user, today()
    correct = chosen == q["answer"]
    retry = has_answered(user.id, quiz.id, qi)
    attempt = Attempt(user.id, quiz.id, qi, chosen, correct, day,
                      variant_of("ai_quiz", user), variant_of("spaced_reminder", user))
    spaced_on = enabled_for("spaced_reminder", user)
    if fs().db:
        # 作答和這題錯題本的新狀態寫在同一個 transaction：資料庫的 wrong_items／review_schedule
        # 和畫面上的錯題本一致（含加強複習、對照組提前訂正）。先寫資料庫，失敗就不改記憶體。
        fs().db.insert_attempt(attempt, q["options"].index(chosen) + 1,
                               wrong_item=preview_answer(fs(), attempt, spaced_on))
    fs().attempts.append(attempt)
    if retry:
        # H2：同一題第二次作答的正確率（value 1 = 答對、0 = 答錯）
        metrics.record("question_retry", "ai_quiz", user=user, value=1 if correct else 0)

    item, review_completed, fixed, mastered = apply_answer(fs(), attempt, spaced_on)
    if review_completed and fixed:
        # H1 只算第 1、3、7 天的複習；加強複習不記，實驗數字不變
        metrics.record("review_completed", "spaced_reminder", user=user)
    out = {"correct": correct, "answer": q["answer"], "chosen": chosen,
           "retry": retry, "review_completed": review_completed}
    if spaced_on and item is not None:
        # 只給 ON 組看：下一次複習日期，或已經熟了
        out["next_review"] = item.next_due()
        out["mastered"] = mastered
    return out


def explanation_for(quiz: Quiz, qi: int) -> dict:
    """ai_quiz 的解析＋出處頁碼。呼叫前要先確認使用者在 ON 組（畫面用 flag_on、API 用 feature_required）。"""
    started = time.monotonic()
    q = get_question_or_abort(quiz, qi)
    data = {"explanation": q.get("explanation") or "", "page": q.get("page"),
            "material_id": quiz.material_id, "answer": q["answer"]}
    metrics.record("explanation_shown", "ai_quiz", user=g.user)
    metrics.record("explanation_latency_ms", "ai_quiz", user=g.user,
                   value=round((time.monotonic() - started) * 1000, 1))
    return data


# ---------------- 提醒 ----------------
def send_due_reminders(day: date | None = None) -> dict:
    """把今天到期的複習題通知給使用者。要在 app context 裡呼叫。

    每個人在「發送前」用 still_on() 再檢查 spaced_reminder（排程後 flag 被關掉就不送，記 suppressed）。
    同一題同一天只提醒一次；使用者自己關掉提醒就不送。
    """
    day = day or today()
    result = {"sent": 0, "suppressed": 0, "opted_out": 0}
    by_user: dict[str, list[WrongItem]] = {}
    for w in fs().wrong.values():
        if w.is_due(day) and day not in w.reminded_on:
            by_user.setdefault(w.user_id, []).append(w)
    for uid, items in by_user.items():
        user = users().get(uid)
        if user is None:
            continue
        if uid in fs().reminders_off:
            result["opted_out"] += 1
            continue
        if not still_on("spaced_reminder", user):
            result["suppressed"] += 1
            continue
        for w in items:
            w.reminded_on.add(day)
        fs().inbox.setdefault(uid, []).append({"on": day.isoformat(), "count": len(items)})
        if fs().db:
            fs().db.insert_reminder(uid, day, len(items))
        metrics.record("reminder_sent", "spaced_reminder", user=user)
        result["sent"] += 1
    current_app.logger.info("reminders day=%s %s", day, result)
    return result


def reminder_card() -> dict | None:
    """樣板用：目前使用者的提醒卡片資料；不在 spaced_reminder 實驗組時回 None。"""
    user = g.get("user")
    if user is None or not enabled_for("spaced_reminder", user):
        return None
    due = fs().due_of(user.id, today())
    return {"due": due, "count": len(due), "off": user.id in fs().reminders_off,
            # 卡片上直接顯示題目，學生不用點進去才知道是哪一題（張）
            "rows": [(w, fs().quizzes[w.quiz_id].questions[w.qi]["question"]) for w in due],
            "upcoming": sorted((w for w in fs().wrong_of(user.id) if not w.is_due(today())),
                               key=lambda w: w.next_due())}


# ---------------- H1 / H2 實驗數據 ----------------
def experiment_stats(h1_window_days: int = 7) -> dict:
    """依作答當下的分組算 H1、H2 的成功指標（只算 beta_tester 的 on / off 兩組）。

    h1_window_days：H1 回訪要在答錯後幾天內才算（設計文件是 7 天；demo 前只看得到 3 天的先行指標）。
    """
    out = {"h1_spaced_reminder": {}, "h2_ai_quiz": {}}
    attempts = fs().attempts
    for variant in ("on", "off"):
        # H1：有答錯過的人裡，N 天內「改天回來」重做錯題的比例
        wrong_first: dict[str, date] = {}
        came_back: set[str] = set()
        for a in attempts:
            if a.spaced_reminder != variant:
                continue
            if not a.correct and a.user_id not in wrong_first:
                wrong_first[a.user_id] = a.on
        for a in attempts:
            start = wrong_first.get(a.user_id)
            # 「回來」= 答錯之後的另一天（N 天內）重做了以前答錯的題
            if (start and a.spaced_reminder == variant
                    and start < a.on <= start + timedelta(days=h1_window_days) and _was_wrong_before(a)):
                came_back.add(a.user_id)
        n = len(wrong_first)
        out["h1_spaced_reminder"][variant] = {
            "users_with_wrong": n, "came_back": len(came_back), "window_days": h1_window_days,
            "rate": round(len(came_back) / n, 4) if n else None}

        # H2：第一次答錯的題，第二次作答答對的比例
        firsts: dict[tuple, Attempt] = {}
        seconds: dict[tuple, Attempt] = {}
        for a in attempts:
            k = (a.user_id, a.quiz_id, a.qi)
            if k not in firsts:
                firsts[k] = a
            elif k not in seconds:
                seconds[k] = a
        pairs = [(firsts[k], seconds[k]) for k in seconds
                 if not firsts[k].correct and firsts[k].ai_quiz == variant]
        ok = sum(s.correct for _, s in pairs)
        out["h2_ai_quiz"][variant] = {"retried_after_wrong": len(pairs), "correct_on_retry": ok,
                                      "rate": round(ok / len(pairs), 4) if pairs else None}
    return out


def _was_wrong_before(a: Attempt) -> bool:
    return any(b.user_id == a.user_id and b.quiz_id == a.quiz_id and b.qi == a.qi
               and not b.correct and b.on < a.on for b in fs().attempts)


# =====================================================================
# 頁面路由
# =====================================================================
class NoWeakPages(Exception):
    pass


def weak_focus(m) -> list[int]:
    """弱點練習要考哪幾頁：弱點地圖「最需要加強」的那幾頁（只看這個人自己的作答）。還沒答錯過就丟 NoWeakPages。"""
    wm = weak_map(m)
    if not wm or not wm["weak"]:
        raise NoWeakPages
    return sorted(p["no"] for p in wm["weak"])


@bp.post("/materials/<int:mid>/quiz")
@login_required
def new_quiz(mid: int):
    m = get_material_or_abort(mid)
    try:
        focus = weak_focus(m) if request.form.get("focus") == "weak" else None
    except NoWeakPages:
        flash("這份講義你還沒有答錯過的頁，先用整份講義出題練習看看", "error")
        return redirect(url_for("main.material", mid=mid))
    try:
        quiz = create_quiz(m, question_count(request.form.get("n")), focus)
    except QuotaExceeded:
        flash(f"今天的出題次數已達上限（{current_app.config['QUIZ_DAILY_LIMIT']} 次），明天就能再出題；"
              "已經出好的題目和錯題本還是可以用。", "error")
        return redirect(url_for("main.material", mid=mid))
    if not quiz.questions:
        flash("你最弱的那幾頁抓不到可以出題的內容，用整份講義出題試試" if focus else
              "這份講義抓不到可以出題的內容，換一份有文字的講義試試", "error")
        return redirect(url_for("main.material", mid=mid))
    return redirect(url_for("features.quiz_page", qid=quiz.id))


@bp.get("/quizzes/<int:qid>")
@login_required
def quiz_page(qid: int):
    quiz = get_quiz_or_abort(qid)
    only = request.args.get("q", type=int)
    items = [(i, q) for i, q in enumerate(quiz.questions) if only is None or i == only]
    material = current_app.extensions["store"].materials.get(quiz.material_id)
    return render_template("features/quiz.html", quiz=quiz, items=items, material=material,
                           card=reminder_card())


@bp.post("/quizzes/<int:qid>/q/<int:qi>")
@login_required
def answer_page(qid: int, qi: int):
    quiz = get_quiz_or_abort(qid)
    result = record_answer(quiz, qi, request.form.get("choice", ""))
    show_expl = not result["correct"] and enabled_for("ai_quiz", g.user)
    return render_template("features/result.html", quiz=quiz, qi=qi, q=quiz.questions[qi],
                           result=result, expl=explanation_for(quiz, qi) if show_expl else None,
                           fb=fs().feedback.get((g.user.id, qid, qi), {}), card=reminder_card())


@bp.post("/quizzes/<int:qid>/submit")
@login_required
def submit_all(qid: int):
    """整份送出：表單欄位 choice-<題號>，有作答的題目逐題用 record_answer() 記錄（和一題一題送出完全一樣，
    錯題本、複習排程、H1／H2 指標都照常）；沒作答的題目跳過，列在結果頁上。"""
    quiz = get_quiz_or_abort(qid)
    picked = {i: request.form.get(f"choice-{i}") for i in range(len(quiz.questions))}
    picked = {i: c for i, c in picked.items() if c}
    if not picked:
        flash("還沒有作答任何一題，選好答案後再整份送出", "error")
        return redirect(url_for("features.quiz_page", qid=qid))
    ai_on = enabled_for("ai_quiz", g.user)
    rows = []
    for i, q in enumerate(quiz.questions):
        if i not in picked:
            rows.append({"i": i, "q": q, "result": None, "expl": None})
            continue
        result = record_answer(quiz, i, picked[i])
        expl = explanation_for(quiz, i) if (ai_on and not result["correct"]) else None
        rows.append({"i": i, "q": q, "result": result, "expl": expl})
    answered = [r for r in rows if r["result"]]
    score = sum(1 for r in answered if r["result"]["correct"])
    current_app.logger.info("quiz submitted uid=%s quiz=%s answered=%d correct=%d",
                            g.user.id, qid, len(answered), score)
    return render_template("features/summary.html", quiz=quiz, rows=rows, score=score,
                           answered=len(answered), total=len(quiz.questions), card=reminder_card())


@bp.post("/quizzes/<int:qid>/q/<int:qi>/report")
@feature_required("ai_quiz")
def report_page(qid: int, qi: int):
    """回報解析錯誤（沒有 JS 時的表單）。和回饋按鈕的 kind=report 共用 give_feedback()：
    要先作答、每題只算一次，不然一個人重複送就能把 H2 的回報率護欄灌爆。"""
    recorded, _ = give_feedback(get_quiz_or_abort(qid), qi, "report")
    flash("已回報這則解析，謝謝！" if recorded else "這題已經回報過了")
    return redirect(url_for("features.quiz_page", qid=qid, q=qi))


# AI 解析下方的回饋（#34，畫面：張；事件名稱：賴 #32）。
# 👍／👎 每題只能選一次；「回報解析錯誤」也只能送一次，可以和 👎 一起送。
# 回報同時記 explanation_reported，H2 護欄（回報率）才算得到。
FEEDBACK_EVENTS = {"up": ("ai_feedback_up",), "down": ("ai_feedback_down",),
                   "report": ("ai_report_error", "explanation_reported")}


def give_feedback(quiz: Quiz, qi: int, kind: str) -> tuple[bool, dict]:
    """記一次回饋。回傳 (這次有沒有記到, 這題目前的回饋狀態)；重複送出不會再記。"""
    if kind not in FEEDBACK_EVENTS:
        abort(400, "kind must be up, down or report")
    get_question_or_abort(quiz, qi)
    if not has_answered(g.user.id, quiz.id, qi):
        abort(409, "answer the question first")
    state = fs().feedback.setdefault((g.user.id, quiz.id, qi), {"vote": None, "reported": False})
    if (kind == "report" and state["reported"]) or (kind != "report" and state["vote"]):
        return False, state
    if kind == "report":
        state["reported"] = True
    else:
        state["vote"] = kind
    if fs().db:
        fs().db.save_feedback(g.user.id, quiz.id, qi, state)
    for event in FEEDBACK_EVENTS[kind]:
        metrics.record(event, "ai_quiz", user=g.user)
    return True, state


@bp.post("/quizzes/<int:qid>/q/<int:qi>/feedback")
@feature_required("ai_quiz")
def feedback_page(qid: int, qi: int):
    """表單送出（沒有 JS 時）：記錄後回到那一題；有 JS 時 feedback.js 改打 /api 那支，不換頁。"""
    recorded, _ = give_feedback(get_quiz_or_abort(qid), qi, request.form.get("kind", ""))
    flash("已收到回饋，謝謝！" if recorded else "這題已經回饋過了")
    return redirect(url_for("features.quiz_page", qid=qid, q=qi))


@bp.get("/wrong")
@login_required
def wrong_book():
    """錯題本（題卡版）：依講義分組，每題一張卡，標出「你選的」和正確答案。

    - 你選的答案：取這題最後一次答錯時選的選項。
    - AI 解析＋頁碼：只給 ai_quiz ON 組看（和作答結果頁同一個條件），直接讀題目裡的解析，
      不呼叫 explanation_for()，所以不會多記 explanation_shown，H2 的指標只算作答結果頁。
    - 「該複習」篩選、第 1／3／7 天進度：只給 spaced_reminder ON 組看（OFF 組維持原本只有錯題清單），H1 不受影響。
      有接資料庫時，哪些題「該複習」是查視圖 v_next_review 得到的。
    - ?hide=1 測驗模式：先遮住答案，點「看答案」才展開，適合自己先想一遍再對答案。
    """
    user, day = g.user, today()
    remind_on = enabled_for("spaced_reminder", user)
    ai_on = enabled_for("ai_quiz", user)
    hide = request.args.get("hide") == "1"
    only_due = remind_on and request.args.get("f") == "due"
    try:
        only_mid = int(request.args.get("m", ""))
    except ValueError:
        only_mid = None
    last_wrong = {(a.quiz_id, a.qi): a.chosen for a in fs().attempts
                  if a.user_id == user.id and not a.correct}
    materials = current_app.extensions["store"].materials
    groups: dict[int, dict] = {}
    all_items = sorted(fs().wrong_of(user.id), key=lambda w: (w.wrong_on, w.quiz_id, w.qi), reverse=True)
    # 有接資料庫時，「該複習」直接查視圖 v_next_review（和每天的提醒用同一個定義）；沒接時用記憶體算
    due_keys = (fs().db.due_reviews(user.id, day) if fs().db else
                {(w.quiz_id, w.qi) for w in all_items if w.is_due(day)}) if remind_on else set()

    def is_due(w) -> bool:
        return (w.quiz_id, w.qi) in due_keys

    due_count = sum(1 for w in all_items if is_due(w))
    for w in all_items:
        quiz = fs().quizzes[w.quiz_id]
        m = materials.get(quiz.material_id)
        g_ = groups.setdefault(quiz.material_id, {"id": quiz.material_id, "title": m.title if m else "（講義已刪除）",
                                                   "items": [], "total": 0})
        g_["total"] += 1
        if (only_due and not is_due(w)) or (only_mid is not None and only_mid != quiz.material_id):
            continue
        q = quiz.questions[w.qi]
        g_["items"].append({"w": w, "quiz": quiz, "q": q, "chosen": last_wrong.get((w.quiz_id, w.qi)),
                            "due": is_due(w)})
    return render_template("features/wrong.html", groups=list(groups.values()), total=len(all_items),
                           due_count=due_count, remind_on=remind_on, ai_on=ai_on, hide=hide,
                           only_due=only_due, only_mid=only_mid, card=reminder_card(), today=day)


@bp.get("/review/<int:qid>/<int:qi>")
@feature_required("spaced_reminder")
def review_click(qid: int, qi: int):
    """從提醒點進來重做：記 reminder_clicked，再導到那一題。"""
    get_question_or_abort(get_quiz_or_abort(qid), qi)
    metrics.record("reminder_clicked", "spaced_reminder", user=g.user)
    return redirect(url_for("features.quiz_page", qid=qid, q=qi))


@bp.post("/reminders/off")
@feature_required("spaced_reminder")
def reminders_off():
    fs().reminders_off.add(g.user.id)
    if fs().db:
        fs().db.set_reminders(g.user.id, False)
    metrics.record("reminder_disabled", "spaced_reminder", user=g.user)
    flash("已關閉複習提醒；錯題仍會留在錯題本")
    return redirect(request.referrer if _same_site(request.referrer) else url_for("features.wrong_book"))


@bp.post("/reminders/on")
@feature_required("spaced_reminder")
def reminders_on():
    fs().reminders_off.discard(g.user.id)
    if fs().db:
        fs().db.set_reminders(g.user.id, True)
    flash("已重新開啟複習提醒")
    return redirect(url_for("features.wrong_book"))


def _same_site(url: str | None) -> bool:
    return bool(url) and url.startswith(request.host_url)


# =====================================================================
# JSON API（不回傳答案；答案只在作答之後才給）
# =====================================================================
def _public(quiz: Quiz) -> dict:
    return {"id": quiz.id, "material_id": quiz.material_id, "source": quiz.source,
            "focus_pages": quiz.focus_pages,
            "questions": [{"index": i, "question": q["question"], "options": q["options"]}
                          for i, q in enumerate(quiz.questions)]}


@bp.post("/api/materials/<int:mid>/quiz")
@login_required
def api_new_quiz(mid: int):
    m = get_material_or_abort(mid)
    body = request.get_json(silent=True) or {}
    try:
        focus = weak_focus(m) if body.get("focus", request.form.get("focus")) == "weak" else None
    except NoWeakPages:
        return jsonify(error="no_weak_pages", status=409), 409
    try:
        quiz = create_quiz(m, question_count(body.get("n", request.form.get("n"))), focus)
    except QuotaExceeded:
        return jsonify(error="quota_exceeded", status=429,
                       limit=current_app.config["QUIZ_DAILY_LIMIT"]), 429
    return jsonify(_public(quiz)), 201


@bp.get("/api/quizzes/<int:qid>")
@login_required
def api_quiz(qid: int):
    return jsonify(_public(get_quiz_or_abort(qid)))


@bp.post("/api/quizzes/<int:qid>/q/<int:qi>/answer")
@login_required
def api_answer(qid: int, qi: int):
    quiz = get_quiz_or_abort(qid)
    body = request.get_json(silent=True) or {}
    choice = body.get("choice") if isinstance(body.get("choice"), str) else request.form.get("choice", "")
    return jsonify(record_answer(quiz, qi, choice))


@bp.get("/api/quizzes/<int:qid>/q/<int:qi>/explanation")
@feature_required("ai_quiz")
def api_explanation(qid: int, qi: int):
    quiz = get_quiz_or_abort(qid)
    get_question_or_abort(quiz, qi)
    if not has_answered(g.user.id, qid, qi):
        abort(409, "answer the question first")      # 先作答才看得到解析，不能拿來偷看答案
    return jsonify(explanation_for(quiz, qi))


@bp.post("/api/quizzes/<int:qid>/q/<int:qi>/report")
@feature_required("ai_quiz")
def api_report(qid: int, qi: int):
    """同 report_page：先作答（否則 409）、每題只算一次；重複送出回 recorded=false，不再記事件。"""
    recorded, _ = give_feedback(get_quiz_or_abort(qid), qi, "report")
    return jsonify(ok=True, recorded=recorded)


@bp.post("/api/quizzes/<int:qid>/q/<int:qi>/feedback")
@feature_required("ai_quiz")
def api_feedback(qid: int, qi: int):
    body = request.get_json(silent=True) or {}
    recorded, state = give_feedback(get_quiz_or_abort(qid), qi, str(body.get("kind", "")))
    return jsonify(ok=True, recorded=recorded, vote=state["vote"], reported=state["reported"])


@bp.get("/api/wrong")
@login_required
def api_wrong():
    on = enabled_for("spaced_reminder", g.user)
    return jsonify([{"quiz_id": w.quiz_id, "index": w.qi, "wrong_on": w.wrong_on.isoformat(),
                     **({"next_due": w.next_due().isoformat(), "stage": w.stage, "extra": w.extra,
                         "gap_days": w.gap()} if on else {})}
                    for w in fs().wrong_of(g.user.id)])


@bp.get("/api/reminders")
@feature_required("spaced_reminder")
def api_reminders():
    due = fs().due_of(g.user.id, today())
    return jsonify(count=len(due), off=g.user.id in fs().reminders_off,
                   due=[{"quiz_id": w.quiz_id, "index": w.qi, "due": w.next_due().isoformat()}
                        for w in due],
                   inbox=fs().inbox.get(g.user.id, [])[-10:])


# ---------------- Admin：手動觸發提醒、看實驗數據 ----------------
@bp.post("/admin/reminders/run")
@role_required("admin")
def admin_run_reminders():
    r = send_due_reminders()
    flash(f"提醒：送出 {r['sent']} 人、flag OFF 擋下 {r['suppressed']} 人、自己關閉 {r['opted_out']} 人")
    return redirect(url_for("flags.console"))


@bp.get("/admin/experiment.json")
@role_required("admin")
def admin_experiment():
    return jsonify(experiment_stats())


# ---------------- 弱點地圖：這份講義你哪幾頁最常錯 ----------------
# ChatGPT 每次對話都從零開始；CourseBuddy 記得你每一次作答，所以能指出「你第 3 頁最不熟」。
# 只用這個人自己在這份講義的作答紀錄，不同人互相看不到。不分 flag 組別都顯示（兩組看到的一樣，H1/H2 的比較不受影響）。
WEAK_TOP_N = 3


def weak_map(m) -> dict | None:
    """回傳每頁的作答次數／答錯次數／錯題本還剩幾題，以及最需要加強的幾頁；還沒作答過就回 None。"""
    user = g.get("user")
    if not user:
        return None
    n_pages = max(len(getattr(m, "pages", []) or []), 1)
    quizzes = {q.id: q for q in fs().quizzes_of(user.id, m.id)}
    pages = {i: {"no": i, "answered": 0, "wrong": 0, "open": 0} for i in range(1, n_pages + 1)}

    def page_of(quiz_id, qi):
        p = quizzes[quiz_id].questions[qi].get("page")
        return p if isinstance(p, int) and p in pages else None

    for a in fs().attempts:
        if a.user_id == user.id and a.quiz_id in quizzes and (p := page_of(a.quiz_id, a.qi)):
            pages[p]["answered"] += 1
            pages[p]["wrong"] += 0 if a.correct else 1
    if not any(v["answered"] for v in pages.values()):
        return None
    for w in fs().wrong_of(user.id):
        if w.quiz_id in quizzes and (p := page_of(w.quiz_id, w.qi)):
            pages[p]["open"] += 1
    for v in pages.values():
        v["rate"] = v["wrong"] / v["answered"] if v["answered"] else 0.0
        # level：none 沒考過／ok 全對／1–3 錯誤率由低到高（顏色深淺）
        v["level"] = ("none" if not v["answered"] else "ok" if not v["wrong"]
                      else 3 if v["rate"] >= 0.67 else 2 if v["rate"] >= 0.34 else 1)
    weak = sorted((v for v in pages.values() if v["wrong"]),
                  key=lambda v: (-v["open"], -v["rate"], -v["wrong"], v["no"]))[:WEAK_TOP_N]
    return {"pages": list(pages.values()), "by_page": pages, "weak": weak,
            "answered": sum(v["answered"] for v in pages.values()),
            "wrong": sum(v["wrong"] for v in pages.values())}


# ---------------- Admin：示範用的模擬日期（只限非 production） ----------------
# 錯題提醒要到第 1、3、7 天才會出現，demo 現場和錄影都等不了；資料又只存在記憶體，
# 不能改設定重開。所以讓 admin 在執行中把「今天」往後撥，所有頁面頂端會顯示模擬日期，
# 避免看的人以為是真的日期。production 一律 404，正式環境的日期不能被改。
DEMO_CLOCK_STEPS = (1, 3, 7)


def demo_clock_enabled() -> bool:
    return current_app.config.get("APP_ENV") != "production"


@bp.post("/admin/demo-clock")
@role_required("admin")
def admin_demo_clock():
    if not demo_clock_enabled():
        abort(404)
    action = request.form.get("action", "")
    if action == "reset":
        current_app.config["FEATURES_TODAY"] = None
        flash("已回到真實日期")
    else:
        try:
            days = int(action)
        except ValueError:
            abort(400)
        if days not in DEMO_CLOCK_STEPS:
            abort(400)
        current_app.config["FEATURES_TODAY"] = today() + timedelta(days=days)
        flash(f"模擬日期往後 {days} 天：{today().isoformat()}")
    current_app.logger.warning("demo clock set to %s by %s", current_app.config["FEATURES_TODAY"], g.user.id)
    return redirect(request.referrer if _same_site(request.referrer) else url_for("main.dashboard"))


# ---------------- 掛上 app ----------------
def init_app(app) -> None:
    for k in ENV_KEYS:
        if k not in app.config:            # create_app({...}) 明確給的值（測試用 ""）優先於環境變數
            app.config[k] = os.environ.get(k, "")
    for k, v in CONFIG_DEFAULTS.items():
        app.config.setdefault(k, v)
    app.config.setdefault("LLM_DAILY_BUDGET_USD", 1.00)   # flags.py 也有同一個預設
    app.extensions["features"] = FeatureStore()
    app.register_blueprint(bp)
    from . import anki                    # 匯出到 Anki（app/anki.py）跟著作答功能一起掛上
    anki.init_app(app)
    from . import analysis              # H1/H2 判定（#18），掛在 features 底下，不用改 __init__.py
    analysis.init_app(app)
    app.jinja_env.globals.update(
        quizzes_for=lambda m: fs().quizzes_of(g.user.id, m.id) if g.get("user") else [],
        reminder_card=reminder_card,
        weak_map=weak_map,
        review_offsets=REVIEW_OFFSETS,
        demo_clock=lambda: ({"today": today(), "real": date.today(), "steps": DEMO_CLOCK_STEPS,
                             "simulated": bool(current_app.config.get("FEATURES_TODAY"))}
                            if demo_clock_enabled() else None),
    )

    @app.cli.command("llm-check")
    def llm_check_cmd():
        """用示範講義實測一次 LLM 出題（真的會呼叫 API、花一點點錢）。失敗時結束碼為 1。"""
        cfg = app.config
        if not llm_configured(cfg):
            click.echo("LLM_API_KEY 或 LLM_MODEL 沒有設定，出題會用規則式題目。")
            raise SystemExit(1)
        click.echo(f"model={cfg['LLM_MODEL']} base_url={cfg.get('LLM_BASE_URL') or 'https://api.openai.com/v1'}")
        questions, source, usage = make_quiz(LLM_CHECK_PAGES, cfg, n=cfg["QUIZ_QUESTIONS"])
        if source != "llm":
            click.echo("LLM 呼叫失敗，已退回規則式題目；原因請看上面的 warning log。")
            raise SystemExit(1)
        click.echo(f"OK：{len(questions)} 題，耗時 {usage['latency_ms']} ms，"
                   f"input {usage['gen_ai.usage.input_tokens']} / output {usage['gen_ai.usage.output_tokens']} tokens，"
                   f"約 ${usage['cost_usd']:.5f}，嘗試 {usage['attempts']} 次")
        if usage["latency_ms"] > cfg["H2_MAX_P95_MS"]:
            click.echo(f"注意：出題超過 {cfg['H2_MAX_P95_MS']} ms。解析是出題時一起產生的，"
                       "學生看解析不用再等 LLM，但出題本身會讓使用者等比較久。")
        q = questions[0]
        click.echo(f"範例：{q['question']}\n  選項：{' / '.join(q['options'])}\n  答案：{q['answer']}"
                   f"（第 {q['page']} 頁）\n  解析：{q['explanation']}")

    @app.cli.command("send-reminders")
    def send_reminders_cmd():
        """把今天到期的複習提醒送出去（可以用 cron 每天跑一次）。"""
        click.echo(send_due_reminders())
