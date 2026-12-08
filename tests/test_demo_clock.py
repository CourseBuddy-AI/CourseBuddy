"""示範用模擬日期（admin 在非 production 把「今天」往後撥，讓錯題提醒能現場展示）。"""
from tests.test_features import app, as_, both_on, flags_file, make_wrong  # noqa: F401  共用 fixture 與工具

# =====================================================================
# 示範用模擬日期（admin，非 production）
# =====================================================================
def test_demo_clock_lets_admin_show_reminder_without_restart(app, flags_file, as_):
    both_on(flags_file)
    app.config["FEATURES_TODAY"] = None              # 從真實日期開始
    betty, admin = as_("betty"), as_("admin")
    make_wrong(app, betty)
    assert "目前沒有該複習" in betty.get("/wrong").get_data(as_text=True)   # 今天還沒到第 1 天
    r = admin.post("/admin/demo-clock", data={"action": "1"})
    assert r.status_code == 302
    page = betty.get("/wrong").get_data(as_text=True)
    assert "示範模式：系統日期模擬為" in page          # 所有人都看得到這是模擬日期
    assert "目前沒有該複習" not in page                 # 第 1 天的提醒出現了
    admin.post("/admin/demo-clock", data={"action": "reset"})
    assert app.config["FEATURES_TODAY"] is None
    assert "示範模式" not in betty.get("/wrong").get_data(as_text=True)


def test_demo_clock_admin_only_and_fixed_steps(app, as_):
    assert as_("betty").post("/admin/demo-clock", data={"action": "1"}).status_code == 403
    admin = as_("admin")
    assert admin.post("/admin/demo-clock", data={"action": "100"}).status_code == 400
    assert admin.post("/admin/demo-clock", data={"action": "abc"}).status_code == 400


def test_demo_clock_disabled_in_production(app, as_):
    admin = as_("admin")
    app.config["APP_ENV"] = "production"
    assert admin.post("/admin/demo-clock", data={"action": "1"}).status_code == 404
    assert "模擬日期" not in admin.get("/").get_data(as_text=True)
