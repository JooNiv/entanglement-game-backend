"""LEXIS (py4lexis) session handling for the IT4I VLQ quantum computer.

The admin starts a login from the admin panel. py4lexis runs an OAuth device
flow: it calls webbrowser.open() with a MyAccessID login URL and then blocks
while polling for ~120 s until the user has logged in. We run it in a thread
and capture the URL with a custom webbrowser so it can be forwarded to the
admin panel. Once logged in, a qaas backend is built with the access token.

qaas backends keep the token they were built with, so the session lasts as long
as that token. When it expires the session is marked expired and the admin has
to log in again.
"""

import asyncio
import logging
import re
import threading
import time
import webbrowser

import jwt

import src.backend as backend_module
from src import config

logger = logging.getLogger(__name__)

# py4lexis polls the device flow for ~120 s before giving up
LOGIN_TIMEOUT_SECONDS = 120
# How long /vlq/auth/start waits for py4lexis to produce the login URL
URL_WAIT_SECONDS = 10
# Treat the session as expired this long before the token does, so jobs in flight can still finish
TOKEN_EXPIRY_MARGIN_SECONDS = 300


class VLQSessionExpired(Exception):
    pass


def _jwt_claims(token: str | None) -> dict:
    if not token:
        return {}
    try:
        return jwt.decode(token, options={"verify_signature": False})
    except Exception:
        return {}


def _safe_logout(session) -> None:
    try:
        session.logout()
    except Exception as exc:
        logger.info(f"LEXIS logout failed: {exc}")


def _build_backend(project: str, resource: str, token: str):
    """Create a qaas VLQ backend. Blocking: submits an init job that may take minutes."""
    from qaas.client import QProvider

    return QProvider(project, token).get_backend(resource)


def _build_backend_with_timeout(project: str, resource: str, token: str):
    """Build the backend, giving up after VLQ_CONNECT_TIMEOUT_SECONDS.

    qaas polls its init job with no time limit and can't be interrupted, so on timeout
    the build thread is abandoned (it keeps polling in the background) and its result ignored.
    """
    timeout = config.VLQ_CONNECT_TIMEOUT_SECONDS
    result = {}

    def target():
        try:
            result["backend"] = _build_backend(project, resource, token)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=target, name="vlq-backend-init", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(
            f"VLQ backend initialisation timed out after {timeout // 60} minutes"
        )
    if "error" in result:
        raise result["error"]
    return result["backend"]


class _Superseded(Exception):
    """The login was cancelled or replaced by a newer one while it was running."""


class VLQSessionManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._url_event = threading.Event()
        self._generation = 0
        self._session = None  # active, logged-in LexisSession
        self._backend_token = (
            None  # access token the current VLQ backend was built with
        )
        self._login_task = None

        self.state = (
            "idle"  # idle | awaiting_login | connecting | ready | failed | expired
        )
        self.project = config.LEXIS_PROJECT
        self.resource = config.LEXIS_RESOURCE
        self.login_url = None
        self.login_deadline = None
        self.username = None
        self.error = None
        self.connected_at = None

    @property
    def is_ready(self) -> bool:
        self._expire_if_needed()
        return self.state == "ready"

    def _session_expires_at(self) -> float | None:
        exp = _jwt_claims(self._backend_token).get("exp")
        return exp - TOKEN_EXPIRY_MARGIN_SECONDS if exp else None

    def _expire_if_needed(self) -> None:
        with self._lock:
            expires_at = self._session_expires_at()
            if self.state != "ready" or expires_at is None or time.time() < expires_at:
                return
            # The backend's token can't be refreshed into qaas, so the admin has to log in again
            session = self._session
            self._session = None
            self._backend_token = None
            self.state = "expired"
            self.error = "VLQ session expired, log in again"
        logger.warning("VLQ session expired")
        if session is not None:
            threading.Thread(target=_safe_logout, args=(session,), daemon=True).start()

    # Login

    async def start(self, project: str, resource: str) -> dict:
        with self._lock:
            if self.state in ("awaiting_login", "connecting"):
                raise RuntimeError("A VLQ login is already in progress")
            self._generation += 1
            gen = self._generation
            self.state = "awaiting_login"
            self.project = project
            self.resource = resource
            self.login_url = None
            self.login_deadline = time.time() + LOGIN_TIMEOUT_SECONDS
            self.error = None
            self._url_event.clear()

        self._login_task = asyncio.create_task(
            asyncio.to_thread(self._login_and_connect, gen, project, resource)
        )
        await asyncio.to_thread(self._url_event.wait, URL_WAIT_SECONDS)
        return self.status()

    def _on_login_url(self, url: str) -> None:
        # LEXIS returns e.g. "https:/aai.lexis.tech/..." (single slash). Browsers resolve that
        # relative to the current host when the page uses the same scheme, so fix it here.
        url = re.sub(r"^(https?):/+", r"\1://", url)
        with self._lock:
            if self.state == "awaiting_login":
                self.login_url = url
        logger.info("LEXIS login URL received, waiting for the admin to log in")
        self._url_event.set()

    def _login_and_connect(self, gen: int, project: str, resource: str) -> None:
        session = None
        try:
            from py4lexis.session import LexisSession

            # Blocks until the admin has logged in via the captured URL (or times out)
            session = LexisSession(
                suppress_print=True,
                suppress_welcome=True,
                reraise_exceptions=True,
                exit_on_error=False,
            )

            with self._lock:
                if gen != self._generation:
                    raise _Superseded()
                self.state = "connecting"
                self.login_url = None
                self.login_deadline = None
                self.username = session.get_username()

            logger.info(
                f"LEXIS login OK for {self.username}, connecting to VLQ backend ({project}/{resource})"
            )
            token = session.get_access_token()
            qbackend = _build_backend_with_timeout(project, resource, token)

            with self._lock:
                if gen != self._generation:
                    raise _Superseded()
                old_session = self._session
                self._session = session
                self._backend_token = token
                self.state = "ready"
                self.error = None
                self.connected_at = time.time()
            backend_module.use_vlq(qbackend)
            logger.info("VLQ backend ready")

            if old_session is not None and old_session is not session:
                _safe_logout(old_session)

        except _Superseded:
            logger.info("VLQ login was cancelled or superseded, discarding it")
            if session is not None:
                _safe_logout(session)
        except Exception as exc:
            logger.exception(f"VLQ login failed: {exc}")
            if "timeout" in str(exc).lower() and self.state == "awaiting_login":
                message = (
                    f"Login not completed within {LOGIN_TIMEOUT_SECONDS // 60} minutes"
                )
            else:
                message = str(exc) or type(exc).__name__
            with self._lock:
                if gen == self._generation:
                    # Keep serving with a previously connected session if there is one
                    self.state = "ready" if self._session is not None else "failed"
                    self.error = message
                    self.login_url = None
                    self.login_deadline = None
            if session is not None and session is not self._session:
                _safe_logout(session)
        finally:
            self._url_event.set()

    def check_session(self) -> None:
        """Raise VLQSessionExpired unless there is a usable VLQ session."""
        if not self.is_ready:
            raise VLQSessionExpired("No active VLQ session")

    def cancel(self) -> None:
        """Abandon a login or connection attempt in progress, keeping any existing session."""
        with self._lock:
            if self.state not in ("awaiting_login", "connecting"):
                return
            # The running attempt sees the generation change and discards its result
            self._generation += 1
            self.state = "ready" if self._session is not None else "idle"
            # The cancelled attempt may have set its own username
            self.username = (
                self._session.get_username() if self._session is not None else None
            )
            self.login_url = None
            self.login_deadline = None
            self.error = None
        logger.info("VLQ login attempt cancelled")

    async def logout(self) -> None:
        with self._lock:
            session = self._session
            self._session = None
            self._backend_token = None
            self._generation += 1
            self.state = "idle"
            self.login_url = None
            self.login_deadline = None
            self.username = None
            self.error = None
            self.connected_at = None
        backend_module.clear_vlq()
        if session is not None:
            await asyncio.to_thread(_safe_logout, session)

    def status(self) -> dict:
        self._expire_if_needed()
        with self._lock:
            return {
                "state": self.state,
                "project": self.project,
                "resource": self.resource,
                "login_url": self.login_url,
                "login_deadline": self.login_deadline,
                "username": self.username,
                "error": self.error,
                "connected_at": self.connected_at,
                "session_expires_at": self._session_expires_at(),
            }


manager = VLQSessionManager()


class _CaptureBrowser(webbrowser.BaseBrowser):
    """Receives the login URL py4lexis tries to open, instead of opening a browser on the server."""

    def open(self, url, new=0, autoraise=True):
        manager._on_login_url(url)
        return True


webbrowser.register(
    "lexis-capture", None, _CaptureBrowser("lexis-capture"), preferred=True
)
