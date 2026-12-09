"""講義頁「用 AI 整理這頁」（Developer A）。LLM 一律用假的 requests.post，不打真的 API。"""
import json

import pytest
import requests

from app import create_app, metrics
from app.page_ai import validate_layout
from tests.conftest import As

PAGE1 = "第 3 週：機器學習的三種學習方式。監督式學習使用有標籤的資料，例如用標好「垃圾信 / 正常信」的郵件訓練分類器。"
GOOD = {"title": "第 3 週：機器學習的三種學習方式",
        "sections": [{"heading": "監督式學習",
                      "points": ["使用有標籤的資料", "例如用標好「垃圾信 / 正常信」的郵件訓練分類器"],
                      "table": None}]}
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


def reply(layout, tokens=300):
    return FakeResp({"choices": [{"message": {"content": json.dumps(layout, ensure_ascii=False)}}],
                     "usage": {"prompt_tokens": 200, "completion_tokens": tokens - 200, "total_tokens": tokens}})


@pytest.fixture
def llm_app(tmp_path):
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "FLAGS_FILE": str(tmp_path / "flags.json"), **LLM_CFG})


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []
    state = {"resp": reply(GOOD)}

    def post(url, json, timeout, headers):
        calls.append({"url": url, "body": json, "timeout": timeout})
        r = state["resp"]
        if r == "echo":   # 原樣回傳那一頁的前段文字（一定找得到原文）
            page = json["messages"][1]["content"].removeprefix("<page>\n").split("\n</page>")[0]
            return reply({"sections": [{"points": [page[:40]]}]})
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(requests, "post", post)
    return calls, state


def as_user(app, uid):
    return As(app.test_client(), uid)


def organize(user, mid=1, page=1, js=True):
    kw = {"headers": {"X-CSRF-Token": user.token, "Accept": "application/json"}} if js else {}
    if js:
        return user.c.post(f"/materials/{mid}/pages/{page}/organize", **kw)
    return user.post(f"/materials/{mid}/pages/{page}/organize")


# ---------- 檢查模型輸出 ----------
def test_validate_accepts_reorganized_text():
    out = validate_layout(GOOD, PAGE1)
    assert out["title"] == GOOD["title"] and out["sections"][0]["points"][0] == "使用有標籤的資料"


@pytest.mark.parametrize("bad", [
    {"sections": [{"heading": None, "points": ["強化學習透過獎勵與懲罰學習策略"], "table": None}]},  # 原文沒有
    {"title": "深度學習導論", "sections": [{"points": ["監督式學習"]}]},                               # 標題是編的
    {"sections": [{"table": {"header": ["方法", "說明"], "rows": [["監督式學習", "需要大量 GPU 運算"]]}}]},
    {"sections": []}, {"title": "x"}, [], {"sections": [{"points": {"a": 1}}]},
])
def test_validate_rejects_added_content_or_bad_shape(bad):
    with pytest.raises(ValueError):
        validate_layout(bad, PAGE1)


def test_validate_drops_a_few_invented_items_but_keeps_the_rest():
    raw = {"title": "第 3 週：機器學習的三種學習方式",
           "sections": [{"heading": "監督式學習", "points": ["使用有標籤的資料", "強化學習透過獎勵學習"],
                         "table": {"header": ["例子"], "rows": [[3]]}}]}
    out = validate_layout(raw, PAGE1)
    assert out["sections"][0]["points"] == ["使用有標籤的資料"]          # 原文沒有的那一點被拿掉
    assert out["sections"][0]["table"]["rows"] == [["3"]]                # 數字儲存格轉成文字


def test_failure_reason_is_shown(llm_app, fake_llm):
    _, state = fake_llm
    state["resp"] = FakeResp({}, status=429)
    d = organize(as_user(llm_app, "alice")).get_json()
    assert d["detail"] == "http_429" and "429" in d["message"] and "sk-" not in d["message"]
    state["resp"] = requests.Timeout("slow")
    assert "逾時" in organize(as_user(llm_app, "alice")).get_json()["message"]


def test_validate_caps_sizes():
    src = " ".join(f"item{i}" for i in range(100))
    raw = {"sections": [{"points": [f"item{i}" for i in range(50)]} for _ in range(30)]}
    out = validate_layout(raw, src)
    assert len(out["sections"]) == 12 and all(len(s["points"]) == 20 for s in out["sections"])


# ---------- 路由 ----------
def test_organize_returns_fragment_and_caches(llm_app, fake_llm):
    calls, _ = fake_llm
    alice = as_user(llm_app, "alice")
    r = organize(alice)
    assert r.status_code == 200
    html = r.get_json()["html"]
    assert "AI 整理" in html and "<h4>監督式學習</h4>" in html and "使用有標籤的資料" in html
    assert calls[0]["url"] == "https://llm.invalid/v1/chat/completions"
    assert calls[0]["body"]["messages"][1]["content"].startswith("<page>")
    # 第二次（含重新整理講義頁）直接用存起來的結果
    assert organize(alice).status_code == 200 and len(calls) == 1
    page = alice.get("/materials/1").get_data(as_text=True)
    assert page.count("AI 整理</span>") == 1 and "原始文字" in page
    assert 'action="/materials/1/pages/1/organize"' not in page          # 整理過的頁不再顯示按鈕
    assert 'action="/materials/1/pages/2/organize"' in page


def test_non_js_form_redirects_to_page(llm_app, fake_llm):
    r = organize(as_user(llm_app, "alice"), page=2, js=False)
    assert r.status_code == 302 and r.headers["Location"].endswith("/materials/1#page-2")


def test_records_llm_cost(llm_app, fake_llm):
    organize(as_user(llm_app, "alice"))
    with llm_app.app_context():
        assert metrics.get().cost_today("ai_quiz") > 0


def test_model_html_is_escaped(llm_app, fake_llm):
    _, state = fake_llm
    evil = {"sections": [{"points": ["監督式學習 <script>alert(1)</script>"]}]}
    # 原文裡也有這段（例如講義本身在教 XSS），驗證能過，但輸出必須跳脫
    llm_app.extensions["store"].materials[1].pages[0] = PAGE1 + " <script>alert(1)</script>"
    state["resp"] = reply(evil)
    html = organize(as_user(llm_app, "alice")).get_json()["html"]
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_other_users_material_is_forbidden(llm_app, fake_llm):
    calls, _ = fake_llm
    for uid in ("bob", "admin"):
        assert organize(as_user(llm_app, uid)).status_code == 403
    assert calls == []


def test_requires_login_and_csrf(llm_app, fake_llm):
    calls, _ = fake_llm
    anon = llm_app.test_client()
    assert anon.post("/materials/1/pages/1/organize").status_code in (302, 400, 401)
    alice = as_user(llm_app, "alice")
    assert alice.c.post("/materials/1/pages/1/organize").status_code == 400          # 沒帶 token
    assert calls == []


@pytest.mark.parametrize("page", [0, 4, 99])
def test_page_out_of_range(llm_app, fake_llm, page):
    assert organize(as_user(llm_app, "alice"), page=page).status_code == 404


@pytest.mark.parametrize("resp", [
    FakeResp({}, status=500),
    requests.Timeout("slow"),
    FakeResp({"choices": [{"message": {"content": "不是 JSON"}}]}),
    reply({"sections": [{"points": ["強化學習透過獎勵與懲罰學習策略"]}]}),          # 加了原文沒有的內容
])
def test_failure_falls_back_and_is_not_cached(llm_app, fake_llm, resp):
    calls, state = fake_llm
    state["resp"] = resp
    alice = as_user(llm_app, "alice")
    r = organize(alice)
    assert r.status_code == 503 and r.get_json()["error"] == "failed"
    page = alice.get("/materials/1").get_data(as_text=True)
    assert "AI 整理</span>" not in page and "監督式學習" in page              # 規則排版還在
    state["resp"] = reply(GOOD)
    assert organize(alice).status_code == 200 and len(calls) == 2            # 可以再試


def test_daily_quota(llm_app, fake_llm):
    llm_app.config["PAGE_AI_DAILY_LIMIT"] = 2
    fake_llm[1]["resp"] = "echo"
    alice = as_user(llm_app, "alice")
    assert organize(alice, page=1).status_code == 200
    assert organize(alice, page=2).status_code == 200
    r = organize(alice, page=3)
    assert r.status_code == 429 and r.get_json()["error"] == "quota"
    assert organize(alice, page=1).status_code == 200                       # 整理過的頁不算次數


def test_budget_exhausted(llm_app, fake_llm):
    calls, _ = fake_llm
    llm_app.config["LLM_DAILY_BUDGET_USD"] = 0.0
    alice = as_user(llm_app, "alice")
    with llm_app.test_request_context():
        metrics.record_llm_call(success=True, model="m", input_tokens=1, output_tokens=1,
                                latency_ms=1, cost_usd=0.01)
    r = organize(alice)
    assert r.status_code == 429 and r.get_json()["error"] == "budget" and calls == []


def test_hidden_and_refused_without_llm(app, fake_llm):
    calls, _ = fake_llm
    app.config.update(LLM_API_KEY="", LLM_MODEL="")
    alice = as_user(app, "alice")
    assert "用 AI 整理這頁" not in alice.get("/materials/1").get_data(as_text=True)
    r = organize(alice)
    assert r.status_code == 429 and r.get_json()["error"] == "not_configured" and calls == []
