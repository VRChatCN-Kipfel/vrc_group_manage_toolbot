"""Independent, injectable Core foundation. No bot/store imports or production wiring.

Session port: ensure_restored(), lease() -> generation-bearing lease,
inspect_session() -> SessionSnapshot, wait_session_changed(generation).
Sender port: async send_once(lease, OperationSpec, immutable params) -> response.
Authorization port receives the captured real bot/event and fixed registry action.
Only the later integration layer may construct/register production operations.
"""
import asyncio
from collections import deque, OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
from types import MappingProxyType
import re
import time
import uuid

import httpx


@dataclass(frozen=True)
class Limits:
    max_pending: int = 32
    per_source: int = 4
    payload_bytes: int = 16384
    result_bytes: int = 262144
    result_items: int = 1000
    receipt_entries: int = 128
    receipt_ttl: float = 300
    ws_events: int = 128
    attempt_timeout: float = 30
    max_deadline: float = 120
    min_interval: float = 1.5
    read_max_attempts: int = 3
    backoff_cap: float = 30

    def __post_init__(self):
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError("invalid Core limits")
        for name in ("max_pending", "per_source", "payload_bytes", "result_bytes", "result_items", "receipt_entries", "ws_events", "read_max_attempts"):
            if type(getattr(self, name)) is not int:
                raise ValueError("integer limit required")


@dataclass(frozen=True, repr=False)
class SourceRef:
    bot_id: str
    actor: str
    kind: str
    group_id: str | None
    correlation_id: str
    bot: object = field(compare=False, repr=False)
    event: object = field(compare=False, repr=False)
    issuer: object = field(compare=False, repr=False)

    @property
    def identity(self):
        return self.bot_id, self.actor, self.kind, self.group_id


@dataclass(frozen=True, repr=False)
class SystemSource:
    """非消息事件的来源：本进程自己的代码触发，不对应任何 QQ 用户。

    **保留真实的事件对象**（`GroupRequestEvent` 是真的，只是它不是
    `MessageEvent`）。这样审计能写出"因为 flag=xxx 的申请产生了这次调用"，
    调用不是无源之水。

    为什么不做操作级白名单：Core 的授权链回答的是"**这个 QQ 用户**能不能通过
    机器人做这件事"，而系统来源没有用户，对它没有可判定的对象。机器人进程本身
    就是信任边界——能构造 `SystemSource` 的代码，同样能改掉任何声明表或白名单
    本身。加一层限制挡不住写它的人，只挡住不写它的人，而后者本来就不会写。

    真正的防护在别处，而且都已经在：`OperationSpec.validate`（参数形状）、
    `_transport` 固定分支 + `quote(safe="")`（数据只能填参数槽，换不了端点）、
    `freeze_registry`（运行期不能新增操作）、`_digest` 绑定、以及审计。
    """

    trigger: str
    correlation_id: str
    bot: object = field(compare=False, repr=False)
    event: object = field(compare=False, repr=False)
    issuer: object = field(compare=False, repr=False)

    @property
    def identity(self):
        return ("system", self.trigger, self.correlation_id)


@dataclass(frozen=True)
class OperationSpec:
    key: str
    action: str
    method: str
    path: object = field(repr=False)  # trusted resolver, never supplied in a request
    validate: object = field(repr=False)
    parse: object = field(repr=False)  # confirms endpoint-specific HTTP and schema
    kind: str = "READ"
    temporary_statuses: tuple = (502, 503, 504)
    rejected_statuses: tuple = ()  # WRITE rejection evidence requires explicit review
    allow_not_sent_retry: bool = False
    target_required: bool = True
    confirmation_required: bool = False
    qq_target_param: str | None = None

    def __post_init__(self):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.key) or not self.action:
            raise ValueError("invalid operation")
        if self.kind not in {"READ", "WRITE"} or self.method not in {"GET", "POST", "PUT", "DELETE", "PATCH"}:
            raise ValueError("invalid operation type")
        if self.kind == "READ" and self.method != "GET":
            raise ValueError("READ must be reviewed GET")
        if not all(callable(x) for x in (self.path, self.validate, self.parse)):
            raise ValueError("operation schemas required")
        if self.key == "update_member_role":
            raise ValueError("unsupported roleIds operation")


@dataclass(frozen=True, repr=False)
class CoreRequest:
    source: SourceRef
    operation_key: str
    canonical_target: str | None
    params: object = field(default_factory=dict)
    deadline: float | None = None
    confirmation: str | None = None
    expected_generation: int | None = None


@dataclass(frozen=True, repr=False)
class CoreResult:
    request_id: str
    status: str
    operation_key: str
    canonical_target: str | None
    data: object = None
    safe_error_code: str | None = None
    retry_after: float | None = None
    attempt_count: int = 0
    session_generation: int | None = None
    execution_evidence: str = "not_sent"
    cancel_requested: bool = False
    delivery_status: str = "pending"

    def __repr__(self):
        return f"CoreResult(status={self.status!r}, evidence={self.execution_evidence!r})"


@dataclass(frozen=True)
class SessionSnapshot:
    generation: int
    state: str
    revision: int = 0


@dataclass(frozen=True)
class SafeEvent:
    """监听层能交出去的事件元数据。

    默认只带类型与稳定标识，不含任何文本。`payload` 是**唯一**的例外，
    且仅对 notification-v2 开放：那里承载群公告/群帖等需要展示的标题与
    正文，由监听层按白名单裁剪后放入（见 vrc_ws._notification_payload）。
    其它事件类型的 payload 恒为 None。
    """
    type: str
    generation: int
    resource_id: str | None = None
    correlation_id: str | None = None
    payload: object = None


@dataclass(frozen=True, repr=False)
class HandshakeToken:
    generation: int
    token: str = field(repr=False)

    def __repr__(self):
        return f"HandshakeToken(generation={self.generation}, token=<redacted>)"


@dataclass(frozen=True)
class ShutdownReport:
    unknown_request_ids: tuple
    safe_close_error: str | None = None


class NotSentError(Exception):
    """Sender may raise ONLY when it can prove zero business bytes dispatched."""


class ProtocolError(Exception):
    pass


class HandshakeError(Exception):
    def __init__(self, error_code, *, generation=None, http_status=None, retry_after=None):
        self.error_code = error_code
        self.generation, self.http_status, self.retry_after = generation, http_status, retry_after
        super().__init__(error_code)


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _plain(value):
    if isinstance(value, (dict, MappingProxyType)):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


@dataclass(eq=False)
class _Entry:
    request: CoreRequest
    spec: OperationSpec
    request_id: str
    future: asyncio.Future
    state: str = "queued"
    cancelled: bool = False
    dispatched: bool = False
    attempts: int = 0
    generation: int | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class ResultHandle:
    def __init__(self, core, entry):
        self._core, self._entry = core, entry
        self._delivery = None

    async def wait(self):
        # A cancelled waiter does not cancel execution or its durable terminal receipt.
        result = await asyncio.shield(self._entry.future)
        if self._core.closed:
            return replace(result, data=None, delivery_status="withheld")
        if self._delivery is None or self._delivery.done():
            if len(self._core.deliveries) >= self._core.limits.receipt_entries:
                return replace(result, data=None, delivery_status="withheld")
            task = asyncio.create_task(self._core._deliver(self._entry.request, self._entry.spec, result))
            self._delivery = task
            self._core.deliveries.add(task)
            task.add_done_callback(self._core.deliveries.discard)
        try:
            return await asyncio.shield(self._delivery)
        except asyncio.CancelledError:
            if self._core.closed:
                return replace(result, data=None, delivery_status="withheld")
            raise


@dataclass(frozen=True)
class Submission:
    accepted: bool
    request_id: str
    rejection: str | None = None
    handle: object = field(default=None, repr=False)


class VRCCore:
    def __init__(self, session, send_once, authorize, *, limits=None, clock=time.monotonic,
                 jitter=lambda: 0.5, wall_clock=lambda: datetime.now(timezone.utc),
                 system_triggers=()):
        self.session, self.send_once, self.authorize = session, send_once, authorize
        self.limits, self.clock = limits or Limits(), clock
        self.jitter, self.wall_clock = jitter, wall_clock
        triggers = frozenset(system_triggers)
        if any(not isinstance(item, str) or not item for item in triggers):
            raise ValueError("system_triggers must be non-empty strings")
        # Core 不认识"入群申请"这种业务词，只知道"有一个被注入的触发源集合"。
        self.system_triggers = triggers
        self.registry = {}
        self.frozen = False
        self.issuer = object()
        self.queue = deque()
        self.entries = {}
        self.receipts = OrderedDict()
        self.confirmations = OrderedDict()
        self.wake = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.worker = None
        self.attempt_task = None
        self.current = None
        self.closed = False
        self.close_task = None
        self.last_dispatch = -float("inf")
        self.events = asyncio.Queue(maxsize=self.limits.ws_events)
        self.event_gap = 0
        self.auxiliary = set()
        self.handshake_task = None
        self.deliveries = set()

    def source(self, bot, event):
        """Adapter-only factory. Never call with identities parsed from message text."""
        actor, bot_id = str(event.user_id), str(bot.self_id)
        group = getattr(event, "group_id", None)
        if not actor.isdecimal() or not bot_id.isdecimal() or (group is not None and not str(group).isdecimal()):
            raise ValueError("invalid trusted source")
        return SourceRef(bot_id, actor, "group" if group is not None else "private",
                         str(group) if group is not None else None, uuid.uuid4().hex, bot, event, self.issuer)

    def system_source(self, trigger, correlation_id, bot, event):
        """System-source factory. 只做形状校验，不做业务判断。

        这里集中构造，是为了让"来源属于哪个 Core"这件事只有一个出处。触发源必须
        在构造 Core 时被注入过，否则拒绝——注入发生在装配期，运行期改不了。
        """
        if trigger not in self.system_triggers:
            raise ValueError("unregistered system trigger")
        if not isinstance(correlation_id, str) or not correlation_id:
            raise ValueError("system source needs a correlation id")
        if bot is None or event is None:
            raise ValueError("system source needs the real bot and event object")
        return SystemSource(trigger, correlation_id, bot, event, self.issuer)

    def register_operation(self, spec):
        if self.frozen or spec.key in self.registry:
            raise ValueError("registry frozen or duplicate")
        self.registry[spec.key] = spec

    def freeze_registry(self):
        self.frozen = True
        self.registry = MappingProxyType(dict(self.registry))

    def _trusted(self, source):
        if isinstance(source, SystemSource):
            # 没有可以重新派生的身份字段（身份就是触发源 + 关联号本身），所以能验的
            # 只有三件事实：来自本 Core、触发源被注入过、事件与 bot 是真的。
            # 再往下验就要把业务事件类型判断下沉进 Core，而那是明知不成立的防护。
            return (source.issuer is self.issuer
                    and source.trigger in self.system_triggers
                    and source.event is not None
                    and source.bot is not None)
        return (isinstance(source, SourceRef) and source.issuer is self.issuer and
                source.bot_id == str(source.bot.self_id) and source.actor == str(source.event.user_id) and
                source.group_id == (str(source.event.group_id) if getattr(source.event, "group_id", None) is not None else None))

    def _purge(self):
        now = self.clock()
        for cache in (self.receipts, self.confirmations):
            for key, value in list(cache.items()):
                if value[0] <= now:
                    cache.pop(key)

    def _digest(self, request):
        return hashlib.sha256(json.dumps([request.operation_key, request.canonical_target, _plain(request.params)],
                                        sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).digest()

    def confirm(self, request):
        """Internal interaction layer issues token after trusted user's confirmation."""
        if not self._trusted(request.source):
            raise ValueError("untrusted confirmation")
        self._purge()
        if len(self.confirmations) >= self.limits.receipt_entries:
            raise ValueError("confirmation capacity")
        token = uuid.uuid4().hex
        deadline = request.deadline or self.clock() + self.limits.max_deadline
        self.confirmations[token] = (deadline, request.source.identity, self._digest(request), request.expected_generation)
        return token

    def _confirmed(self, request, spec):
        if not spec.confirmation_required:
            return True
        value = self.confirmations.get(request.confirmation)
        return bool(value and value[0] > self.clock() and value[1] == request.source.identity and
                    value[2] == self._digest(request) and value[3] == request.expected_generation)

    def submit(self, request):
        self._purge()
        for entry in list(self.queue):
            if entry.request.deadline <= self.clock():
                self.queue.remove(entry)
                self._finish(entry, self._result(entry, "expired"))
        rid = uuid.uuid4().hex
        reject = "closed" if self.closed else None
        spec = self.registry.get(request.operation_key) if isinstance(request, CoreRequest) else None
        if not reject and (not self.frozen or spec is None or not self._trusted(request.source)):
            reject = "invalid_input"
        if not reject:
            try:
                raw = json.dumps(_plain(request.params), ensure_ascii=True, allow_nan=False)
                if len(raw.encode()) > self.limits.payload_bytes:
                    raise ValueError()
                params = json.loads(raw)
                if not isinstance(params, dict) or not spec.validate(params):
                    raise ValueError()
                target = request.canonical_target
                if target is not None and not re.fullmatch(r"grp_[A-Za-z0-9-]+", target):
                    raise ValueError()
                if spec.target_required and target is None:
                    raise ValueError()
                if "group_id" in params and params["group_id"] != target:
                    raise ValueError()
                # Parameter dictionaries cannot smuggle transport/auth controls.
                if any(k in params for k in ("headers", "cookies", "auth", "action", "endpoint", "method", "path")):
                    raise ValueError()
                deadline = request.deadline if request.deadline is not None else self.clock() + self.limits.max_deadline
                if not math.isfinite(deadline) or deadline > self.clock() + self.limits.max_deadline:
                    raise ValueError()
                request = replace(request, params=_freeze(params), deadline=deadline)
                if not self._confirmed(request, spec):
                    raise ValueError()
            except (ValueError, TypeError, OverflowError):
                reject = "invalid_input"
        if not reject and request.deadline <= self.clock():
            reject = "expired"
        if not reject and (len(self.entries) >= self.limits.max_pending or sum(
                e.request.source.identity == request.source.identity for e in self.entries.values()) >= self.limits.per_source):
            reject = "queue_full"
        if reject:
            # 没进队列就被拒的系统请求同样要留痕：参数形状错、registry 里没有这个
            # 操作、来源不可信——这三种都是"内部代码写错了"，事后必须能看见。
            self._audit_system(request, status=reject)
            return Submission(False, rid, reject)
        if spec.confirmation_required:
            # Token is single-use, but proof remains bound to this exact queued entry.
            confirmation = self.confirmations[request.confirmation]
        else:
            confirmation = None
        entry = _Entry(request, spec, rid, asyncio.get_running_loop().create_future())
        entry.confirmation = confirmation
        if confirmation:
            self.confirmations.pop(request.confirmation)
        self.entries[rid] = entry
        self.queue.append(entry)
        if self.worker is None:
            self.worker = asyncio.create_task(self._worker())
        self.wake.set()
        return Submission(True, rid, handle=ResultHandle(self, entry))

    async def execute(self, request):
        submitted = self.submit(request)
        if not submitted.accepted:
            return CoreResult(submitted.request_id, submitted.rejection, request.operation_key,
                              request.canonical_target, safe_error_code=submitted.rejection)
        return await submitted.handle.wait()

    async def _authorized(self, request, spec):
        if not self._trusted(request.source):
            return False
        kwargs = {"target_group_id": request.canonical_target, "expected_group_id": request.canonical_target}
        if spec.qq_target_param:
            kwargs["target_qq_group_id"] = request.params.get(spec.qq_target_param)
        try:
            decision = await self.authorize(request.source.bot, request.source.event, spec.action, **kwargs)
            return decision is True or (isinstance(decision, tuple) and decision[0] is True)
        except Exception:
            return False

    async def _cleared(self, request, spec):
        """执行前的授权判定。

        系统来源不走授权链：那条链回答的是"这个 QQ 用户能不能通过机器人做这件事"，
        系统来源没有用户，对它没有可判定的对象。代价是这条链原本会落一条授权审计
        （`authorize` → `audit_decision`），跳过授权就连它一起跳过了——所以
        `submit` 的拒绝分支和 `_finish` 必须为系统请求补一条审计，否则这一层
        比补之前更糟。
        """
        if isinstance(request.source, SystemSource):
            return True
        return await self._authorized(request, spec)

    def _audit_system(self, request, *, status, evidence="not_sent"):
        """为系统来源的请求记一条审计。

        位置选在统一收尾点而不是某个执行器里：绕开 `RoleService` 直接调 Core 的
        调用同样逃不掉。Core 只认"有一个系统来源"，不认识业务含义。
        """
        if not isinstance(request, CoreRequest) or not isinstance(request.source, SystemSource):
            return
        source = request.source
        params = request.params if isinstance(request.params, (dict, MappingProxyType)) else {}
        from .audit import audit_system
        audit_system(source.trigger, correlation_id=source.correlation_id,
                     operation=request.operation_key, target=request.canonical_target,
                     user=params.get("user_id"), status=status, evidence=evidence)

    async def _deliver(self, request, spec, result):
        try:
            allowed = await asyncio.wait_for(self._cleared(request, spec), self.limits.attempt_timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            allowed = False
        if not allowed or self.closed:
            return replace(result, data=None, delivery_status="withheld")
        return replace(result, delivery_status="allowed")

    def inspect(self, request_id, source):
        self._purge()
        if not self._trusted(source):
            return None
        entry = self.entries.get(request_id)
        if entry and entry.request.source.identity == source.identity:
            return {"request_id": request_id, "state": entry.state}
        receipt = self.receipts.get(request_id)
        if receipt and receipt[1] == source.identity:
            return dict(receipt[2])  # no business payload or parameter data
        return None

    def cancel(self, request_id, source):
        if not self._trusted(source):
            return False
        entry = self.entries.get(request_id)
        if not entry or entry.request.source.identity != source.identity:
            return False
        entry.cancelled = True
        entry.changed.set()
        if entry.state == "queued":
            self.queue.remove(entry)
            self._finish(entry, self._result(entry, "cancelled"))
        self.wake.set()
        return True

    def _result(self, entry, status, evidence="not_sent", **kwargs):
        return CoreResult(entry.request_id, status, entry.spec.key, entry.request.canonical_target,
                          safe_error_code=None if status == "succeeded" else status,
                          attempt_count=entry.attempts, session_generation=entry.generation,
                          execution_evidence=evidence, cancel_requested=entry.cancelled, **kwargs)

    def _finish(self, entry, result):
        if entry.future.done():
            return
        entry.state = "terminal"
        self.entries.pop(entry.request_id, None)
        entry.future.set_result(result)
        # 统一收尾点：所有终端结果（含队列里过期、取消）都在这里过一次审计。
        # 系统来源没有授权判定可记，这条审计就是它的替代物。
        self._audit_system(entry.request, status=result.status,
                           evidence=result.execution_evidence)
        self._purge()
        record = {"schema_version": 1, "request_id": result.request_id, "operation": result.operation_key,
                  "generation": result.session_generation, "status": result.status,
                  "evidence": result.execution_evidence, "attempts": result.attempt_count,
                  "cancel_requested": result.cancel_requested, "safe_error_code": result.safe_error_code}
        self.receipts[entry.request_id] = (self.clock() + self.limits.receipt_ttl, entry.request.source.identity, record)
        while len(self.receipts) > self.limits.receipt_entries:
            self.receipts.popitem(last=False)

    def _blocked(self, entry):
        if entry.cancelled or self.closed:
            return "cancelled"
        if entry.request.deadline <= self.clock():
            return "expired"
        return None

    async def _wait(self, entry, delay):
        if delay > entry.request.deadline - self.clock():
            return "expired"
        entry.state = "waiting"
        if delay > 0:
            try:
                await asyncio.wait_for(entry.changed.wait(), delay)
            except asyncio.TimeoutError:
                pass
        return self._blocked(entry)

    def _retry_delay(self, response, attempts):
        header = response.headers.get("retry-after") if response is not None else None
        if header:
            try:
                value = float(header)
            except ValueError:
                try:
                    value = (parsedate_to_datetime(header) - self.wall_clock()).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    value = None
            if value is not None and math.isfinite(value) and value >= 0:
                return value  # never truncate valid server wait to an earlier request
        return min(self.limits.backoff_cap, 2 ** (attempts - 1)) * max(0, min(1, self.jitter()))

    async def _attempt(self, entry):
        restored = await self.session.ensure_restored()
        if restored.status != "authenticated":
            status = restored.status if restored.status in {"network_error", "rate_limited", "protocol_error", "persistence_error", "closed"} else "auth_required"
            return self._result(entry, status, retry_after=restored.retry_after), None
        async with self.session.lease() as lease:
            generation = lease.generation
            if entry.generation is None:
                entry.generation = generation
            expected = entry.request.expected_generation
            if generation != entry.generation or (expected is not None and expected != generation):
                return self._result(entry, "session_changed"), None
            entry.state = "authorizing"
            if not await self._cleared(entry.request, entry.spec):
                return self._result(entry, "permission_denied"), None
            blocked = self._blocked(entry)
            if blocked:
                return self._result(entry, blocked), None
            snapshot = self.inspect_session()
            if snapshot.state != "authenticated" or snapshot.generation != generation:
                return self._result(entry, "session_changed"), None
            proof = getattr(entry, "confirmation", None)
            if entry.spec.confirmation_required and (not proof or proof[0] <= self.clock()):
                return self._result(entry, "expired"), None
            entry.state = "dispatching"
            entry.dispatched = True
            entry.attempts += 1
            self.last_dispatch = self.clock()
            response = None
            try:
                response = await self.send_once(lease, entry.spec, entry.request.params)
                if entry.spec.kind == "READ" and (response.status_code == 429 or response.status_code in entry.spec.temporary_statuses):
                    status = "rate_limited" if response.status_code == 429 else "network_error"
                    delay = self._retry_delay(response, entry.attempts)
                    return self._result(entry, status, "rejected", retry_after=delay), delay
                if response.status_code not in range(200, 300):
                    evidence = "rejected" if entry.spec.kind == "READ" or response.status_code in entry.spec.rejected_statuses else "unknown"
                    status = "failed_known" if evidence == "rejected" else "outcome_unknown"
                    return self._result(entry, status, evidence), None
                data = entry.spec.parse(response)
                raw = json.dumps(_plain(data), ensure_ascii=True, allow_nan=False)
                if len(raw.encode()) > self.limits.result_bytes or (isinstance(data, (list, tuple, dict)) and len(data) > self.limits.result_items):
                    raise ProtocolError()
                return self._result(entry, "succeeded", "confirmed", data=data), None
            except NotSentError:
                retry = entry.spec.kind == "READ" or entry.spec.allow_not_sent_retry
                return self._result(entry, "network_error", "not_sent"), self._retry_delay(None, entry.attempts) if retry else None
            except (httpx.RequestError, asyncio.TimeoutError):
                if entry.spec.kind == "WRITE":
                    return self._result(entry, "outcome_unknown", "unknown"), None
                return self._result(entry, "network_error", "unknown"), self._retry_delay(None, entry.attempts)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                code = getattr(error, "error_code", None)
                if code in {"rate_limited", "network_error", "protocol_error", "persistence_error", "auth_required", "invalid_credentials", "session_changed", "needs_2fa", "closed"}:
                    status = "outcome_unknown" if entry.spec.kind == "WRITE" else ("auth_required" if code in {"invalid_credentials", "needs_2fa"} else code)
                    return self._result(entry, status, "unknown", retry_after=getattr(error, "retry_after", None)), None
                return self._result(entry, "outcome_unknown" if entry.spec.kind == "WRITE" else "protocol_error", "unknown"), None

    async def _run(self, entry):
        tries = 0
        delay = max(0, self.limits.min_interval - (self.clock() - self.last_dispatch))
        while True:
            blocked = await self._wait(entry, delay)
            if blocked:
                return self._result(entry, blocked)
            remaining = entry.request.deadline - self.clock()
            entry.dispatched = False
            tries += 1
            self.attempt_task = asyncio.create_task(self._attempt(entry))
            try:
                result, retry = await asyncio.wait_for(self.attempt_task, min(remaining, self.limits.attempt_timeout))
            except asyncio.CancelledError:
                return self._result(entry, "outcome_unknown" if entry.dispatched and entry.spec.kind == "WRITE" else "cancelled",
                                    "unknown" if entry.dispatched else "not_sent")
            except asyncio.TimeoutError:
                result = self._result(entry, "outcome_unknown" if entry.dispatched and entry.spec.kind == "WRITE" else "network_error",
                                      "unknown" if entry.dispatched else "not_sent")
                retry = self._retry_delay(None, max(1, entry.attempts)) if entry.spec.kind == "READ" else None
            except Exception as error:
                code = getattr(error, "error_code", None)
                status = code if code in {"rate_limited", "network_error", "protocol_error", "persistence_error", "session_changed", "closed"} else "auth_required"
                if entry.dispatched and entry.spec.kind == "WRITE": status = "outcome_unknown"
                result, retry = self._result(entry, status, "not_sent" if not entry.dispatched else "unknown",
                                             retry_after=getattr(error, "retry_after", None)), None
            finally:
                self.attempt_task = None
            if retry is None or tries >= self.limits.read_max_attempts:
                return replace(result, cancel_requested=entry.cancelled)
            blocked = self._blocked(entry)
            if blocked:
                return self._result(entry, blocked)
            delay = max(retry, self.limits.min_interval - (self.clock() - self.last_dispatch))

    async def _worker(self):
        while not self.closed or self.queue:
            if not self.queue:
                self.wake.clear()
                if not self.queue and not self.closed:
                    await self.wake.wait()
                continue
            entry = self.queue.popleft()
            self.current = entry
            try:
                self._finish(entry, await self._run(entry))
            finally:
                self.current = None

    def inspect_session(self):
        snapshot = self.session.inspect_session()
        return SessionSnapshot(snapshot.generation, snapshot.state, getattr(snapshot, "revision", 0))

    def lease(self):
        return self.session.lease()

    async def wait_session_changed(self, after_generation):
        if self.closed:
            return SessionSnapshot(self.inspect_session().generation, "closed")
        wait = asyncio.create_task(self.session.wait_session_changed(after_generation))
        stop = asyncio.create_task(self._wait_closed())
        self.auxiliary.update((wait, stop))
        try:
            done, _ = await asyncio.wait((wait, stop), return_when=asyncio.FIRST_COMPLETED)
            if stop in done:
                return SessionSnapshot(self.inspect_session().generation, "closed")
            snapshot = await wait
            return SessionSnapshot(snapshot.generation, snapshot.state, getattr(snapshot, "revision", 0))
        finally:
            for task in (wait, stop):
                if not task.done():
                    task.cancel()
            await asyncio.gather(wait, stop, return_exceptions=True)
            self.auxiliary.difference_update((wait, stop))

    async def _wait_closed(self):
        await self.stop_event.wait()

    async def open_ws_handshake(self, generation):
        """Single bounded /auth bootstrap outside business queue, never a system identity."""
        if self.handshake_task is not None and not self.handshake_task.done():
            raise HandshakeError("busy", generation=generation)
        task = asyncio.create_task(self._open_ws_handshake(generation))
        self.handshake_task = task
        try:
            return await task
        except HandshakeError:
            raise
        except (httpx.RequestError, asyncio.TimeoutError):
            raise HandshakeError("network_error", generation=generation) from None
        except Exception:
            raise HandshakeError("protocol_error", generation=generation) from None
        finally:
            if self.handshake_task is task:
                self.handshake_task = None

    async def _open_ws_handshake(self, generation):
        """Injected port owns response/jar semantics, not Core queue."""
        snapshot = self.inspect_session()
        if self.closed or snapshot.state != "authenticated" or snapshot.generation != generation:
            raise HandshakeError("session_changed", generation=generation)
        async with self.session.lease() as lease:
            if lease.generation != generation:
                raise HandshakeError("session_changed", generation=generation)
            response = await asyncio.wait_for(self.session.open_ws_handshake(lease), self.limits.attempt_timeout)
            if response.status_code in {401, 403}:
                raise HandshakeError("auth_blocked", generation=generation, http_status=response.status_code)
            if response.status_code == 429:
                delay = self._retry_delay(response, 1) if response.headers.get("retry-after") else None
                raise HandshakeError("rate_limited", generation=generation, http_status=429, retry_after=delay)
            data = response.json()
            if (response.status_code != 200 or not isinstance(data, dict) or data.get("ok") is not True or
                    not isinstance(data.get("token"), str) or not data["token"] or len(data["token"]) > 4096):
                raise HandshakeError("protocol_error", generation=generation, http_status=response.status_code)
            current = self.inspect_session()
            if self.closed or current.generation != generation or current.state != "authenticated":
                raise HandshakeError("session_changed", generation=generation)
            return HandshakeToken(generation, data["token"])

    def publish_ws_event(self, event):
        snapshot = self.inspect_session()
        # 必须与 vrc_ws._ALLOWED 一致：这里是第二道门，少一项会被静默丢弃。
        allowed = {"friend-online", "friend-offline", "friend-location", "user-update", "user-location",
                   "notification", "notification-v2",
                   "group-member-updated", "group-role-updated"}
        if (self.closed or not isinstance(event, SafeEvent) or event.type not in allowed or
                event.generation != snapshot.generation or snapshot.state != "authenticated"):
            return False
        for value in (event.resource_id, event.correlation_id):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)):
                return False
        # payload 只允许是监听层裁剪过的 dict，且只有 notification-v2 能带。
        if event.payload is not None:
            if event.type != "notification-v2" or not isinstance(event.payload, dict):
                return False
        try:
            self.events.put_nowait(event)
            return True
        except asyncio.QueueFull:
            # 邮箱满意味着这段事件流出现缺口，必须留痕而不是只加计数。
            self.event_gap += 1
            try:
                from .audit import audit_ws_drop
            except ImportError:
                # 测试中本模块可能被当作顶层模块加载，没有父包。
                pass
            else:
                audit_ws_drop("core_mailbox_full", event_type=event.type,
                              detail=f"累计缺口 {self.event_gap}")
            return False

    async def next_ws_event(self):
        while not self.closed:
            take = asyncio.create_task(self.events.get())
            stop = asyncio.create_task(self._wait_closed())
            self.auxiliary.update((take, stop))
            try:
                done, _ = await asyncio.wait((take, stop), return_when=asyncio.FIRST_COMPLETED)
                if stop in done:
                    return None
                event = await take
                snapshot = self.inspect_session()
                if event.generation == snapshot.generation and snapshot.state == "authenticated":
                    return event
            finally:
                for task in (take, stop):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(take, stop, return_exceptions=True)
                self.auxiliary.difference_update((take, stop))
        return None

    async def _close(self, grace_timeout):
        self.closed = True
        self.stop_event.set()
        delivery_tasks = list(self.deliveries)
        for task in delivery_tasks:
            task.cancel()
        if delivery_tasks:
            await asyncio.gather(*delivery_tasks, return_exceptions=True)
        for entry in list(self.queue):
            self.cancel(entry.request_id, entry.request.source)
        if self.current and not self.current.dispatched:
            self.current.cancelled = True
            self.current.changed.set()
        self.wake.set()
        error = None
        if self.worker:
            try:
                await asyncio.wait_for(asyncio.shield(self.worker), grace_timeout)
            except asyncio.TimeoutError:
                if self.attempt_task:
                    self.attempt_task.cancel()
                if self.current:
                    self.current.cancelled = True
                    self.current.changed.set()
                try:
                    await self.worker
                except Exception:
                    error = "core_close_failed"
            except Exception:
                error = "core_close_failed"
        if self.handshake_task:
            self.handshake_task.cancel()
            await asyncio.gather(self.handshake_task, return_exceptions=True)
        if self.auxiliary:
            await asyncio.gather(*list(self.auxiliary), return_exceptions=True)
        self.confirmations.clear()
        while not self.events.empty():
            self.events.get_nowait()
        return ShutdownReport(tuple(rid for rid, (_, _, r) in self.receipts.items() if r["status"] == "outcome_unknown"), error)

    async def close(self, grace_timeout=5):
        if not isinstance(grace_timeout, (int, float)) or not math.isfinite(grace_timeout) or grace_timeout <= 0:
            raise ValueError("invalid grace timeout")
        if self.close_task is None:
            self.close_task = asyncio.create_task(self._close(grace_timeout))
        return await asyncio.shield(self.close_task)
