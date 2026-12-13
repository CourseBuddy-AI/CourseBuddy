"""實驗資料：模擬模式與快照（負責：陳儀珊，#68）。

為什麼需要：
- 資料只放在記憶體，系統一重開，正式實驗（12/10–12/12）的數字就找不回來。
  → 快照：打開實驗結果頁、按「存一份快照」、或停掉系統時，把 3 天與 7 天的報告寫成 JSON 檔。
- demo 現場沒有真的 beta_tester，實驗頁只會顯示「樣本不足」，看不出分析流程怎麼運作。
  → 模擬模式：產生一批「模擬使用者」的作答與回饋，跑同一套 experiment_stats() / evaluate()。

模擬資料一定要看得出是模擬的：
- 只在非 production 開放（production 一律 404），只有 admin 能按。
- 一旦產生，所有頁面頂端都有「含模擬資料」的橫幅，報告 JSON 和快照都帶 "simulated"。
- 模擬使用者的 id 都是 sim-xx，名字是「模擬使用者 xx」；要清掉就重開系統（資料在記憶體）。
- 模擬參數（各組答對、回來複習的機率）寫在橫幅和報告裡：結論是由這些假設產生的，不是使用者行為。

分組：模擬使用者不看 flags.json，用和 flags.py 一樣的 bucket() 依 rollout 分組（預設 50，同正式實驗），
所以不必為了 demo 去改 flags.json。
"""
from __future__ import annotations

import atexit
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, redirect, request, url_for

from .auth import role_required
from .store import User

bp = Blueprint("experiment_sim", __name__)

SIM_PREFIX = "sim-"
SIM_QUIZ_BASE = 900_000           # 模擬作答用的題組 id，避開真的題組（從 1 開始編）
SIM_QUESTIONS = 5
SIM_DAYS = 3                      # 作答從「今天往前 3 天」開始，H1 才有「改天回來」可以算

# 預設模擬參數。ON / OFF 的差距是「假設」，不是量到的結果；畫面和報告都會原樣列出。
DEFAULT_PARAMS = {
    "users": 40,
    "rollout": 50,
    "seed": 1215,
    "p_first_correct": 0.6,       # 第一次作答答對
    "p_retry": 0.8,               # 答錯後當場按「再做一次」
    "p_retry_correct_on": 0.70,   # H2：ON 組（有 AI 解析）第二次答對
    "p_retry_correct_off": 0.55,  # H2：OFF 組第二次答對
    "p_return_on": 0.60,          # H1：ON 組（有提醒）3 天內回來重做錯題
    "p_return_off": 0.40,         # H1：OFF 組 3 天內回來重做錯題
    "p_feedback_up": 0.55,        # 看到解析後按 👍
    "p_feedback_down": 0.15,      # 看到解析後按 👎
    "p_report": 0.03,             # 看到解析後按「回報解析錯誤」
    "p_disable_reminder": 0.05,   # ON 組關閉提醒
}
LIMITS = {"users": (10, 200), "rollout": (1, 99)}


def sim_enabled() -> bool:
    return current_app.config.get("APP_ENV") != "production"


def sim_info() -> dict | None:
    """目前的模擬參數；沒有產生過模擬資料時是 None。"""
    return current_app.extensions.get("experiment_sim")


# ---------------- 產生模擬資料 ----------------
def simulate(**overrides) -> dict:
    """產生模擬使用者的作答與回饋，回傳用到的參數。要在 app context 裡呼叫。"""
    from . import features, metrics
    from .flags import bucket

    p = {**DEFAULT_PARAMS, **{k: v for k, v in overrides.items() if k in DEFAULT_PARAMS}}
    for k, (lo, hi) in LIMITS.items():
        if not lo <= int(p[k]) <= hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
    if sim_info():
        raise RuntimeError("已經有模擬資料了；要重新產生請先重開系統")

    rng = random.Random(p["seed"])
    store, fs, m = current_app.extensions["store"], features.fs(), metrics.get()
    day0 = features.today() - timedelta(days=SIM_DAYS)

    def group(flag: str, uid: str) -> str:
        return "on" if bucket(flag, uid) < p["rollout"] else "off"

    for i in range(1, int(p["users"]) + 1):
        uid = f"{SIM_PREFIX}{i:02d}"
        store.users[uid] = User(uid, f"模擬使用者 {i:02d}", "beta_tester", f"{uid}@simulated.invalid")
        ai, sr = group("ai_quiz", uid), group("spaced_reminder", uid)
        quiz_id = SIM_QUIZ_BASE + i
        wrong: list[int] = []

        def answer(qi: int, correct: bool, on, _ai=ai, _sr=sr, _uid=uid, _quiz=quiz_id):
            fs.attempts.append(features.Attempt(_uid, _quiz, qi, "simulated", correct, on, _ai, _sr))
            if _ai == "on":
                m.add("request", "ai_quiz", "on", _uid)
            if _sr == "on":
                m.add("request", "spaced_reminder", "on", _uid)

        for qi in range(SIM_QUESTIONS):
            first_ok = rng.random() < p["p_first_correct"]
            answer(qi, first_ok, day0)
            if first_ok:
                continue
            wrong.append(qi)
            if ai == "on":                       # ON 組答錯會看到解析，可以給回饋
                m.add("explanation_shown", "ai_quiz", "on", uid)
                m.add("explanation_latency_ms", "ai_quiz", "on", uid, value=round(rng.uniform(600, 3200), 1))
                r = rng.random()
                vote = ("up" if r < p["p_feedback_up"]
                        else "down" if r < p["p_feedback_up"] + p["p_feedback_down"] else None)
                reported = rng.random() < p["p_report"]
                if vote:
                    m.add(f"ai_feedback_{vote}", "ai_quiz", "on", uid)
                if reported:
                    m.add("ai_report_error", "ai_quiz", "on", uid)
                    m.add("explanation_reported", "ai_quiz", "on", uid)
                if vote or reported:
                    fs.feedback[(uid, quiz_id, qi)] = {"vote": vote, "reported": reported}
            if rng.random() < p["p_retry"]:
                ok = rng.random() < p[f"p_retry_correct_{ai}"]
                answer(qi, ok, day0)
                m.add("question_retry", "ai_quiz", ai, uid, value=1 if ok else 0)

        if not wrong:
            continue
        if sr == "on":
            m.add("reminder_sent", "spaced_reminder", "on", uid)
            if rng.random() < p["p_disable_reminder"]:
                m.add("reminder_disabled", "spaced_reminder", "on", uid)
        if rng.random() < p[f"p_return_{sr}"]:   # 改天回來重做一題以前答錯的題
            back_on = day0 + timedelta(days=rng.randint(1, SIM_DAYS))
            if sr == "on":
                m.add("reminder_clicked", "spaced_reminder", "on", uid)
            answer(rng.choice(wrong), rng.random() < 0.7, back_on)

    info = {**p, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "start_date": day0.isoformat()}
    current_app.extensions["experiment_sim"] = info
    return info


# ---------------- 快照：把報告存成檔案 ----------------
def has_experiment_data() -> bool:
    from . import features
    return any(a.ai_quiz != "excluded" or a.spaced_reminder != "excluded" for a in features.fs().attempts)


def save_snapshot(reason: str) -> Path | None:
    """把 3 天、7 天的報告和回饋數寫成 JSON；還沒有任何 beta_tester 作答時不寫。要在 app context 裡呼叫。"""
    from . import analysis, metrics
    if not has_experiment_data():
        return None
    folder = Path(current_app.config.get("EXPERIMENT_SNAPSHOT_DIR") or "experiment-snapshots")
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    on = metrics.summary()["ai_quiz"]["on"]["events"]
    data = {
        "saved_at": now.isoformat(timespec="seconds"),
        "reason": reason,
        "simulated": sim_info(),
        "ai_feedback": {"up": on["ai_feedback_up"], "down": on["ai_feedback_down"],
                        "report_error": on["ai_report_error"], "explanation_shown": on["explanation_shown"]},
        "report_3d": analysis.report(3),
        "report_7d": analysis.report(7),
    }
    tag = "simulated" if data["simulated"] else "real"
    path = folder / f"experiment-{now.strftime('%Y%m%d-%H%M%S')}-{tag}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return path


# ---------------- 路由（admin，只限非 production） ----------------
@bp.post("/admin/experiment/simulate")
@role_required("admin")
def admin_simulate():
    if not sim_enabled():
        abort(404)
    try:
        info = simulate(users=int(request.form.get("users", DEFAULT_PARAMS["users"])))
    except (ValueError, RuntimeError) as e:
        flash(str(e), "error")
        return redirect(url_for("analysis.admin_experiment", days=3))
    flash(f"已產生 {info['users']} 位模擬使用者的作答（模擬資料，重開系統即清除）")
    return redirect(url_for("analysis.admin_experiment", days=3))


@bp.post("/admin/experiment/snapshot")
@role_required("admin")
def admin_snapshot():
    path = save_snapshot("manual")
    if path:
        flash(f"已存成 {path}")
    else:
        flash("還沒有 beta_tester 的作答，沒有東西可以存", "error")
    return redirect(url_for("analysis.admin_experiment", days=request.form.get("days", "3")))


def init_app(app) -> None:
    app.register_blueprint(bp)
    app.jinja_env.globals["experiment_sim"] = sim_info
    app.jinja_env.globals["experiment_sim_enabled"] = sim_enabled
    # 停掉系統（Ctrl+C）時自動存一份；測試不存，免得每跑一次測試就多一堆檔案
    if not app.testing and app.config.get("EXPERIMENT_SNAPSHOT_ON_EXIT", True):
        def _on_exit():
            try:
                with app.app_context():
                    path = save_snapshot("shutdown")
                if path:
                    print(f"[experiment] 實驗報告已存到 {path}")
            except Exception as e:   # 關機時不要讓例外蓋掉原本的訊息
                print(f"[experiment] 存快照失敗：{e}")
        atexit.register(_on_exit)
