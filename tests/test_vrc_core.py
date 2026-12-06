"""Injectable Core foundation matrix; no real services package, data or network."""
import asyncio
from contextlib import asynccontextmanager
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

import httpx

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("offline_core", ROOT / "services/vrc_core.py")
coremod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = coremod
spec.loader.exec_module(coremod)


class SessionPort:
    def __init__(self):
        self.generation = 1
        self.state = "authenticated"
        self.refs = 0
        self.restores = 0
        self.changed = asyncio.Event()

    async def ensure_restored(self):
        self.restores += 1
        return SimpleNamespace(status="authenticated" if self.state == "authenticated" else "invalid_credentials")

    @asynccontextmanager
    async def lease(self):
        if self.state != "authenticated":
            raise RuntimeError("no lease")
        self.refs += 1
        try:
            yield SimpleNamespace(generation=self.generation)
        finally:
            self.refs -= 1

    def inspect_session(self):
        return coremod.SessionSnapshot(self.generation, self.state)

    async def wait_session_changed(self, generation):
        while self.generation == generation and self.state != "closed":
            self.changed.clear()
            if self.generation != generation:
                break
            await self.changed.wait()
        return self.inspect_session()

    async def open_ws_handshake(self, lease):
        return httpx.Response(200, json={"ok": True, "token": "synthetic-secret"})

    def advance(self):
        self.generation += 1
        self.changed.set()


class CoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = SessionPort()
        self.calls = []
        self.checks = []
        self.allowed = True
        self.responses = []
        async def authorize(bot, event, action, **kwargs):
            self.checks.append((event.user_id, getattr(event, "group_id", None), action, kwargs))
            return self.allowed, ""
        self.authorize = authorize
        async def send(lease, operation, params):
            self.assertEqual(self.session.refs, 1)
            self.calls.append((lease.generation, operation.key, params))
            if self.responses:
                response = self.responses.pop(0)
                if isinstance(response, BaseException):
                    raise response
                return response
            return httpx.Response(200, json={"ok": True})
        self.send = send
        self.cores = []

    async def asyncTearDown(self):
        for core in self.cores:
            await core.close(.1)
        self.assertEqual(self.session.refs, 0)

    def make(self, **limits):
        config = dict(min_interval=.001, attempt_timeout=.2, max_deadline=2, backoff_cap=.01)
        config.update(limits)
        core = coremod.VRCCore(self.session, self.send, self.authorize,
                              limits=coremod.Limits(**config), jitter=lambda: 0)
        def parse(response):
            data = response.json()
            if response.status_code != 200 or data.get("ok") is not True:
                raise coremod.ProtocolError()
            return data
        for key, kind in (("read", "READ"), ("write", "WRITE")):
            core.register_operation(coremod.OperationSpec(key, "instances" if kind == "READ" else "gkick",
                                    "GET" if kind == "READ" else "DELETE",
                                    lambda p: "/groups/" + p["group_id"],
                                    lambda p: set(p) == {"group_id"} and isinstance(p["group_id"], str), parse,
                                    kind=kind, rejected_statuses=(400, 403)))
        core.freeze_registry()
        self.cores.append(core)
        return core

    def request(self, core, key="read", actor=42, group=7, target="grp_alpha", **kwargs):
        source = core.source(SimpleNamespace(self_id=1), SimpleNamespace(user_id=actor, group_id=group))
        return coremod.CoreRequest(source, key, target, {"group_id": target}, **kwargs)

    async def test_capacity_fifo_cancel_and_snapshot_authorization(self):
        core = self.make(max_pending=2, per_source=2)
        entered, release = asyncio.Event(), asyncio.Event()
        async def gated(lease, operation, params):
            entered.set(); await release.wait()
            return httpx.Response(200, json={"ok": True})
        core.send_once = gated
        first = core.submit(self.request(core))
        await entered.wait()
        request = self.request(core, actor=99, target="grp_beta")
        second = core.submit(request)
        request.params["group_id"] = "grp_mutated"
        self.assertEqual(core.submit(self.request(core)).rejection, "queue_full")
        stranger = self.request(core, actor=66).source
        self.assertFalse(core.cancel(second.request_id, stranger))
        self.assertTrue(core.cancel(second.request_id, request.source))
        cancelled = await second.handle.wait()
        self.assertEqual(cancelled.status, "cancelled")
        third = core.submit(self.request(core, actor=88, target="grp_beta"))
        release.set()
        self.assertEqual((await first.handle.wait()).status, "succeeded")
        self.assertEqual((await third.handle.wait()).canonical_target, "grp_beta")
        self.assertEqual(len(core.entries), 0)
        for actor, group, action, kwargs in self.checks:
            self.assertEqual(group, 7)
            self.assertEqual(kwargs["target_group_id"], kwargs["expected_group_id"])
        self.assertIsNone(core.inspect(first.request_id, stranger))

    async def test_waiting_revocation_generation_and_retry_authorization(self):
        for changed in ("permission", "generation"):
            core = self.make()
            entered, release = asyncio.Event(), asyncio.Event()
            async def check(bot, event, action, **kwargs):
                entered.set(); await release.wait()
                if changed == "generation":
                    self.session.advance()
                return changed != "permission", ""
            core.authorize = check
            submitted = core.submit(self.request(core))
            await entered.wait(); release.set()
            result = await submitted.handle.wait()
            self.assertEqual(result.status, "permission_denied" if changed == "permission" else "session_changed")
            self.assertEqual(result.execution_evidence, "not_sent")
        core = self.make(read_max_attempts=3)
        self.responses = [httpx.Response(503), httpx.Response(200, json={"ok": True})]
        count = [0]
        async def fresh(bot, event, action, **kwargs):
            count[0] += 1
            return count[0] == 1, ""
        core.authorize = fresh
        self.calls.clear()
        result = await core.execute(self.request(core))
        self.assertEqual(result.status, "permission_denied")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result.delivery_status, "withheld")

    async def test_read_retry_after_and_write_unknown_never_replays(self):
        for response in (httpx.Response(503), httpx.Response(200, json={"ok": False}),
                         httpx.ReadTimeout("synthetic-secret")):
            core = self.make()
            self.responses = [response]
            self.calls.clear()
            result = await core.execute(self.request(core, "write"))
            self.assertEqual(result.status, "outcome_unknown")
            self.assertEqual(result.execution_evidence, "unknown")
            self.assertEqual(len(self.calls), 1)
            self.assertNotIn("synthetic-secret", repr(result))
            receipt = core.inspect(result.request_id, next(iter(core.receipts.values())) and self.request(core).source)
            self.assertNotIn("data", receipt)
        core = self.make(read_max_attempts=2)
        self.calls.clear()
        self.responses = [httpx.Response(429, headers={"retry-after": ".01"}), httpx.Response(200, json={"ok": True})]
        result = await core.execute(self.request(core))
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.attempt_count, 2)
        self.assertEqual(len(self.calls), 2)
        self.responses = [httpx.Response(429, headers={"retry-after": "100"})]
        result = await core.execute(self.request(core))
        self.assertEqual(result.status, "expired")
        self.assertEqual(result.attempt_count, 1)

    async def test_wait_cancel_delivery_withhold_and_shutdown_unknown(self):
        core = self.make()
        entered, release = asyncio.Event(), asyncio.Event()
        async def gated(lease, operation, params):
            entered.set(); await release.wait()
            return httpx.Response(200, json={"ok": True, "sentinel": "sensitive-body"})
        core.send_once = gated
        request = self.request(core, "write")
        submitted = core.submit(request)
        await entered.wait()
        waiter = asyncio.create_task(submitted.handle.wait())
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertTrue(core.cancel(submitted.request_id, request.source))
        release.set()
        self.allowed = False
        result = await submitted.handle.wait()
        self.assertEqual(result.status, "succeeded")
        self.assertTrue(result.cancel_requested)
        self.assertEqual(result.delivery_status, "withheld")
        self.assertIsNone(result.data)
        self.assertNotIn("sensitive-body", repr(core.inspect(submitted.request_id, request.source)))
        self.allowed = True
        core2 = self.make()
        entered2 = asyncio.Event()
        async def forever(lease, operation, params):
            entered2.set(); await asyncio.Event().wait()
        core2.send_once = forever
        pending = core2.submit(self.request(core2, "write"))
        await entered2.wait()
        report = await core2.close(.01)
        self.assertIn(pending.request_id, report.unknown_request_ids)
        self.assertEqual((await pending.handle.wait()).status, "outcome_unknown")
        self.assertEqual(await core2.close(.01), report)
        self.assertTrue(core2.worker.done())
        self.assertEqual(core2.submit(self.request(core2)).rejection, "closed")

    async def test_registry_confirmation_session_and_ws_ports(self):
        confirmed = coremod.VRCCore(self.session, self.send, self.authorize,
                                   limits=coremod.Limits(min_interval=.001, max_deadline=2))
        self.cores.append(confirmed)
        confirmed.register_operation(coremod.OperationSpec("kick", "gkick", "DELETE", lambda p: "/fixed",
                                      lambda p: set(p) == {"group_id"}, lambda r: r.json(), kind="WRITE",
                                      confirmation_required=True))
        confirmed.freeze_registry()
        request = self.request(confirmed, "kick")
        self.assertEqual(confirmed.submit(request).rejection, "invalid_input")
        token = confirmed.confirm(request)
        submitted = confirmed.submit(coremod.replace(request, confirmation=token))
        self.assertTrue(submitted.accepted)
        self.assertEqual(confirmed.submit(coremod.replace(request, confirmation=token)).rejection, "invalid_input")
        self.assertEqual((await submitted.handle.wait()).status, "succeeded")
        self.session.state = "unauthenticated"
        self.assertEqual((await confirmed.execute(self.request(confirmed, "kick"))).status, "invalid_input")
        self.session.state = "authenticated"
        for value in (0, -1, float("inf"), True):
            with self.assertRaises(ValueError):
                coremod.Limits(max_pending=value)
        core = self.make(ws_events=1)
        with self.assertRaises(ValueError):
            core.register_operation(next(iter(core.registry.values())))
        bad = self.request(core)
        forged = coremod.SourceRef("1", "42", "group", "7", "x", bad.source.bot, bad.source.event, object())
        self.assertEqual(core.submit(coremod.CoreRequest(forged, "read", "grp_alpha", {"group_id": "grp_alpha"})).rejection, "invalid_input")
        self.assertEqual(core.submit(self.request(core, target="https://foreign.invalid")).rejection, "invalid_input")
        self.assertEqual((await core.execute(self.request(core, expected_generation=999))).status, "session_changed")
        token = await core.open_ws_handshake(self.session.generation)
        self.assertNotIn("synthetic-secret", repr(token))
        self.assertEqual(self.session.refs, 0)
        event = coremod.SafeEvent("friend-online", self.session.generation, "usr_test")
        self.assertTrue(core.publish_ws_event(event))
        self.assertFalse(core.publish_ws_event(event))
        self.assertEqual(core.event_gap, 1)
        self.assertFalse(core.publish_ws_event(coremod.SafeEvent("friend-online", 999)))
        wait = asyncio.create_task(core.wait_session_changed(self.session.generation))
        self.session.advance()
        self.assertEqual((await wait).generation, self.session.generation)
        wait = asyncio.create_task(core.wait_session_changed(self.session.generation))
        core.events.get_nowait()  # discard old generation event before blocking receiver
        receiver = asyncio.create_task(core.next_ws_event())
        await core.close(.1)
        self.assertEqual((await wait).state, "closed")
        self.assertIsNone(await receiver)
        self.assertFalse(core.auxiliary)

    async def test_typed_handshake_and_bounded_delivery_shutdown(self):
        core = self.make()
        from datetime import datetime, timezone
        from email.utils import format_datetime
        fixed = datetime(2026, 1, 1, tzinfo=timezone.utc)
        core.wall_clock = lambda: fixed
        cases = [(httpx.Response(401), "auth_blocked", None), (httpx.Response(403), "auth_blocked", None),
                 (httpx.Response(429, headers={"retry-after": "17"}), "rate_limited", 17),
                 (httpx.Response(429, headers={"retry-after": format_datetime(fixed.replace(second=20))}), "rate_limited", 20),
                 (httpx.Response(200, json={"ok": "true", "token": "secret"}), "protocol_error", None),
                 (httpx.ConnectError("secret-url"), "network_error", None)]
        original = self.session.open_ws_handshake
        for response, code, delay in cases:
            async def handshake(lease):
                if isinstance(response, Exception): raise response
                return response
            self.session.open_ws_handshake = handshake
            with self.assertRaises(coremod.HandshakeError) as caught:
                await core.open_ws_handshake(self.session.generation)
            self.assertEqual(caught.exception.error_code, code)
            self.assertEqual(caught.exception.retry_after, delay)
            self.assertNotIn("secret", repr(caught.exception))
        async def advance(lease):
            self.session.advance()
            return httpx.Response(200, json={"ok": True, "token": "secret"})
        self.session.open_ws_handshake = advance
        with self.assertRaises(coremod.HandshakeError) as caught:
            await core.open_ws_handshake(self.session.generation)
        self.assertEqual(caught.exception.error_code, "session_changed")
        self.session.open_ws_handshake = original
        entry = core.submit(self.request(core, "write"))
        await asyncio.shield(entry.handle._entry.future)
        entered = asyncio.Event()
        async def hang(*args, **kwargs):
            entered.set(); await asyncio.Event().wait()
        core.authorize = hang
        first = asyncio.create_task(entry.handle.wait())
        second = asyncio.create_task(entry.handle.wait())
        await entered.wait()
        self.assertEqual(len(core.deliveries), 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError): await first
        await core.close(.1)
        result = await second
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(result.delivery_status, "withheld")
        self.assertIsNone(result.data)
        self.assertFalse(core.deliveries)


if __name__ == "__main__":
    unittest.main()
