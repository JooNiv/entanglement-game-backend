import base64
import time

import pytest
from fastapi.testclient import TestClient

from src import config, lumi_session
from src.main import app
from src.routes import admin
from src.workers import batcher
from tests.test_lumi import FakeFirecrest, make_token


@pytest.fixture
def client(monkeypatch, tmp_path):
    fake = FakeFirecrest(tmp_path)
    monkeypatch.setattr(lumi_session, "AsyncFirecrest", lambda **kwargs: fake)
    monkeypatch.setattr(config, "LAYOUT_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "LUMI_JOB_POLL_SECONDS", 0)
    monkeypatch.setattr(config, "LUMI_WORKER_POLL_SECONDS", 0.1)
    monkeypatch.setattr(batcher, "BATCH_INTERVAL_SECONDS", 0.2)
    with TestClient(app) as c:
        creds = base64.b64encode(
            f"{admin.ADMIN_USER}:{admin.ADMIN_PASS}".encode()
        ).decode()
        token = c.post(
            "/admin/login", headers={"Authorization": f"Basic {creds}"}
        ).json()["token"]
        c.headers["X-Token"] = token
        yield c, fake
        c.post("/lumi/auth/logout")
    fake.kill_all()


def wait_until(predicate, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def play(client, q1, q2):
    task_id = client.post(
        "/submit", json={"username": f"u{q1}", "q1": q1, "q2": q2}
    ).json()["task_id"]
    with client.websocket_connect(f"/ws/{task_id}") as ws:
        while True:
            msg = ws.receive_json()
            if msg["status"] == "done":
                return msg["result"]


def test_games_run_on_q50_through_lumi(client):
    c, fake = client

    # The simulator still works before switching
    assert sum(play(c, 1, 2).values()) == config.SHOTS
    status = c.post(
        "/lumi/auth/connect", json={"token": make_token(), "account": "project_1"}
    ).json()
    assert status["state"] == "ready"

    assert c.post("/set_device", json={"device": "q50"}).json()["status"] == "loading"
    assert wait_until(lambda: c.get("/get_device").json()["device"] == "q50")
    assert c.get("/get_device").json()["max_qubit"] == 54

    result = play(c, 5, 6)
    assert sum(result.values()) == config.SHOTS
    assert any(" serve --device q50 " in s for s in fake.scripts)
    assert c.get("/lumi/auth/status").json()["workers"]["q50"]["jobs"]

    leaderboard = c.get("/leaderboard").json()
    assert any(entry["q1"] == "5" and entry["q2"] == "6" for entry in leaderboard)

    # Logging out of LUMI goes back to the simulator
    c.post("/lumi/auth/logout")
    assert c.get("/get_device").json()["device"] == "simulator"


def test_refresh_layout_from_admin_panel(client):
    c, fake = client
    c.post("/lumi/auth/connect", json={"token": make_token(), "account": "project_1"})

    response = c.post("/lumi/refresh_layout", json={"device": "q20"})
    assert response.status_code == 200
    assert response.json()["devices"]["q20"]["layout"] == "loading"
    assert wait_until(
        lambda: c.get("/lumi/auth/status").json()["devices"]["q20"]["layout"] == "ready"
    )
    assert any("architecture --device q20" in s for s in fake.scripts)
