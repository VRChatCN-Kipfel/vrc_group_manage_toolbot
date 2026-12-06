"""Single-role management. Community groups.yaml routes, no whole-list PUT.

set is deliberately unsupported: no atomic replace/CAS endpoint is documented.
A readback can detect drift, but is not a lock against external writers.
"""
from dataclasses import dataclass, replace
import re
from types import MappingProxyType
from urllib.parse import quote

from .vrc_core import CoreRequest, OperationSpec, ProtocolError


_KEYS = {"list": "grole__roles_list", "member": "grole__roles_member",
         "add": "grole__role_add", "remove": "grole__role_remove"}


def _id(value, prefix):
    return isinstance(value, str) and bool(re.fullmatch(prefix + r"[A-Za-z0-9-]{1,128}", value))


def role_transport(key, params):
    group = "/groups/" + quote(params["group_id"], safe="")
    if key == _KEYS["list"]:
        return group + "/roles", {}
    member = group + "/members/" + quote(params["user_id"], safe="")
    if key == _KEYS["member"]:
        return member, {}
    if key in (_KEYS["add"], _KEYS["remove"]):
        return member + "/roles/" + quote(params["role_id"], safe=""), {}
    raise ValueError("unsupported role operation")


def _validate(kind, params):
    required = {"group_id"} if kind == "list" else {"group_id", "user_id"}
    if kind in {"add", "remove"}:
        required |= {"role_id"}
    return set(params) == required and all(_id(params[key], prefix) for key, prefix in
        (("group_id", "grp_"), ("user_id", "usr_"), ("role_id", "grol_")) if key in params)


def _role_ids(value):
    if not isinstance(value, list) or len(value) > 1000 or any(not _id(item, "grol_") for item in value) or len(set(value)) != len(value):
        raise ProtocolError()
    return value


def _parse(kind, response):
    if response.status_code != 200:
        raise ProtocolError()
    try:
        data = response.json()
    except ValueError:
        raise ProtocolError() from None
    if kind in {"add", "remove"}:
        return _role_ids(data)
    if kind == "member":
        if not isinstance(data, dict) or not _id(data.get("groupId"), "grp_") or not _id(data.get("userId"), "usr_"):
            raise ProtocolError()
        _role_ids(data.get("roleIds"))
        return {key: data[key] for key in ("groupId", "userId", "roleIds")}
    if not isinstance(data, list) or len(data) > 1000:
        raise ProtocolError()
    seen, roles = set(), []
    for item in data:
        if (not isinstance(item, dict) or not _id(item.get("id"), "grol_") or item["id"] in seen
                or not isinstance(item.get("name"), str) or not 0 < len(item["name"]) <= 256):
            raise ProtocolError()
        seen.add(item["id"])
        if "groupId" in item and not _id(item["groupId"], "grp_"):
            raise ProtocolError()
        roles.append({"id": item["id"], "name": item["name"], **({"groupId": item["groupId"]} if "groupId" in item else {})})
    return roles


def role_operations():
    """Internal reviewed fixed specs; registration must happen before Core freeze."""
    return tuple(OperationSpec(_KEYS[kind], "grole", "PUT" if kind == "add" else "DELETE" if kind == "remove" else "GET",
        lambda p, key=_KEYS[kind]: role_transport(key, p)[0],
        lambda p, k=kind: _validate(k, p), lambda r, k=kind: _parse(k, r),
        kind="WRITE" if kind in {"add", "remove"} else "READ",
        confirmation_required=kind in {"add", "remove"}) for kind in _KEYS)


class RoleError(ValueError):
    pass


def select_role(roles, reference):
    exact_ids = [role for role in roles if role["id"] == reference]
    matches = exact_ids or [role for role in roles if role["name"] == reference]
    if not matches:
        raise RoleError("角色未找到，请提供完整角色ID或精确名称")
    if len(matches) != 1:
        raise RoleError("角色名称有歧义，请使用完整角色ID")
    return matches[0]


@dataclass(frozen=True, repr=False)
class RolePlan:
    request: object
    token: str
    before: frozenset
    after: frozenset
    role_name: str

    def preview(self):
        p = self.request.params
        verb = "增加" if self.request.operation_key == _KEYS["add"] else "移除"
        return (f"目标群：{self.request.canonical_target}\n用户：{p['user_id']}\n"
                f"{verb}角色：{self.role_name} ({p['role_id']})\n"
                f"原角色：{', '.join(sorted(self.before)) or '无'}\n"
                f"预计角色：{', '.join(sorted(self.after)) or '无'}\n"
                "仅执行一次单角色变更；非原子操作，无法阻止外部并发。回复 yes 确认。")


class RoleService:
    def __init__(self, core):
        self.core = core

    async def _read_result(self, source, kind, group, *, expected_generation=None, **params):
        result = await self.core.execute(CoreRequest(source, _KEYS[kind], group,
            {"group_id": group, **params}, expected_generation=expected_generation))
        if result.status != "succeeded" or result.delivery_status != "allowed":
            raise RoleError("角色读取未完成，请重新预览：" + (result.safe_error_code or result.status))
        # Provenance comes from the exact lease that produced the data, never
        # from a later inspect. Inspect only invalidates stale observations.
        generation = result.session_generation
        snapshot = self.core.inspect_session()
        if (type(generation) is not int or (expected_generation is not None and generation != expected_generation)
                or snapshot.generation != generation or snapshot.state != "authenticated"):
            raise RoleError("读取期间会话已换代，请重新预览")
        if kind == "member" and (result.data["groupId"] != group or result.data["userId"] != params["user_id"]):
            raise RoleError("成员响应目标不一致")
        if kind == "list" and any(role.get("groupId", group) != group for role in result.data):
            raise RoleError("角色响应目标不一致")
        return result

    async def _read(self, source, kind, group, *, expected_generation=None, **params):
        return (await self._read_result(source, kind, group,
            expected_generation=expected_generation, **params)).data

    async def list(self, source, group):
        return await self._read(source, "list", group)

    async def show(self, source, group, reference):
        return select_role(await self.list(source, group), reference)

    async def prepare(self, source, group, user, reference, kind):
        if kind not in {"add", "remove"} or not _id(user, "usr_"):
            raise RoleError("角色操作参数无效")
        listing = await self._read_result(source, "list", group)
        generation = listing.session_generation
        role = select_role(listing.data, reference)
        member = await self._read(source, "member", group,
                                  expected_generation=generation, user_id=user)
        before = frozenset(member["roleIds"])
        after = before | {role["id"]} if kind == "add" else before - {role["id"]}
        if after == before:
            raise RoleError("角色已处于目标状态，未提交变更")
        request = CoreRequest(source, _KEYS[kind], group,
            MappingProxyType({"group_id": group, "user_id": user, "role_id": role["id"]}),
            deadline=self.core.clock() + min(30, self.core.limits.max_deadline),
            expected_generation=generation)
        return RolePlan(request, self.core.confirm(request), before, frozenset(after), role["name"])

    async def apply(self, source, plan):
        if not isinstance(plan, RolePlan) or source.identity != plan.request.source.identity:
            raise RoleError("确认来源不一致，未提交角色变更")
        if self.core.clock() >= plan.request.deadline:
            raise RoleError("角色确认已到期，未提交变更")
        p = plan.request.params
        current = await self._read(source, "member", plan.request.canonical_target,
            expected_generation=plan.request.expected_generation, user_id=p["user_id"])
        if frozenset(current["roleIds"]) != plan.before:
            raise RoleError("确认期间角色已变化，请重新预览；未提交变更")
        # New trusted event context, same bound operation/target/params/deadline.
        result = await self.core.execute(replace(plan.request, source=source, confirmation=plan.token))
        if result.status != "succeeded" or result.delivery_status != "allowed":
            if result.execution_evidence == "unknown" and result.delivery_status == "allowed":
                try:
                    observed = await self._read(source, "member", plan.request.canonical_target,
                        expected_generation=plan.request.expected_generation, user_id=p["user_id"])
                except RoleError:
                    return result, "结果未知且读回未完成；请核对且勿重放，未回滚"
                state = "读回符合目标" if frozenset(observed["roleIds"]) == plan.after else "读回不符合目标"
                return result, f"执行结果仍未知，{state}；读回不能证明本请求执行，勿重放，未回滚"
            return result, "结果未知，请核对且勿重放" if result.execution_evidence == "unknown" else "变更未确认完成"
        # No retry or rollback on uncertain writes. Readback is observation only.
        try:
            observed = await self._read(source, "member", plan.request.canonical_target,
                        expected_generation=plan.request.expected_generation, user_id=p["user_id"])
        except RoleError:
            return result, "单角色请求已确认，读回未完成；无法确认最终角色，请核对"
        if frozenset(result.data) != plan.after or frozenset(observed["roleIds"]) != plan.after:
            return result, "请求已确认，但角色读回与预览不一致；可能有外部并发，未回滚"
        return result, "单角色变更已确认并读回；外部并发仍可能随后改变角色"
