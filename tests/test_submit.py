import asyncio

import pytest
from fastapi.testclient import TestClient

import src.backend as backend_module
from src import config, state
from src.main import app
from src.ratelimit import RateLimiter
from src.routes import admin
from src.routes.submit import submit_limiter
from src.workers import transpiler


@pytest.fixture
def client(monkeypatch):
    backend_module.init_backend()
    monkeypatch.setattr(state, "PAUSED", False)
    monkeypatch.setattr(state, "transpile_queue", asyncio.Queue())
    monkeypatch.setattr(state, "active_tasks", set())
    monkeypatch.setattr(state, "finished_tasks", {})
    monkeypatch.setattr(state, "TOKENS", {})
    monkeypatch.setattr(submit_limiter, "_hits", {})
    return TestClient(app)


def queued():
    items = []
    while not state.transpile_queue.empty():
        items.append(state.transpile_queue.get_nowait())
    return items


def test_submit_queues_only_validated_fields(client):
    res = client.post(
        "/submit",
        json={"username": "  alice ", "q1": 1, "q2": "2", "task_id": ["x"], "extra": 1},
    )
    assert res.status_code == 200
    [task] = queued()
    assert task["task_id"] == res.json()["task_id"]
    assert set(task) == {"task_id", "username", "q1", "q2", "qb1", "qb2"}
    assert task["username"] == "alice"
    assert (task["qb1"], task["qb2"]) == (1, 2)
    assert task["task_id"] in state.active_tasks


@pytest.mark.parametrize(
    "username", [None, {"a": 1}, ["a"], 5, "", "   ", "x" * 33, "a\nb"]
)
def test_invalid_usernames_are_rejected(client, username):
    res = client.post("/submit", json={"username": username, "q1": 1, "q2": 2})
    assert res.status_code == 400
    assert isinstance(res.json()["detail"], str)
    assert queued() == []


@pytest.mark.parametrize("qubit", ["abc", 1.5, [1], {"a": 1}, True])
def test_qubits_must_be_whole_numbers(client, qubit):
    res = client.post("/submit", json={"username": "a", "q1": qubit, "q2": 3})
    assert res.status_code == 400
    assert queued() == []


def test_integral_floats_and_numeric_strings_are_accepted(client):
    res = client.post("/submit", json={"username": "a", "q1": 1.0, "q2": " 2 "})
    assert res.status_code == 200


def test_submissions_are_rate_limited_per_ip(client, monkeypatch):
    monkeypatch.setattr(submit_limiter, "limit", 2)
    body = {"username": "a", "q1": 1, "q2": 2}
    assert [client.post("/submit", json=body).status_code for _ in range(3)] == [
        200,
        200,
        429,
    ]


def test_rate_limit_uses_the_ip_added_by_the_proxy(client, monkeypatch):
    monkeypatch.setattr(submit_limiter, "limit", 1)
    monkeypatch.setattr(config, "TRUSTED_PROXY_HOPS", 1)
    body = {"username": "a", "q1": 1, "q2": 2}

    def post(forwarded):
        return client.post(
            "/submit", json=body, headers={"X-Forwarded-For": forwarded}
        ).status_code

    assert post("1.1.1.1") == 200
    # A faked entry on the left doesn't change the IP the proxy appended
    assert post("9.9.9.9, 1.1.1.1") == 429
    assert post("2.2.2.2") == 200


def test_active_tasks_are_capped(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_ACTIVE_TASKS", 1)
    body = {"username": "a", "q1": 1, "q2": 2}
    assert client.post("/submit", json=body).status_code == 200
    assert client.post("/submit", json=body).status_code == 503


def test_rate_limiter_window():
    limiter = RateLimiter(2, window_seconds=60)
    assert limiter.allow("ip", now=0)
    assert limiter.allow("ip", now=1)
    assert not limiter.allow("ip", now=2)
    assert limiter.allow("other", now=2)
    assert limiter.allow("ip", now=61)
    limiter.prune(now=200)
    assert limiter._hits == {}


def test_transpile_worker_survives_a_failing_task(monkeypatch):
    monkeypatch.setattr(state, "transpile_queue", asyncio.Queue())
    monkeypatch.setattr(state, "active_tasks", {"bad", "good"})
    monkeypatch.setattr(state, "finished_tasks", {})
    batched = []

    async def fake_transpile(task_id, username, q1, q2):
        return "circuit"

    async def fake_add_to_batch(task_id, *args):
        if task_id == "bad":
            raise RuntimeError("boom")
        batched.append(task_id)

    monkeypatch.setattr(transpiler, "transpile_circuit", fake_transpile)
    monkeypatch.setattr(transpiler, "add_to_batch", fake_add_to_batch)

    async def run():
        worker = asyncio.create_task(transpiler.transpile_worker())
        for task_id in ("bad", "good"):
            await state.transpile_queue.put(
                {
                    "task_id": task_id,
                    "username": "a",
                    "q1": 0,
                    "q2": 1,
                    "qb1": 1,
                    "qb2": 2,
                }
            )
        await asyncio.wait_for(state.transpile_queue.join(), 5)
        alive = not worker.done()
        worker.cancel()
        return alive

    assert asyncio.run(run())
    assert batched == ["good"]
    assert "bad" in state.finished_tasks
    assert state.active_tasks == {"good"}


def test_finished_tasks_are_pruned(monkeypatch):
    for store in ("pending_results", "pending_transpiled", "pending_statuses"):
        monkeypatch.setattr(state, store, {})
    monkeypatch.setattr(state, "transpiled_images", {})
    monkeypatch.setattr(state, "active_tasks", {"old", "new"})
    monkeypatch.setattr(state, "finished_tasks", {})

    for task_id in ("old", "new"):
        state.pending_results[task_id] = {"00": 1}
        state.pending_transpiled[task_id] = [{"status": "transpiled"}]
        state.pending_statuses[task_id] = [{"status": "executing"}]
        state.finish_task(task_id)
    state.finished_tasks["old"] -= 700

    state.prune_finished_tasks(600)

    assert state.active_tasks == set()
    assert list(state.finished_tasks) == ["new"]
    for store in (
        state.pending_results,
        state.pending_transpiled,
        state.pending_statuses,
    ):
        assert list(store) == ["new"]


def test_admin_logout_invalidates_the_token(client, monkeypatch):
    monkeypatch.setattr(admin, "ADMIN_USER", "admin")
    monkeypatch.setattr(admin, "ADMIN_PASS", "pw")
    token = client.post("/admin/login", auth=("admin", "pw")).json()["token"]
    headers = {"X-Token": token}

    assert client.post("/admin/check_token", headers=headers).status_code == 200
    assert client.post("/admin/logout", headers=headers).status_code == 200
    assert client.post("/admin/check_token", headers=headers).status_code == 401
    assert client.post("/admin/logout", headers=headers).status_code == 401


def test_expired_tokens_are_removed(client):
    state.TOKENS["old"] = 0
    assert (
        client.post("/admin/check_token", headers={"X-Token": "old"}).status_code == 401
    )
    assert "old" not in state.TOKENS

    state.TOKENS["older"] = 0
    state.TOKENS["valid"] = float("inf")
    state.prune_tokens()
    assert list(state.TOKENS) == ["valid"]
