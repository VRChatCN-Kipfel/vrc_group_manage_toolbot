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
         "add": "grole__role_add", "remove": "grole__role_remove",
         "create": "grole__role_create", "update": "grole__role_update",
         "delete": "grole__role_delete"}

# 角色定义本身的改动，与“给成员增删角色”是两条不同路径。
_CRUD = {"create", "update", "delete"}

# 规范里的 28 个可授予权限。"*" 是全权限通配，聊天命令不提供，见 _validate。
GROUP_PERMISSIONS = frozenset({
    "group-announcement-manage", "group-audit-view", "group-bans-manage",
    "group-calendar-manage", "group-data-manage", "group-default-role-manage",
    "group-galleries-manage", "group-instance-age-gated-create",
    "group-instance-announcement-create", "group-instance-bypass-avatar-performance",
    "group-instance-calendar-link", "group-instance-join", "group-instance-manage",
    "group-instance-moderate", "group-instance-open-create", "group-instance-plus-create",
    "group-instance-plus-portal", "group-instance-plus-portal-unlocked",
    "group-instance-public-create", "group-instance-queue-priority",
    "group-instance-restricted-create", "group-invites-manage", "group-members-manage",
    "group-members-remove", "group-members-viewall", "group-roles-assign",
    "group-roles-manage",
})


def _id(value, prefix):
    return isinstance(value, str) and bool(re.fullmatch(prefix + r"[A-Za-z0-9-]{1,128}", value))


def role_transport(key, params):
    group = "/groups/" + quote(params["group_id"], safe="")
    if key == _KEYS["list"]:
        return group + "/roles", {}
    if key in (_KEYS["create"],):
        return group + "/roles", {"json": _crud_body(params)}
    if key in (_KEYS["update"], _KEYS["delete"]):
        role_path = group + "/roles/" + quote(params["role_id"], safe="")
        if key == _KEYS["delete"]:
            return role_path, {}
        return role_path, {"json": _crud_body(params)}
    member = group + "/members/" + quote(params["user_id"], safe="")
    if key == _KEYS["member"]:
        return member, {}
    if key in (_KEYS["add"], _KEYS["remove"]):
        return member + "/roles/" + quote(params["role_id"], safe=""), {}
    raise ValueError("unsupported role operation")


def _crud_body(params):
    """只写调用方明确给出的字段；None 与“未提供”等价。"""
    body = {"name": params["name"]}
    for src, dst in (("description", "description"), ("permissions", "permissions"),
                     ("is_added_on_join", "isAddedOnJoin"),
                     ("is_self_assignable", "isSelfAssignable"),
                     ("requires_two_factor", "requiresTwoFactor"), ("order", "order")):
        if params.get(src) is not None:
            body[dst] = list(params[src]) if src == "permissions" else params[src]
    return body


def _validate(kind, params):
    required = {"group_id"} if kind == "list" else {"group_id", "user_id"}
    if kind in {"add", "remove"}:
        required |= {"role_id"}
    if kind in _CRUD:
        required = {"group_id", "name"} | ({"role_id"} if kind != "create" else set())
        optional = {"description", "permissions", "is_added_on_join",
                    "is_self_assignable", "requires_two_factor", "order"}
        if not (required <= set(params) <= required | optional):
            return False
        if not _id(params["group_id"], "grp_"):
            return False
        if "role_id" in params and not _id(params["role_id"], "grol_"):
            return False
        if not isinstance(params["name"], str) or not 1 <= len(params["name"]) <= 256:
            return False
        if "description" in params and not isinstance(params["description"], str):
            return False
        for key in ("is_added_on_join", "is_self_assignable", "requires_two_factor"):
            if key in params and type(params[key]) is not bool:
                return False
        if "order" in params and type(params["order"]) is not int:
            return False
        if "permissions" in params:
            value = params["permissions"]
            if (not isinstance(value, list) or len(value) > 100
                    or len(set(value)) != len(value)
                    # "*" 是全权限通配：聊天命令不授予，避免一次把群交出去。
                    or any(p not in GROUP_PERMISSIONS for p in value)):
                return False
        return True
    return set(params) == required and all(_id(params[key], prefix) for key, prefix in
        (("group_id", "grp_"), ("user_id", "usr_"), ("role_id", "grol_")) if key in params)


def _role_ids(value):
    if not isinstance(value, list) or len(value) > 1000 or any(not _id(item, "grol_") for item in value) or len(set(value)) != len(value):
        raise ProtocolError()
    return value


def _role_item(item, seen):
    if (not isinstance(item, dict) or not _id(item.get("id"), "grol_") or item["id"] in seen
            or not isinstance(item.get("name"), str) or not 0 < len(item["name"]) <= 256):
        raise ProtocolError()
    seen.add(item["id"])
    if "groupId" in item and not _id(item["groupId"], "grp_"):
        raise ProtocolError()
    role = {"id": item["id"], "name": item["name"],
            **({"groupId": item["groupId"]} if "groupId" in item else {})}
    # 这三个只读属性各自有用处：前两个供删除前的保护性判断，
    # isAddedOnJoin 是"新成员进来时应该拿到哪些角色"的唯一依据——角色表
    # 随时会被管理员改，事后再推等于用现在的表解释过去发生过的事。
    for flag in ("isManagementRole", "defaultRole", "isAddedOnJoin"):
        if isinstance(item.get(flag), bool):
            role[flag] = item[flag]
    return role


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
        # 规范里目标不是群成员时返回 HTTP 200 + 字面 null。那是"查无此人"
        # 这个**事实**，不是协议违约。当成异常抛出，调用方就只能报"协议错误"，
        # 而真实原因是"他不在群里"——这两件事的处理方式完全不同。
        if data is None:
            return None
        if not isinstance(data, dict) or not _id(data.get("groupId"), "grp_") or not _id(data.get("userId"), "usr_"):
            raise ProtocolError()
        _role_ids(data.get("roleIds"))
        member = {key: data[key] for key in ("groupId", "userId", "roleIds")}
        # 成员/封禁/邀请/申请共用同一个模型，状态决定这条记录属于哪份名单。
        # 丢掉它，"这个人被本群封禁过"这个事实就消失了，后面无从判断。
        if isinstance(data.get("membershipStatus"), str):
            member["membershipStatus"] = data["membershipStatus"]
        return member
    if kind == "create":
        # 创建返回单个 GroupRole，不是列表。
        return _role_item(data, set())
    if not isinstance(data, list) or len(data) > 1000:
        raise ProtocolError()
    seen, roles = set(), []
    for item in data:
        roles.append(_role_item(item, seen))
    return roles


def role_operations():
    """Internal reviewed fixed specs; registration must happen before Core freeze."""
    methods = {"add": "PUT", "remove": "DELETE", "create": "POST", "update": "PUT",
               "delete": "DELETE"}
    # 每个操作自带 action，Core 的两道授权（执行前、发送前）都用它。
    # 全部写成 "grole" 会让命令层拆分形同虚设：真正执行时仍只查 assign 节点。
    return tuple(OperationSpec(_KEYS[kind], _action_for_kind(kind), methods.get(kind, "GET"),
        lambda p, key=_KEYS[kind]: role_transport(key, p)[0],
        lambda p, k=kind: _validate(k, p), lambda r, k=kind: _parse(k, r),
        kind="WRITE" if kind in {"add", "remove"} | _CRUD else "READ",
        confirmation_required=kind in {"add", "remove"} | _CRUD) for kind in _KEYS)


def _action_for_kind(kind):
    """角色子操作 → 授权节点，与插件层 _SUBCOMMAND_ACTIONS 保持一致。"""
    if kind in _CRUD:
        return "grole_manage"
    if kind in {"add", "remove"}:
        return "grole"
    return "grole_read"


class RoleError(ValueError):
    pass


class RoleUnchanged(RoleError):
    """角色已经在目标状态，没有提交任何变更。

    单独一个类型而不是一条错误消息：调用方要据此记 `skipped` 而不是 `failed`。
    靠比对消息文本来区分，改一次措辞就悄悄失效。
    """


def select_role(roles, reference):
    exact_ids = [role for role in roles if role["id"] == reference]
    matches = exact_ids or [role for role in roles if role["name"] == reference]
    if not matches:
        raise RoleError("角色未找到，请提供完整角色ID或精确名称")
    if len(matches) != 1:
        raise RoleError("角色名称有歧义，请使用完整角色ID")
    return matches[0]


def resolve_role_by_id(roles, role_id):
    """严格按 ID 解析，绝不回退到名称。

    交互命令用 `select_role` 是对的——人敲的是名字，回退让他少打几次。但
    **自动路径必须走这里**：`select_role` 的名字回退允许把另一个角色改名成
    字面上的 `"grol_xxx"` 来冒充。配置里写的是一个 ID，落笔的却可能是另一个
    角色的实际 ID，配置与实际操作就此错位。查不到就报配置失效，不许猜。
    """
    if not _id(role_id, "grol_"):
        raise RoleError("角色ID格式无效")
    matches = [role for role in roles if role["id"] == role_id]
    if not matches:
        raise RoleError("角色ID未找到，配置可能已失效：" + role_id)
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
        if kind == "member" and result.data is not None and (
                result.data["groupId"] != group or result.data["userId"] != params["user_id"]):
            raise RoleError("成员响应目标不一致")
        if kind == "list" and any(role.get("groupId", group) != group for role in result.data):
            raise RoleError("角色响应目标不一致")
        if kind == "create" and result.data.get("groupId", group) != group:
            raise RoleError("新建角色响应目标不一致")
        return result

    async def _read(self, source, kind, group, *, expected_generation=None, **params):
        return (await self._read_result(source, kind, group,
            expected_generation=expected_generation, **params)).data

    async def list(self, source, group):
        return await self._read(source, "list", group)

    async def list_with_provenance(self, source, group):
        """角色表 + 产生它的那个会话代号。

        快照必须记下"是哪一代会话读出来的"：只有这个代号能让后来的读回判断
        "我看到的和当初决定时看到的是不是同一批数据"。
        """
        result = await self._read_result(source, "list", group)
        return list(result.data), result.session_generation

    async def show(self, source, group, reference):
        return select_role(await self.list(source, group), reference)

    async def prepare(self, source, group, user, reference, kind, *, strict_id=False):
        if kind not in {"add", "remove"} or not _id(user, "usr_"):
            raise RoleError("角色操作参数无效")
        listing = await self._read_result(source, "list", group)
        generation = listing.session_generation
        role = (resolve_role_by_id if strict_id else select_role)(listing.data, reference)
        member = await self._read(source, "member", group,
                                  expected_generation=generation, user_id=user)
        if member is None:
            raise RoleError("该用户不是群成员，无法分配角色")
        before = frozenset(member["roleIds"])
        after = before | {role["id"]} if kind == "add" else before - {role["id"]}
        if after == before:
            raise RoleUnchanged("角色已处于目标状态，未提交变更")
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
        if current is None:
            raise RoleError("该用户已不是群成员，未提交变更")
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
                if observed is None:
                    return result, "执行结果未知，且读回显示该用户已不在群组；请核对且勿重放，未回滚"
                state = "读回符合目标" if frozenset(observed["roleIds"]) == plan.after else "读回不符合目标"
                return result, f"执行结果仍未知，{state}；读回不能证明本请求执行，勿重放，未回滚"
            return result, "结果未知，请核对且勿重放" if result.execution_evidence == "unknown" else "变更未确认完成"
        # No retry or rollback on uncertain writes. Readback is observation only.
        try:
            observed = await self._read(source, "member", plan.request.canonical_target,
                        expected_generation=plan.request.expected_generation, user_id=p["user_id"])
        except RoleError:
            return result, "单角色请求已确认，读回未完成；无法确认最终角色，请核对"
        # 写入之后他可能已经离群——那是"读回没有角色可读"，不是角色不一致。
        if observed is None:
            return result, "请求已确认，但读回显示该用户已不在群组；未回滚，请核对"
        if frozenset(result.data) != plan.after or frozenset(observed["roleIds"]) != plan.after:
            return result, "请求已确认，但角色读回与预览不一致；可能有外部并发，未回滚"
        return result, "单角色变更已确认并读回；外部并发仍可能随后改变角色"


@dataclass(frozen=True, repr=False)
class RoleCrudPlan:
    """角色定义本身的改动。与 RolePlan（成员归属）不同，这里没有角色集合前后态。"""
    request: object
    token: str
    kind: str
    role_name: str
    detail: str

    def preview(self):
        p = self.request.params
        verb = {"create": "创建", "update": "修改", "delete": "删除"}[self.kind]
        lines = [f"目标群：{self.request.canonical_target}", f"{verb}角色：{p['name']}"]
        if "role_id" in p:
            lines.append(f"角色ID：{p['role_id']}")
        if p.get("permissions"):
            lines.append("权限：" + ", ".join(sorted(p["permissions"])))
        if self.detail:
            lines.append(self.detail)
        return "\n".join(lines)


class RoleDefinitionService:
    """角色 CRUD。删除前必须确认目标不是管理角色或默认角色。"""

    def __init__(self, core):
        self.core = core

    async def _run(self, source, kind, group, params):
        request = CoreRequest(
            source, _KEYS[kind], group, MappingProxyType({"group_id": group, **params}))
        result = await self.core.execute(request)
        if result.status != "succeeded" or result.delivery_status != "allowed":
            raise RoleError("角色操作未完成：" + (result.safe_error_code or result.status))
        return result

    async def prepare_create(self, source, group, name, *, permissions=None, description=None):
        if not _id(group, "grp_") or not isinstance(name, str) or not 1 <= len(name) <= 256:
            raise RoleError("角色名称无效")
        params = {"group_id": group, "name": name}
        if permissions is not None:
            params["permissions"] = list(permissions)
        if description is not None:
            params["description"] = description
        request = CoreRequest(source, _KEYS["create"], group, MappingProxyType(params),
            deadline=self.core.clock() + min(30, self.core.limits.max_deadline))
        return RoleCrudPlan(request, self.core.confirm(request), "create", name,
                            "新建角色不会自动授予任何成员。")

    async def prepare_delete(self, source, group, reference):
        """删除前先读角色定义，拒绝管理角色与默认角色。"""
        listing = await self._run(source, "list", group, {})
        role = select_role(listing.data, reference)
        detail = dict(role)
        if detail.get("isManagementRole"):
            raise RoleError("该角色是管理角色，删除可能导致 bot 自身失权，已拒绝")
        if detail.get("defaultRole"):
            raise RoleError("该角色是默认角色，不能删除")
        if detail.get("isAddedOnJoin"):
            raise RoleError("该角色是入组自动授予角色，删除会让之后进来的成员少拿一个角色，已拒绝")
        params = {"group_id": group, "role_id": role["id"], "name": role["name"]}
        request = CoreRequest(source, _KEYS["delete"], group, MappingProxyType(params),
            deadline=self.core.clock() + min(30, self.core.limits.max_deadline))
        return RoleCrudPlan(request, self.core.confirm(request), "delete", role["name"],
                            f"成员将失去该角色。角色ID：{role['id']}")

    async def prepare_update(self, source, group, reference, *, name=None, permissions=None,
                             description=None):
        """update 需要 role_id；name 是必填字段，未改名也要带上原名。"""
        listing = await self._run(source, "list", group, {})
        role = select_role(listing.data, reference)
        target_name = name or role["name"]
        if not isinstance(target_name, str) or not 1 <= len(target_name) <= 256:
            raise RoleError("角色名称无效")
        params = {"group_id": group, "role_id": role["id"], "name": target_name}
        changed = []
        if permissions is not None:
            if role.get("isManagementRole"):
                raise RoleError("拒绝通过网络命令改写管理角色的权限集合")
            params["permissions"] = list(permissions)
            changed.append("权限已替换为：" + (", ".join(sorted(permissions)) or "无"))
        if description is not None:
            params["description"] = description
            changed.append("描述已更新")
        if name is not None and name != role["name"]:
            changed.append(f"名称 {role['name']} → {name}")
        request = CoreRequest(source, _KEYS["update"], group, MappingProxyType(params),
            deadline=self.core.clock() + min(30, self.core.limits.max_deadline))
        return RoleCrudPlan(request, self.core.confirm(request), "update", target_name,
                            "\n".join(changed) or "未指定任何变更字段")

    async def apply(self, source, plan):
        if not isinstance(plan, RoleCrudPlan) or source.identity != plan.request.source.identity:
            raise RoleError("确认来源不一致，未提交角色变更")
        if self.core.clock() >= plan.request.deadline:
            raise RoleError("角色确认已到期，未提交变更")
        result = await self.core.execute(
            replace(plan.request, source=source, confirmation=plan.token))
        if result.status != "succeeded" or result.delivery_status != "allowed":
            return result, "角色变更未确认完成，勿重放"
        if plan.kind == "delete":
            # 删除没有“读回等于目标”可验，只能确认读回里不再包含该角色。
            try:
                observed = await self._run(source, "list", plan.request.canonical_target, {})
            except RoleError:
                return result, "删除已受理，读回未完成；请自行核对角色列表"
            still = any(r["id"] == plan.request.params["role_id"] for r in observed.data)
            return result, ("删除已确认，但读回仍包含该角色" if still else "删除已确认并读回")
        if plan.kind == "create":
            return result, f"角色已创建：{plan.role_name} ({result.data.get('id')})"
        return result, f"角色已更新：{plan.role_name}"
