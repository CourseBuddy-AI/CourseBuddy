"""出題品質回歸測試（Operator / QA：賴，#67）。修正本身是 #70。

守住兩個出過的問題：
  A. 拿頁首、投影片標題出題（例如「第 1 頁：作業系統____」）
  B. 錯誤選項來自講義以外（作業系統的題目出現「激活函數」「梯度下降」）
講義在 tests/fixtures/，LLM 用固定回應，不會連網，結果每次一樣。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import requests

from app.quiz_engine import generate_quiz, make_quiz

FIXTURES = Path(__file__).parent / "fixtures"
LECTURES = ["os_lecture", "nn_lecture"]
SEEDS = range(5)              # 同一份講義重出幾次，選項是隨機抽的
FOREIGN_TO_OS = {"激活函數", "梯度下降"}
PAGE_NO = re.compile(r"第\s*\d+\s*頁")


def load(name: str) -> list[str]:
    text = (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
    return [p.strip() for p in text.split("---PAGE---")]


def headings(pages: list[str]) -> set[str]:
    """每頁的前兩行是頁首與投影片標題（fixtures 就是這樣寫的）。"""
    return {line for p in pages for line in p.splitlines()[:2]}


def word_in(option: str, lecture: str) -> bool:
    """選項至少有一個詞出現在講義裡：英文看單字，中文看相連的兩個字。"""
    text, o = lecture.lower(), option.lower()
    if any(w in text for w in re.findall(r"[a-z]{3,}", o)):
        return True
    cjk = re.findall(r"[一-鿿]", o)
    return o in text or any(a + b in text for a, b in zip(cjk, cjk[1:]))


def stub_quizzes(pages):
    out = [q for seed in SEEDS for q in generate_quiz(pages, n=10, seed=seed)]
    assert out, "講義應該出得了題（沒有題目的話下面的檢查都是空的）"
    return out


def assert_not_from_heading(quiz, pages):
    titles = headings(pages)
    for q in quiz:
        stem = q["question"]
        assert not PAGE_NO.search(stem), f"題幹含頁碼：{stem}"
        filled = stem.replace("_____", q["answer"])
        assert filled not in titles, f"拿頁首標題出題：{stem}"


def assert_distractors_from_lecture(quiz, pages, name):
    lecture = "\n".join(pages)
    if name == "os_lecture":
        leaked = sorted({o for q in quiz for o in q["options"]} & FOREIGN_TO_OS)
        assert not leaked, f"作業系統題目出現別科選項：{'、'.join(leaked)}"
    outside = sorted({o for q in quiz for o in q["options"] if o != q["answer"] and not word_in(o, lecture)})
    assert not outside, f"選項不在講義裡：{'、'.join(outside)}"


# ---------------- 規則式出題 ----------------
@pytest.mark.parametrize("name", LECTURES)
def test_a_no_heading_questions(name):
    pages = load(name)
    assert_not_from_heading(stub_quizzes(pages), pages)


@pytest.mark.parametrize("name", LECTURES)
def test_b_distractors_come_from_lecture(name):
    pages = load(name)
    assert_distractors_from_lecture(stub_quizzes(pages), pages, name)


# ---------------- LLM 出題（固定回應） ----------------
class FakeResp:
    status_code = 200

    def __init__(self, questions):
        self.questions = questions

    def raise_for_status(self):
        pass

    def json(self):
        content = json.dumps({"questions": self.questions}, ensure_ascii=False)
        return {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 100}}


def os_question(stem, options):
    return {"question": stem, "options": options, "answer": options[0], "page": 3, "explanation": "見講義。"}


def test_b_llm_foreign_distractors_are_rejected(monkeypatch):
    reply = [
        os_question("哪一個確保同一時間只有一個行程進入臨界區？", ["互斥鎖", "號誌", "執行緒", "分頁"]),
        os_question("哪一個依照抵達順序執行？", ["先到先服務", "最短工作優先", "輪流排程", "銀行家演算法"]),
        os_question("哪一個保存行程的狀態？", ["行程控制區塊", "虛擬記憶體", "競爭條件", "臨界區"]),
        os_question("哪一個只能用 wait 與 signal 操作？", ["號誌", "激活函數", "梯度下降", "互斥鎖"]),   # 混入別科
    ]
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResp(reply))
    pages = load("os_lecture")
    quiz, source, _ = make_quiz(pages, {"LLM_API_KEY": "test-key", "LLM_MODEL": "test-model"}, n=4)
    assert source == "llm"
    assert_distractors_from_lecture(quiz, pages, "os_lecture")
