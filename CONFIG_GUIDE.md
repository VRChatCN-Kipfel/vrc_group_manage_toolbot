# 业务开关与 LuckPerms 授权

> 本版本不再使用 Lv0–Lv5。升级后旧数字等级、临权和黑名单不会自动导入授权；业务节点未授予时拒绝。首次上线前必须按本文配置并在隔离环境验证。

## 职责分工

- `#bot` 管理当前 QQ 群的业务开关、状态和默认开关重置。
- `/lp` 管理用户、权限组、继承、上下文、临时授权和限制策略。
- 群聊的 VRChat 操作对象仍固定为当前 QQ 群绑定的目标，不从命令正文接受其它目标群。
- QQ 角色及绑定是上下文事实，不自动授予业务权限。
- 官方后端健康与连接要求见 [OBLP 安装指南](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/安装与配置)。本项目依赖 OBLP `>=0.2.3,<0.3`，仅设置 SUPERUSERS 不足以授予 vrc.*。

## 首次授权与恢复

1. 停止旧版本，备份本地配置/账号绑定/Cookie及官方权限数据。不要提交备份。
2. 部署并配置官方 LuckPerms 服务，配置 OBLP 连接。外部模式连接现有服务；托管模式会下载制品并启动 Java，必须由运营者明确选择。本轮开发未启动任何服务。
3. 配置管理员 SUPERUSERS。OBLP 启动时只授予保留组的 luckperms.* 管理能力，不授予 vrc.*。
4. 管理员使用 `/lp` 显式授予自身必要的业务节点，然后在隔离环境核对普通用户、跨群、拒绝及到期行为。
5. 身份/上下文/后端查询故障时拒绝，不回退到数字等级或 SUPERUSER OR 放行。恢复权限可通过官方后端控制台或已授权 `/lp` 管理入口进行；不能靠 #bot reset 重置授权。

以下聊天命令使用虚构账号 `123456`、虚构群 `987654`，替换为实际对象后执行：

```text
/lp user 123456 permission set vrc.config.manage true group_id=987654
/lp user 123456 permission set vrc.group.binding.manage true group_id=987654
/lp user 123456 permission set vrc.instances.read true group_id=987654
/lp user 123456 permission settemp vrc.group.kick true 30m group_id=987654
/lp check 123456 vrc.group.kick group_id=987654
/lp user 123456 permission unsettemp vrc.group.kick group_id=987654
```

开启命令不等于授予节点；撤销直接用户节点也不等于撤销继承授权。最终结果由官方后端决定。上下文限定授权前检查并移除同节点的无上下文允许项。不要盲目授予 `vrc.*`：它也可能匹配正向限制节点导致业务被拒绝。

## 业务配置命令

`#bot` 仅群聊可用，要求配置超级管理员身份 **且** `vrc.config.manage`，不存在绕过节点的超管路径。

```text
#bot status
#bot list
#bot enable gkick
#bot disable gkick
#bot switch admin_ops off
#bot switch user_bind off
#bot reset gkick
```

- `list` 显示命令开关与固定业务节点；`reset` 仅恢复历史功能开关默认值，不改官方授权、总开关或旧等级记录。
- `admin_ops` 管理操作总闸和 `user_bind` 绑定总闸均参与实际授权前检查。
- `permission`、`settemppermission`、`cleartemppermission`、`temppermissions`、`blacklist` 旧子命令只提示迁移，不执行写入。
- 旧 JSON 的 permission 字段兼容保留，不再用于计算；旧黑名单文件不会被当前权限层读取、删除或自动翻译。上线前由运营者手工迁移，未迁移旧封禁不保证继续有效。
- 群配置读取错误导致启动或操作失败，不能清空再写默认值；修复源文件后重试。查询不持久化默认记录；显式修改采用临时文件加替换保存。

## 限制与白名单策略

本项目对每个主动业务动作检查 `vrc.access.blocked`，然后检查对应允许节点：

- 限制节点本次结果 true：拒绝，不检查业务允许节点。
- 限制节点 false 或 undefined：继续检查本次业务允许节点。
- 任一查询故障：拒绝。
- 业务允许节点必须 true；false 或 undefined 不放行。

名单本身由使用者运行时定义，不另存本地名单：

```text
/lp user 123456 permission set vrc.access.blocked true group_id=987654
/lp user 123456 permission unset vrc.access.blocked group_id=987654
```

正向限制标记不是“所有 false 必须压过 true”的自定义计算器；标记自身的最终结果仍由官方继承、上下文和优先规则决定。移除标记前检查是否还从权限组继承；`unset` 与 `unsettemp` 分别删除永久和临时节点，必须提供原上下文。不要增加 `require(...) | GROUP_ADMIN` 原生旁路。

## 业务节点与上下文

完整节点表以 [ACTIONS](services/authorization.py) 和 `#bot list` 为准。

| 操作族 | 主要节点 |
|---|---|
| 认证（仅私聊，另需配置超管） | vrc.auth.login / verify / inspect |
| 查询 | vrc.instances.read、vrc.users.locate、vrc.users.binding.read |
| 用户绑定 | vrc.binding.create / confirm / remove / force |
| 群绑定 | vrc.group.binding.read / manage |
| 群管理 | vrc.group.members.read、invite、kick、ban、unban、roles.assign |
| 申请与公告 | vrc.group.requests.read / accept / reject、announcements.create / delete、audit.read |
| 欢迎与配置 | vrc.welcome.read / manage、vrc.config.manage |

表中斜杠表示共享前缀的独立节点，不是实际节点字符串。认证、强制绑定、群绑定修改及配置管理保留配置超管硬约束，并且仍需节点授权。

OBLP 提供可信 `platform`、`user_id`、`role`、`group_id`、`bot_id`。本项目提供 `vrc_account_bound=true|false` 和有绑定时的 `vrc_group_id`。节点可限制绑定或目标群，不接受消息正文伪造这些事实。私聊查询使用管理员全局节点；目前不支持以消息提供的目标群覆盖可信群上下文。

```text
/lp user 123456 permission set vrc.group.kick true group_id=987654 vrc_account_bound=true
```

每次确认执行前重新查询节点并核对目标群。改绑或撤权后，旧确认不继续执行。

## 自动欢迎策略与待决策项

自动欢迎不是新成员主动调用命令；当前只执行管理员通过 `vrc.welcome.manage` 保存的欢迎配置，并检查全局 welcome_enabled 和群 welcome 开关。不会构造虚假 MessageEvent 或 QQ 角色，也不查询新成员消息权限。旧 notify_enabled 字段保留但不是此发送总闸。

是否让新成员的运行时限制名单影响自动欢迎属于产品策略，待用户确认；当前不能承诺该过滤生效。绑定仅作身份事实；是否要求操作者自身拥有 VRChat 群管理能力、可赋角色白名单，也需要独立产品策略，不用显示名猜测替代远端 Bot 权限。

## 测试与上线界限

见 [测试说明](TESTING.md)。离线测试替代授权后端和网络，不能证明真实服务可用。升级到当前代码后，必须先在隔离部署完成权限授予与确认，禁止直接将旧数字策略当作自动迁移成功。回滚应恢复同一版本配套代码和私有数据备份；当前没有自动回滚官方写入的功能。
