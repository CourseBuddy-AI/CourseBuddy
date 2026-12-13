"""LLM 題目的「出自講義第 X 頁」要對得上講義（ai_quiz 的賣點就是頁碼，錯的頁碼比沒有更糟）。

validate_questions(pages=...) 會檢查：答案在 LLM 說的那頁 → 保留；不在 → 改成答案真正出現的頁；
哪一頁都找不到 → 不給頁碼（畫面就不顯示「出自講義第 X 頁」）。
"""
from __future__ import annotations

import json

import requests

from app.quiz_engine import make_quiz, validate_questions, verify_page
from tests.test_features import LLM_CFG, FakeResp

PAGES = [
    "作業系統負責管理 CPU、記憶體與 I/O 裝置。",
    "排程演算法：先到先服務（FCFS）、最短工作優先（SJF）、輪流排程（Round Robin）。",
    "死結（deadlock）的四個必要條件：互斥、持有並等待、不可搶占、循環等待。",
    "銀行家演算法（Banker's algorithm）用來避免死結。",
]
OPTIONS = ["先到先服務", "最短工作優先", "輪流排程", "銀行家演算法"]


def q(answer, page):
    return {"question": "題目", "options": OPTIONS, "answer": answer, "explanation": "", "page": page}


def check(answer, page):
    [out] = validate_questions({"questions": [q(answer, page)]}, n_pages=len(PAGES), n=5, pages=PAGES)
    return out["page"]


def test_correct_page_is_kept():
    assert check("輪流排程", 2) == 2


def test_wrong_page_is_moved_to_where_the_answer_is():
    assert check("銀行家演算法", 2) == 4      # LLM 說第 2 頁，答案其實在第 4 頁
    assert verify_page("round robin", 1, PAGES) == 2   # 英文、大小寫不同也找得到


def test_answer_not_in_material_has_no_page():
    assert verify_page("分頁置換", 2, PAGES) is None


def test_single_characters_elsewhere_do_not_count():
    # 「先」「服」「務」單字散在別頁不算；第 2 頁才有「先到先服務」這個詞
    assert verify_page("先到先服務", 3, PAGES) == 2


def test_nearest_page_wins_when_answer_is_on_several_pages():
    pages = ["死結很重要。", "其他內容。", "其他內容。", "再談死結。"]
    assert verify_page("死結", 3, pages) == 4
    assert verify_page("死結", 2, pages) == 1


def test_without_pages_behaviour_is_unchanged():
    [out] = validate_questions({"questions": [q("銀行家演算法", 2)]}, n_pages=4, n=5)
    assert out["page"] == 2


def test_llm_quiz_page_is_corrected_end_to_end(monkeypatch):
    qs = [q("銀行家演算法", 1), q("輪流排程", 2), q("最短工作優先", 2)]
    payload = {"choices": [{"message": {"content": json.dumps({"questions": qs})}}],
               "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}}
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResp(payload))
    quiz, source, _ = make_quiz(PAGES, LLM_CFG, n=3)
    assert source == "llm"
    assert [x["page"] for x in quiz] == [4, 2, 2]
