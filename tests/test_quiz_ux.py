"""講義頁頁卡、出題題數、整份送出（使用者實測回饋，Developer A）。"""
import re

import pytest

import app.features as features


def fstore(app):
    return app.extensions["features"]


@pytest.fixture
def spy_n(monkeypatch):
    """記下 make_quiz 收到的題數 n（不改變出題結果）。"""
    seen = []
    real = features.make_quiz

    def spy(pages, cfg, **kw):
        seen.append(kw.get("n"))
        return real(pages, cfg, **kw)
    monkeypatch.setattr(features, "make_quiz", spy)
    return seen


def new_quiz(c, n=None):
    data = {} if n is None else {"n": n}
    r = c.post("/materials/1/quiz", data=data)
    assert r.status_code == 302
    return int(re.search(r"/quizzes/(\d+)", r.headers["Location"]).group(1))


# ---------- 題數 ----------
@pytest.mark.parametrize("n,expected", [(None, 5), ("1", 1), ("7", 7), ("10", 10), ("23", 23), ("30", 30),
                                        (" 12 ", 12), ("31", 30), ("999", 30), ("0", 5), ("-3", 5),
                                        ("abc", 5), ("", 5), ("2.5", 5)])
def test_question_count_is_free_input_within_limit(login, spy_n, n, expected):
    new_quiz(login("alice"), n)
    assert spy_n == [expected]


def test_api_accepts_question_count(login, spy_n):
    alice = login("alice")
    r = alice.api_post("/api/materials/1/quiz", json={"n": 10})
    assert r.status_code == 201 and spy_n == [10]


def test_material_page_offers_question_count(login):
    html = login("alice").get("/materials/1").get_data(as_text=True)
    assert re.search(r'<input type="number" name="n" value="5" min="1" max="30"', html)
    assert all(f'<option value="{c}">' in html for c in (5, 10, 15, 20, 30))
    assert "1–30" in html


# ---------- 整份送出 ----------
def answers_of(app, qid):
    return [q["answer"] for q in fstore(app).quizzes[qid].questions]


def wrong_of(app, qid, i):
    q = fstore(app).quizzes[qid].questions[i]
    return next(o for o in q["options"] if o != q["answer"])


def test_submit_all_records_every_answer(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    ans = answers_of(app, qid)
    assert len(ans) >= 2
    data = {f"choice-{i}": a for i, a in enumerate(ans)}
    data["choice-0"] = wrong_of(app, qid, 0)
    r = alice.post(f"/quizzes/{qid}/submit", data=data)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert f"答對 {len(ans) - 1} / {len(ans)} 題" in body
    mine = [a for a in fstore(app).attempts if a.user_id == "alice" and a.quiz_id == qid]
    assert len(mine) == len(ans)                                  # 每題都記一筆，和一題一題送出一樣
    assert ("alice", qid, 0) in fstore(app).wrong                 # 答錯的進錯題本
    assert not any(k[:2] == ("alice", qid) and k[2] > 0 for k in fstore(app).wrong)


def test_submit_all_partial_lists_unanswered(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    ans = answers_of(app, qid)
    body = alice.post(f"/quizzes/{qid}/submit", data={"choice-1": ans[1]}).get_data(as_text=True)
    assert "答對 1 / 1 題" in body and f"{len(ans) - 1} 題沒有作答" in body and "回去作答" in body
    assert len([a for a in fstore(app).attempts if a.quiz_id == qid]) == 1


def test_submit_all_with_nothing_goes_back_with_message(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    r = alice.post(f"/quizzes/{qid}/submit", data={})
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/quizzes/{qid}")
    assert "還沒有作答任何一題" in alice.get(r.headers["Location"]).get_data(as_text=True)
    assert not [a for a in fstore(app).attempts if a.quiz_id == qid]


def test_submit_all_rejects_choice_not_in_options(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    assert alice.post(f"/quizzes/{qid}/submit", data={"choice-0": "不是選項"}).status_code == 400


def test_submit_all_on_someone_elses_quiz_is_403(app, login):
    qid = new_quiz(login("alice"))
    bob = login("bob")
    ans = answers_of(app, qid)
    assert bob.post(f"/quizzes/{qid}/submit", data={"choice-0": ans[0]}).status_code == 403
    assert not [a for a in fstore(app).attempts if a.quiz_id == qid]


def test_submit_all_needs_csrf(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    r = alice.c.post(f"/quizzes/{qid}/submit", data={"choice-0": answers_of(app, qid)[0]})
    assert r.status_code == 400


def test_submit_all_needs_login(app, login):
    qid = new_quiz(login("alice"))
    r = app.test_client().post(f"/quizzes/{qid}/submit", data={"choice-0": "x"})
    assert r.status_code in (302, 400, 401)
    assert not [a for a in fstore(app).attempts if a.quiz_id == qid]


def test_quiz_page_has_submit_all_and_keeps_single_forms(app, login):
    alice = login("alice")
    qid = new_quiz(alice)
    html = alice.get(f"/quizzes/{qid}").get_data(as_text=True)
    assert f'action="/quizzes/{qid}/submit"' in html and 'id="submit-all"' in html and "quiz.js" in html
    assert 'id="q-0"' in html and 'name="choice"' in html            # 一題一題送出照舊
    assert f'action="/quizzes/{qid}/q/0"' in html


# ---------- 講義頁 ----------
def test_material_page_puts_quiz_panel_before_pages(login):
    html = login("alice").get("/materials/1").get_data(as_text=True)
    assert html.index("用這份講義出題") < html.index('id="page-1"')
    assert "<details>" in html and "第 1 頁" in html and "material.js" in html


def test_material_page_removes_spaces_between_chinese(app, login):
    store = app.extensions["store"]
    m = store.add_material("測試", "alice", ["科 技 政 策 期 末 考\nAI Act 與 NIST 風 險 框 架"])
    html = login("alice").get(f"/materials/{m.id}").get_data(as_text=True)
    assert "科技政策期末考" in html
    assert "AI Act 與 NIST 風險框架" in html          # 英文單字之間的空白保留


def test_tidy_filter():
    from app.routes import tidy
    assert tidy("資 料 庫 系 統") == "資料庫系統"
    assert tidy("SELECT 子 句 retrieves rows") == "SELECT 子句 retrieves rows"
    assert tidy("第一行\n第二行") == "第一行\n第二行"
    assert tidy(None) == ""


# ---------- 講義頁：每頁內容排版 ----------
SQL_PAGES = [
    "2026/11/11\n1\nComparison Operators\n6-3\nChapter 6 · SQL Queries 25\nOperator Meaning Form\n"
    "= A equals B A = B Score = 60\nDefinition\nUse WHERE to keep only rows that meet a condition.\n"
    "Advantages\n1. Matches the user's real need.\n2. The result is more focused.\n"
    "■ SELECT → chooses columns\n■ WHERE → chooses rows",
] + [f"2026/11/11\n{i}\nTopic {i} Title\n6-{i}\nChapter 6 · SQL Queries {25 + 2 * i}\n"
     f"The clause number {i} does something specific in a query." for i in range(2, 6)]


def test_format_pages_hides_headers_and_structures_content():
    from app.routes import format_pages
    p = format_pages(SQL_PAGES)[0]
    texts = [b.get("text") for b in p["blocks"]] + sum([b.get("items", []) for b in p["blocks"]], [])
    assert p["title"] == "Comparison Operators"
    assert not any(t and ("2026/11/11" == t or "Chapter 6" in t or t in ("1", "6-3")) for t in texts)
    subs = [b["text"] for b in p["blocks"] if b["type"] == "sub"]
    assert "Definition" in subs and "Advantages" in subs
    lists = [b["items"] for b in p["blocks"] if b["type"] == "ul"]
    assert ["1. Matches the user's real need.", "2. The result is more focused."] in lists
    assert ["SELECT → chooses columns", "WHERE → chooses rows"] in lists       # ■ 拿掉
    assert "= A equals B A = B Score = 60" in texts                            # 含 = 的行不當小標
    assert p["preview"].startswith("Comparison Operators — ")
    assert "Chapter 6 · SQL Queries 25" in p["raw"]                            # 原始文字還在


def test_format_pages_never_hides_a_whole_page():
    from app.routes import format_pages
    same = [f"Same slide line\nAnother same line {i}" for i in range(4)]
    assert all(p["title"] or p["blocks"] for p in format_pages(same))


def test_format_pages_short_material_keeps_everything():
    from app.routes import format_pages
    p = format_pages(["死結\n死結是指兩個以上的行程互相等待對方釋放資源。"])[0]
    assert p["title"] == "死結"
    assert p["blocks"] == [{"type": "p", "text": "死結是指兩個以上的行程互相等待對方釋放資源。"}]
    assert format_pages([""])[0] == {"title": None, "blocks": [], "preview": "", "raw": ""}


def test_material_page_renders_structure_and_escapes_html(app, login):
    store = app.extensions["store"]
    m = store.add_material("SQL", "alice", SQL_PAGES + ["<script>alert(1)</script> 是 XSS 測試。"])
    html = login("alice").get(f"/materials/{m.id}").get_data(as_text=True)
    assert '<h3 class="page-title">Comparison Operators</h3>' in html
    assert "<h4>Definition</h4>" in html and "<li>WHERE → chooses rows</li>" in html
    assert '<ul class="num"><li>1. Matches' in html
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert "原始文字" in html


# ---------- 一頁印兩張投影片的講義（實際上傳的 SQL 講義格式） ----------
SLIDES_2P = [
    "2026/11/11\n1\nDATABASE SYSTEMS · EMI\nBasic SQL (I)\n資料定義與資料操作語言入門\n"
    "Chiu-Hung Su (蘇秋紅)\nWednesday W6,W7,W8 (13:20-16:20)\nLearning Objectives\nChapter 6 · SQL Queries 2\n"
    "Objective 1\nUse the basic forms of the SELECT statement on \na single table.\nKey terms preview\n"
    "Key term 中文\nprojection 投影運算\nselection (filtering) 篩選\nalias 別名\nwildcard 萬用字元",
    "2026/11/11\n2\nChapter Contents\nChapter 6 · SQL Queries 3\n6-1 Querying a single table\n"
    "6-2 The SELECT clause\nThe SELECT Statement\nChapter 6 · SQL Queries 4\n"
    "SELECT retrieves rows and columns from one or more tables in the\ndatabase.",
    "2026/11/11\n3\nComparison operators\nChapter 6 · SQL Queries 5\nUse comparison operators in WHERE.",
]


def test_format_pages_two_slides_per_page():
    from app.routes import format_pages
    p1, p2, _ = format_pages(SLIDES_2P)
    assert p1["title"] == "DATABASE SYSTEMS · EMI"
    types = [(b["type"], b.get("text")) for b in p1["blocks"]]
    assert ("slide", "Learning Objectives") in types                       # 頁尾前一行 = 第二張投影片的標題
    assert ("p", "Chiu-Hung Su (蘇秋紅)") in types                         # 封面連續短行不當小標
    assert ("sub", "Objective 1") in types
    assert ("p", "Use the basic forms of the SELECT statement on a single table.") in types   # 斷行接回
    table = next(b for b in p1["blocks"] if b["type"] == "table")
    assert table["header"] == ["Key term", "中文"] and table["rows"][0] == ["projection", "投影運算"]
    assert not any("SQL Queries" in (b.get("text") or "") for p in (p1, p2) for b in p["blocks"])
    assert p2["title"] == "Chapter Contents"
    assert p2["blocks"][0] == {"type": "ul", "kind": "num", "items": ["6-1 Querying a single table", "6-2 The SELECT clause"]}
    assert p2["blocks"][1] == {"type": "slide", "text": "The SELECT Statement"}


def test_material_page_renders_slide_titles_and_tables(app, login):
    app.extensions["store"].add_material("SQL", "alice", SLIDES_2P)
    html = login("alice").get("/materials/4").get_data(as_text=True)
    assert '<h3 class="slide-title">Learning Objectives</h3>' in html
    assert "<th>Key term</th>" in html and "<td>投影運算</td>" in html


# ---------- 長講義：AI 出題要讀得到後面的頁 ----------
def test_llm_quiz_reads_whole_long_material(monkeypatch):
    import requests
    from app.quiz_engine import LLMError, _llm_once
    sent = {}

    def fake_post(url, json, timeout, headers):
        sent["doc"] = json["messages"][1]["content"]
        raise requests.ConnectionError("stop here")
    monkeypatch.setattr(requests, "post", fake_post)
    pages = [f"Topic {i}: " + "SQL text " * 550 for i in range(1, 51)]      # 上傳上限：50 頁 × 每頁約 5,000 字
    cfg = {"LLM_API_KEY": "k", "LLM_MODEL": "m"}
    with pytest.raises(LLMError):
        _llm_once(pages, cfg, 5, 10)
    assert "[第 50 頁]" in sent["doc"] and "Topic 50:" in sent["doc"]       # 不另外截斷
    with pytest.raises(LLMError):
        _llm_once(pages, {**cfg, "LLM_MAX_INPUT_CHARS": 12_000}, 5, 10)    # config 可以調回去
    assert "[第 50 頁]" not in sent["doc"]
