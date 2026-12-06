"""Google OIDC 完整流程（Developer A，issue #30）。

test_google_auth.py 直接把 authorize_access_token 換掉，驗證只測到「拿到 userinfo 之後」。
這裡只把連到 Google 的兩個網路請求換成假的（換 token、下載公鑰），
state、nonce、id_token 的簽章／iss／aud／exp 檢查都由 Authlib 真的執行：

    /login/google ──302──▶ Google（帶 state、nonce）
    /auth/callback?code&state ──▶ Authlib 比對 state ──▶ 換 token（假）──▶ 驗 id_token（真）──▶ 登入
"""
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey

from app import create_app

REPO_FLAGS = Path(__file__).resolve().parent.parent / "flags.json"
ISSUER = "https://accounts.google.com"
CLIENT_ID = "fake-id.apps.googleusercontent.com"
GOOGLE_KEY = RSAKey.generate_key(2048, parameters={"kid": "google-test-key"}, private=True)
ATTACKER_KEY = RSAKey.generate_key(2048, parameters={"kid": "google-test-key"}, private=True)


@pytest.fixture
def gapp(tmp_path):
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "GOOGLE_CLIENT_ID": CLIENT_ID, "GOOGLE_CLIENT_SECRET": "fake-secret",
                       "ALLOWED_EMAIL_DOMAIN": "mail.ntust.edu.tw",
                       "ADMIN_EMAILS": "prof@mail.ntust.edu.tw",
                       "BETA_TESTER_EMAILS": "b11233030@mail.ntust.edu.tw",
                       "FLAGS_FILE": str(tmp_path / "flags.json")})


class FakeGoogle:
    """代替 Google：提供 metadata、公鑰，並在換 token 時回傳我們簽的 id_token。"""

    def __init__(self, app, monkeypatch):
        self.claims = {}
        self.sign_key = GOOGLE_KEY
        google = app.extensions["oauth"].google
        monkeypatch.setattr(google, "load_server_metadata", lambda: {
            "issuer": ISSUER,
            "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_endpoint": "https://oauth2.googleapis.com/token",
            "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
            "id_token_signing_alg_values_supported": ["RS256"],
        })
        monkeypatch.setattr(google, "fetch_jwk_set", lambda force=False: {
            "keys": [GOOGLE_KEY.as_dict(private=False)]})
        monkeypatch.setattr(google, "fetch_access_token", self._token)

    def _token(self, **params):
        assert params.get("code") == "fake-code"
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "iat": now, "exp": now + 3600,
                  "sub": "1001", "email": "b11233030@mail.ntust.edu.tw",
                  "email_verified": True, "name": "陳儀珊", "nonce": self.nonce}
        claims.update(self.claims)
        claims = {k: v for k, v in claims.items() if v is not None}
        id_token = jwt.encode({"alg": "RS256", "kid": "google-test-key"}, claims, self.sign_key)
        return {"access_token": "fake-access", "token_type": "Bearer", "id_token": id_token}

    def start(self, client):
        """按「使用學校 Google 帳號登入」，回傳 Google 收到的 state；nonce 記下來給 id_token 用。"""
        r = client.get("/login/google")
        assert r.status_code == 302
        q = parse_qs(urlparse(r.headers["Location"]).query)
        self.nonce = q["nonce"][0]
        return q["state"][0]


def callback(client, state):
    return client.get(f"/auth/callback?code=fake-code&state={state}")


def logged_in_uid(client):
    with client.session_transaction() as s:
        return s.get("uid")


# ---------- 導向 Google ----------
def test_login_google_redirect_has_state_nonce_and_domain_hint(gapp, monkeypatch):
    FakeGoogle(gapp, monkeypatch)
    loc = urlparse(gapp.test_client().get("/login/google").headers["Location"])
    q = parse_qs(loc.query)
    assert loc.netloc == "accounts.google.com"
    assert q["redirect_uri"] == ["http://localhost/auth/callback"]
    assert q["scope"] == ["openid email profile"] and q["response_type"] == ["code"]
    assert len(q["state"][0]) >= 20 and len(q["nonce"][0]) >= 20
    assert q["hd"] == ["mail.ntust.edu.tw"]


def test_each_login_gets_new_state_and_nonce(gapp, monkeypatch):
    g = FakeGoogle(gapp, monkeypatch)
    c = gapp.test_client()
    s1, n1 = g.start(c), g.nonce
    s2, n2 = g.start(c), g.nonce
    assert s1 != s2 and n1 != n2


# ---------- 正常登入 ----------
def test_full_login_with_real_id_token_validation(gapp, monkeypatch):
    g = FakeGoogle(gapp, monkeypatch)
    c = gapp.test_client()
    r = callback(c, g.start(c))
    assert r.status_code == 302 and r.headers["Location"] == "/"
    me = c.get("/api/me").get_json()
    assert me["id"] == "google:1001" and me["role"] == "beta_tester"


@pytest.mark.parametrize("sub,email,role", [
    ("2001", "prof@mail.ntust.edu.tw", "admin"),
    ("2002", "b11233030@mail.ntust.edu.tw", "beta_tester"),
    ("2003", "b11299999@mail.ntust.edu.tw", "student"),
])
def test_role_assignment_through_full_flow(gapp, monkeypatch, sub, email, role):
    g = FakeGoogle(gapp, monkeypatch)
    g.claims = {"sub": sub, "email": email}
    c = gapp.test_client()
    assert callback(c, g.start(c)).status_code == 302
    assert c.get("/api/me").get_json()["role"] == role


def test_google_login_rotates_session(gapp, monkeypatch):
    # 防 session fixation：登入前塞進去的 session 內容，登入後不能還在
    g = FakeGoogle(gapp, monkeypatch)
    c = gapp.test_client()
    state = g.start(c)
    with c.session_transaction() as s:
        s["planted_by_attacker"] = "x"
    callback(c, state)
    with c.session_transaction() as s:
        assert "planted_by_attacker" not in s
        assert not any(k.startswith("_state_google_") for k in s)   # 用過的 state 也清掉
        assert s["uid"] == "google:1001"


# ---------- state ----------
def test_wrong_state_is_401(gapp, monkeypatch):
    g = FakeGoogle(gapp, monkeypatch)
    c = gapp.test_client()
    g.start(c)
    r = callback(c, "attacker-made-state")
    assert r.status_code == 401 and logged_in_uid(c) is None


def test_state_from_another_browser_is_401(gapp, monkeypatch):
    # login CSRF：攻擊者把自己的 callback 網址丟給受害者，受害者的 session 裡沒有這個 state
    g = FakeGoogle(gapp, monkeypatch)
    attacker, victim = gapp.test_client(), gapp.test_client()
    state = g.start(attacker)
    assert callback(victim, state).status_code == 401
    assert logged_in_uid(victim) is None


def test_state_cannot_be_replayed(gapp, monkeypatch):
    g = FakeGoogle(gapp, monkeypatch)
    c = gapp.test_client()
    state = g.start(c)
    assert callback(c, state).status_code == 302
    c.post("/logout", data={"csrf": _csrf(c)})
    assert callback(c, state).status_code == 401


def test_google_error_param_is_401(gapp, monkeypatch):
    FakeGoogle(gapp, monkeypatch)
    r = gapp.test_client().get("/auth/callback?error=access_denied")   # 使用者在 Google 按取消
    assert r.status_code == 401


# ---------- id_token ----------
@pytest.mark.parametrize("claims", [
    {"nonce": "replayed-nonce"},                       # nonce 不符（重放別次登入的 id_token）
    {"aud": "someone-elses-client.apps.googleusercontent.com"},   # 發給別的 app 的 token
    {"iss": "https://evil.example.com"},               # 不是 Google 簽發
    {"exp": int(time.time()) - 3600},                  # 過期（超過 120 秒容許誤差）
])
def test_invalid_id_token_claims_are_401(gapp, monkeypatch, claims):
    g = FakeGoogle(gapp, monkeypatch)
    g.claims = claims
    c = gapp.test_client()
    assert callback(c, g.start(c)).status_code == 401
    assert logged_in_uid(c) is None


def test_id_token_signed_with_other_key_is_401(gapp, monkeypatch):
    g = FakeGoogle(gapp, monkeypatch)
    g.sign_key = ATTACKER_KEY          # kid 一樣，但不是 Google 的私鑰
    c = gapp.test_client()
    assert callback(c, g.start(c)).status_code == 401


# ---------- email_verified、網域：403 並顯示中文說明 ----------
@pytest.mark.parametrize("verified", [False, "true", None])
def test_unverified_email_is_403_with_explanation(gapp, monkeypatch, verified):
    g = FakeGoogle(gapp, monkeypatch)
    g.claims = {"email_verified": verified}
    c = gapp.test_client()
    r = callback(c, g.start(c))
    assert r.status_code == 403 and logged_in_uid(c) is None
    assert "還沒有通過驗證" in r.get_data(as_text=True)


@pytest.mark.parametrize("email", ["someone@gmail.com", "evil@fakemail.ntust.edu.tw",
                                   "b11233030@mail.ntust.edu.tw.evil.com"])
def test_wrong_domain_is_403_with_explanation(gapp, monkeypatch, email):
    g = FakeGoogle(gapp, monkeypatch)
    g.claims = {"email": email}
    c = gapp.test_client()
    r = callback(c, g.start(c))
    body = r.get_data(as_text=True)
    assert r.status_code == 403 and logged_in_uid(c) is None
    assert "只開放 @mail.ntust.edu.tw 的學校帳號登入" in body


def test_login_failure_page_explains_what_to_do(gapp, monkeypatch):
    g = FakeGoogle(gapp, monkeypatch)
    c = gapp.test_client()
    g.start(c)
    body = callback(c, "bad").get_data(as_text=True)
    assert "重新按一次" in body


def test_login_error_page_shows_reason_instead_of_generic_hint(gapp, monkeypatch):
    # 網域不符時，原因要當主要內容；不能再出現「這份講義不屬於你」這種跟登入無關的預設說明
    g = FakeGoogle(gapp, monkeypatch)
    g.claims = {"email": "someone@gmail.com"}
    c = gapp.test_client()
    body = callback(c, g.start(c)).get_data(as_text=True)
    assert "只開放 @mail.ntust.edu.tw 的學校帳號登入" in body
    assert "這份講義或作答紀錄不屬於你" not in body
    assert "系統訊息" not in body


def test_ordinary_403_still_shows_generic_hint(login):
    # 一般的 403（沒帶原因）照舊顯示預設說明
    body = login("alice").get("/admin/users").get_data(as_text=True)
    assert "這份講義或作答紀錄不屬於你" in body


# ---------- 示範登入只在 development ----------
@pytest.mark.parametrize("env,demo", [("development", True), ("staging", False), ("production", False)])
def test_demo_login_only_in_development(env, demo):
    app = create_app({"APP_ENV": env, "SECRET_KEY": "x", "GOOGLE_CLIENT_ID": CLIENT_ID,
                      "GOOGLE_CLIENT_SECRET": "s", "ALLOWED_EMAIL_DOMAIN": "mail.ntust.edu.tw"})
    c = app.test_client()
    page = c.get("/login").get_data(as_text=True)
    assert ("開發模式" in page) is demo
    assert "使用學校 Google 帳號登入" in page
    with c.session_transaction() as s:      # 放一個合法的 CSRF token，確保擋下來的是路由本身而不是 CSRF
        s["csrf"] = "t"
    r = c.post("/login", data={"uid": "admin", "csrf": "t"})
    assert (r.status_code == 302) is demo
    if not demo:
        assert r.status_code == 404 and logged_in_uid(c) is None


def test_wildcard_domain_allows_any_google_account(tmp_path, monkeypatch):
    app = create_app({"TESTING": True, "SECRET_KEY": "x", "GOOGLE_CLIENT_ID": CLIENT_ID,
                      "GOOGLE_CLIENT_SECRET": "s", "ALLOWED_EMAIL_DOMAIN": "*",
                      "FLAGS_FILE": str(tmp_path / "flags.json")})
    g = FakeGoogle(app, monkeypatch)
    g.claims = {"email": "someone@gmail.com"}
    c = app.test_client()
    assert callback(c, g.start(c)).status_code == 302
    assert c.get("/api/me").get_json()["role"] == "student"


# ---------- 錯誤頁只顯示「給使用者看」的訊息（#36 review） ----------
@pytest.fixture
def app(tmp_path):
    # 覆寫 conftest 的 app：這個檔案的 login 都用 flags.json 的暫存複本，不會改到 repo 的檔案
    flags = tmp_path / "flags.json"
    flags.write_text(REPO_FLAGS.read_text(encoding="utf-8"), encoding="utf-8")
    return create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development",
                       "FLAGS_FILE": str(flags)})


DEV_MESSAGES = ["CSRF token", "admin cannot demote", "rollout must be", "Traceback", "Error"]


def _assert_no_developer_text(body):
    for text in DEV_MESSAGES:
        assert text not in body, f"錯誤頁出現給開發者看的訊息：{text}"


def test_csrf_failure_page_has_no_english(login):
    r = login("alice").post("/logout", data={"csrf": "expired-form"})
    body = r.get_data(as_text=True)
    assert r.status_code == 400 and "表單過期了" in body
    _assert_no_developer_text(body)


def test_admin_demote_self_page_has_no_english(login):
    admin = login("admin")
    r = admin.post("/admin/users/admin/role", data={"role": "student"})
    assert r.status_code == 400
    _assert_no_developer_text(r.get_data(as_text=True))


def test_flag_validation_page_has_no_english(login):
    admin = login("admin")
    r = admin.post("/admin/flags/ai_quiz", data={"rollout": "abc"})
    assert r.status_code == 400
    _assert_no_developer_text(r.get_data(as_text=True))


# ---------- production 設定漏了就拒絕啟動（#36 review） ----------
PROD = {"APP_ENV": "production", "SECRET_KEY": "x", "GOOGLE_CLIENT_ID": CLIENT_ID,
        "GOOGLE_CLIENT_SECRET": "s", "ALLOWED_EMAIL_DOMAIN": "mail.ntust.edu.tw"}


@pytest.mark.parametrize("missing,value", [
    ("GOOGLE_CLIENT_SECRET", None), ("GOOGLE_CLIENT_SECRET", ""),
    ("ALLOWED_EMAIL_DOMAIN", ""), ("ALLOWED_EMAIL_DOMAIN", "  "),
])
def test_production_refuses_to_start_without(missing, value):
    with pytest.raises(RuntimeError, match=missing):
        create_app({**PROD, missing: value})


def test_production_starts_with_wildcard_domain():
    assert create_app({**PROD, "ALLOWED_EMAIL_DOMAIN": "*"}).config["ALLOWED_EMAIL_DOMAIN"] == "*"


def test_staging_does_not_require_domain():
    create_app({**PROD, "APP_ENV": "staging", "ALLOWED_EMAIL_DOMAIN": ""})


# ---------- HTTPS 反向代理後面的 redirect_uri（#36 review） ----------
PROXY = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "coursebuddy.onrender.com"}


def test_production_behind_https_proxy_uses_https_redirect_uri(monkeypatch):
    app = create_app(PROD)
    FakeGoogle(app, monkeypatch)
    r = app.test_client().get("/login/google", headers=PROXY)
    q = parse_qs(urlparse(r.headers["Location"]).query)
    assert q["redirect_uri"] == ["https://coursebuddy.onrender.com/auth/callback"]


def test_development_ignores_forwarded_headers(gapp, monkeypatch):
    # 本機沒有代理，不能讓任何人用 header 改掉 redirect_uri
    FakeGoogle(gapp, monkeypatch)
    r = gapp.test_client().get("/login/google", headers=PROXY)
    q = parse_qs(urlparse(r.headers["Location"]).query)
    assert q["redirect_uri"] == ["http://localhost/auth/callback"]


# ---------- 登出 ----------
def test_logout_requires_post_and_csrf_then_clears_session(gapp, monkeypatch):
    g = FakeGoogle(gapp, monkeypatch)
    c = gapp.test_client()
    callback(c, g.start(c))
    assert c.get("/logout").status_code == 405                 # GET 不能登出（防 <img src=/logout>）
    assert c.post("/logout").status_code == 400                # 沒有 CSRF token
    assert c.get("/api/me").status_code == 200                 # 上面兩次都沒有登出
    assert c.post("/logout", data={"csrf": _csrf(c)}).status_code == 302
    with c.session_transaction() as s:
        assert dict(s) == {}
    assert c.get("/api/me").status_code == 401


def _csrf(client):
    client.get("/login")
    with client.session_transaction() as s:
        return s.get("csrf")
