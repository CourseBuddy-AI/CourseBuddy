"""監控：依 flag × 分組（on / off / excluded）記錄事件（負責：賴 / Operator・QA）。

分組：
- on        beta_tester，被分到實驗組
- off       beta_tester，沒被分到（對照組）；或 flag 整個關掉
- excluded  student / admin：不在實驗裡，事件另外放，不會汙染對照組

事件：
- Designer（張）定義的：
    spaced_reminder：reminder_sent、reminder_clicked、review_completed、reminder_disabled
    ai_quiz：explanation_shown、question_retry、explanation_reported、explanation_latency_ms
- 系統自動記錄的：
    request / error   feature_required 包住的 API，ON 組請求數與 5xx（錯誤率）
    blocked           flag OFF 或不在實驗組時被 feature_required 擋下（403）
    suppressed        已排程的提醒在發送前檢查 flag 為 OFF，沒有送出
    llm_call          呼叫 LLM（帶 cost_usd、latency_ms）
回饋事件（#32，按鈕在 #34）：
    ai_feedback_up、ai_feedback_down、ai_report_error

用法（Juinn 的 features.py）：
    from app import metrics
    metrics.record("explanation_shown", "ai_quiz", user=g.user)
    metrics.record("explanation_latency_ms", "ai_quiz", user=g.user, value=1830)
    metrics.record_llm_call(user=g.user, model="gpt-4o-mini", input_tokens=1800, output_tokens=600,
                            latency_ms=4120, cost_usd=0.0015, success=True)

log（#32）：logger "coursebuddy.metrics"，一行一筆 JSON。type = request / event / llm_call / slo_alert。
使用者只記雜湊（user_hash），路由記樣板（/quizzes/<int:qid>）不記實際網址；不記 prompt、講義、回答。
黃金指標與 SLO：GET /admin/metrics.json（admin），定義與告警處理見 docs/slo.md。

自動 kill switch（guardrails）：
- ON 組最近 KILL_WINDOW 個請求錯誤率 ≥ KILL_ERROR_RATE（且至少 KILL_MIN_REQUESTS 個）→ 該 flag enabled=false
- ai_quiz 當天 LLM 成本 > LLM_DAILY_BUDGET_USD → ai_quiz enabled=false
觸發者記為 auto:error_rate / auto:llm_budget，寫進 flags.json 的 updated_by 與控制台的變更紀錄。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import statistics
import threading
import time
from collections import Counter, defaultdict, deque
from datetime import date, datetime, timezone

from flask import current_app, g, request

from . import db

DESIGNER_EVENTS = {
    "spaced_reminder": ("reminder_sent", "reminder_clicked", "review_completed", "reminder_disabled"),
    "ai_quiz": ("explanation_shown", "question_retry", "explanation_reported", "explanation_latency_ms",
                "ai_feedback_up", "ai_feedback_down", "ai_report_error"),
}
SYSTEM_EVENTS = ("request", "error", "blocked", "suppressed", "llm_call")
VARIANTS = ("on", "off", "excluded")
LATENCY_EVENTS = {"explanation_latency_ms"}

# 不算進黃金指標：靜態檔與健康檢查探針會把延遲和請求數稀釋掉（log 還是會記）
UNMEASURED_ENDPOINTS = {"static", "main.healthz"}
EXPLANATION_API = "features.api_explanation"
# 作答結果頁（單題、整份送出）也會呼叫 explanation_for()，出錯一樣要算（#41）
EXPLANATION_PAGES = {"features.answer_page", "features.submit_all"}

# SLO：99% 的 AI 解析在 5 秒內成功回應（docs/slo.md）
SLO_TARGET = 0.99
SLI_THRESHOLD_MS = 5000
SLO_MIN_EVENTS = 10          # 長窗格少於這個數量不告警，避免 1/1 = 100% 誤報
# (等級, burn rate 門檻, 長窗格秒數, 短窗格秒數, 處理方式)；兩個窗格都超過才告警
BURN_RULES = (
    ("critical", 14.4, 3600, 300, "立刻關閉 ai_quiz flag"),
    ("high", 6.0, 6 * 3600, 1800, "30 分鐘內查原因，查不到就關閉 ai_quiz flag"),
    ("ticket", 1.0, 3 * 86400, 6 * 3600, "開 issue，下一個工作天處理"),
)

log = logging.getLogger("coursebuddy.metrics")


def _setup_logger() -> None:
    """獨立的 handler：每行只有 JSON 本身，方便之後用工具解析。"""
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def log_json(kind: str, severity: int = logging.INFO, **fields) -> None:
    entry = {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "type": kind, **fields}
    log.log(severity, json.dumps(entry, ensure_ascii=False))


def hash_user(user_id) -> str | None:
    """用 SECRET_KEY 做 HMAC：同一人對得起來，但拿到 log 的人無法用帳號清單反推。"""
    if not user_id:
        return None
    key = str(current_app.config["SECRET_KEY"]).encode()
    return hmac.new(key, str(user_id).encode(), hashlib.sha256).hexdigest()[:16]


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.counts: Counter = Counter()                       # (flag, variant, event) -> 次數
        self.users: defaultdict = defaultdict(set)             # (flag, variant, event) -> 不重複使用者
        self.latency: defaultdict = defaultdict(lambda: deque(maxlen=1000))   # (flag, variant) -> ms
        self.llm_cost: defaultdict = defaultdict(float)        # (flag, variant, date) -> 美元
        self.window: defaultdict = defaultdict(deque)          # flag -> ON 組最近請求是否出錯
        self.llm_latency: defaultdict = defaultdict(lambda: deque(maxlen=1000))   # (flag, variant) -> ms
        self.routes: dict = {}                                 # "GET /path" -> 請求數、4xx、5xx、延遲
        self.llm: Counter = Counter()                          # calls / failures / input_tokens / output_tokens
        self.llm_models: Counter = Counter()                   # request model -> 次數
        self.clock = time.time                                 # 測試可以換掉，模擬時間經過
        self.sli: deque = deque(maxlen=20000)                  # (時間, 是否達標)
        self.firing: set = set()                               # 正在告警的等級

    def add(self, event: str, flag: str, variant: str, user_id: str | None = None,
            value: float | None = None, cost_usd: float | None = None, latency_ms: float | None = None):
        if flag not in DESIGNER_EVENTS:
            raise ValueError(f"unknown flag {flag!r}")
        if event not in DESIGNER_EVENTS[flag] and event not in SYSTEM_EVENTS:
            raise ValueError(f"unknown event {event!r} for flag {flag!r}")
        if variant not in VARIANTS:
            raise ValueError(variant)
        key = (flag, variant, event)
        with self._lock:
            self.counts[key] += 1
            if user_id:
                self.users[key].add(user_id)
            if event in LATENCY_EVENTS and value is not None:
                self.latency[(flag, variant)].append(float(value))
            if event == "llm_call":
                # 出題耗時（數秒）和解析顯示延遲（毫秒）分開，H2 護欄只看後者
                if latency_ms is not None:
                    self.llm_latency[(flag, variant)].append(float(latency_ms))
                self.llm_cost[(flag, variant, date.today())] += float(cost_usd or 0)

    def push_outcome(self, flag: str, error: bool, size: int) -> None:
        with self._lock:
            w = self.window[flag]
            w.append(error)
            while len(w) > size:
                w.popleft()

    def recent_error_rate(self, flag: str) -> tuple[float, int]:
        w = self.window[flag]
        return (sum(w) / len(w) if w else 0.0), len(w)

    def cost_today(self, flag: str) -> float:
        today = date.today()
        return sum(v for (f, _, d), v in self.llm_cost.items() if f == flag and d == today)

    def reset_guard(self, flag: str) -> None:
        with self._lock:
            self.window[flag].clear()

    # ---- 黃金指標 ----
    def add_request(self, route: str, status: int, duration_ms: float) -> None:
        with self._lock:
            r = self.routes.setdefault(route, {"requests": 0, "errors_4xx": 0, "errors_5xx": 0,
                                               "latency": deque(maxlen=1000)})
            r["requests"] += 1
            if 400 <= status < 500:
                r["errors_4xx"] += 1
            elif status >= 500:
                r["errors_5xx"] += 1
            r["latency"].append(duration_ms)

    def http_summary(self) -> dict:
        with self._lock:
            snapshot = {k: (dict(v), list(v["latency"])) for k, v in self.routes.items()}
        out = {}
        for route, (r, lat) in sorted(snapshot.items()):
            n = r["requests"]
            out[route] = {"requests": n,
                          "errors_4xx": r["errors_4xx"], "errors_5xx": r["errors_5xx"],
                          "error_rate_4xx": round(r["errors_4xx"] / n, 4),
                          "error_rate_5xx": round(r["errors_5xx"] / n, 4),
                          "latency_ms_p50": round(statistics.median(lat), 1),
                          "latency_ms_p95": round(_p95(lat), 1)}
        return out

    # ---- LLM 遙測 ----
    def add_llm(self, success: bool, model: str | None, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            self.llm["calls"] += 1
            self.llm["failures"] += 0 if success else 1
            self.llm["input_tokens"] += int(input_tokens or 0)
            self.llm["output_tokens"] += int(output_tokens or 0)
            self.llm_models[model or "unknown"] += 1

    def llm_summary(self) -> dict:
        with self._lock:
            lat = [x for d in self.llm_latency.values() for x in d]
            c, models = dict(self.llm), dict(self.llm_models)
        return {"calls": c.get("calls", 0), "failures": c.get("failures", 0),
                "input_tokens": c.get("input_tokens", 0), "output_tokens": c.get("output_tokens", 0),
                "request_models": models,
                "llm_latency_ms_p50": round(statistics.median(lat)) if lat else None,
                "llm_latency_ms_p95": round(_p95(lat)) if lat else None}

    # ---- SLO ----
    def add_sli(self, good: bool) -> None:
        with self._lock:
            self.sli.append((self.clock(), good))

    def slo_status(self) -> dict:
        now = self.clock()
        with self._lock:
            events = list(self.sli)

        def window(seconds):
            xs = [good for t, good in events if now - t <= seconds]
            bad = sum(not g_ for g_ in xs)
            return len(xs), (bad / len(xs) / (1 - SLO_TARGET) if xs else 0.0)

        alerts = []
        for level, threshold, long_s, short_s, action in BURN_RULES:
            n, long_burn = window(long_s)
            _, short_burn = window(short_s)
            # round：浮點誤差會讓剛好等於門檻的值被判成沒超過
            firing = (n >= SLO_MIN_EVENTS and round(long_burn, 6) >= threshold
                      and round(short_burn, 6) >= threshold)
            alerts.append({"level": level, "burn_rate_threshold": threshold,
                           "long_window_s": long_s, "short_window_s": short_s,
                           "long_burn_rate": round(long_burn, 2), "short_burn_rate": round(short_burn, 2),
                           "events": n, "firing": firing, "action": action})
        good = sum(g_ for _, g_ in events)
        return {"sli": "AI 解析在 5 秒內成功回應的比例", "target": SLO_TARGET,
                "current": round(good / len(events), 4) if events else None,
                "total": len(events), "bad": len(events) - good, "alerts": alerts}

    def summary(self) -> dict:
        out: dict = {}
        today = date.today()
        for flag, events in DESIGNER_EVENTS.items():
            out[flag] = {}
            for v in VARIANTS:
                c = {e: self.counts[(flag, v, e)] for e in (*events, *SYSTEM_EVENTS)}
                lat = list(self.latency[(flag, v)])
                llm_lat = list(self.llm_latency[(flag, v)])
                req = c["request"]
                out[flag][v] = {
                    "events": c,
                    "unique_users": {e: len(self.users[(flag, v, e)]) for e in events},
                    "error_rate": round(c["error"] / req, 4) if req else None,
                    "latency_ms_p50": round(statistics.median(lat)) if lat else None,
                    "latency_ms_p95": round(_p95(lat)) if lat else None,
                    "llm_calls": c["llm_call"],
                    "llm_latency_ms_p50": round(statistics.median(llm_lat)) if llm_lat else None,
                    "llm_latency_ms_p95": round(_p95(llm_lat)) if llm_lat else None,
                    "llm_cost_usd_today": round(self.llm_cost[(flag, v, today)], 4),
                    "blocked": c["blocked"],
                }
        return out


def _p95(xs: list[float]) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]


# ---------------- 模組層級介面 ----------------
def get() -> Metrics:
    return current_app.extensions["metrics"]


def record(event: str, flag: str, user=None, variant: str | None = None, value: float | None = None,
           cost_usd: float | None = None, latency_ms: float | None = None) -> str:
    """記一筆事件，回傳它被算在哪一組。variant 不給時依使用者目前的分組決定。"""
    from .flags import variant_of
    v = variant or variant_of(flag, user)
    uid = getattr(user, "id", None)
    get().add(event, flag, v, uid, value, cost_usd, latency_ms)
    repo = db.get()
    if repo:
        db.best_effort(repo.insert_event, flag, v, event, uid, value)
    log_json("event", event=event, flag=flag, variant=v, user_hash=hash_user(uid),
             value=value, cost_usd=cost_usd, latency_ms=latency_ms)
    if event == "llm_call":
        # 直接呼叫 record("llm_call") 的舊寫法：算一次成功，模型與 token 未知
        if not g.get("_llm_detailed"):
            get().add_llm(True, None, 0, 0)
        _check_budget(flag)
    elif event == "explanation_latency_ms" and value is not None:
        _record_sli(value <= SLI_THRESHOLD_MS)
    return v


def record_llm_call(user=None, *, success: bool = True, model: str | None = None,
                    input_tokens: int = 0, output_tokens: int = 0,
                    latency_ms: float | None = None, cost_usd: float = 0.0, feature: str = "quiz") -> str:
    """features.py 每次呼叫 LLM 後執行一次（成功或失敗都要）。沒有放 prompt / 回答的參數，所以不會被記到。

    和 record("llm_call", ...) 二選一，不要兩個都呼叫。
    """
    get().add_llm(success, model, input_tokens, output_tokens)
    repo = db.get()
    if repo:     # feature：quiz 出題／qa 問答／summary 講義整理（llm_calls 表）
        db.best_effort(repo.insert_llm_call, getattr(user, "id", None), feature, model, input_tokens,
                       output_tokens, latency_ms, cost_usd, success)
    log_json("llm_call", success=success, user_hash=hash_user(getattr(user, "id", None)),
             **{"gen_ai.request.model": model, "gen_ai.usage.input_tokens": input_tokens,
                "gen_ai.usage.output_tokens": output_tokens},
             latency_ms=latency_ms, cost_usd=cost_usd)
    g._llm_detailed = True
    try:
        return record("llm_call", "ai_quiz", user=user, cost_usd=cost_usd, latency_ms=latency_ms)
    finally:
        g._llm_detailed = False


def _record_sli(good: bool) -> None:
    m = get()
    m.add_sli(good)
    _log_new_alerts(m, m.slo_status())


def _log_new_alerts(m: Metrics, status: dict) -> None:
    """只在某個等級「開始」告警時寫一行，避免每個請求都洗版。"""
    started = []
    with m._lock:           # 檢查和寫入要一起做，否則兩個執行緒會各寫一次告警
        for a in status["alerts"]:
            if a["firing"] and a["level"] not in m.firing:
                m.firing.add(a["level"])
                started.append(a)
            elif not a["firing"]:
                m.firing.discard(a["level"])
    for a in started:       # 寫 log 放在 lock 外面
        log_json("slo_alert", logging.ERROR, level=a["level"], burn_rate=a["long_burn_rate"],
                 threshold=a["burn_rate_threshold"], action=a["action"])


def overview() -> dict:
    """GET /admin/metrics.json 的內容：四大黃金指標、LLM 遙測、SLO、各 flag 分組。"""
    m = get()
    budget = current_app.config["LLM_DAILY_BUDGET_USD"]
    spent = m.cost_today("ai_quiz")
    slo = m.slo_status()
    _log_new_alerts(m, slo)
    return {
        "http": m.http_summary(),
        "saturation": {"llm_cost_usd_today": round(spent, 4), "llm_daily_budget_usd": budget,
                       "llm_budget_used_ratio": round(spent / budget, 4) if budget else None},
        "llm": m.llm_summary(),
        "slo": slo,
        "flags": m.summary(),
    }


def record_request(flag: str, user, error: bool) -> None:
    """feature_required 用：ON 組的請求與錯誤，順便檢查錯誤率 guardrail。"""
    record("request", flag, user=user)
    if error:
        record("error", flag, user=user)
    cfg = current_app.config
    m = get()
    m.push_outcome(flag, error, cfg["KILL_WINDOW"])
    rate, n = m.recent_error_rate(flag)
    if n >= cfg["KILL_MIN_REQUESTS"] and rate >= cfg["KILL_ERROR_RATE"]:
        _auto_kill(flag, "auto:error_rate",
                   f"error rate {rate:.0%} over last {n} requests ≥ {cfg['KILL_ERROR_RATE']:.0%}")
        m.reset_guard(flag)


def _check_budget(flag: str) -> None:
    if flag != "ai_quiz":
        return
    budget = current_app.config["LLM_DAILY_BUDGET_USD"]
    spent = get().cost_today(flag)
    if spent > budget:
        _auto_kill(flag, "auto:llm_budget", f"LLM cost today ${spent:.4f} > budget ${budget:.2f}")


def _auto_kill(flag: str, actor: str, reason: str) -> None:
    fs = current_app.extensions["flags"]
    f = fs.get(flag)
    if f is not None and f.enabled:
        fs.kill(flag, actor, reason)
        current_app.logger.error("KILL SWITCH %s triggered by %s: %s", flag, actor, reason)


def summary() -> dict:
    return get().summary()


# ---------------- 每個請求：計時、寫一行 log ----------------
def _start_timer() -> None:
    g._started = time.perf_counter()


def _record_http(resp):
    started = g.get("_started")
    if started is None:
        return resp
    from .flags import KNOWN_FLAGS, variant_of
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    rule = request.url_rule.rule if request.url_rule else "<unmatched>"   # 不記實際網址
    user = g.get("user")
    log_json("request", method=request.method, route=rule, status=resp.status_code,
             duration_ms=duration_ms, user_hash=hash_user(getattr(user, "id", None)),
             variants={f: variant_of(f, user) for f in KNOWN_FLAGS})
    if request.endpoint not in UNMEASURED_ENDPOINTS:
        get().add_request(f"{request.method} {rule}", resp.status_code, duration_ms)
    # 成功的解析由 explanation_latency_ms 記；失敗的在這裡記。
    # 結果頁在 flag OFF／不在實驗組時本來就不顯示解析，那些 5xx 不算解析失敗。
    # API 不看分組：這次的 5xx 可能剛觸發 auto kill switch，看分組會漏掉。
    if resp.status_code >= 500 and (
            request.endpoint == EXPLANATION_API
            or (request.endpoint in EXPLANATION_PAGES and variant_of("ai_quiz", user) == "on")):
        _record_sli(False)
    return resp


def init_app(app) -> None:
    _setup_logger()
    app.extensions["metrics"] = Metrics()
    # 排在最前面：就算後面的 CSRF 檢查直接擋掉，也量得到這個請求
    app.before_request_funcs.setdefault(None, []).insert(0, _start_timer)
    app.after_request(_record_http)
