"""實驗資料快照與 demo 用模擬資料（experiment_sim.py，#68）。"""
import json

import pytest

from app import create_app
from app.experiment_sim import save_snapshot, simulate


def test_simulate_produces_enough_sample_and_is_labelled(app, login):
    admin = login("admin")
    r = admin.post("/admin/experiment/simulate", data={"users": "40"})
    assert r.status_code == 302
    rep = admin.get("/admin/experiment/report.json?days=3").get_json()
    assert rep["simulated"]["users"] == 40 and rep["simulated"]["rollout"] == 50
    for key in ("h1_spaced_reminder", "h2_ai_quiz"):
        assert rep[key]["verdict"] != "insufficient_data", rep[key]["sample"]
    page = admin.get("/admin/experiment?days=3").get_data(as_text=True)
    assert "模擬資料" in page and "模擬參數" in page


def test_banner_shows_on_every_page_after_simulation(app, login):
    alice = login("alice")
    assert "含<strong>模擬資料" not in alice.get("/").get_data(as_text=True)
    login("admin").post("/admin/experiment/simulate", data={"users": "20"})
    assert "含<strong>模擬資料" in alice.get("/").get_data(as_text=True)


def test_report_json_says_not_simulated_by_default(login):
    assert login("admin").get("/admin/experiment/report.json").get_json()["simulated"] is None


def test_simulate_is_admin_only(login):
    assert login("betty").post("/admin/experiment/simulate", data={"users": "40"}).status_code == 403


def test_simulate_is_404_in_production(app, login):
    admin = login("admin")
    app.config["APP_ENV"] = "production"        # 正式環境不能產生模擬資料
    assert admin.post("/admin/experiment/simulate", data={"users": "40"}).status_code == 404
    assert "產生模擬資料" not in admin.get("/admin/experiment").get_data(as_text=True)


def test_simulate_twice_is_refused(app):
    with app.app_context():
        simulate(users=10)
        with pytest.raises(RuntimeError):
            simulate(users=10)


def test_simulation_is_reproducible():
    reports = []
    for _ in range(2):
        a = create_app({"TESTING": True, "SECRET_KEY": "test-only", "APP_ENV": "development"})
        with a.app_context():
            from app import analysis
            simulate(users=40, seed=7)
            reports.append(analysis.report(3))
    assert reports[0] == reports[1]


def test_simulated_users_are_marked(app):
    with app.app_context():
        simulate(users=10)
        sims = [u for uid, u in app.extensions["store"].users.items() if uid.startswith("sim-")]
        assert len(sims) == 10
        assert all(u.role == "beta_tester" and u.name.startswith("模擬使用者") for u in sims)


def test_snapshot_skips_when_no_experiment_data(app, tmp_path):
    app.config["EXPERIMENT_SNAPSHOT_DIR"] = str(tmp_path)
    with app.app_context():
        assert save_snapshot("manual") is None
    assert not list(tmp_path.iterdir())


def test_snapshot_writes_reports_and_simulated_flag(app, tmp_path):
    app.config["EXPERIMENT_SNAPSHOT_DIR"] = str(tmp_path)
    with app.app_context():
        simulate(users=20)
        path = save_snapshot("manual")
    assert path.name.endswith("-simulated.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["simulated"]["users"] == 20
    assert set(data["ai_feedback"]) == {"up", "down", "report_error", "explanation_shown"}
    assert "h2_ai_quiz" in data["report_3d"] and "h2_ai_quiz" in data["report_7d"]


def test_snapshot_button(app, login, tmp_path):
    app.config["EXPERIMENT_SNAPSHOT_DIR"] = str(tmp_path)
    admin = login("admin")
    admin.post("/admin/experiment/simulate", data={"users": "20"})
    assert admin.post("/admin/experiment/snapshot", data={"days": "3"}).status_code == 302
    assert len(list(tmp_path.glob("experiment-*.json"))) == 1
