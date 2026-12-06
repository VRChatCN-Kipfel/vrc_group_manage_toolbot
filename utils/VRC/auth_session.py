"""Candidate authentication and leased HTTP session ownership, without bot imports."""
import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import re
import time
import uuid
from urllib.parse import quote

import httpx

from .cookie_store import auth_value, clone_jar, scoped_cookie, serialize
from .vrc_models import User

METHODS = {"totp": "/auth/twofactorauth/totp/verify",
           "emailOtp": "/auth/twofactorauth/emailotp/verify",
           "otp": "/auth/twofactorauth/otp/verify"}
RETRYABLE = {"invalid_code", "rate_limited", "network_error"}


@dataclass(frozen=True)
class AuthResult:
    status: str
    user: object = None
    request_id: str = None
    methods: tuple = ()
    expires_at: float = None
    retry_after: float = None
    error_code: str = None
    generation: int = None


@dataclass(frozen=True)
class SessionSnapshot:
    generation: int
    state: str
    revision: int = 0


@dataclass(frozen=True)
class PendingView:
    request_id: str
    methods: tuple
    expires_at: float


@dataclass(eq=False)
class Candidate:
    owner: str
    generation: int
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    client: object = None
    methods: tuple = ()
    deadline: float = None
    invalid: str = None
    busy: bool = False
    verified: bool = False
    task: object = None
    timer: object = None


@dataclass(eq=False)
class Session:
    client: object
    generation: int
    user: object
    refs: int = 0
    idle: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self):
        self.idle.set()


class SessionUnavailable(RuntimeError):
    def __init__(self, error_code, *, retry_after=None, http_status=None, generation=None):
        safe = {"rate_limited", "network_error", "protocol_error", "persistence_error", "auth_required",
                "invalid_credentials", "session_changed", "closed", "client_cleanup_failed", "needs_2fa",
                "unsupported_method", "invalid_lease", "invalid_transport_controls", "unauthenticated"}
        self.error_code = error_code if error_code in safe else "protocol_error"
        self.retry_after, self.http_status, self.generation = retry_after, http_status, generation
        super().__init__(self.error_code)


def parse_user(data):
    if not isinstance(data, dict):
        return AuthResult("protocol_error")
    if "requiresTwoFactorAuth" in data:
        methods = data["requiresTwoFactorAuth"]
        if (not isinstance(methods, list) or not methods or
                any(not isinstance(m, str) or not m for m in methods) or
                "id" in data or "displayName" in data):
            return AuthResult("protocol_error")
        supported = tuple(dict.fromkeys(m for m in methods if m in METHODS))
        return AuthResult("needs_2fa" if supported else "unsupported_method", methods=supported)
    if (not isinstance(data.get("id"), str) or not re.fullmatch(r"usr_[A-Za-z0-9-]+", data["id"]) or
            not isinstance(data.get("displayName"), str) or not data["displayName"].strip()):
        return AuthResult("protocol_error")
    try:
        return AuthResult("authenticated", user=User(**data))
    except ValueError:
        return AuthResult("protocol_error")


class AuthSession:
    def __init__(self, config, store, *, client_factory=None, clock=time.monotonic, ttl=30):
        self.config, self.store = config, store
        self.clock, self.ttl = clock, ttl
        self.factory = client_factory or (lambda **kwargs: httpx.AsyncClient(**kwargs))
        self.lock = asyncio.Lock()
        self.restore_lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.state_revision = 0
        self._state = "uninitialized"
        self.generation = 0
        self.restore_generation = None
        self.active = None
        self.restoring_jar = None
        self.attempts = {}
        self.tasks = set()
        self.retired = set()
        self.close_task = None
        self.cleanup_errors = []
        self.owned_clients = set()
        self.restore_result = AuthResult("invalid_credentials")

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        if value != self._state:
            self._state = value
            self.state_revision += 1
            self.changed.set()

    def _client(self, cookies=None):
        client = self.factory(base_url=self.config.base_url, timeout=self.config.timeout,
                              headers={"User-Agent": "VRChat-Group-Manage-ToolBot/1.0", "Accept": "application/json"},
                              cookies=cookies)
        self.owned_clients.add(client)
        return client

    def inspect_session(self):
        return SessionSnapshot(self.generation, self.state, self.state_revision)

    async def wait_session_changed(self, observed):
        if isinstance(observed, int):
            generation, revision = observed, self.state_revision
        else:
            generation, revision = observed.generation, observed.revision
        while self.generation == generation and self.state_revision == revision and self.state != "closed":
            self.changed.clear()
            if self.generation != generation or self.state_revision != revision or self.state == "closed":
                break
            await self.changed.wait()
        return self.inspect_session()

    async def open_ws_handshake(self, lease):
        # WS auth errors do not invalidate HTTP authentication on their own.
        return await self.send_once(lease, "GET", "/auth", ws_bootstrap=True)

    async def _close_client(self, client):
        try:
            await client.aclose()
        except Exception:
            self.cleanup_errors.append("client_cleanup_failed")
            return False
        self.owned_clients.discard(client)
        return True

    async def _safe_operation(self, coroutine):
        failures = len(self.cleanup_errors)
        result = await coroutine
        if len(self.cleanup_errors) != failures and result.status != "authenticated":
            return AuthResult("network_error", request_id=result.request_id,
                              error_code="client_cleanup_failed")
        return result

    @property
    def user_url(self):
        return self.config.base_url.rstrip("/") + "/auth/user"

    def inspect(self):
        return self.state

    def _track(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        def settled(task):
            self.tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                self.cleanup_errors.append("background_cleanup_failed")
        task.add_done_callback(settled)
        return task

    async def _response(self, client, method, path, **kwargs):
        try:
            response = await client.request(method, path, **kwargs)
        except httpx.RequestError:
            return AuthResult("network_error"), None
        if response.status_code == 429:
            try:
                delay = max(0, min(3600, float(response.headers.get("retry-after", "0"))))
            except ValueError:
                delay = None
            return AuthResult("rate_limited", retry_after=delay), None
        if response.status_code == 401:
            return AuthResult("invalid_credentials"), None
        if response.status_code != 200:
            return AuthResult("protocol_error"), None
        try:
            data = response.json()
        except ValueError:
            return AuthResult("protocol_error"), None
        return None, data

    async def _user(self, client, **kwargs):
        error, data = await self._response(client, "GET", "/auth/user", **kwargs)
        if error:
            return error
        result = parse_user(data)
        if result.status in {"authenticated", "needs_2fa"} and not auth_value(client.cookies, self.user_url):
            return AuthResult("protocol_error")
        return result

    async def ensure_restored(self):
        result = await self._safe_operation(self._restore_once())
        return AuthResult(result.status, result.user, result.request_id, result.methods,
                          result.expires_at, result.retry_after, result.error_code,
                          self.restore_generation)

    async def _restore_once(self):
        async with self.restore_lock:
            if self.state == "closed":
                return AuthResult("closed")
            if self.state != "uninitialized":
                return (AuthResult("authenticated", self.active.user)
                        if self.state == "authenticated" and self.active else self.restore_result)
            self.state = "restoring"
            self.changed.set()
            client = None
            try:
                jar = (scoped_cookie(self.config.auth_cookie, self.config.base_url)
                       if self.config.auth_cookie else self.store.load())
                client = self._client(jar)
                result = await self._user(client)
                async with self.lock:
                    if self.state == "closed":
                        return AuthResult("closed")
                    self.restore_result = result
                    if result.status == "authenticated":
                        try:
                            self.store.save(client.cookies)
                        except OSError:
                            self.restore_result = result = AuthResult("persistence_error")
                        else:
                            self.generation += 1
                            self.active = Session(client, self.generation, result.user)
                            self.config.auth_cookie = auth_value(client.cookies, self.user_url)
                            client = None
                    if client is not None:
                        self.restoring_jar = clone_jar(client.cookies)
                    self.state = "authenticated" if self.active else "unauthenticated"
                    self.changed.set()
                    self.restore_generation = self.generation
                    return result
            except (ValueError, TypeError, OSError):
                self.state = "unauthenticated" if self.state != "closed" else "closed"
                self.changed.set()
                self.restore_result = AuthResult("persistence_error")
                self.restore_generation = self.generation
                return self.restore_result
            except asyncio.CancelledError:
                if self.state != "closed":
                    self.state = "uninitialized"
                raise
            finally:
                if client is not None:
                    await self._close_client(client)

    def _valid(self, candidate):
        if self.state == "closed":
            return "closed"
        if candidate.invalid:
            return candidate.invalid
        if self.attempts.get(candidate.owner) is not candidate:
            return "superseded"
        if candidate.deadline is not None and self.clock() >= candidate.deadline:
            candidate.invalid = "expired"
            return "expired"
        if candidate.generation != self.generation:
            return "session_changed"
        return None

    def _result(self, candidate, result):
        return AuthResult(result.status, result.user, candidate.request_id, candidate.methods,
                          candidate.deadline, result.retry_after, result.error_code or result.status)

    async def _dispose(self, candidate):
        if self.attempts.get(candidate.owner) is candidate:
            self.attempts.pop(candidate.owner)
        timer = candidate.timer
        if timer and timer is not asyncio.current_task():
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
        if candidate.client is not None:
            client = candidate.client
            if await self._close_client(client):
                candidate.client = None

    async def _expire(self, candidate):
        await asyncio.sleep(max(0, candidate.deadline - self.clock()))
        candidate.invalid = candidate.invalid or "expired"
        if not candidate.busy:
            await self._dispose(candidate)

    def pending(self, owner):
        candidate = self.attempts.get(str(owner))
        if candidate and candidate.methods and not self._valid(candidate):
            return PendingView(candidate.request_id, candidate.methods, candidate.deadline)
        return None

    async def _start(self, owner, cookie, before_commit, username, password):
        if self.state == "closed":
            return AuthResult("closed")
        owner = str(owner)
        old = self.attempts.get(owner)
        if old:
            old.invalid = "superseded"
        candidate = Candidate(owner, self.generation, busy=True, task=asyncio.current_task())
        self.attempts[owner] = candidate
        try:
            initially_uninitialized = self.state in {"uninitialized", "restoring"}
            if old and not old.busy:
                await self._dispose(old)
            restored = await self.ensure_restored()
            if initially_uninitialized:
                candidate.generation = restored.generation
            invalid = self._valid(candidate)
            if invalid:
                return self._result(candidate, AuthResult(invalid))
            if cookie is None and restored.status == "authenticated":
                async with self.lease() as session:
                    snapshot = serialize(session.client.cookies, self.config.base_url)
                    restored = await self._user(session.client)
                    restored = await self._observe_user(session, restored, snapshot)
                invalid = self._valid(candidate)
                if invalid:
                    return self._result(candidate, AuthResult(invalid))
                if restored.status != "authenticated":
                    if restored.status == "invalid_credentials":
                        async with self.lock:
                            if self.active is session:
                                self.state = "unauthenticated"
                                self.changed.set()
                                self.restore_result = restored
                                self.restoring_jar = clone_jar(session.client.cookies)
                    else:
                        return self._result(candidate, restored)
            if cookie is None and restored.status == "authenticated":
                # Fresh authorization even when reusing, but no Basic/new session.
                async with self.lock:
                    invalid = self._valid(candidate)
                    if not invalid:
                        try:
                            if before_commit is not None:
                                await before_commit()
                        except Exception:
                            return self._result(candidate, AuthResult("permission_denied"))
                        invalid = self._valid(candidate)
                    return self._result(candidate, AuthResult(invalid) if invalid else restored)
            if cookie is not None:
                try:
                    jar = scoped_cookie(cookie, self.config.base_url)
                except ValueError:
                    return self._result(candidate, AuthResult("invalid_input"))
            else:
                if restored.status not in {"invalid_credentials", "needs_2fa", "unsupported_method", "network_error", "rate_limited"}:
                    return self._result(candidate, restored)
                jar = clone_jar(self.restoring_jar) if self.restoring_jar is not None else httpx.Cookies()
            candidate.client = self._client(jar)
            result = await self._user(candidate.client)
            invalid = self._valid(candidate)
            if invalid:
                return self._result(candidate, AuthResult(invalid))
            if cookie is None and result.status == "invalid_credentials":
                username = self.config.username if username is None else username
                password = self.config.password if password is None else password
                if not isinstance(username, str) or not username or not isinstance(password, str) or not password:
                    return self._result(candidate, AuthResult("invalid_input"))
                encoded = base64.b64encode((quote(username, safe="") + ":" + quote(password, safe="")).encode("utf-8")).decode("ascii")
                result = await self._user(candidate.client, headers={"Authorization": "Basic " + encoded})
            invalid = self._valid(candidate)
            if invalid:
                return self._result(candidate, AuthResult(invalid))
            if result.status == "needs_2fa":
                candidate.methods = result.methods
                candidate.deadline = self.clock() + self.ttl
                candidate.timer = self._track(self._expire(candidate))
                return self._result(candidate, result)
            if result.status == "authenticated":
                return await self._commit(candidate, result, before_commit)
            return self._result(candidate, result)
        finally:
            candidate.busy = False
            candidate.task = None
            if not candidate.methods or candidate.invalid or self._valid(candidate):
                await self._dispose(candidate)

    async def begin_login(self, owner, before_commit=None, username=None, password=None):
        return await self._safe_operation(self._track(self._start(owner, None, before_commit, username, password)))

    async def begin_cookie_login(self, owner, cookie, before_commit=None):
        return await self._safe_operation(self._track(self._start(owner, cookie, before_commit, None, None)))

    async def _retire(self, session):
        await session.idle.wait()
        if await self._close_client(session.client):
            self.retired.discard(session)

    async def _observe_user(self, session, result, snapshot):
        async with self.lock:
            if self.active is not session or self.state == "closed":
                return result
            self.config.auth_cookie = auth_value(session.client.cookies, self.user_url)
            if result.status != "authenticated":
                self.state = "unauthenticated"
                self.changed.set()
                self.restore_result = result
                self.restoring_jar = clone_jar(session.client.cookies)
            if snapshot != serialize(session.client.cookies, self.config.base_url):
                try:
                    self.store.save(session.client.cookies)
                except (OSError, ValueError, TypeError):
                    result = AuthResult("persistence_error")
                    self.state = "unauthenticated"
                    self.changed.set()
                    self.restore_result = result
            return result

    async def _commit(self, candidate, result, before_commit):
        async with self.lock:
            invalid = self._valid(candidate)
            if not invalid:
                try:
                    if before_commit is not None:
                        await before_commit()
                except Exception:
                    invalid = "permission_denied"
                invalid = invalid or self._valid(candidate)
            if invalid:
                candidate.invalid = invalid
                return self._result(candidate, AuthResult(invalid))
            try:
                self.store.save(candidate.client.cookies)
            except (OSError, ValueError, TypeError):
                candidate.invalid = "persistence_error"
                return self._result(candidate, AuthResult("persistence_error"))
            old = self.active
            self.generation += 1
            self.active = Session(candidate.client, self.generation, result.user)
            candidate.client = None
            self.config.auth_cookie = auth_value(self.active.client.cookies, self.user_url)
            self.state = "authenticated"
            self.changed.set()
            candidate.invalid = "cancelled"  # no longer a candidate; ownership transferred
            if old:
                self.retired.add(old)
                retirement = self._track(self._retire(old))
                retirement._vrc_retirement = True
            return self._result(candidate, result)

    async def verify(self, owner, request_id, method, code, before_commit=None):
        candidate = self.attempts.get(str(owner))
        if candidate is None or candidate.request_id != request_id:
            return AuthResult("superseded", request_id=request_id)
        invalid = self._valid(candidate)
        if invalid:
            if not candidate.busy:
                await self._dispose(candidate)
            return self._result(candidate, AuthResult(invalid))
        if candidate.busy:
            return self._result(candidate, AuthResult("busy"))
        method = method or (candidate.methods[0] if len(candidate.methods) == 1 else None)
        if method not in candidate.methods:
            return self._result(candidate, AuthResult("unsupported_method"))
        if not isinstance(code, str) or not code or len(code) > 128 or any(c.isspace() for c in code):
            return self._result(candidate, AuthResult("invalid_input"))
        if method in {"totp", "emailOtp"} and not re.fullmatch(r"[0-9]{6}", code):
            return self._result(candidate, AuthResult("invalid_input"))
        candidate.busy = True
        async def run():
            candidate.task = asyncio.current_task()
            result = AuthResult("protocol_error")
            try:
                invalid = self._valid(candidate)
                if invalid:
                    candidate.invalid = invalid
                    return self._result(candidate, AuthResult(invalid))
                if not candidate.verified:
                    error, data = await self._response(candidate.client, "POST", METHODS[method], json={"code": code})
                    invalid = self._valid(candidate)
                    if invalid:
                        result = AuthResult(invalid)
                    elif error:
                        result = error
                    elif not isinstance(data, dict) or type(data.get("verified")) is not bool:
                        result = AuthResult("protocol_error")
                    elif not data["verified"]:
                        result = AuthResult("invalid_code")
                    else:
                        candidate.verified = True
                if candidate.verified and not self._valid(candidate):
                    result = await self._user(candidate.client)
                    invalid = self._valid(candidate)
                    if invalid:
                        result = AuthResult(invalid)
                    elif result.status == "authenticated":
                        return await self._commit(candidate, result, before_commit)
                    elif result.status == "needs_2fa":
                        result = AuthResult("protocol_error")
                if result.status not in RETRYABLE:
                    candidate.invalid = result.status
                return self._result(candidate, result)
            finally:
                candidate.busy = False
                candidate.task = None
                if candidate.invalid or self._valid(candidate):
                    await self._dispose(candidate)
        task = self._track(run())
        candidate.task = task  # synchronous ownership registration before yielding
        return await self._safe_operation(task)

    async def cancel(self, owner, request_id):
        return await self._safe_operation(self._cancel(owner, request_id))

    async def _cancel(self, owner, request_id):
        candidate = self.attempts.get(str(owner))
        if not candidate or candidate.request_id != request_id:
            return AuthResult("superseded", request_id=request_id)
        candidate.invalid = "cancelled"
        if candidate.task and candidate.task is not asyncio.current_task():
            candidate.task.cancel()
            await asyncio.gather(candidate.task, return_exceptions=True)
        # A task cancelled before its first step never enters run's finally.
        # Dispose this exact object after termination, even when run did clean up.
        candidate.busy = False
        candidate.task = None
        await self._dispose(candidate)
        return self._result(candidate, AuthResult("cancelled"))

    @asynccontextmanager
    async def lease(self):
        await self.ensure_restored()
        async with self.lock:
            if self.state != "authenticated" or self.active is None:
                result = self.restore_result
                raise SessionUnavailable(result.status, retry_after=result.retry_after, generation=self.generation)
            session = self.active
            session.refs += 1
            session.idle.clear()
        try:
            yield session
        finally:
            async with self.lock:
                session.refs -= 1
                if session.refs == 0:
                    session.idle.set()

    async def request(self, method, path, **kwargs):
        async with self.lease() as session:
            response = await self.send_once(session, method, path, **kwargs)
            response.raise_for_status()
            return {} if response.status_code == 204 else response.json()

    async def send_once(self, session, method, path, **kwargs):
        if session.refs <= 0 or session.client not in self.owned_clients:
            raise SessionUnavailable("invalid_lease")
        if any(key in kwargs for key in ("auth", "cookies", "headers")):
            raise SessionUnavailable("invalid_transport_controls")
        ws_bootstrap = kwargs.pop("ws_bootstrap", False)
        before = serialize(session.client.cookies, self.config.base_url)
        try:
            response = await session.client.request(method, path, **kwargs)
        except httpx.RequestError:
            if method == "GET" and path == "/auth/user":
                await self._observe_user(session, AuthResult("network_error"), before)
            raise
        if method == "GET" and path == "/auth/user":
            if response.status_code == 401:
                observed = AuthResult("invalid_credentials")
            elif response.status_code == 429:
                from email.utils import parsedate_to_datetime
                from datetime import datetime, timezone
                import math
                delay = None
                try:
                    value = response.headers.get("retry-after", "")
                    try:
                        delay = float(value)
                    except ValueError:
                        delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
                    if not math.isfinite(delay) or delay < 0:
                        delay = None
                except (ValueError, TypeError, OverflowError):
                    delay = None
                observed = AuthResult("rate_limited", retry_after=delay)
            elif response.status_code != 200:
                observed = AuthResult("protocol_error")
            else:
                try:
                    observed = parse_user(response.json())
                except ValueError:
                    observed = AuthResult("protocol_error")
                if observed.status == "authenticated" and not auth_value(session.client.cookies, self.user_url):
                    observed = AuthResult("protocol_error")
            observed = await self._observe_user(session, observed, before)
            if observed.status != "authenticated":
                raise SessionUnavailable(observed.status, retry_after=observed.retry_after,
                                         http_status=response.status_code, generation=session.generation)
        async with self.lock:
            if self.active is session and self.state != "closed":
                self.config.auth_cookie = auth_value(session.client.cookies, self.user_url)
                if (response.status_code == 401 and not ws_bootstrap) or not self.config.auth_cookie:
                    self.state = "unauthenticated"
                    self.changed.set()
                    self.restore_result = AuthResult("invalid_credentials")
                if before != serialize(session.client.cookies, self.config.base_url):
                    try:
                        self.store.save(session.client.cookies)
                    except (OSError, ValueError, TypeError):
                        raise SessionUnavailable("persistence_error") from None
        return response


    async def _close(self):
        self.state = "closed"
        self.changed.set()
        for candidate in list(self.attempts.values()):
            candidate.invalid = "closed"
        # Restore is serialized so close cannot orphan a restoring client.
        async with self.restore_lock:
            pass
        current = asyncio.current_task()
        # The registry includes superseded attempts no longer in the owner map.
        # Retirement tasks must drain, not be cancelled while old leases exist.
        retirement_tasks = {task for task in self.tasks if getattr(task, "_vrc_retirement", False)}
        candidate_tasks = self.tasks - retirement_tasks - {current}
        timers = {c.timer for c in self.attempts.values() if c.timer}
        for task in candidate_tasks | timers:
            if task is not current:
                task.cancel()
        await asyncio.gather(*(candidate_tasks | timers), return_exceptions=True)
        for candidate in list(self.attempts.values()):
            await self._dispose(candidate)
        if self.active:
            await self.active.idle.wait()
            if await self._close_client(self.active.client):
                self.active = None
        remaining = [task for task in self.tasks if task is not current and not task.done()]
        if remaining:
            await asyncio.gather(*remaining)
        # Failed resources remain owned; retry each after all in-flight work drains.
        for client in list(self.owned_clients):
            await self._close_client(client)
        if self.cleanup_errors or self.owned_clients:
            raise SessionUnavailable("client_cleanup_failed")

    async def close(self):
        if self.close_task is None:
            self.close_task = asyncio.create_task(self._close())
        await asyncio.shield(self.close_task)
