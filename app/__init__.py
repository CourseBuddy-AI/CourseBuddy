"""App 骨架（負責：陳儀珊）。

組員的模組只要提供 init_app(app)，放進 OPTIONAL_MODULES 的檔名，就會自動掛上：
- app/flags.py      賴：is_on、feature_required、Admin flag 控制台
- app/features.py   Juinn：作答、AI 解析、第 1/3/7 天提醒
- app/upload.py     林：PDF 上傳
- app/material_ai.py 陳：講義頁「用 AI 整理整份講義」
- app/experiment_sim.py 陳儀珊：實驗資料快照、demo 用的模擬資料（只限非 production）
檔案還不存在時直接略過，所以每個人可以各自合併，不會互相卡住。
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import secrets
from datetime import timedelta

from flask import Flask, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from .auth import csrf_protect, csrf_token, load_user
from .store import Store

OPTIONAL_MODULES = ("app.flags", "app.features", "app.upload", "app.subtitles", "app.youtube", "app.links", "app.transcribe", "app.material_ai",
                    "app.experiment_sim", "app.db")   # app.db 要放最後：其他模組的資料結構建好之後才讀回資料庫的內容


def _env_config() -> dict:
    env = os.environ.get("APP_ENV", "development")
    return dict(
        APP_ENV=env,
        SECRET_KEY=os.environ.get("SECRET_KEY") or None,
        GOOGLE_CLIENT_ID=os.environ.get("GOOGLE_CLIENT_ID") or None,
        GOOGLE_CLIENT_SECRET=os.environ.get("GOOGLE_CLIENT_SECRET") or None,
        ALLOWED_EMAIL_DOMAIN=os.environ.get("ALLOWED_EMAIL_DOMAIN", ""),
        ADMIN_EMAILS=os.environ.get("ADMIN_EMAILS", ""),
        BETA_TESTER_EMAILS=os.environ.get("BETA_TESTER_EMAILS", ""),
        # MySQL：mysql://帳號:密碼@主機:3306/coursebuddy；沒設定就只放記憶體（見 app/db.py）
        DATABASE_URL=os.environ.get("DATABASE_URL") or None,
        # Session：Flask 預設的簽章 cookie
        SESSION_COOKIE_NAME="cb_session",
        SESSION_COOKIE_HTTPONLY=True,          # JavaScript 讀不到，XSS 偷不走
        SESSION_COOKIE_SAMESITE="Lax",         # 跨站 POST 不帶 cookie，再加上 CSRF token
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(_env_config())
    app.config.update(config or {})
    prod = app.config["APP_ENV"] == "production"
    if prod:
        app.config["SESSION_COOKIE_SECURE"] = True   # 正式環境 cookie 只走 HTTPS
    # 示範登入（選帳號就登入）只在開發環境開放；staging、production 一律走 Google OIDC
    app.config["DEMO_LOGIN"] = app.config["APP_ENV"] == "development"
    app.config["GOOGLE_ENABLED"] = bool(app.config.get("GOOGLE_CLIENT_ID"))

    # 密鑰只從環境變數（本機 .env、CI 由 GitHub Secrets 注入）來；正式環境沒設定就拒絕啟動
    if not app.config.get("SECRET_KEY"):
        if app.config["APP_ENV"] == "production":
            raise RuntimeError("SECRET_KEY must be set in production")
        app.config["SECRET_KEY"] = secrets.token_hex(32)  # 開發用：每次重啟都不同
    if prod:
        # 正式環境只能用 Google 登入：設定漏了就拒絕啟動，部署（#38 smoke job）當下就會發現，不要等到有人登入才失敗
        if not app.config["GOOGLE_ENABLED"]:
            raise RuntimeError("GOOGLE_CLIENT_ID must be set in production (demo login is disabled)")
        if not app.config.get("GOOGLE_CLIENT_SECRET"):
            raise RuntimeError("GOOGLE_CLIENT_SECRET must be set in production")
        # fail closed：沒設網域就拒絕啟動，避免漏設時對所有 Google 帳號開放；真的不限網域要明確設 "*"
        if not (app.config.get("ALLOWED_EMAIL_DOMAIN") or "").strip():
            raise RuntimeError('ALLOWED_EMAIL_DOMAIN must be set in production (use "*" to allow any domain)')
        # Render / Fly 等平台由 HTTPS 反向代理轉給 app，Flask 收到的是 http；
        # 信任一層代理的 X-Forwarded-Proto／Host，Google 的 redirect_uri 才會是 https://正式網址/auth/callback
        app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
        app.config["PREFERRED_URL_SCHEME"] = "https"

    logging.basicConfig(level=logging.INFO)
    app.extensions["store"] = Store()
    app.before_request(load_user)
    app.before_request(csrf_protect)
    app.after_request(_security_headers)
    app.jinja_env.globals["csrf_token"] = csrf_token
    _register_error_handlers(app)

    from .routes import bp
    app.register_blueprint(bp)

    if app.config["GOOGLE_ENABLED"]:
        from .google_auth import init_google
        init_google(app)

    for name in OPTIONAL_MODULES:
        if importlib.util.find_spec(name) is not None:
            importlib.import_module(name).init_app(app)
    return app


def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'")
    return resp


def _register_error_handlers(app: Flask) -> None:
    messages = {400: "請求格式錯誤", 401: "請先登入", 403: "你沒有權限做這件事",
                404: "找不到這個頁面", 405: "不支援這個操作"}

    def handle(e):
        code = getattr(e, "code", 500)
        if request.path.startswith("/api/"):
            return jsonify(error=e.name if hasattr(e, "name") else "error", status=code), code
        # 只顯示用 abort_user() 主動標記的訊息；一般 abort 帶的是給開發者看的說明（英文、內部例外），不給使用者看
        detail = getattr(e, "user_message", None)
        message = detail or messages.get(code, "發生錯誤")
        return render_template("error.html", code=code, message=message, detail=detail), code

    for code in messages:
        app.register_error_handler(code, handle)
