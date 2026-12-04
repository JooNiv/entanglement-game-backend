import asyncio
from types import SimpleNamespace

import pytest

import src.backend as backend_module
from src import config, state
from src.routes.device import toggle_pause
from src.workers.idle import check_idle


class FakeLumi:
    def __init__(self, state_name):
        self.state = state_name
        self.logged_out = False

    async def logout(self):
        self.logged_out = True
        self.state = "idle"
        backend_module.clear_hpc()


@pytest.fixture
def idle(monkeypatch):
    monkeypatch.setattr(config, "IDLE_PAUSE_SECONDS", 1200)
    monkeypatch.setattr(config, "IDLE_END_SESSION_SECONDS", 3600)
    lumi = FakeLumi("ready")
    monkeypatch.setattr("src.workers.idle.lumi_manager", lumi)
    backend_module.init_backend()
    # Pretend a LUMI device is active
    config.DEVICE = "q50"
    state.PAUSED = False
    start = state.last_activity
    yield lumi, start
    state.PAUSED = False
    backend_module.use_simulator()


def test_nothing_happens_before_pause_threshold(idle):
    lumi, start = idle
    asyncio.run(check_idle(start + 1199))
    assert not state.PAUSED
    assert not lumi.logged_out


def test_pauses_after_20_minutes_but_keeps_lumi(idle):
    lumi, start = idle
    asyncio.run(check_idle(start + 1200))
    assert state.PAUSED
    assert not lumi.logged_out
    assert config.DEVICE == "q50"


def test_ends_lumi_session_after_an_hour(idle):
    lumi, start = idle
    asyncio.run(check_idle(start + 3600))
    assert state.PAUSED
    assert lumi.logged_out
    assert config.DEVICE == "simulator"


def test_expired_lumi_session_is_also_ended(idle):
    lumi, start = idle
    lumi.state = "expired"
    asyncio.run(check_idle(start + 3600))
    assert lumi.logged_out
    assert config.DEVICE == "simulator"


def test_no_logout_without_a_lumi_session(idle):
    lumi, start = idle
    lumi.state = "idle"
    asyncio.run(check_idle(start + 3600))
    assert state.PAUSED
    assert not lumi.logged_out


def test_resume_and_mode_change_reset_the_timer(idle):
    _, start = idle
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


def test_submission_resets_the_timer(idle):
    from src.routes.submit import submit

    backend_module.set_device("simulator")
    state.last_activity = 0
    asyncio.run(
        submit({"username": "u", "q1": 1, "q2": 2}, SimpleNamespace(client=None))
    )
    assert state.last_activity > 0
    # Drain the queued task so it doesn't leak into other tests
    task = state.transpile_queue.get_nowait()
    state.active_tasks.discard(task["task_id"])
