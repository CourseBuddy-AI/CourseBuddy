"""講義頁「用 AI 整理整份講義」（Developer A）。LLM 一律用假的 requests.post，不打真的 API。"""
import json

import pytest
import requests

from app import create_app, metrics
from app.material_ai import clean_pages, validate_summary
from app.store import SAMPLE_AI_WEEK3
from tests.conftest import As

SOURCE = "\n".join(SAMPLE_AI_WEEK3)
GOOD = {
    "title": "機器學習的三種學習方式",
    "overview": ["監督式學習使用有標籤的資料。"],
    "sections": [{"heading": "監督式學習", "pages": [1],
                  "points": ["使用有標籤的資料", "例如用標好「垃圾信 / 正常信」的郵件訓練分類器"],
                  "table": None}],
}
LLM_CFG = {"LLM_API_KEY": "sk-test-not-real", "LLM_MODEL": "test-model", "LLM_BASE_URL": "https://llm.invalid/v1"}


class FakeResp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            e = requests.HTTPError("boom")
            e.response = self
            raise e

    def json(self):
        return self.payload


def reply(summary, tokens=3000):
    return FakeResp({"choices": [{"message": {"content": json.dumps(summary, ensure_ascii=False)}}],
                     "usage": {"prompt_tokens": tokens - 500, "completion_tokens": 500, "total_tokens": tokens}})


@pytest.fixture
def llm_app(tmp_path):
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "FLAGS_FILE": str(tmp_path / "flags.json"), **LLM_CFG})


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr("app.material_ai.RETRY_DELAYS", (0, 0))


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []
    state = {"resp": reply(GOOD)}

    def post(url, json, timeout, headers):
        calls.append({"url": url, "body": json, "timeout": timeout})
        r = state["resp"]
        if r == "echo":   # 原樣回傳講義第一行（一定找得到原文）
            first = json["messages"][1]["content"].split("\n")[2]
            return reply({"sections": [{"points": [first[:40]]}]})
        if isinstance(r, list):          # 依序回應（測自動重試）
            r = r.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(requests, "post", post)
    return calls, state


def as_user(app, uid):
    return As(app.test_client(), uid)


def summarize(user, mid=1, js=True):
    if js:
        return user.c.post(f"/materials/{mid}/summary",
                           headers={"X-CSRF-Token": user.token, "Accept": "application/json"})
    return user.post(f"/materials/{mid}/summary")


# ---------- 送出前 ----------
def test_clean_pages_drops_headers_and_page_numbers():
    bodies = ["SELECT picks columns.", "WHERE filters rows.", "ORDER BY sorts.", "GROUP BY makes groups."]
    pages = [f"2026/11/11\n{i}\nTopic {t}\nChapter 6 · SQL Queries {i + 1}\n{b}"
             for i, (t, b) in enumerate(zip("ABCD", bodies), start=1)]
    out = clean_pages(pages)
    assert len(out) == 4 and "SQL Queries" not in "".join(out) and "2026/11/11" not in "".join(out)
    assert "SELECT picks columns." in out[0]


# ---------- 檢查模型輸出 ----------
def test_validate_accepts_grounded_summary():
    out = validate_summary(GOOD, SOURCE, 3)
    assert out["sections"][0]["pages"] == [1] and out["overview"] == ["監督式學習使用有標籤的資料。"]


def test_validate_drops_invented_items_and_bad_pages():
    raw = {"overview": ["這份講義介紹深度學習與 GPU 硬體架構。"],                 # 講義沒有 → 拿掉
           "sections": [{"heading": "監督式學習", "pages": [1, 99, "2", "x", True],
                         "points": ["使用有標籤的資料", "例如用標好「垃圾信 / 正常信」的郵件訓練分類器",
                                    "量子電腦使用超導位元"],                       # 講義沒有 → 拿掉
                         "table": {"header": ["學習方式"], "rows": [["監督式學習"], [3]]}}]}
    out = validate_summary(raw, SOURCE + " 3", 3)
    s = out["sections"][0]
    assert out["overview"] == [] and s["pages"] == [1, 2]
    assert s["points"] == ["使用有標籤的資料", "例如用標好「垃圾信 / 正常信」的郵件訓練分類器"]
    assert s["table"]["rows"] == [["監督式學習"], ["3"]]


@pytest.mark.parametrize("bad", [
    {"sections": [{"points": ["量子電腦使用超導位元", "區塊鏈需要礦工驗證"]}]},             # 都是編的
    {"sections": []}, {"title": "x"}, [], {"sections": [{"points": {"a": 1}}]},
    {"sections": [{"heading": "監督式學習", "points": []}]},                           # 只有標題沒內容
])
def test_validate_rejects(bad):
    with pytest.raises(ValueError):
        validate_summary(bad, SOURCE, 3)


def test_validate_caps_sizes():
    src = " ".join(f"item{i}" for i in range(100))
    raw = {"sections": [{"points": [f"item{i}" for i in range(50)]} for _ in range(30)]}
    out = validate_summary(raw, src, 3)
    assert len(out["sections"]) == 15 and all(len(s["points"]) == 10 for s in out["sections"])


# ---------- 路由 ----------
def test_summary_returns_fragment_and_caches(llm_app, fake_llm):
    calls, _ = fake_llm
    alice = as_user(llm_app, "alice")
    r = summarize(alice)
    assert r.status_code == 200
    html = r.get_json()["html"]
    assert "AI 整理" in html and "<h4>監督式學習</h4>" in html and 'href="#page-1"' in html
    doc = calls[0]["body"]["messages"][1]["content"]
    assert doc.startswith("<document>") and "[第 1 頁]" in doc and "[第 3 頁]" in doc   # 整份一起送
    assert 89 < calls[0]["timeout"] <= 90
    assert summarize(alice).status_code == 200 and len(calls) == 1                   # 第二次用存起來的
    page = alice.get("/materials/1").get_data(as_text=True)
    assert page.count("AI 整理</span>") == 1 and "用 AI 整理整份講義" not in page
    assert "第 1 頁" in page and "原始文字" in page                                   # 各頁內容還在


def test_material_page_shows_button_before_summary(llm_app, fake_llm):
    page = as_user(llm_app, "alice").get("/materials/1").get_data(as_text=True)
    assert 'action="/materials/1/summary"' in page and "AI 重點整理" in page
    assert "用 AI 整理這頁" not in page                                              # 不再每頁一個按鈕


def test_long_material_says_how_far_it_got(llm_app, fake_llm):
    _, state = fake_llm
    state["resp"] = "echo"
    llm_app.config["MATERIAL_AI_MAX_CHARS"] = 300
    llm_app.extensions["store"].add_material("長講義", "alice", [f"第 {i} 段內容 " + "文字" * 60 for i in range(10)])
    html = summarize(as_user(llm_app, "alice"), mid=4).get_json()["html"]
    assert "只整理到第" in html and "共 10 頁" in html


def test_non_js_form_redirects(llm_app, fake_llm):
    r = summarize(as_user(llm_app, "alice"), js=False)
    assert r.status_code == 302 and r.headers["Location"].endswith("/materials/1#ai-summary")


def test_records_llm_cost(llm_app, fake_llm):
    summarize(as_user(llm_app, "alice"))
    with llm_app.app_context():
        assert metrics.get().cost_today("ai_quiz") > 0


def test_model_html_is_escaped(llm_app, fake_llm):
    _, state = fake_llm
    llm_app.extensions["store"].materials[1].pages[0] += " <script>alert(1)</script>"
    state["resp"] = reply({"sections": [{"points": ["監督式學習 <script>alert(1)</script>"]}]})
    html = summarize(as_user(llm_app, "alice")).get_json()["html"]
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_other_users_material_is_forbidden(llm_app, fake_llm):
    calls, _ = fake_llm
    for uid in ("bob", "admin"):
        assert summarize(as_user(llm_app, uid)).status_code == 403
    assert calls == []


def test_requires_login_and_csrf(llm_app, fake_llm):
    calls, _ = fake_llm
    assert llm_app.test_client().post("/materials/1/summary").status_code in (302, 400, 401)
    assert as_user(llm_app, "alice").c.post("/materials/1/summary").status_code == 400
    assert calls == []


@pytest.mark.parametrize("resp", [
    FakeResp({}, status=500),
    requests.Timeout("slow"),
    FakeResp({"choices": [{"message": {"content": "不是 JSON"}}]}),
    reply({"sections": [{"points": ["量子電腦使用超導位元運算"]}]}),
])
def test_failure_is_reported_and_not_cached(llm_app, fake_llm, resp):
    calls, state = fake_llm
    state["resp"] = resp
    alice = as_user(llm_app, "alice")
    r = summarize(alice)
    assert r.status_code == 503 and r.get_json()["error"] == "failed" and "原因" in r.get_json()["message"]
    assert "監督式學習" in alice.get("/materials/1").get_data(as_text=True)          # 各頁內容不受影響
    before = len(calls)                                                            # 500 會自動重試，次數不固定
    state["resp"] = reply(GOOD)
    assert summarize(alice).status_code == 200 and len(calls) == before + 1        # 可以再試


def test_retries_when_llm_is_busy(llm_app, fake_llm):
    calls, state = fake_llm
    state["resp"] = [FakeResp({}, status=503), FakeResp({}, status=429), reply(GOOD)]
    assert summarize(as_user(llm_app, "alice")).status_code == 200 and len(calls) == 3


def test_gives_up_after_retries_and_explains(llm_app, fake_llm):
    calls, state = fake_llm
    state["resp"] = FakeResp({}, status=503)
    d = summarize(as_user(llm_app, "alice")).get_json()
    assert len(calls) == 3 and d["detail"] == "http_503" and "太忙" in d["message"]


def test_does_not_retry_bad_key(llm_app, fake_llm):
    calls, state = fake_llm
    state["resp"] = FakeResp({}, status=401)
    assert summarize(as_user(llm_app, "alice")).get_json()["detail"] == "http_401" and len(calls) == 1


def test_failure_reason_is_shown(llm_app, fake_llm):
    _, state = fake_llm
    state["resp"] = FakeResp({}, status=429)
    d = summarize(as_user(llm_app, "alice")).get_json()
    assert d["detail"] == "http_429" and "429" in d["message"] and "sk-" not in d["message"]


def test_daily_quota(llm_app, fake_llm):
    _, state = fake_llm
    state["resp"] = "echo"
    llm_app.config["MATERIAL_AI_DAILY_LIMIT"] = 1
    store = llm_app.extensions["store"]
    m2 = store.add_material("第二份", "alice", ["監督式學習使用有標籤的資料。"])
    alice = as_user(llm_app, "alice")
    assert summarize(alice).status_code == 200
    r = summarize(alice, mid=m2.id)
    assert r.status_code == 429 and r.get_json()["error"] == "quota"
    assert summarize(alice).status_code == 200                                      # 整理過的不算次數


def test_budget_exhausted(llm_app, fake_llm):
    calls, _ = fake_llm
    llm_app.config["LLM_DAILY_BUDGET_USD"] = 0.0
    with llm_app.test_request_context():
        metrics.record_llm_call(success=True, model="m", input_tokens=1, output_tokens=1,
                                latency_ms=1, cost_usd=0.01)
    r = summarize(as_user(llm_app, "alice"))
    assert r.status_code == 429 and r.get_json()["error"] == "budget" and calls == []


def test_hidden_and_refused_without_llm(app, fake_llm):
    calls, _ = fake_llm
    app.config.update(LLM_API_KEY="", LLM_MODEL="")
    alice = as_user(app, "alice")
    assert "AI 重點整理" not in alice.get("/materials/1").get_data(as_text=True)
    r = summarize(alice)
    assert r.status_code == 429 and r.get_json()["error"] == "not_configured" and calls == []
