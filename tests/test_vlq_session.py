import asyncio
import threading
import time
import webbrowser

import jwt
import pytest
from fastapi import HTTPException
from py4lexis.core.exceptions import Py4LexisAuthException

import src.backend as backend_module
import src.config as config
import src.vlq_session as vlq_session
from src.routes.submit import submit


class FakeSession:
    """Stands in for py4lexis.session.LexisSession: 'opens' the login URL, then blocks until released."""

    login_done = None
    fail_with = None
    instances = []
    next_token = "token-1"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.token = FakeSession.next_token
        self.logged_out = False
        FakeSession.instances.append(self)
        webbrowser.open("https:/aai.example.org/device?user_code=ABCD")
        if FakeSession.fail_with:
            raise FakeSession.fail_with
        FakeSession.login_done.wait(5)

    def get_username(self):
        return "admin-user"

    def get_access_token(self):
        return self.token

    def logout(self):
        self.logged_out = True


@pytest.fixture
def manager(monkeypatch):
    import py4lexis.session

    FakeSession.login_done = threading.Event()
    FakeSession.fail_with = None
    FakeSession.instances = []
    FakeSession.next_token = "token-1"
    monkeypatch.setattr(py4lexis.session, "LexisSession", FakeSession)

    built = []

    def fake_build(project, resource, token):
        backend = object()
        built.append((project, resource, token, backend))
        return backend

    monkeypatch.setattr(vlq_session, "_build_backend", fake_build)

    m = vlq_session.VLQSessionManager()
    m.built = built
    # The capture browser and the routes use the module-level manager
    monkeypatch.setattr(vlq_session, "manager", m)
    monkeypatch.setattr("src.routes.submit.vlq_manager", m)
    backend_module.init_backend()
    yield m
    backend_module.clear_vlq()


def wait_for(predicate, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def login(manager):
    async def run():
        status = await manager.start("proj", "VLQ-FI")
        FakeSession.login_done.set()
        await manager._login_task
        return status

    return asyncio.run(run())


def test_login_flow_reaches_ready_and_activates_vlq(manager):
    status = login(manager)

    assert status["state"] == "awaiting_login"
    assert status["login_url"] == "https://aai.example.org/device?user_code=ABCD"
    assert status["login_deadline"] > time.time()

    assert manager.state == "ready"
    assert manager.username == "admin-user"
    assert FakeSession.instances[0].kwargs["reraise_exceptions"] is True
    project, resource, token, backend = manager.built[0]
    assert (project, resource, token) == ("proj", "VLQ-FI", "token-1")
    assert config.DEVICE == "vlq"
    assert backend_module.backend is backend


def test_second_start_while_awaiting_is_rejected(manager):
    async def run():
        await manager.start("proj", "VLQ-FI")
        with pytest.raises(RuntimeError):
            await manager.start("proj", "VLQ-FI")
        FakeSession.login_done.set()
        await manager._login_task

    asyncio.run(run())


def test_login_timeout_marks_failed(manager):
    FakeSession.fail_with = Py4LexisAuthException("Check if user is logged in: FAILED! (timeout)")

    async def run():
        await manager.start("proj", "VLQ-FI")
        await manager._login_task

    asyncio.run(run())

    assert manager.state == "failed"
    assert "2 minutes" in manager.error
    assert config.DEVICE == "simulator"


def test_backend_init_timeout_marks_failed(manager, monkeypatch):
    monkeypatch.setattr(config, "VLQ_CONNECT_TIMEOUT_SECONDS", 0.2)
    never_finishes = threading.Event()

    def hanging_build(*args):
        never_finishes.wait(5)

    monkeypatch.setattr(vlq_session, "_build_backend", hanging_build)
    login(manager)
    never_finishes.set()

    assert manager.state == "failed"
    assert "timed out" in manager.error
    assert FakeSession.instances[0].logged_out
    assert config.DEVICE == "simulator"


def test_cancel_while_connecting_discards_attempt(manager, monkeypatch):
    build_started = threading.Event()
    release_build = threading.Event()

    def slow_build(project, resource, token):
        build_started.set()
        release_build.wait(5)
        return object()

    monkeypatch.setattr(vlq_session, "_build_backend", slow_build)

    async def run():
        await manager.start("proj", "VLQ-FI")
        FakeSession.login_done.set()
        await asyncio.to_thread(build_started.wait, 5)
        assert manager.state == "connecting"
        manager.cancel()
        assert manager.state == "idle"
        assert manager.username is None
        # A new attempt is allowed straight away
        await manager.start("proj", "VLQ-FI")
        manager.cancel()
        release_build.set()
        await manager._login_task

    asyncio.run(run())

    assert manager.state == "idle"
    # The first attempt's thread finishes on its own once its build returns
    assert wait_for(lambda: all(s.logged_out for s in FakeSession.instances))
    assert config.DEVICE == "simulator"


def test_cancel_reauth_keeps_existing_session(manager):
    login(manager)
    first_backend = backend_module.backend
    FakeSession.login_done = threading.Event()

    async def run():
        await manager.start("proj", "VLQ-FI")
        manager.cancel()
        FakeSession.login_done.set()
        await manager._login_task

    asyncio.run(run())

    assert manager.state == "ready"
    assert manager.username == "admin-user"
    assert backend_module.backend is first_backend
    assert config.DEVICE == "vlq"


def test_session_expires_with_backend_token(manager, monkeypatch):
    exp = int(time.time()) + 3600
    FakeSession.next_token = jwt.encode({"exp": exp}, "secret", algorithm="HS256")
    login(manager)

    assert manager.is_ready
    status = manager.status()
    assert status["session_expires_at"] == exp - vlq_session.TOKEN_EXPIRY_MARGIN_SECONDS

    # Move the expiry margin past the token's remaining lifetime
    monkeypatch.setattr(vlq_session, "TOKEN_EXPIRY_MARGIN_SECONDS", 7200)
    with pytest.raises(vlq_session.VLQSessionExpired):
        manager.check_session()

    assert manager.state == "expired"
    assert "log in again" in manager.error
    assert wait_for(lambda: FakeSession.instances[0].logged_out)
    # Stays on VLQ so players get a clear error instead of silent simulator results
    assert config.DEVICE == "vlq"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(submit({"username": "u", "q1": 1, "q2": 2}))
    assert exc.value.status_code == 503


def test_logout_returns_to_simulator(manager):
    login(manager)
    session = FakeSession.instances[0]

    asyncio.run(manager.logout())

    assert manager.state == "idle"
    assert session.logged_out
    assert config.DEVICE == "simulator"
    assert backend_module.set_device("vlq")["error"]
