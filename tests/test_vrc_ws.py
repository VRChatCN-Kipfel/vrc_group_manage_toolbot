"""Single offline WS matrix: fake sockets/Core, no bot/store/network imports."""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch
import json

ROOT = Path(__file__).resolve().parents[1]

# vrc_ws 用 `from ...services.vrc_core`，需要包上下文才能解析；
# 这里搭最小骨架，再把离线 core 挂到真实点分名下供其导入。
_pkg = "vrc_group_manage_toolbot"
for _name, _sub in ((_pkg, ""), (f"{_pkg}.utils", "utils"),
                    (f"{_pkg}.utils.VRC", "utils/VRC"),
                    (f"{_pkg}.services", "services")):
    if _name not in sys.modules:
        _m = ModuleType(_name)
        _m.__path__ = [str(ROOT / _sub) if _sub else str(ROOT)]
        _m.__package__ = _name
        sys.modules[_name] = _m

cs = importlib.util.spec_from_file_location("ws_offline_core", ROOT / "services/vrc_core.py")
coremod = importlib.util.module_from_spec(cs)
cs.loader.exec_module(coremod)
spec = importlib.util.spec_from_file_location("ws_offline_listener", ROOT / "utils/VRC/vrc_ws.py")
wsmod = importlib.util.module_from_spec(spec)
wsmod.__package__ = f"{_pkg}.utils.VRC"
sys.modules["ws_offline_listener"] = wsmod
with patch.dict(sys.modules, {f"{_pkg}.services.vrc_core": coremod,
                              "services.vrc_core": coremod}):
    spec.loader.exec_module(wsmod)


class FakeCore:
    def __init__(self, state="authenticated"):
        self.snapshot = coremod.SessionSnapshot(1, state, 1)
        self.closed = False
        self.changed = asyncio.Event()
        self.calls = []
        self.events = []
        self.errors = []
        self.block = None
        self.wait_inputs = []

    def inspect_session(self):
        return self.snapshot

    def change(self, generation=2, state="authenticated"):
        self.snapshot = coremod.SessionSnapshot(generation, state, self.snapshot.revision + 1)
        self.changed.set()

    async def wait_session_changed(self, snapshot):
        self.wait_inputs.append(snapshot)
        while self.snapshot == snapshot and not self.closed:
            self.changed.clear()
            await self.changed.wait()
        return self.snapshot

    async def open_ws_handshake(self, generation):
        self.calls.append(generation)
        if self.block is not None:
            await self.block.wait()
        if self.errors:
            raise self.errors.pop(0)
        return coremod.HandshakeToken(generation, "secret/token+" + str(generation))

    def publish_ws_event(self, event):
        if len(self.events) >= 2 or event.generation != self.snapshot.generation:
            return False
        self.events.append(event)
        return True


class Socket:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.closes = 0

    async def recv(self):
        item = await self.queue.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        self.closes += 1


async def until(predicate):
    async def run():
        while not predicate():
            await asyncio.sleep(0)
    await asyncio.wait_for(run(), 1)


class WSTests(unittest.IsolatedAsyncioTestCase):
    def listener(self, core, connector, **kwargs):
        listener = wsmod.VRCWebSocket(core, connector=connector, **kwargs)
        self.addAsyncCleanup(listener.close)
        return listener

    async def test_committed_token_safe_events_and_generation_reconnect(self):
        core = FakeCore()
        sockets, urls = [], []
        async def connector(url, limits):
            urls.append(url)
            socket = Socket()
            sockets.append(socket)
            return socket
        listener = self.listener(core, connector)
        first = listener.start()
        self.assertIs(listener.start(), first)
        await until(lambda: listener.state == "connected")
        self.assertEqual(urls, ["wss://pipeline.vrchat.cloud/?auth=secret%2Ftoken%2B1"])
        for raw in ("bad", "[]", '{"type":[]}', b"binary", "x" * 262145,
                    json.dumps({"type":"unrecognized", "content":{}}),
                    json.dumps({"type":"notification", "content":"bad"})):
            sockets[0].queue.put_nowait(raw)
        sockets[0].queue.put_nowait(json.dumps({"type":"friend-online", "content":json.dumps({"userId":"usr_test", "secret":"SENTINEL"})}))
        await until(lambda: len(core.events) == 1)
        self.assertEqual(core.events[0], coremod.SafeEvent("friend-online", 1, "usr_test"))
        self.assertNotIn("SENTINEL", repr(core.events))
        core.change()
        sockets[0].queue.put_nowait(json.dumps({"type":"notification", "content":{}}))
        await until(lambda: len(sockets) == 2 and listener.state == "connected")
        self.assertGreaterEqual(sockets[0].closes, 1)
        self.assertEqual(core.calls, [1, 2])
        self.assertNotEqual(urls[0], urls[1])
        self.assertTrue(all(isinstance(x, coremod.SessionSnapshot) for x in core.wait_inputs))
        await listener.close()
        self.assertFalse(listener._children)
        self.assertTrue(first.done())
        self.assertEqual(listener.state, "closed")
        self.assertNotIn("secret/token", repr(vars(listener)))

    async def test_idle_same_generation_revision_and_cancel_before_start(self):
        for state in ("uninitialized", "unauthenticated"):
            core = FakeCore(state)
            async def connector(*args):
                return Socket()
            listener = self.listener(core, connector)
            listener.start()
            await until(lambda: listener.state == "waiting_session")
            self.assertEqual(core.calls, [])
            core.change(1)
            await until(lambda: listener.state == "connected")
            await listener.close()
            self.assertFalse(listener._children)
        listener = self.listener(FakeCore(), connector)
        listener.start()
        await listener.close()
        self.assertEqual(listener.state, "closed")

    async def test_auth_blocked_waits_and_5xx_rate_network_backoff(self):
        for status, code in ((401,"auth_blocked"), (403,"auth_blocked"),
                             (503,"protocol_error"), (429,"rate_limited"), (None,"network_error")):
            with self.subTest(status=status):
                core = FakeCore()
                core.errors = [coremod.HandshakeError(code, generation=1, http_status=status, retry_after=17)]
                async def connector(*args):
                    return Socket()
                listener = self.listener(core, connector)
                listener.start()
                await until(lambda: listener.state in {"auth_blocked", "backoff"})
                self.assertEqual(listener.state, "auth_blocked" if status in (401,403) else "backoff")
                self.assertEqual(core.calls, [1])
                core.change()
                await until(lambda: listener.state == "connected")
                await listener.close()
        self.assertEqual(listener._delay(20, 1000), 1000)
        self.assertGreater(listener._delay(0), 0)

    async def test_cancel_and_change_during_bootstrap_and_connection(self):
        for stage in ("bootstrap", "connection"):
            for change in (False, True):
                core = FakeCore()
                gate = asyncio.Event()
                entered = asyncio.Event()
                if stage == "bootstrap":
                    core.block = gate
                async def connector(*args):
                    entered.set()
                    if stage == "connection":
                        await gate.wait()
                    return Socket()
                listener = self.listener(core, connector)
                listener.start()
                await until(lambda: bool(core.calls))
                if stage == "connection":
                    await entered.wait()
                if change:
                    core.change()
                    gate.set()
                    await until(lambda: listener.state == "connected")
                    self.assertEqual(core.calls[-1], 2)
                await listener.close()
                self.assertFalse(listener._children)
                self.assertIsNone(listener._socket)

    async def test_disconnect_retries_and_overflow_is_lossy(self):
        core, sockets = FakeCore(), []
        async def connector(*args):
            socket = Socket()
            sockets.append(socket)
            return socket
        limits = wsmod.WSLimits(backoff_base=.01, backoff_cap=.02, stable_seconds=.02)
        listener = self.listener(core, connector, limits=limits, jitter=lambda: 0)
        listener.start()
        await until(lambda: listener.state == "connected")
        for _ in range(3):
            sockets[0].queue.put_nowait('{"type":"notification","content":{}}')
        await until(lambda: listener.dropped == 1)
        sockets[0].queue.put_nowait(RuntimeError("token URL secret"))
        await until(lambda: len(sockets) == 2)
        self.assertEqual(len(core.events), 2)
        self.assertNotIn("token URL", repr(vars(listener)))
        await listener.close()

    async def test_retry_after_public_core_http_and_transport_not_before(self):
        from contextlib import asynccontextmanager
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime
        import httpx

        now = datetime.now(timezone.utc).replace(microsecond=0)
        for route in ("core", "transport"):
            for header in ("120", format_datetime(now + timedelta(seconds=120), usegmt=True)):
                for stop in (True, False):
                    with self.subTest(route=route, header=header, stop=stop):
                        session = FakeCore()
                        calls = []
                        @asynccontextmanager
                        async def lease():
                            yield SimpleNamespace(generation=session.snapshot.generation)
                        async def http_bootstrap(leased):
                            calls.append(leased.generation)
                            if leased.generation == 1:
                                return httpx.Response(429, headers={"Retry-After":header})
                            return httpx.Response(200, json={"ok":True,"token":"next-token"})
                        session.lease = lease
                        session.inspect_session = session.inspect_session
                        session.open_ws_handshake = http_bootstrap
                        core = coremod.VRCCore(session, None, None, wall_clock=lambda: now)
                        self.addAsyncCleanup(core.close)
                        transports = []
                        async def connector(url, limits):
                            transports.append(url)
                            if route == "transport" and len(transports) == 1:
                                error = RuntimeError("sensitive URL")
                                error.response = SimpleNamespace(status_code=429, headers={"Retry-After":header})
                                raise error
                            return Socket()
                        port = core if route == "core" else FakeCore()
                        listener = self.listener(port, connector)
                        listener.start()
                        await until(lambda: listener.state == "rate_paused")
                        self.assertEqual(listener.error_code, "rate_limited")
                        # Same-generation revisions cannot bypass the server not-before.
                        target = session if route == "core" else port
                        target.change(1)
                        await asyncio.sleep(.01)
                        self.assertEqual(listener.state, "rate_paused")
                        self.assertEqual(len(calls) if route == "core" else len(transports), 1)
                        if not stop:
                            target.change(2)
                            await until(lambda: listener.state == "connected")
                        await listener.close()
                        self.assertFalse(listener._children)
                        self.assertIsNone(core.handshake_task)

        # In-budget server waits are preserved, not shortened by exponential cap.
        core = FakeCore()
        core.errors = [coremod.HandshakeError("rate_limited", generation=1, http_status=429, retry_after=.08)]
        async def connector(*args):
            return Socket()
        listener = self.listener(core, connector, limits=wsmod.WSLimits(backoff_base=.01, backoff_cap=.1), jitter=lambda:0)
        listener.start()
        await until(lambda: listener.state == "backoff")
        await asyncio.sleep(.02)
        self.assertEqual(core.calls, [1])
        core.change()
        await until(lambda: listener.state == "connected")
        await listener.close()
        # Same-generation revision does not erase an in-budget not-before.
        for outcome in ("complete", "stop", "generation"):
            core = FakeCore()
            call_times = []
            original = core.open_ws_handshake
            async def timed_handshake(generation):
                call_times.append(asyncio.get_running_loop().time())
                return await original(generation)
            core.open_ws_handshake = timed_handshake
            core.errors = [coremod.HandshakeError("rate_limited", generation=1, http_status=429, retry_after=.08)]
            listener = self.listener(core, connector, limits=wsmod.WSLimits(backoff_base=.01, backoff_cap=.1), jitter=lambda:0)
            listener.start()
            await until(lambda: listener.state == "backoff")
            core.change(1)
            await asyncio.sleep(.02)
            core.change(1, "unauthenticated")
            await asyncio.sleep(.01)
            core.change(1)
            self.assertEqual(core.calls, [1])
            if outcome == "complete":
                await until(lambda: listener.state == "connected")
                self.assertGreaterEqual(call_times[1] - call_times[0], .08)
                self.assertEqual(core.calls, [1, 1])
            elif outcome == "generation":
                core.change(2)
                await until(lambda: listener.state == "connected")
                self.assertEqual(core.calls, [1, 2])
            await listener.close()
            self.assertFalse(listener._children)
            if outcome == "stop":
                self.assertEqual(core.calls, [1])
        # Invalid bounds retain local finite retry; valid numeric bounds are exact.
        self.assertEqual(listener._delay(0, 120), 120)
        self.assertLessEqual(listener._delay(0, float("nan")), .1)

    async def test_blocked_generation_and_owned_close_matrix(self):
        for status in (401, 403):
            for stop in (True, False):
                core = FakeCore()
                core.errors = [coremod.HandshakeError("auth_blocked", generation=1, http_status=status)]
                async def connector(*args):
                    return Socket()
                listener = self.listener(core, connector)
                listener.start()
                await until(lambda: listener.state == "auth_blocked")
                for state in ("authenticated", "unauthenticated", "authenticated"):
                    core.change(1, state)
                    await asyncio.sleep(.005)
                    self.assertEqual(core.calls, [1])
                    self.assertEqual(listener.state, "auth_blocked")
                if not stop:
                    core.change(2)
                    await until(lambda: listener.state == "connected")
                    self.assertEqual(core.calls, [1, 2])
                await listener.close()
                self.assertFalse(listener._children)

        for failure in ("blocked", "error", "timeout", "no_abort"):
            core = FakeCore()
            entered, gate = asyncio.Event(), asyncio.Event()
            socket = Socket()
            aborted = []
            if failure != "no_abort":
                socket.transport = SimpleNamespace(abort=lambda: aborted.append(True))
            async def close_socket():
                socket.closes += 1
                entered.set()
                if failure == "blocked":
                    await gate.wait()
                elif failure in ("error", "no_abort"):
                    raise RuntimeError("secret close reason")
                else:
                    await asyncio.Event().wait()
            socket.close = close_socket
            async def connector(*args):
                return socket
            listener = self.listener(core, connector, limits=wsmod.WSLimits(close_timeout=.02))
            listener.start()
            await until(lambda: listener.state == "connected")
            socket.queue.put_nowait(RuntimeError("disconnect"))
            await entered.wait()
            # Stop while the supervisor is already closing a disconnected socket.
            stopping = asyncio.create_task(listener.close())
            await asyncio.sleep(0)
            gate.set()
            if failure == "no_abort":
                with self.assertRaisesRegex(wsmod.SocketCleanupError, "^socket_cleanup_failed$"):
                    await asyncio.wait_for(stopping, 1)
            else:
                await asyncio.wait_for(stopping, 1)
            self.assertFalse(listener._closing_tasks)
            self.assertFalse(listener._children)
            if failure == "no_abort":
                self.assertEqual(listener.state, "cleanup_failed")
                self.assertEqual(listener.cleanup_error, "socket_cleanup_failed")
                self.assertTrue(listener._pending_sockets)
                # Explicit retry can recover ownership after a close failure.
                socket.close = Socket.close.__get__(socket)
                await listener.close()
                self.assertFalse(listener._pending_sockets)
            else:
                self.assertFalse(listener._pending_sockets)
                self.assertEqual(listener.state, "closed")
                if failure != "blocked":
                    self.assertEqual(aborted, [True])
                    self.assertEqual(listener.cleanup_error, "socket_close_aborted")
            await listener.close()
            self.assertNotIn("secret close reason", repr(vars(listener)))

    async def test_production_connector_options_and_stable_backoff_reset(self):
        captured = {}
        socket = Socket()
        class FakeConnect:
            def __init__(self, url, **kwargs):
                captured.update(kwargs)
            def __await__(self):
                async def result():
                    return socket
                return result().__await__()
        with patch.object(wsmod, "_NoRedirectConnect", FakeConnect):
            self.assertIs(await wsmod._connect("wss://pipeline.vrchat.cloud/?auth=fake", wsmod.WSLimits()), socket)
        self.assertEqual({key:captured[key] for key in ("proxy", "open_timeout", "close_timeout", "ping_interval", "ping_timeout", "max_size", "max_queue")},
                         {"proxy":None, "open_timeout":10, "close_timeout":5, "ping_interval":30, "ping_timeout":10, "max_size":262144, "max_queue":128})
        self.assertIs(captured["logger"], wsmod._WIRE_LOG)
        self.assertTrue(captured["logger"].disabled)
        # ping/pong is library configuration only; no actual frame exchange here.
        core, sockets, now, attempts = FakeCore(), [], [0.0], []
        async def connector(*args):
            current = Socket()
            sockets.append(current)
            return current
        listener = self.listener(core, connector, clock=lambda:now[0])
        def delay(attempt, retry_after=None):
            attempts.append(attempt)
            return .005
        listener._delay = delay
        listener.start()
        for index in range(3):
            await until(lambda: len(sockets) > index and listener.state == "connected")
            if index == 2:
                now[0] = 61
            sockets[index].queue.put_nowait(RuntimeError("disconnect"))
            await until(lambda: len(attempts) > index)
        self.assertEqual(attempts[:3], [0, 1, 0])
        await listener.close()

    async def test_limits_redirect_and_typed_transport_errors(self):
        for kwargs in ({"frame_bytes":0}, {"handshake_timeout":float("inf")}, {"input_queue":True}):
            with self.assertRaises(ValueError):
                wsmod.WSLimits(**kwargs)
        listener = self.listener(FakeCore(), lambda *args: None)
        for status in (401,403,429,503):
            error = RuntimeError("secret URL")
            error.response = SimpleNamespace(status_code=status, headers={"Retry-After":"17"})
            result = listener._transport_error(error, 1)
            self.assertEqual(result.error_code, "auth_blocked" if status in (401,403) else "rate_limited" if status == 429 else "network_error")
            self.assertNotIn("secret", str(result))
        connection = wsmod._NoRedirectConnect("wss://pipeline.vrchat.cloud/?auth=secret", logger=wsmod._WIRE_LOG)
        self.assertEqual(str(connection.process_redirect(RuntimeError("secret"))), "ws_handshake_rejected")
        self.assertTrue(wsmod._WIRE_LOG.disabled)


if __name__ == "__main__":
    unittest.main()
