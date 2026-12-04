import asyncio
from types import SimpleNamespace

import pytest

import src.backend as backend_module
from src import config, state, vlq_session
from src.routes.device import toggle_pause
from src.workers.idle import check_idle


class FakeVLQ:
    def __init__(self, state_name):
        self.state = state_name
        self.logged_out = False

    async def logout(self):
        self.logged_out = True
        self.state = "idle"
        backend_module.clear_vlq()


class FakeLumi(FakeVLQ):
    async def logout(self):
        self.logged_out = True
        self.state = "idle"
        backend_module.clear_hpc()


@pytest.fixture
def lumi(monkeypatch):
    fake = FakeLumi("idle")
    monkeypatch.setattr("src.workers.idle.lumi_manager", fake)
    return fake


@pytest.fixture
def idle(monkeypatch, lumi):
    monkeypatch.setattr(config, "IDLE_PAUSE_SECONDS", 1200)
    monkeypatch.setattr(config, "IDLE_END_SESSION_SECONDS", 3600)
    vlq = FakeVLQ("ready")
    monkeypatch.setattr("src.workers.idle.vlq_manager", vlq)
    backend_module.init_backend()
    # Pretend VLQ is active
    backend_module.use_vlq(object())
    state.PAUSED = False
    start = state.last_activity
    yield vlq, start
    state.PAUSED = False
    backend_module.clear_vlq()


def test_nothing_happens_before_pause_threshold(idle):
    vlq, start = idle
    asyncio.run(check_idle(start + 1199))
    assert not state.PAUSED
    assert not vlq.logged_out


def test_pauses_after_20_minutes_but_keeps_vlq(idle):
    vlq, start = idle
    asyncio.run(check_idle(start + 1200))
    assert state.PAUSED
    assert not vlq.logged_out
    assert config.DEVICE == "vlq"


def test_ends_vlq_session_after_an_hour(idle):
    vlq, start = idle
    asyncio.run(check_idle(start + 3600))
    assert state.PAUSED
    assert vlq.logged_out
    assert config.DEVICE == "simulator"


def test_expired_vlq_session_is_also_ended(idle):
    vlq, start = idle
    vlq.state = "expired"
    asyncio.run(check_idle(start + 3600))
    assert vlq.logged_out
    assert config.DEVICE == "simulator"


def test_ends_lumi_session_after_an_hour(idle, lumi):
    vlq, start = idle
    lumi.state = "ready"
    asyncio.run(check_idle(start + 1200))
    assert not lumi.logged_out
    asyncio.run(check_idle(start + 3600))
    assert lumi.logged_out


def test_resume_and_mode_change_reset_the_timer(idle):
    vlq, start = idle
    state.PAUSED = True
    state.last_activity = start - 5000

    toggle_pause(True)  # resume
    assert not state.PAUSED
    asyncio.run(check_idle(state.last_activity + 1199))
    assert not state.PAUSED

    state.last_activity = start - 5000
    backend_module.set_device("simulator")
    asyncio.run(check_idle(state.last_activity + 1199))
    assert not state.PAUSED


def test_submission_resets_the_timer(idle, monkeypatch):
    from src.routes.submit import submit

    monkeypatch.setattr(
        "src.routes.submit.vlq_manager", vlq_session.VLQSessionManager()
    )
    backend_module.set_device("simulator")
    state.last_activity = 0
    asyncio.run(
        submit({"username": "u", "q1": 1, "q2": 2}, SimpleNamespace(client=None))
    )
    assert state.last_activity > 0
    # Drain the queued task so it doesn't leak into other tests
    task = state.transpile_queue.get_nowait()
    state.active_tasks.discard(task["task_id"])
