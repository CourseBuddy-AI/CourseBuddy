"""健康檢查、structured log、黃金指標、LLM 遙測、SLO（負責：賴，issue #32）。"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app import create_app, metrics
from app.analysis import report
from tests.conftest import As

REPO_FLAGS = Path(__file__).resolve().parent.parent / "flags.json"


@pytest.fixture
def app(tmp_path):
    data = json.loads(REPO_FLAGS.read_text(encoding="utf-8"))
    for f in data.values():
        f.update(enabled=True, rollout=100, allow=[])
    p = tmp_path / "flags.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "FLAGS_FILE": str(p), "LLM_API_KEY": "", "LLM_MODEL": ""})


@pytest.fixture
def as_(app):
    return lambda uid: As(app.test_client(), uid)


@pytest.fixture
def logs():
    """收集 coursebuddy.metrics 寫出的每一行（解析成 dict）。"""
    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = Collect()
    logger = logging.getLogger("coursebuddy.metrics")
    logger.addHandler(handler)
    yield lambda: [json.loads(x) for x in lines]
    logger.removeHandler(handler)


def overview(as_):
    r = as_("admin").get("/admin/metrics.json")
    assert r.status_code == 200
    return r.get_json()


def betty(app):
    return app.extensions["store"].users["betty"]


# ---------------- 健康檢查 ----------------
def test_healthz_needs_no_login_and_is_not_measured(client, app, as_):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.get_json() == {"status": "ok"}
    assert "GET /healthz" not in overview(as_)["http"]


# ---------------- structured log ----------------
def test_request_log_is_one_json_line_with_hashed_user(as_, logs):
    c = as_("betty")
    c.get("/api/materials/3?token=do-not-log")
    entry = [e for e in logs() if e["type"] == "request"][-1]
    assert entry["route"] == "/api/materials/<int:mid>"          # 樣板，不是實際網址
    assert entry["status"] == 200 and entry["method"] == "GET"
    assert entry["duration_ms"] >= 0 and entry["time"]
    assert entry["variants"] == {"ai_quiz": "on", "spaced_reminder": "on"}
    assert len(entry["user_hash"]) == 16
    text = json.dumps(entry)
    assert "betty" not in text and "do-not-log" not in text


def test_same_user_same_hash_and_anonymous_has_none(app, client, as_, logs):
    client.get("/login")
    as_("betty").get("/api/me")
    as_("betty").get("/api/me")
    as_("ben").get("/api/me")
    entries = [e for e in logs() if e["type"] == "request"]
    assert entries[0]["user_hash"] is None
    b1, b2, ben = [e["user_hash"] for e in entries if e["route"] == "/api/me"]
    assert b1 == b2 != ben


def test_logs_never_contain_prompt_lecture_or_answer(as_, logs, app):
    c = as_("betty")
    quiz = c.api_post("/api/materials/3/quiz").get_json()
    c.api_post(f"/api/quizzes/{quiz['id']}/q/0/answer", json={"choice": quiz["questions"][0]["options"][0]})
    c.get(f"/api/quizzes/{quiz['id']}/q/0/explanation")
    with app.test_request_context():
        metrics.record_llm_call(user=betty(app), model="m", input_tokens=10, output_tokens=5,
                                latency_ms=900, cost_usd=0.001)
    text = json.dumps(logs(), ensure_ascii=False)
    stored = app.extensions["features"].quizzes[quiz["id"]].questions[0]
    for secret in (app.extensions["store"].materials[3].pages[0], stored["question"], stored["answer"]):
        assert secret not in text


def test_llm_call_cannot_be_given_prompt_or_response(app):
    with app.test_request_context():
        with pytest.raises(TypeError):
            metrics.record_llm_call(prompt="講義內容")


# ---------------- 黃金指標 ----------------
def test_golden_signals_split_4xx_and_5xx(app, as_):
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    c = as_("alice")
    assert c.get("/api/me").status_code == 200
    assert c.get("/api/materials/2").status_code == 403
    assert c.get("/boom").status_code == 500
    assert c.get("/no/such/page-123").status_code == 404
    http = overview(as_)["http"]
    assert http["GET /api/me"]["requests"] == 1
    assert http["GET /api/me"]["latency_ms_p95"] >= http["GET /api/me"]["latency_ms_p50"] >= 0
    m = http["GET /api/materials/<int:mid>"]
    assert (m["errors_4xx"], m["errors_5xx"], m["error_rate_4xx"]) == (1, 0, 1.0)
    assert (http["GET /boom"]["errors_4xx"], http["GET /boom"]["errors_5xx"]) == (0, 1)
    assert http["GET <unmatched>"]["errors_4xx"] == 1            # 亂打的網址不會各佔一列


def test_requests_blocked_by_csrf_are_measured(app, as_):
    c = as_("alice")
    assert c.c.post("/logout").status_code == 400
    assert overview(as_)["http"]["POST /logout"]["errors_4xx"] == 1


def test_overview_is_admin_only(client, as_):
    assert client.get("/admin/metrics.json").status_code in (302, 401)
    assert as_("alice").get("/admin/metrics.json").status_code == 403
    assert as_("betty").get("/admin/metrics.json").status_code == 403


# ---------------- LLM 遙測 ----------------
def test_llm_call_updates_metrics(app, as_, logs):
    with app.test_request_context():
        metrics.record_llm_call(user=betty(app), model="gpt-4o-mini", input_tokens=1800,
                                output_tokens=600, latency_ms=4000, cost_usd=0.2)
        metrics.record_llm_call(user=betty(app), model="gpt-4o-mini", success=False, latency_ms=30000)
    data = overview(as_)
    llm = data["llm"]
    assert (llm["calls"], llm["failures"]) == (2, 1)          # 不會因為內部呼叫 record 而重複算
    assert (llm["input_tokens"], llm["output_tokens"]) == (1800, 600)
    assert llm["request_models"] == {"gpt-4o-mini": 2}
    assert llm["llm_latency_ms_p95"] == 30000
    assert data["saturation"]["llm_budget_used_ratio"] == 0.2
    entry = [e for e in logs() if e["type"] == "llm_call"][0]
    assert entry["gen_ai.request.model"] == "gpt-4o-mini" and entry["success"] is True


def test_plain_llm_call_record_still_counts(app, as_):
    """features.py 目前的寫法（record("llm_call", ...)）也要出現在指標裡。"""
    with app.test_request_context():
        metrics.record("llm_call", "ai_quiz", user=betty(app), cost_usd=0.01, latency_ms=900)
    llm = overview(as_)["llm"]
    assert llm["calls"] == 1 and llm["llm_latency_ms_p50"] == 900


def test_h2_guardrail_p95_ignores_quiz_generation_time(app):
    with app.test_request_context():
        metrics.record("llm_call", "ai_quiz", user=betty(app), latency_ms=10_000)
        metrics.record("explanation_latency_ms", "ai_quiz", user=betty(app), value=5)
        on = metrics.summary()["ai_quiz"]["on"]
        assert on["latency_ms_p95"] == 5
        assert on["llm_latency_ms_p95"] == 10_000
        guard = report()["h2_ai_quiz"]["guardrails"][0]
        assert guard["value"] == 5 and guard["passed"] is True


# ---------------- 回饋事件 ----------------
@pytest.mark.parametrize("event", ["ai_feedback_up", "ai_feedback_down", "ai_report_error"])
def test_feedback_events_are_recorded(app, event):
    with app.test_request_context():
        metrics.record(event, "ai_quiz", user=betty(app))
        assert metrics.summary()["ai_quiz"]["on"]["events"][event] == 1


# ---------------- SLO / burn rate ----------------
def explanations(app, good: int, bad: int):
    with app.test_request_context():
        for ms in [100] * good + [6000] * bad:
            metrics.record("explanation_latency_ms", "ai_quiz", user=betty(app), value=ms)


def firing(app):
    return [a["level"] for a in app.extensions["metrics"].slo_status()["alerts"] if a["firing"]]


@pytest.mark.parametrize("good, bad, expected", [
    (100, 0, []),
    (995, 5, []),                                    # 0.5% 壞：burn 0.5
    (98, 2, ["ticket"]),                             # 2%：burn 2
    (93, 7, ["high", "ticket"]),                     # 7%：burn 7
    (80, 20, ["critical", "high", "ticket"]),        # 20%：burn 20
])
def test_burn_rate_levels(app, good, bad, expected):
    explanations(app, good, bad)
    assert firing(app) == expected


def test_no_alert_with_too_few_events(app):
    explanations(app, 0, 9)
    assert firing(app) == []


def test_alert_stops_when_short_window_recovers(app):
    now = [1_000_000.0]
    app.extensions["metrics"].clock = lambda: now[0]
    explanations(app, 0, 20)
    assert "critical" in firing(app)
    now[0] += 600                      # 10 分鐘後：5 分鐘短窗格裡沒有壞事件
    assert "critical" not in firing(app)


def test_alert_is_logged_once_with_action(app, logs):
    explanations(app, 0, 30)
    alerts = [e for e in logs() if e["type"] == "slo_alert" and e["level"] == "critical"]
    assert len(alerts) == 1 and "ai_quiz" in alerts[0]["action"]


def test_failed_explanation_request_counts_against_slo(app, as_, monkeypatch):
    app.config["PROPAGATE_EXCEPTIONS"] = False
    c = as_("betty")
    quiz = c.api_post("/api/materials/3/quiz").get_json()
    c.api_post(f"/api/quizzes/{quiz['id']}/q/0/answer", json={"choice": quiz["questions"][0]["options"][0]})

    from app import features
    monkeypatch.setattr(features, "explanation_for", lambda *a: 1 / 0)
    assert c.get(f"/api/quizzes/{quiz['id']}/q/0/explanation").status_code == 500
    slo = app.extensions["metrics"].slo_status()
    assert (slo["total"], slo["bad"]) == (1, 1)


# ---------------- #41：結果頁的失敗要算進 SLI、告警不重複寫 ----------------
def _answer_with_failure(app, as_, monkeypatch, submit_all):
    from app import features
    app.config["PROPAGATE_EXCEPTIONS"] = False      # 和正式環境一樣：例外變成 500 回應
    c = as_("betty")
    app.config["FEATURES_TODAY"] = None
    r = c.post("/materials/3/quiz")
    assert r.status_code == 302, r.status_code
    quiz = list(app.extensions["features"].quizzes.values())[-1]
    q = quiz.questions[0]
    wrong = next(o for o in q["options"] if o != q["answer"])

    def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(features, "explanation_for", boom)
    monkeypatch.setattr(features, "reminder_card", boom)      # 解析關閉時也讓結果頁出錯
    if submit_all:
        return c.post(f"/quizzes/{quiz.id}/submit", data={"choice-0": wrong})
    return c.post(f"/quizzes/{quiz.id}/q/0", data={"choice": wrong})


@pytest.mark.parametrize("submit_all", [False, True])
def test_result_page_5xx_counts_as_bad_sli(app, as_, monkeypatch, submit_all):
    assert _answer_with_failure(app, as_, monkeypatch, submit_all).status_code == 500
    assert list(good for _, good in app.extensions["metrics"].sli) == [False]


def test_result_page_5xx_ignored_when_ai_quiz_off(app, as_, monkeypatch):
    from app import flags
    monkeypatch.setattr(flags, "variant_of", lambda flag, user=None: "off")
    assert _answer_with_failure(app, as_, monkeypatch, False).status_code == 500
    assert not app.extensions["metrics"].sli


def test_concurrent_alert_is_logged_once(app, logs):
    import threading
    import time as time_

    class SlowSet(set):                      # 放大「檢查」和「寫入」之間的空隙
        def __contains__(self, x):
            found = super().__contains__(x)
            time_.sleep(0.02)
            return found

    m = app.extensions["metrics"]
    m.firing = SlowSet()
    status = {"alerts": [{"level": "critical", "firing": True, "long_burn_rate": 50,
                          "burn_rate_threshold": 14.4, "action": "x"}]}
    threads = [threading.Thread(target=metrics._log_new_alerts, args=(m, status)) for _ in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len([e for e in logs() if e["type"] == "slo_alert"]) == 1
