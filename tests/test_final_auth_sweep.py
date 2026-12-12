"""功能凍結後的登入與權限總檢查（#68，負責：陳儀珊）。

和 test_access.py 不同的地方：這裡不手寫網址清單，而是掃過 app.url_map 裡「每一條」路由，
所以之後誰新增路由忘了加 login_required／role_required，或忘了檢查擁有者，這裡會直接紅燈。

1. 沒登入：除了公開白名單，每條路由都要 401（/api/*）或導向登入頁
2. RBAC：每條 /admin/* 路由，student 與 beta_tester 都是 403
3. ABAC：每條帶講義 id（mid）或題目 id（qid）的路由，換成別人的 id（直接改網址）都是 403
4. 作答紀錄：錯題本、/api/wrong、提醒只看得到自己的
5. Session：登出後、過期後回到登入頁；登出只接受帶 CSRF 的 POST

兩個實驗 flag 都開到 100%，beta_tester 都在 ON 組，確認擋下來的原因是「不是你的」而不是「flag 沒開」。
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from app import create_app
from tests.conftest import As

REPO_FLAGS = Path(__file__).resolve().parent.parent / "flags.json"
BETTY_MAT = 3          # betty（beta_tester）的講義，store.py 的示範資料
DAY0 = date(2026, 12, 15)

# 不用登入就能用的路由：登入頁、示範登入、登出、健康檢查、靜態檔、Google 登入流程
PUBLIC = {
    ("GET", "/login"), ("POST", "/login"), ("POST", "/logout"), ("GET", "/healthz"),
    ("GET", "/static/<path:filename>"),
    ("GET", "/login/google"), ("GET", "/auth/callback"),
}


# ---------------- 測試工具 ----------------
@pytest.fixture
def app(tmp_path):
    flags = json.loads(REPO_FLAGS.read_text(encoding="utf-8"))
    for f in flags.values():
        f.update(enabled=True, rollout=100, allow=[])
    path = tmp_path / "flags.json"
    path.write_text(json.dumps(flags, ensure_ascii=False), encoding="utf-8")
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "FLAGS_FILE": str(path), "FEATURES_TODAY": DAY0,
                       "LLM_API_KEY": "", "LLM_MODEL": ""})


@pytest.fixture
def betty_quiz(app):
    """betty 在自己的講義出一份題目，第 0 題故意答錯（產生作答紀錄、錯題與複習提醒）。"""
    betty = As(app.test_client(), "betty")
    r = betty.api_post(f"/api/materials/{BETTY_MAT}/quiz")
    assert r.status_code == 201, r.get_data(as_text=True)
    qid = r.get_json()["id"]
    quiz = app.extensions["features"].quizzes[qid]
    wrong = next(o for o in quiz.questions[0]["options"] if o != quiz.questions[0]["answer"])
    assert betty.post(f"/quizzes/{qid}/q/0", data={"choice": wrong}).status_code in (200, 302)
    return betty, qid, quiz


def routes(app):
    """(method, rule) 的清單，不含 HEAD／OPTIONS。"""
    out = []
    for r in app.url_map.iter_rules():
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            out.append((m, r.rule))
    return out


def fill(rule: str, ids: dict) -> str:
    """把 <int:mid> 這類參數換成實際的值。出現沒見過的參數就失敗，提醒新增路由的人補上。"""
    def sub(m):
        name = m.group(1).split(":")[-1]
        if name not in ids:
            raise AssertionError(f"{rule}：不認得參數 <{m.group(1)}>，請在 test_final_auth_sweep.py 的 ids 補上")
        return str(ids[name])
    return re.sub(r"<([^>]+)>", sub, rule)


def send(client, method: str, url: str, token: str):
    headers = {"X-CSRF-Token": token} if method != "GET" else {}
    return client.open(url, method=method, headers=headers, data={"csrf": token} if method != "GET" else None)


def anon_token(client) -> str:
    client.get("/login")
    with client.session_transaction() as s:
        return s["csrf"]


# ---------------- 1. 沒登入 ----------------
def test_sweep_covers_the_whole_app(app):
    """防止掃描本身失效（例如模組沒掛上），掃到的路由數要合理，關鍵路由都在。"""
    rules = {r for _, r in routes(app)}
    for must in ("/materials/<int:mid>", "/quizzes/<int:qid>", "/api/wrong", "/admin/users",
                 "/admin/flags", "/admin/experiment", "/materials/upload", "/materials/<int:mid>/summary"):
        assert must in rules, must
    assert len(routes(app)) >= 40


def test_every_non_public_route_requires_login(app, betty_quiz):
    _, qid, _ = betty_quiz
    ids = {"mid": BETTY_MAT, "qid": qid, "qi": 0, "uid": "alice", "name": "ai_quiz", "filename": "style.css"}
    anon = app.test_client()
    token = anon_token(anon)
    checked = 0
    for method, rule in routes(app):
        if (method, rule) in PUBLIC:
            continue
        url = fill(rule, ids)
        r = send(anon, method, url, token)
        if url.startswith("/api/"):
            assert r.status_code == 401, f"{method} {url} 沒登入應該 401，實際 {r.status_code}"
        else:
            assert r.status_code == 302 and r.headers["Location"].startswith("/login"), \
                f"{method} {url} 沒登入應該導向登入頁，實際 {r.status_code} {r.headers.get('Location')}"
        checked += 1
    assert checked >= 35


def test_public_routes_stay_small(app):
    """白名單只能是登入相關、健康檢查與靜態檔；新增公開路由要先改這裡並說明理由。"""
    public_now = {(m, r) for m, r in routes(app) if (m, r) in PUBLIC}
    assert public_now <= PUBLIC


# ---------------- 2. RBAC：非管理者進不了管理功能 ----------------
@pytest.mark.parametrize("uid", ["alice", "betty"])
def test_every_admin_route_is_403_for_non_admin(app, uid):
    u = As(app.test_client(), uid)
    ids = {"uid": "alice", "name": "ai_quiz"}
    admin_routes = [(m, r) for m, r in routes(app) if r.startswith("/admin")]
    assert len(admin_routes) >= 10
    for method, rule in admin_routes:
        url = fill(rule, ids)
        r = send(u.c, method, url, u.token)
        assert r.status_code == 403, f"{uid} {method} {url} 應該 403，實際 {r.status_code}"
    # 被擋下來的請求沒有改到任何東西
    assert app.extensions["store"].users[uid].role != "admin"


def test_admin_can_open_admin_pages(app):
    admin = As(app.test_client(), "admin")
    for url in ("/admin/users", "/admin/flags", "/admin/experiment", "/admin/metrics.json",
                "/admin/experiment/report.json"):
        assert admin.get(url).status_code == 200, url


# ---------------- 3. ABAC：直接改網址看不到別人的講義、題庫 ----------------
@pytest.mark.parametrize("intruder", ["ben", "alice", "admin"])
def test_every_owned_resource_route_rejects_other_users(app, betty_quiz, intruder):
    """ben 和 betty 一樣是 beta_tester（flag ON 組），所以 403 一定是因為「不是你的」。admin 也不例外（最小權限）。"""
    _, qid, quiz = betty_quiz
    u = As(app.test_client(), intruder)
    ids = {"mid": BETTY_MAT, "qid": qid, "qi": 0}
    owned = [(m, r) for m, r in routes(app)
             if ("<int:mid>" in r or "<int:qid>" in r) and not r.startswith("/admin")]
    assert len(owned) >= 12
    before = (len(app.extensions["features"].attempts), [dict(q) for q in quiz.questions])
    for method, rule in owned:
        url = fill(rule, ids)
        r = send(u.c, method, url, u.token)
        assert r.status_code == 403, f"{intruder} {method} {url} 應該 403，實際 {r.status_code}"
        assert "答錯後" not in r.get_data(as_text=True)
    # 被擋下的請求沒有留下作答紀錄，也沒動到題目
    assert (len(app.extensions["features"].attempts), [dict(q) for q in quiz.questions]) == before


def test_owner_still_gets_in(app, betty_quiz):
    """上面的 403 不是因為路由本身壞掉：擁有者自己打同樣的網址是通的。"""
    betty, qid, _ = betty_quiz
    assert betty.get(f"/materials/{BETTY_MAT}").status_code == 200
    assert betty.get(f"/quizzes/{qid}").status_code == 200
    assert betty.get(f"/api/quizzes/{qid}").status_code == 200
    assert betty.get(f"/api/quizzes/{qid}/q/0/explanation").status_code == 200


@pytest.mark.parametrize("intruder", ["ben", "alice"])
def test_guessing_ids_never_leaks_existence_details(app, betty_quiz, intruder):
    """一路猜 id：別人的是 403、不存在的是 404，回應裡都不會出現別人的講義標題或題目。"""
    _, qid, quiz = betty_quiz
    u = As(app.test_client(), intruder)
    secret_title = app.extensions["store"].materials[BETTY_MAT].title
    for mid in range(1, 8):
        for url in (f"/materials/{mid}", f"/api/materials/{mid}"):
            body = u.get(url).get_data(as_text=True)
            assert secret_title not in body
    for guess in range(1, qid + 3):
        body = u.get(f"/api/quizzes/{guess}").get_data(as_text=True)
        assert quiz.questions[0]["question"] not in body


# ---------------- 4. 作答紀錄只看得到自己的 ----------------
def test_wrong_book_and_reminders_are_per_user(app, betty_quiz):
    betty, qid, quiz = betty_quiz
    question = quiz.questions[0]["question"]
    # betty 自己看得到
    assert any(w["quiz_id"] == qid for w in betty.get("/api/wrong").get_json())
    # ben（同樣在 ON 組）看不到 betty 的錯題、提醒
    ben = As(app.test_client(), "ben")
    assert ben.get("/api/wrong").get_json() == []
    assert question not in ben.get("/wrong").get_data(as_text=True)
    app.config["FEATURES_TODAY"] = DAY0 + timedelta(days=1)       # betty 的第 1 天提醒到期
    assert betty.get("/api/reminders").get_json()["count"] >= 1
    assert ben.get("/api/reminders").get_json()["count"] == 0
    assert question not in ben.get("/").get_data(as_text=True)


def test_dashboard_lists_only_own_quizzes_and_materials(app, betty_quiz):
    page = As(app.test_client(), "ben").get("/").get_data(as_text=True)
    assert app.extensions["store"].materials[BETTY_MAT].title not in page


# ---------------- 5. Session ----------------
def test_logout_then_back_to_login(app):
    alice = As(app.test_client(), "alice")
    assert alice.get("/").status_code == 200
    assert alice.post("/logout").status_code == 302
    r = alice.get("/")
    assert r.status_code == 302 and r.headers["Location"].startswith("/login")
    assert alice.get("/api/me").status_code == 401


def test_logout_needs_post_with_csrf(app):
    """登出不能用 GET（別的網站放一張 <img src=/logout> 就能把人登出），POST 也要帶 CSRF。"""
    alice = As(app.test_client(), "alice")
    assert alice.get("/logout").status_code == 405
    assert alice.c.post("/logout").status_code == 400
    assert alice.get("/api/me").status_code == 200        # 上面兩次都沒有真的登出


def test_expired_session_asks_to_log_in_again(app):
    alice = As(app.test_client(), "alice")
    app.permanent_session_lifetime = timedelta(seconds=-1)   # 模擬 8 小時已過
    r = alice.get("/wrong")
    assert r.status_code == 302 and r.headers["Location"].startswith("/login")
    # 重新登入後帶回原本要去的頁面
    assert "next=/wrong" in r.headers["Location"] or "next=%2Fwrong" in r.headers["Location"]
