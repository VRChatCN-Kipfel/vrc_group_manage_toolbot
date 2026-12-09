"""子命令的结构化描述与权限裁剪后的渲染。

为什么要结构化：帮助文本原先是一整段硬编码字符串，于是「有哪些子命令」
「每个子命令要什么节点」「帮助里怎么写」三处各写一遍，必然漂移——
`#grole` 就出现过白名单漏掉 new/edit/del 的问题。

这里把三者绑定在一个 Subcommand 上，渲染时再按权限过滤。

严格模式（setting: strict_help）开启时，渲染前先逐个查子命令节点，
只保留确定有权限的行；一条都没有时明确告知“可能没有权限”，而不是
一条不显示或退回显示全部。
"""

from dataclasses import dataclass
from typing import Callable, Iterable, Optional

# 一条子命令：名称、对应授权节点、用法片段、一句话说明。
@dataclass(frozen=True)
class Subcommand:
    name: str
    action: str
    usage: str
    summary: str
    # 不是真正可执行的子命令（例如显式拒绝的保留词）标 False。
    runnable: bool = True

    def line(self) -> str:
        return f"  {self.usage}    {self.summary}"


@dataclass(frozen=True)
class CommandHelp:
    """一个命令族的帮助。"""
    name: str                 # 不带 # 的命令名
    subcommands: tuple        # Subcommand 序列
    note: str = ""            # 末尾附带说明

    def all_actions(self):
        seen = []
        for sub in self.subcommands:
            if sub.action not in seen:
                seen.append(sub.action)
        return tuple(seen)


def render_help(help_spec: CommandHelp, allowed_actions: Optional[Iterable[str]]) -> str:
    """渲染帮助。

    allowed_actions 为 None 表示普通模式：不做裁剪，原样全部展示。
    传入集合时只保留命中该集合的子命令；集合为空则返回无权限提示。
    """
    if allowed_actions is None:
        visible = list(help_spec.subcommands)
    else:
        allowed = set(allowed_actions)
        visible = [s for s in help_spec.subcommands if s.action in allowed]
        if not visible:
            # 严格模式下一条都不可见：不能静静返回空字符串，
            # 否则用户会以为命令不存在。
            return (
                f"⚠️ 请求被拒绝：你可能没有获取 #${help_spec.name} 帮助的权限。\n"
                "详情请咨询管理员。"
            )

    lines = [f"用法: #{help_spec.name} [群目标] <子命令>"]
    lines.extend(sub.line() for sub in visible)
    if help_spec.note:
        lines.append(help_spec.note)
    # 严格模式下不提示“被裁剪过”：部署者的意图是让用户只知道自己能用的
    # 部分，任何“还有更多”的暗示都是多余的信息泄露。
    return "\n".join(lines)


async def collect_allowed(checker: Callable, actions: Iterable[str]) -> set:
    """逐个查询权限，返回命中集合。

    checker 是异步的 `(action) -> bool`，由调用方注入真实授权实现。
    查询异常一律视为“无权限”：严格模式必须失败即收紧，不能因服务
    故障就把功能列表全暴露出去。
    """
    allowed = set()
    for action in actions:
        try:
            if await checker(action):
                allowed.add(action)
        except Exception:
            continue
    return allowed
