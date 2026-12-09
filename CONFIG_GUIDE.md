# 业务开关与 LuckPerms 授权

> 本版本不再使用 Lv0–Lv5。升级后旧数字等级、临权和黑名单不会自动导入授权；业务节点未授予时拒绝。首次上线前必须按本文配置并在隔离环境验证。

## 职责分工

- `#bot` 管理当前 QQ 群的业务开关、状态和默认开关重置。
- `/lp` 管理用户、权限组、继承、上下文、临时授权和限制策略。
- 先解析显式 VRChat 目标，再检查运行时授权；省略目标时使用来源 QQ 群的默认绑定，默认绑定不是隔离边界。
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

开启命令不等于授予节点；撤销直接用户节点也不等于撤销继承授权。最终结果由官方后端决定。上下文限定授权前检查并移除同节点的无上下文允许项。`vrc.*` 可用于批量授权（它只匹配正常的允许节点）；若要封禁，用 `vrc.* false` 负权限，见下节。

## 业务配置命令

`#bot` 管理来源群的功能配置，要求 `vrc.config.manage`。不再额外要求本地 SUPERUSERS 身份，授权可由用户或权限组运行时委托。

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

本项目对每个主动业务动作只检查**一个**节点：该动作对应的允许节点。

- 允许节点 true：放行。
- false 或 undefined：拒绝。
- 查询故障：拒绝（失败即收紧，不让请求带病通过）。

名单本身由使用者运行时定义，不另存本地名单。

### 封禁某个用户

用 LuckPerms 的**负权限**——`vrc.* false` 就是拒绝全部 vrc 节点：

```text
/lp user 123456 permission set vrc.* false
/lp user 123456 permission unset vrc.*
```

需要限定范围时加上下文：

```text
/lp user 123456 permission set vrc.* false group_id=987654
/lp user 123456 permission unset vrc.* group_id=987654
```

`unset` 与 `unsettemp` 分别删除永久和临时节点，必须提供原上下文。移除前检查是否还从权限组继承。

### 为什么没有 `vrc.access.blocked` 节点

早期版本提供过它，true 时拒绝全部动作，现已移除。原因有两条：

1. **语义反向**：其他节点都是「授予即放行」，只有它「授予即封禁」，却与其他节点同处 `vrc.*` 命名空间。于是最自然的两条部署命令——`/lp group admin permission set vrc.* true`、`/lp user 某人 permission set vrc.* true`——会把它一并授予，把用户误拉黑；而被拉黑后连 `#bot` 本身都被拒，**无法通过 QQ 命令自救**。
2. **多余**：LuckPerms 的负权限已能表达同样效果。`vrc.* false` 就是全拒，且是引擎原生的否定语义，不会与正向授权混淆。

> 从旧版本迁移：确认没有用户或权限组仍持有 `vrc.access.blocked`（该节点已不注册，残留授予不生效但会干扰排查），需要封禁的改用上面的 `vrc.* false`。

不要增加 `require(...) | GROUP_ADMIN` 之类的原生旁路。

## 业务节点与上下文

完整节点表以 [ACTIONS](services/authorization.py) 和 `#bot list` 为准。

| 操作族 | 主要节点 |
|---|---|
| 认证（仅私聊保护凭据传输） | vrc.auth.login / verify / inspect |
| 查询 | vrc.instances.read、vrc.users.locate、vrc.users.binding.read |
| 用户绑定 | vrc.binding.create / confirm / remove / force |
| 群绑定 | vrc.group.binding.read / manage |
| 群管理 | vrc.group.members.read、invite、kick、ban、unban、roles.read / assign / manage |
| 名单与帖子 | vrc.group.bans.read、invites.read / revoke、members.search、posts.read / create / update / delete、calendar.read |
| 群实例 | vrc.instances.create / close、vrc.instance.announce |
| 申请与公告 | vrc.group.requests.read / accept / reject、announcements.create / delete、audit.read |
| 欢迎与配置 | vrc.welcome.read / manage、vrc.config.manage |

表中斜杠表示共享前缀的独立节点，不是实际节点字符串。认证、强制绑定、默认群映射及配置管理均由对应节点授权，不再设置本地超管身份门槛。

### 严格帮助模式（可选）

设环境变量 `VRC_STRICT_HELP=1` 后，子命令帮助会**按调用者权限裁剪**：只列出当前主体在这个目标群确实有权限的子命令。默认关闭，不设该变量时行为与之前完全一致。

- 逐个子命令查权限，用各子命令自己的节点（例如 `#gposts` 会分别查 `posts.read` / `posts.create` / `posts.update` / `posts.delete`）
- 一条都不可见时明确回复「请求被拒绝：你可能没有获取帮助的权限，详情请咨询管理员」，**不提示还有更多**——部署者的意图是让用户只知道自己能用的部分
- 权限查询失败（服务不可用/超时）一律按无权限处理，失败即收紧，不因故障暴露全量能力
- 这是部署侧策略，改完需重启；属于运营配置而非业务数据，因此用环境变量而非配置文件

> 开销提示：严格模式下每渲染一次帮助要对每个子命令查一次权限。`#gposts` 有 5 个子命令就查 5 次（其中 list/show 共用 `posts.read`，实现上按 action 去重，实际 4 次）。普通模式无任何额外查询。

OBLP 提供可信 `platform`、`user_id`、`role`、`group_id`、`bot_id`。group_id 始终是来源 QQ 群。本项目提供 vrc_account_bound、本次已解析的 vrc_group_id；默认映射管理另提供 target_qq_group_id，表示准备读取或修改哪个 QQ 群的默认映射。目标参数不是身份声明，需经解析后由后端授权。来源群和目标群分开，不覆盖 OBLP 保留键。

```text
/lp user 123456 permission set vrc.group.kick true group_id=987654 vrc_account_bound=true
```

每次确认及执行前重新检查固定目标的节点。等待期间来源群默认映射改变，不会偷偷更换既已选定的目标；撤权后拒绝执行。

## 自动欢迎策略与待决策项

自动欢迎不是新成员主动调用命令；当前只执行管理员通过 `vrc.welcome.manage` 保存的欢迎配置，并检查全局 welcome_enabled 和群 welcome 开关。不会构造虚假 MessageEvent 或 QQ 角色，也不查询新成员消息权限。旧 notify_enabled 字段保留但不是此发送总闸。

是否让新成员的运行时限制名单影响自动欢迎属于产品策略，待用户确认；当前不能承诺该过滤生效。绑定仅作身份事实；是否要求操作者自身拥有 VRChat 群管理能力、可赋角色白名单，也需要独立产品策略，不用显示名猜测替代远端 Bot 权限。

## 配置和恢复 VRChat 认证

认证命令仅私聊处理，分别要求 `vrc.auth.login`、`vrc.auth.verify`、`vrc.auth.inspect`；SUPERUSERS 不是业务授权旁路。登录及2FA提交前再次查询授权，查询故障或撤权拒绝替换共享会话。

- 配置 `VRC_USERNAME`、`VRC_PASSWORD` 供确认401后的密码登录使用。用户名、密码分别URL编码后再组成Basic；成功复用会话不创建新的密码登录会话。
- 可配置敏感的 `VRC_AUTH_COOKIE`：它优先于默认私有存储 `data/auth_cookie.txt`，不是与磁盘拼接的第二套Cookie header。不要将认证材料写进日志、群聊或版本库。
- 恢复在首次认证访问时执行 `GET /auth/user`，不是启动时自动密码登录。明确CurrentUser及可用auth后才保存；旧裸auth成功验证后迁移为JSON Cookie jar。损坏存储返回保存故障，不清空覆盖；网络、429或协议故障不直接降级为Basic。
- `#vrclLogin cookie=<auth值>` 是候选验证，不保证跳过2FA；若返回挑战，按提示的请求ID及可用方式继续。`#2fa <请求ID> <方式> <代码>` 支持totp、emailOtp、otp恢复码，单一方式可只给代码。
- 30秒仅为本地交互期限，不是远端Cookie有效期。取消使用 `#2fa cancel <请求ID>` 或 `#vrclLogin cancel <请求ID>`，不调用logout，也不撤销已提交会话。
- 验证必须HTTP200且 `verified` 严格为true；同候选jar最终GET确认用户，不要求新Set-Cookie或设备记忆Cookie。提交时fresh授权后再次检查ID、期限、generation；保存失败保留旧磁盘及共享会话。
- 共享会话换代后，旧client等最后一个在途租约退出才关闭。退出程序等待资源清理，不等于远端登出；关闭故障只暴露安全分类，失败资源仍由会话管理器持有并在关闭收尾时重试。

完整API及离线证据见 [认证会话交付说明](<docs/VRC_AUTH_SESSION_DELIVERY.md>)。本阶段未启动真实Bot、Java、QQ或VRChat服务，未验收真实认证；请勿因离线通过直接部署。此前认证阶段不含Core；当前Core阶段已另行离线审查，见 [Core交付说明](<docs/VRC_CORE_DELIVERY.md>)。WS及后续命令扩展仍需独立阶段验收。

## Core排队、确认和结果发送

现有OneBot远端业务请求使用真实bot/event来源及固定operation/action登记，canonical目标入队后不重新解析默认映射。每次尝试在等待结束、取得会话租约后fresh授权，并同步复核取消、期限、generation；执行结果交付和最终消息每段也再次授权。业务授权不缓存，Cookie会话不授予业务节点。

Core本地默认：pending32、同bot/actor/来源4、payload16KiB、结果256KiB/1000项、内存回执128条/300秒、事件128条；单尝试30秒、期限120秒、最小间隔1.5秒、READ最多3次、回退上限30秒。不得设0表示无限。修改需在内部构造Limits，不是新的环境变量承诺；旧ApiGuard参数仅兼容标签，缓存和双重重试已禁用。

WRITE未知结果不自动重放，请先人工核对。READ有限重试尊重有效Retry-After；等待超过deadline返回过期。回执不持久化、不跨重启，inspect仅原bot/actor/来源可查受控元数据，取消仅匹配同来源。发送后取消仍可能成功或未知，不能当远端回滚。

kick/ban在最初目标提示前固定来源、操作、canonical、参数摘要及120秒以内的原期限，yes只消费原证明；缺证明、换操作者、改参数、过期均不发送。公告保留现有确认策略，但旧创建实际替换当前公告；旧整表角色设置和按ID删公告安全停用。

最终发送生命周期默认128任务，授权和transport各10秒预算。超时只发安全withheld提示或停止发送，不公开旧payload；停机先停止并收齐最终发送，再Core，最后HTTP（即使Core关闭失败也finally清理HTTP）。关闭不是远端logout，内存回执不是持久化审计日志。

完整开发接口和后续分支隔离见 [Core交付说明](<docs/VRC_CORE_DELIVERY.md>)；本轮不启动真实服务，不构成部署验收。

## WS本地策略及停止

WS通过Core的完整SessionSnapshot(generation,state,revision)等待变化，不直接读取Cookie；握手GET /auth取得局部token后才尝试固定pipeline WSS。默认握手10秒、关闭5秒、ping30秒/pong10秒、帧256KiB、输入队列128、Core事件邮箱128；fallback jitter退避1–60秒、稳定60秒重置，均为本地预算。401/403绑定generation暂停；有效Retry-After不提前重试，超60秒预算安全rate_paused而非截到60秒。事件为有损标识元数据，不是授权、业务消息或HTTP续期。

已有停机接线先停止WS，嵌套finally仍确保Core/HTTP关闭。socket关闭异常/超时尝试安全本地abort；未释放资源保留pending，close抛socket_cleanup_failed，不静默报告成功，可在资源恢复后幂等重试。真实WS/HTTP/QQ和ping/pong实帧验收未执行，不因测试通过直接部署。接口和证据见 [功能分支交付说明](<docs/VRC_FEATURE_DELIVERY.md>)。

## 群目标解析与公开查找部署

目标支持grp_标识、3–6位ASCII字母数字短码（可带四位discriminator）、精确HTTPS `vrc.group/<code.discriminator>` 和 `vrchat.com/home/group/<grp_id>`。拒绝用户信息、端口、query/fragment、编码路径及其他host；不访问输入URL。短码走固定Core GET /groups/strictsearch，校验id/shortCode/discriminator、分页及唯一性；最多3页、每页100，不能确认完整唯一时安全拒绝。缓存128条/300秒仅映射事实，冷/热每次均fresh lookup授权，业务canonical授权另检查。

**公开查找配置尚未应用。** OBLP 0.2.3注册不支持default=True，代码仅default=False声明节点，不等于自动授予普通用户。运营者若确认允许公开短码查询，应在真实LuckPerms配置默认/公开组策略，例如以下部署命令（本轮未执行）：

```text
/lp group default permission set vrc.group.lookup true
```

这只授予查找，不授予绑定或管理；可用上下文缩小公开范围。未授予lookup时短码拒绝，不能本地默认放行。grp_直接canonical仍需对应业务节点。

lookup冷热缓存、selector、instances canonical检查及bindgroup初次/GET后保存前均使用authorize_bounded纯授权端口，共享有限128任务/10秒和stop所有权。closed/capacity/timeout/unavailable/permission_denied不返回缓存、不继续请求保存。绑定固定来源QQ和目标QQ，GET确认群后再次fresh授权并复查旧映射，不静默替换并发变化。未覆盖的其他非目标直接authorize不因此被宣称全项目统一生命周期。

接口、哈希与独立提交见 [功能分支交付说明](<docs/VRC_FEATURE_DELIVERY.md>)；真实lookup及线上授权部署未验收，角色分页另阶段。

## 单角色管理

`#grole` 按子命令拆成三个节点：`list`/`show` 需 `vrc.group.roles.read`；`add`/`remove`（改成员归属）需 `vrc.group.roles.assign`；`new`/`edit`/`del`（改角色定义本身）需 `vrc.group.roles.manage`。能列角色不等于能给成员发角色，更不等于能删角色，因此不共用一个节点。重复名称拒绝，名称不模糊匹配。写操作先预览，30秒本地期限内yes只执行原来源、canonical、user、role、参数及generation绑定的计划；成员变化或会话换代需重新预览，最终消息再fresh授权。

PUT/DELETE仅单角色路径，保留其他角色；读回用于观察，不能防止外部并发。未知写不自动重放/回滚，即使读回符合目标也不能证明本请求成功。`set`明确未提供，没有已核实原子整表替换/CAS或批量事务保障。真实角色权限/白名单与可赋角色政策仍需运营者决定并另行真实授权验收。

## 成员、申请和实例分页

成员/申请每页20条，页码1–10000，经Core固定n/offset；成员可roleId及joinedAt:asc/desc，申请可blocked=true/false。contains仅对返回当前页本地筛选，不能写成远端或全量筛选。下一页保留canonical及所有筛选参数；默认映射变化不改已展示目标。成员明确排除API调用者，满页仅可能有下一页，短页也不是全群总数/并发快照。重复稳定ID去重标partial；响应大于可信请求n拒绝，不展示超量或判尾页。

实例不使用无社区规格依据的n/offset，只对单次响应本地10条分页/当前页contains。页面显示抓取与显示条数，不保证完整或一致。请求/结果仍走Core三态与ProtectedMatcher，未知写不重放；查询失败不编造空页。真实分页、服务端过滤及长期并发验收未授权执行。

## 测试与上线界限

见 [测试说明](TESTING.md)。离线测试替代授权后端和网络，不能证明真实服务可用。升级到当前代码后，必须先在隔离部署完成权限授予与确认，禁止直接将旧数字策略当作自动迁移成功。回滚应恢复同一版本配套代码和私有数据备份；当前没有自动回滚官方写入的功能。

## 跨群操作与 settemp

群管理命令统一支持首个目标参数；群聊可省略，私聊应明确指定。每次操作一个目标，但同一个人可以获准管理多个目标，不需要复制本地角色名单。

```text
#gkick grp_alpha usr_target
#gkick grp_beta usr_target
#gmembers grp_alpha 2
#instances grp_beta
#bindgroup grp_alpha 987654
#bindgroup unbind 987654
```

将演示标识替换为真实对象。多行公告使用 `#gannounce grp_alpha 标题`，下一行填写正文；确认提示显示固定目标。

```text
/lp user 123456 permission settemp vrc.group.kick true 30m vrc_group_id=grp_alpha
/lp user 123456 permission settemp vrc.group.kick true 30m vrc_group_id=grp_beta
/lp check 123456 vrc.group.kick vrc_group_id=grp_alpha
/lp user 123456 permission unsettemp vrc.group.kick vrc_group_id=grp_alpha
```

不带 group_id 的这些授权不限制来源 QQ 群；希望只从某个来源群使用时，再加 group_id=987654。临时授权与到期全部由官方 LuckPerms 处理，本项目没有临权计时器。默认映射管理可另限定 target_qq_group_id=987654 及 vrc_group_id；未限定目标维度的允许项将按官方规则允许更广范围，这是使用者明确的策略选择。
