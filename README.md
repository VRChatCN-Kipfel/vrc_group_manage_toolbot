# VRC Group Manage ToolBot

基于 NoneBot2 + OneBot V11 的 QQ Bot，用于通过 QQ 管理 VRChat 群组。

> **授权迁移提示：** 当前权限由 LuckPerms 0.2.3 接入层管理，旧数字等级和本地名单不自动迁移。上线前按 [配置指南](CONFIG_GUIDE.md) 显式授予业务节点；没有节点授权时拒绝。

## 功能概览

| 模块 | 命令数 | 说明 |
|------|--------|------|
| 查询 | 4 | 用户位置、群实例、开房、关房 |
| 群管理 | 18 | 成员/名单/搜索/角色/公告/群帖/活动/审核/封禁/房内公告；公告、群帖、活动各收成一个命令 + 子命令 |
| 用户绑定 | 5 | QQ↔VRChat 账号绑定与查询 |
| 群组绑定 | 2 | QQ 群与 VRChat 群组绑定管理、欢迎消息 |
| 业务配置 | 1 | 命令开关与通知订阅 |
| 系统 | 3 | 登录、两步验证、Cookie 直登 |

---

## 安装

本仓库是一个 NoneBot 插件包（仓库根即包根），以下是**注意事项**：

> **不要把本插件用 `pip install` / `nb plugin install` 装进环境。** 
> 包根 `__init__.py` 用绝对路径加载 `plugins/` 下的子插件，而 NoneBot 的 
> `path_to_module_name` 以**当前工作目录**为基准推导模块名：包一旦落到 
> `site-packages`，就会抛 `ValueError: ... is not in the subpath of ...`； 
> 该异常会被 NoneBot 捕获成一条日志，最终表现为「启动成功、但没有任何命令」。 
> 结论：**依赖用 pip 装，插件本体靠目录加载。** 

### 第 1 步：把源码放进你的项目

目标位置：`<你的 NoneBot 运行目录>/plugins/vrc_group_manage_toolbot`。三种取法按需选一。

#### 方式一：git clone（推荐）

目录名天然正确，之后可 `git pull` 更新：

```bash
cd <你的 NoneBot 项目>/plugins && git clone -b master https://github.com/VRChatCN-Kipfel/vrc_group_manage_toolbot.git
```

#### 方式二：git submodule

适合希望宿主 git 记录插件版本、并与其他自研插件共存的场景：

```bash
cd <你的 NoneBot 项目> && git submodule add -b master https://github.com/VRChatCN-Kipfel/vrc_group_manage_toolbot.git plugins/vrc_group_manage_toolbot
```

#### 方式三：Download ZIP

不想装 git 时可用。解压后**必须先把目录重命名为 `vrc_group_manage_toolbot`**——ZIP 解出的目录名是「仓库名-分支名」，带连字符，与模块名对不上；重命名后再放进 `plugins/`。

ZIP 不含 `.git`，升级只能下载新版覆盖；覆盖前先备份 `config/vrc_toolbot/`（运行期配置副本）与 `data/`。

### 第 2 步：用 pip 装依赖

```bash
cd <你的 NoneBot 项目> && pip install -e ./plugins/vrc_group_manage_toolbot
```

### 第 3 步：在 pyproject.toml 里声明加载

插件加载交给宿主的 `pyproject.toml`， 
宿主声明 `plugin_dirs = ["plugins"]`（`nb create` 生成的新格式项目默认就有）： 
**无需任何额外声明**，`plugins/` 下的本插件及其 6 个子插件会被自动发现。

没有 `plugin_dirs` 时，在 `[tool.nonebot.plugins]` 里显式声明：

```toml
# pyproject.toml
[tool.nonebot.plugins]
"@local" = ["plugins.vrc_group_manage_toolbot"]
```

生效前提：宿主入口要调用 `nonebot.load_from_toml("pyproject.toml")`（见下节「启动」；用 `nb run` 且项目里没有 `bot.py` 时，nb-cli 会自己生成等价入口）。

> ⚠️ `plugin_dirs` 与本表**不要同时覆盖同一个插件**：实测会抛
> `RuntimeError: Plugin already exists: vrc_group_manage_toolbot`。
> ⚠️ 只有宿主入口仍在用 `nonebot.load_plugin(...)` 硬编码时才需要写模块名（`nonebot.load_plugin("plugins.vrc_group_manage_toolbot")`）——与 pyproject 声明二选一。
> 若把源码放在项目根（`<你的 NoneBot 项目>/vrc_group_manage_toolbot`）而不是 `plugins/` 下，模块名没有 `plugins.` 前缀，换成 `vrc_group_manage_toolbot` 即可。
> **唯一硬约束：包目录必须位于宿主的运行根（当前工作目录）之下。**

---

## 配置与启动

### 配置环境变量

复制 `.env.example` 为 `.env`（放在**宿主的运行根目录**），至少填写以下配置项：

```ini
# VRChat API 凭据
VRC_USERNAME="你的VRChat邮箱"
VRC_PASSWORD="你的VRChat密码"

# Bot 管理员 QQ 号
SUPERUSERS=["你的QQ号"]

# 命令前缀（QQ 内 / 会被转成表情，建议用 #；不要包含空串 ""）
COMMAND_START=["#", "!"]
```

其余可选项（`ONEBOT_ACCESS_TOKEN`、`LOG_LEVEL`、`LOCALSTORE_USE_CWD`、`APSCHEDULER_AUTOSTART` 等）连同说明见 [`.env.example`](.env.example)。有两项容易踩：

- **`NICKNAME` 不需要配**：本插件命令靠 `#` 前缀命中，配成 `[""]` 会把每条纯文本消息标成 `to_me`，误触发宿主里按 `to_me` 判定的其他插件；
- **`VRC_REQUEST_DELAY` 暂未生效**：只在配置层解析，没有任何消费方。

`SUPERUSERS` 的值必须是带引号的字符串数组；留空要写 `[]`，不要写 `[""]`（OBLP 的启动校验会因它不是 QQ 号而中止启动）。

配置官方 LuckPerms 服务及 OBLP 连接，完整配置参见 [配置指南](CONFIG_GUIDE.md)。SUPERUSERS 只引导权限管理授权，不自动开放业务节点。

`.env` 与 `data/`、`config/` 的位置由 localstore 决定（默认在运行根的对应子目录；
`LOCALSTORE_USE_CWD=true` 时跟随当前工作目录）。插件升级不会覆盖用户配置：
首次运行从包内模板复制到用户配置目录，之后由用户维护。

### 启动（在你自己的项目里）

本插件不接管宿主的入口文件：**插件加载由 `pyproject.toml` 控制**（见第 3 步），入口只负责初始化与适配器注册：

```python
import nonebot
from nonebot.adapters.onebot.v11 import Adapter

nonebot.init()
driver = nonebot.get_driver()
driver.register_adapter(Adapter)

nonebot.load_from_toml("pyproject.toml")  # 插件加载在这里读声明

app = nonebot.get_app()

if __name__ == "__main__":
    nonebot.run()
```

注意 `nonebot.load_from_toml` 只读 `[tool.nonebot]` 下的 `plugins` / `plugin_dirs`，**不注册适配器**——适配器仍由上面的 `driver.register_adapter(...)` 完成。若宿主用 `nb run` 且项目里没有 `bot.py`，nb-cli 会按 `pyproject.toml` 生成等价入口，无需手写。

插件包根 `__init__.py` 已完成：`require` 三个库插件（localstore / apscheduler / onebot-luckperms）、用 `load_plugins` 加载 `plugins/` 下的 6 个子插件、注册 VRC WebSocket 启停与资源关闭顺序的钩子。宿主不需要再写任何生命周期代码。

ASGI 部署可使用 `bot:app`，同样必须以宿主项目根作为工作目录。插件加载失败时入口会报错退出，不继续启动缺少功能的机器人。

调度器启停由 `nonebot-plugin-apscheduler` 管理，默认 `APSCHEDULER_AUTOSTART=true`；若设为 `false`，调度器不会自动运行。

看到 `Uvicorn running on http://127.0.0.1:40796` 表示服务器已启动，监听地址以实际环境配置为准。

### 本地调试入口（仅本仓库开发用）

仓库根的 `bot.py` 只是贡献者调试入口，**不属于用户部署路径**，也不要拷进你自己的项目：

```bash
python bot.py
```

该入口会先把工作目录上移到仓库父级，再 `nonebot.init()`——NoneBot 按「路径相对当前工作目录」推导插件模块名，不上移就会把子插件识别成 `plugins.xxx`，导致包内相对导入越界。正因为 cwd 在父级，它加载插件用的是 `nonebot.load_plugin("vrc_group_manage_toolbot")`（没有 `plugins.` 前缀），与用户侧 pyproject 里的写法不同，别照抄。cwd 同时决定 `.env` 与 localstore 的数据目录，因此上移后它们落在父目录下，与「以本包为插件运行」的语义一致。

### 配置 NapCatQQ

1. 下载 [NapCatQQ](https://github.com/NapNeko/NapCatQQ)
2. 用 Bot QQ 号扫码登录
3. 在 WebUI（`http://127.0.0.1:6099/webui`）添加反向 WebSocket：
   - 地址：`ws://127.0.0.1:40796/onebot/v11/ws`
   - Token：留空
4. 将 Bot QQ 拉入目标群聊

---

## 命令参考

### 系统命令（仅私聊保护凭据，需对应业务节点）

| 命令 | 用法 | 说明 |
|------|------|------|
| `#vrclLogin` | 直接发 | 优先验证并复用已有 Cookie；确认 401 后才使用配置的用户名和密码 |
| `#2fa <请求ID> <方式> <代码>` | 使用登录提示中的请求ID，方式为 `totp`、`emailOtp` 或 `otp` | 只接受服务端声明的方法；`otp` 为恢复码 |
| `#2fa <代码>` | 单一可用方式时可省略ID和方式 | 使用处理器入口取得的当前请求ID，不在提交时改取新请求 |
| `#2fa cancel <请求ID>` | 或 `#vrclLogin cancel <请求ID>` | 取消本地候选，不调用远端登出 |
| `#vrclLogin cookie=<auth值>` | 可兼容 `cookie=auth=<值>` | 验证候选 Cookie；不保证跳过 2FA，成功确认并授权后才替换共享会话 |
| `#vrcCheck` | 直接发 | 先恢复并检查当前用户；不发送 Basic 密码登录 |

2FA 本地交互期限默认30秒，重试不延长；多种方式必须明确选择。`totp`/`emailOtp` 本地要求6位ASCII数字；恢复码保持原字符，非空、无空白且最多128字符。错误码、限速及网络故障有不同安全提示；验证已成功而最终用户查询遇到网络或限速故障时，可在原期限内重试用户查询，不重复提交代码。登录和2FA提交前再次检查 OBLP 授权，撤权或请求/会话换代时拒绝提交。

首次认证访问按需恢复 Cookie，显式 `VRC_AUTH_COOKIE` 优先于私有磁盘存储。存储包含敏感认证材料，旧裸 `auth` 文件在成功验证后迁移为保留域、路径、过期等信息的 JSON；不要分享或提交它。完整接口、资源关闭与离线边界见 [认证会话交付说明](<docs/VRC_AUTH_SESSION_DELIVERY.md>)。本阶段只完成社区契约和离线验证，**未验收真实 VRChat 认证兼容性**。Core队列及OneBot接线已单独完成离线审查，见 [Core交付说明](<docs/VRC_CORE_DELIVERY.md>)；WS监听已另行完成离线审查，见 [功能分支交付说明](<docs/VRC_FEATURE_DELIVERY.md>)；群目标短码及链接解析也已独立交付，见同一说明；角色/分页仍属后续阶段。

### 查询命令

| 命令 | 用法 | 说明 |
|------|------|------|
| `#whereis <用户ID>` | `#whereis usr_xxx` | 查用户在线状态和位置 |
| `#instances [目标] [页] [contains=...]` | 群聊可省略目标 | 单次响应本地10条分页，contains仅当前页，不发送远端n/offset；每条附带实例标识、短链、准入状态与限制标签 |
| `#gcreate [目标] <世界ID> [access=members\|plus\|public] [region=us\|use\|eu\|jp] [18+] [queue] [role=grol_x] [name=房名]` | 群聊可省略目标 | 创建群实例；成功后自动取短链，并给出配套的 `#iannounce` 用法 |
| `#gclose [目标] <实例标识> [hard] [at=<ISO时间>]` | 实例标识取自 `#instances` 的「实例 ...」一行 | 关闭实例；`hard` 立即踢人，`at=` 只设定关闭时间，两者互斥 |
| `#whois @某人` | `#whois @QQ用户` | 查已绑定 QQ 用户的 VRChat 状态 |

> `#instances [目标]` 支持grp_标识、`ABC.1234`短码、`https://vrc.group/ABC.1234`及`https://vrchat.com/home/group/grp_标识`。链接仅本地解析，不抓取用户URL。省略时使用来源群默认目标，私聊必须指定。短码查找需`vrc.group.lookup`且随后仍须业务节点；公开lookup策略需要运营者显式配置，未自动应用。
>
> 实例短链优先用 `shortName`，为空时回退到必有的 `secureName`。准入状态（可进/排队/已满/未知）只依据接口返回的 `hasCapacityForYou`、`queueEnabled`+`queueSize`、`full` 判断，**没有信号时报告“未知”，不猜成可进**。限制标签（18+/限模型等级/已排定关闭/已关闭）只描述限制，不表达是否进得去；`minimumAvatarPerformance` 为 `None` 表示不限制，不产出标签。`roleRestricted` 在社区规范中没有语义定义、且会缺失或为 null，**当前不展示**。

每条实例会打印「实例 wrld_xxx:12345~region(jp)」这一行，它就是 `#gclose` 与 `#iannounce` 需要的**实例标识**，可直接复制。

> **`#gcreate` 的两条硬约束**：`type` 固定为 `group`、`ownerId` 必须是群 ID，这两项都不来自用户输入，避免建出非群实例。`role=grol_x` 白名单**只在 `access=members` 下生效**（规范原文如此），对 `plus`/`public` 传入会被拒绝而不是静默忽略。建实例需要 bot 具备对应的 `group-instance-*-create` 权限，缺失时服务端返回 403，命令按“未执行”明确反馈，不记为结果未知。

### 用户绑定

| 命令 | 用法 | 权限 | 说明 |
|------|------|------|------|
| `#bind <VRC用户ID>` | `#bind usr_xxx` | 对应节点授权 | Bio 验证码绑定（3 分钟有效） |
| `#bind force @QQ <VRCID>` | `#bind force @某人 usr_xxx` | 对应节点授权 | 跳过验证直接绑定 |
| `#confirm` | 直接发 | 对应节点授权 | 确认 Bio 验证码，完成绑定 |
| `#unbind` | 直接发 | 绑定存在＋对应节点 | 解绑（需二次确认） |
| `#bindinfo [@某人]` | `#bindinfo` | 对应节点授权 | 查绑定状态 |

### 默认群目标映射管理（运行时节点授权）

| 命令 | 用法 | 权限 | 说明 |
|------|------|------|------|
| `#bindgroup` | 群聊中直接发送 | 对应节点授权 | 查询当前群绑定的 VRChat 群组 |
| `#bindgroup <群ID>` | `#bindgroup grp_xxx` | 对应节点授权 | 将当前群绑定到指定 VRChat 群组 |
| `#bindgroup unbind` | 群聊中发送 | 对应节点授权 | 解除当前群的绑定 |
| `#bindgroup <群ID> <QQ号>` | 私聊中发送 | 对应节点授权 | 为指定 QQ 群绑定 VRChat 群组 |

> 群管理选择器和`#bindgroup <目标> [QQ群]`支持上述目标格式；歧义、未命中或分页预算耗尽不猜第一个群。短码映射缓存默认128条/300秒，每次命中仍fresh lookup授权；canonical业务权限独立检查。群绑定只是默认选择，来源QQ与目标QQ分开，不是隔离边界。

### 群管理（需对应节点授权 + Bot 有远端操作权限）

| 命令 | 用法 | 说明 |
|------|------|------|
| `#gmembers [目标] [页] [roleId=...] [sort=joinedAt:asc/desc] [contains=...]` | 默认20条远端当前页 | 排除API调用者；contains仅本页，满页仅可能下一页，不报全群总数 |
| `#gbans [目标] [页] [contains=...]` | 默认20条远端当前页 | 群封禁名单；显示名优先，缺失时回退 userId |
| `#ginvites [目标] [页] [contains=...]` | 默认20条远端当前页 | 已发出但未被接受的邀请 |
| `#gsearch [目标] <关键词>` | 关键词 1–100 字符 | 按显示名搜索成员；该接口不提供 offset，只在单次响应内本地分页 |
| `#guninvite <用户ID>` | `#guninvite usr_xxx` | 撤回发给该用户的入群邀请（二次确认） |
| `#ginvite <用户ID>` | `#ginvite usr_xxx` | 邀请用户加入**选定目标**的群组 |
| `#gkick <用户ID>` | `#gkick usr_xxx` | 从**选定目标**的群组踢出成员（二次确认） |
| `#gban <用户ID>` | `#gban usr_xxx` | 封禁**选定目标**的群组成员（二次确认） |
| `#gunban <用户ID>` | `#gunban usr_xxx` | 解封**选定目标**的群组成员 |
| `#grole [目标] list/show/add/remove` | `#grole grp_x add usr_x grol_x` | 精确角色ID或名称；add/remove预览后yes，单角色操作，不提供set/CAS |
| `#grole [目标] new <名称> [perm=a,b] [desc=说明]` | `#grole new VIP perm=group-instance-plus-create` | 创建角色；不自动授予任何成员 |
| `#grole [目标] edit <角色> [name=新名] [perm=a,b] [desc=说明]` | `#grole edit grol_x perm=group-audit-view` | 修改角色定义；`perm=` 是**整体替换**，不是增量 |
| `#grole [目标] del <角色>` | `#grole del grol_x` | 删除角色定义；管理角色与默认角色会被拒绝 |

> **`#grole` 的三个权限节点**：`list`/`show` 走 `vrc.group.roles.read`；`add`/`remove` 改**成员归属**，走 `vrc.group.roles.assign`；`new`/`edit`/`del` 改**角色定义本身**，走 `vrc.group.roles.manage`。三者分开是因为「能列角色」不代表「能给成员发角色」，更不代表「能删角色」。命令层和 `OperationSpec` 用的是同一套映射——后者决定 Core 在执行前与发送前各查哪个节点，只改命令层会让拆分空转。
| `#grequests [目标] [页] [blocked=true/false] [contains=...]` | 默认20条远端当前页 | 远端blocked与本地contains分开；去重/超量标partial |
| `#gaccept <用户ID>` | `#gaccept usr_xxx` | 批准**选定目标**的群组入群申请 |
| `#greject <用户ID>` | `#greject usr_xxx` | 拒绝**选定目标**的群组入群申请 |
| `#gannounce [目标] list` | 需显式给出（无子命令只回用法） | 查看当前公告（含标题、正文、更新时间） |
| `#gannounce [目标] set <标题>`<br>`<正文>` | 标题后换行接正文 | **替换**当前公告；该接口只有一个公告位，二次确认 |
| `#gannounce [目标] del` | — | 删除当前公告；先展示内容再确认 |
| `#gaudit` | 直接发送 | 查看**选定目标**的群组审核日志（最近50条） |
| `#gposts [目标] list [页] [public_only=true] [contains=...]` | 默认子命令，可省略 | 列出群帖：ID / 标题 / 摘要 / 字数 / 时间 |
| `#gposts [目标] show <帖子ID>` | 帖子ID 取自 `list` | 查看单帖全文与元信息 |
| `#gposts [目标] add [public] [notify] [role=grol_x] <标题>`<br>`<正文>` | 标题后换行接正文 | 发布群帖；`group`/`public` 控制可见范围，二次确认 |
| `#gposts [目标] edit <帖子ID> [public] [notify] [role=] <标题>`<br>`<正文>` | 帖子ID 取自 `list` | 整篇覆盖；update 复用创建 schema，四个字段必填 |
| `#gposts [目标] del <帖子ID>` | 帖子ID 取自 `list` | 删除群帖（二次确认，不可恢复） |
| `#gcal [目标] list [页] [after=<ISO时间>] [sort=startTime_ascending]` | 默认子命令，可省略 | 列出群活动：标题 / 时间(UTC) / 分类 / 摘要 |
| `#gcal [目标] show <活动ID>` | 活动ID 以 `cal_` 开头 | 单场活动详情：时间、分类、可见范围、角色限制、简介等 |
| `#gcal [目标] add <开始> <结束> [public] [notify] <标题>`<br>`<简介>` | 时间如 `2026-12-25 20:00` | 创建活动；不是草稿，会直接上群日历 |
| `#gcal [目标] edit <活动ID> [public] [notify] <标题>`<br>`<简介>` | 活动ID 取自 `list` | 修改标题/简介/可见性；**时间保持不变** |
| `#gcal [目标] del <活动ID>` | 活动ID 取自 `list` | 删除活动（二次确认） |
| `#iannounce [群目标] <实例标识> <公告内容>` | 实例标识取自 `#instances` 的「实例 ...」一行 | 向**房内**在场用户广播公告；首行即标题，与 `#gannounce` 的群公告不是同一接口 |

> **命令形态**：公告与群帖都收成一个命令 + 子命令（`list`/`set`/`del`、`list`/`show`/`add`/`edit`/`del`），活动为 `#gcal list`/`show`，**每个子命令独立鉴权**。不做“先选后改”的会话态：NoneBot 给每条消息新建 `state`，跨命令不共享，硬造选中态只会引入 TTL、作用域、失效这些额外复杂度。
>
> **无子命令时的行为**：原则是**不得产生任何副作用**。`#gposts`、`#gcal`、`#grole` 默认 `list`（只读）；`#gannounce` 和 `#bot` 无子命令时只回用法，不做任何动作。`#gannounce` 曾经把“无子命令但写了内容”当作 `set`，导致拼错一个词就弹出替换确认，已移除。
>
> **帮助按权限裁剪（可选）**：设 `VRC_STRICT_HELP=1` 后，子命令帮助只列出调用者确实有权限的部分，并在一条都不可见时明确告知无权；不会提示“还有更多”。默认关闭。详见 [配置指南](CONFIG_GUIDE.md)。
>
> **帮助与子命令同源**：帮助文本不再是硬编码字符串，而是由结构化的 `CommandHelp` / `Subcommand` 生成——子命令名、权限节点、帮助行绑在一处。此前三者各写一遍，`#grole` 的白名单就漏掉了 `new`/`edit`/`del`，导致那三个子命令实际不可用。
>
> **列表只给索引，详情按 ID 取**：`list` 输出 ID、标题、摘要、字数与时间，长正文不在列表里铺开，避免刷屏；看全文用 `show <ID>`。三类标识互不相同，不能混用：公告 `gpos_`、群帖 `not_`、活动 `cal_`。
>
> **ID 可以只写开头几位**（短哈希语义，与 git 一致）：至少 4 位，例如 `#gposts show 3fa1`。规则是**唯一命中才执行**——命中多条会拒绝并列出候选让你补全，绝不会替你挑一个。`not_` 前缀可省略，补上再比对。写操作（`edit`/`del`）同样走这条判定，不存在“歧义时取第一个”。
>
> **为什么群帖的 show 要在列表里翻找**：`posts` 没有 `GET .../posts/{id}` 端点，只有列表、PUT、DELETE。所以 `#gposts show` 会按 20 条一页扫描（上限 5 页）直到命中该 ID，页数有界。活动的 `GET /calendar/{groupId}/{calendarId}` 是真正的单查端点，`#gcal show` 直接请求。

> **活动的三个实现要点**：① 规范里 `isDraft` 默认 **true**，不显式传 `false` 会建出草稿、群日历上看不到——代码里一律显式给 `false`。② 时间按**宿主本地时区**补全，`2026-12-25 20:00` 与 `12-25 20:00` 都能用（省略年份时取最近一次未过去的同月日）；已带 `Z`/`+08:00` 的输入原样尊重，不再套本地时区。③ `edit` **不改时间**：`UpdateCalendarEventRequest` 里时间字段可选，但省略时服务端行为不明确，因此显式回填原值，避免"只想改标题却把时间清空"。
>
> **公告 vs 群帖**：公告**只有一个公告位**，`set` 是整体替换；需要多条内容请用 `#gposts`。标识也不同：公告是 `gpos_`，群帖是 `not_`。`#gannounce del` 不接受 ID——VRChat 的删除端点只清空当前那一条，不能定向删。

> **`#grole` 的两条路径**：`add`/`remove` 改的是**某成员的角色归属**；`new`/`edit`/`del` 改的是**角色定义本身**。`perm=` 只接受规范里的 `group-*` 权限名，**不支持 `"*"` 通配**（那等于一次把群交出去）；拼错的值会直接拒绝而不是静默丢弃。删除前会读一次角色定义，`isManagementRole` 或 `defaultRole` 为真时拒绝执行，避免 bot 自己失权。`edit` 修改管理角色的权能集合同样会被拒绝。

> **为什么用 posts 而不是旧公告接口**：规范在 `createGroupAnnouncement` 上明确写着它会**清空该群原有全部公告**，并要求“改用 posts”。`#gannounce set` 仍走旧接口，只是为了保留“一个公告位”的既有语义；需要多条并存的内容请用 `#gposts`。

> **`#iannounce` 的前提**：VRChat 要求调用者**本人必须在该实例内**，且目标必须是群实例。bot 是否在房内由部署者自行负责，插件不会自动进房；不满足时服务端返回 403，命令会明确说明这一原因，而不是笼统报失败。该端点响应在社区规范中标为 `Unknown`，因此只在 200 时确认“已受理”，不推断送达情况。

> **执行一致性**：先解析目标，再交给 OBLP 授权；确认与每次执行检查同一个目标。默认映射变更不会偷偷替换已确认目标。

### 配置管理

`#bot` 要求 `vrc.config.manage`，可由运行时用户或权限组授权。保留 `status`、`list`、`enable`、`disable`、`switch`、`reset` 业务开关功能；数字权限、临权和本地黑名单管理已退役。运行时授权统一使用 `/lp`。

`#bot switch` 可用项：`admin_ops`、`user_bind`。

### VRChat 通知推送

bot 会把 VRChat 侧的**群相关通知**转发到绑定了该群的 QQ 群。**默认全部关闭**，按类型逐个订阅：

```
#bot notify                    查看当前订阅状态
#bot notify all on             订阅全部类型
#bot notify announcement on    只订阅群公告
#bot notify post off           取消群帖
```

可订阅的类型（短名为命令里可用的写法）：

| 短名 | 通知类型 | 说明 |
|---|---|---|
| `announcement` | `group.announcement` | 群公告 |
| `post` | `group.post` | 群帖 |
| `event` | `group.event.created` | 新建群活动 |
| `event-starting` | `group.event.starting` | 群活动即将开始 |
| `invite` | `group.invite` | 群邀请 |
| `joinrequest` | `group.joinRequest` | 入群申请 |
| `transfer` | `group.transfer` | 群转让 |
| `informative` | `group.informative` | 群通知 |
| `event-announcement` | `event.announcement` | 活动公告（不带 `group.` 前缀） |

完整类型名同样可用（`#bot notify group.post on`），两种写法等价。未知类型直接拒绝，不做模糊匹配——猜错等于悄悄改错订阅。

> **为什么 `all` 只是选择器而不是总开关**：`all` 会被展开成对每种类型逐个写入，存储里只有「类型 → 开关」这一层。如果额外加一个总开关字段，两者就会叠加成两层——用户关掉某个类型却仍收不到（或反过来），又判断不出是哪层拦住的。

> **为什么用 `notification-v2` 而不是 `group-*` 事件**：WS 的群事件只有 `group-joined` / `group-left` / `group-member-updated` / `group-role-updated` 四种，它们只说明「某事变了」——`group-member-updated` 的规范原文是 "the user's group membership changes"，指的是**你自己**的成员身份。这些事件不带内容，推不出有价值的信息。`notification-v2` 才带群公告/群帖的标题与正文。

> **推送的边界**：它不是命令响应，**没有可信的 QQ 事件上下文**，因此不走授权链，只读取已缓存的「VRC 群 → QQ 群」绑定关系。内容经过两道裁剪：监听层只留白名单字段（`type`/`title`/`message`/`link` 与 `data` 里若干具名键），提取层再清洗——规范里有 `titleKey`/`messageKey` 暗示顶层字段可能是本地化模板 key，**看起来像 key 就丢弃**，宁可少展示也不把 `notification.group.post.title` 发到群里。没有在线 bot 时直接跳过，不排队重放。

详细配置、节点、限时授权和迁移步骤见 [配置指南](CONFIG_GUIDE.md)。

---

## 项目结构

```text
vrc_group_manage_toolbot/     # 仓库根 = 插件包根（目录名即包名）
├── __init__.py             # 包入口：require 库插件 + 加载子插件 + 生命周期钩子
├── bot.py                  # 本地调试入口（仅开发用，宿主不需要它）
├── pyproject.toml          # 包元数据与依赖声明
├── .env.example            # 配置模板
│
├── plugins/                # 子插件（由包入口用 nonebot.load_plugins 加载）
│   ├── group_manager.py    # 查询命令 + 登录/2FA
│   ├── group_admin.py      # 群管理命令（12个）
│   ├── user_bind.py        # 用户绑定命令（5个）
│   ├── config_manager.py   # 配置管理
│   ├── group_bind.py       # 群组绑定命令
│   └── group_roles.py      # 单角色管理
│
├── services/               # 服务层（插件 ↔ 后端）
│   ├── vrc_core.py         # 有界队列/租约授权/内存回执/WS公开端口
│   ├── vrc_adapter.py      # 固定OneBot操作与原交互确认
│   ├── api_guard.py        # 旧签名兼容，缓存及双重重试禁用
│   ├── authorization.py    # LuckPerms 业务授权与上下文
│   ├── permission.py       # 已退役接口的迁移提示
│   ├── message_utils.py    # 消息格式化/分段
│   ├── user_binding.py     # 绑定数据持久化
│   ├── group_config.py     # 每群独立配置
│   ├── global_config.py    # 全局配置
│   ├── group_target.py     # 群目标解析（ID/短码/链接）
│   ├── group_roles.py      # 单角色服务
│   ├── html_render.py      # HTML 渲染服务
│   └── scheduler_service.py # 定时任务调度器
│
├── utils/                  # 后端
│   └── VRC/
│       ├── vrc_client.py   # 业务API门面，委托会话租约
│       ├── auth_session.py # 候选认证、提交、会话及资源所有权
│       ├── cookie_store.py # 敏感Cookie jar私有原子存储
│       ├── vrc_config.py   # 配置模型
│       ├── vrc_models.py   # Pydantic 数据模型
│       └── vrc_ws.py       # VRChat pipeline WebSocket 监听
│
├── assets/                 # 渲染模板（随包分发）
├── config/                 # 默认配置模板（随包分发，用户配置由 localstore 管理）
│
└── tests/                  # 离线测试
```

运行时数据不在本仓库内：`.env` 与 `data/` 位于**宿主**的运行根，位置由
nonebot-plugin-localstore 决定（`data/vrc_toolbot/` 下有 `bindings.json`、
`group_configs.json`）。

---

## 安全须知

- **不要将 `.env` 提交到代码仓库**（已在 `.gitignore` 中排除）
- **使用专用 VRChat Bot 账号**，不要绑定运营者主账号
- **遵守 VRChat 使用条款**：频繁批量操作可能导致账号被封
- **Cookie 是敏感凭据**，不要在群聊中公开分享
- **BIO 验证码 3 分钟自动过期**，过时需重新绑定
- **目标一致性**：运行时节点决定跨群范围；实际目标必须与本次授权上下文一致
- **私聊权限**：群管理及查询可由节点委托；认证仍仅私聊处理，避免群聊暴露凭据

---

## WS监听（离线交付，非真实事件验收）

启动钩子只启动独立WS任务，不等待握手、不发送业务通知。监听通过Core已提交generation取得局部token，固定WSS主机，禁重定向/proxy/transport日志；完整snapshot revision检查旧握手、连接和帧。401/403暂停该generation，同代状态变化不重试；429有效Retry-After不提前截断，预算内完整等待，超预算rate_paused直到换代/停止。事件只进入有界Core邮箱的allowlist标识元数据，不授权写操作、不声称可靠完整投递，也不以101或心跳续期HTTP认证。

停止先WS，再Core及最终发送，最后HTTP；socket关闭失败可本地abort，仍未释放则保留资源并传播安全错误，允许幂等重试。ping/pong仅核对库配置，未真实连接或验收服务事件。详见 [功能分支交付说明](<docs/VRC_FEATURE_DELIVERY.md>)。

## 日志与审计

这个 bot 面向公开部署，日志的首要目的是**审计**而不是调试：出问题时需要能回答「谁、何时、对哪个群、做了什么、结果如何」。

### 一条核心原则：通过与拒绝都记

只记录拒绝是个错误假设——它假设攻击者一定会被拦下。真正的风险恰恰是**授权通过了**：那才是造成影响的一步。若只有拒绝日志，事后无法区分「没人来过」和「有人来了并且成功了」。同理，操作成功也必须留痕，否则无法重建「谁在什么时候改了什么」。

### 授权判定

`authorize` 在统一出口记录每一次判定，不区分结果：

```
INFO     AUDIT AUTH ALLOW action=gkick source=qq_group:123456/user:789 target=grp_71a7ff59-... qq_group=123456
WARNING  AUDIT AUTH DENY  action=gban source=qq_group:123456/user:999 target=grp_71a7ff59-... qq_group=123456 reason=❌ 缺少权限节点：vrc.group.ban
```

内部有十几个拒绝分支，逐个加日志既啰嗦又易漏，因此在出口统一记录。来源（QQ 群 + 用户 ID）与目标（VRC 群）都**完整记录不截断**——审计的意义就是定位到具体对象和人。

### 操作结果

所有改远端状态的调用都经过 `vrc_adapter.call_vrc`，一处埋点覆盖全部命令：

```
INFO     AUDIT OK     action=gkick operation=kick_user_from_group target=grp_... source=... status=succeeded
WARNING  AUDIT FAILED action=gban operation=ban_user_from_group target=grp_... source=... status=failed delivery=blocked evidence=not_sent code=AuthBlocked
```

失败行带**投递态 / 执行证据 / 错误码**——这三者是区分「确定没执行」与「结果未知」的依据。

**不经过 Core 的拒绝**同样留痕（`AUDIT REJECTED`）：确认失效、参数数量不符、调用非法。这类最值得关注——确认失效意味着有写操作在「已预览但被篡改或过期」的情况下被拦下。

### 会话与事件

| 事件 | 记录 |
|---|---|
| `SESSION ws_auth_blocked` | 凭证被服务端拒绝，等待换代 |
| `SESSION ws_rate_paused` | 退避超出本地预算，暂停至换代 |
| `WS_DROP <reason>` | 丢弃原因细分：`frame_too_large_or_not_text` / `type_not_allowed` / `content_not_object` / `notification_without_group` / `core_rejected` / `core_mailbox_full` |

丢弃意味着「事件到了但我们没处理」，必须能统计与追查，否则出问题时无法判断是没收到还是被自己丢掉了。

### 推送

| 级别 | 内容 |
|---|---|
| DEBUG | 忽略的事件类型、监听层**裁剪后**的载荷、跳过原因（未绑定 / 未订阅 / 无在线 bot） |
| INFO | `收到通知 · 群公告 · 群 grp_xxx · 首个展示行`；推送成功 |
| WARNING/ERROR | 读绑定失败、发送失败 |

### 脱敏

- **auth token / cookie / 密码：任何级别都不记录。** WS 的 URL 带 token，任何日志都不引用它——底层库日志正是因此被禁用（`vrc_ws._WIRE_LOG`）。
- **完整事件体**含 `receiverUserId` / `senderUserId` / `imageUrl` / `responses`。我们对事件做了两道字段裁剪，DEBUG 打的是**裁剪后**的结构，不是原始帧。
- 通知正文只记标题；正文与安全无关且可能很长。

`test_logging.py` 静态扫描所有日志语句，出现敏感字段名即失败，并断言 WS 日志不引用 `url`。

## 速率限制

现有OneBot远端业务调用统一经过有界Core；认证候选流程仍由AuthSession独立管理。Core默认总pending32、同来源4、单worker，在途最多1；满载立即拒绝，不无限排队。业务发送间隔默认1.5秒、单尝试30秒、请求期限最多120秒，均为本地预算，不是VRChat额度保证。

- READ只对登记的GET执行有限重试，最多3次尝试；有效Retry-After数字/日期不提前截断，超过期限则不继续。每次尝试都重新授权并复核同租约generation。
- WRITE默认一次；发送后的网络、超时、异常响应可能为 `outcome_unknown`，不自动重放，也不声称未执行。确认成功、已拒绝、未发送和未知证据分开。
- 回执只在内存保存，默认128条/300秒TTL，不是磁盘日志或跨重启恢复。业务数据不进入查询回执或repr；交付撤权保留执行状态但不公开数据。
- 最终消息及长消息每段再次fresh授权；授权/transport受有限发送生命周期约束，停机拒绝新发送并收齐任务。旧ApiGuard不再任意调用、缓存或双重重试，缺可信上下文拒绝。
- 认证请求不自动循环重试；429/网络故障需在原本地期限内显式重试。`VRC_REQUEST_DELAY` 不驱动认证请求。

参数、回执字段、WS接口和后续文件隔离见 [Core交付说明](<docs/VRC_CORE_DELIVERY.md>)。此次仅离线测试，未验收真实VRChat/QQ服务或长期负载。

---

## 权限体系

### 节点与上下文授权

每个业务动作检查本次运行时节点结果；身份绑定和 QQ 角色是上下文，不是数字等级。群管理目标可显式选择，默认绑定只作快捷值，确认执行前复核授权和固定目标。查询故障拒绝，不用超级用户 OR 旁路。

详细节点和授权示例见 [配置指南](CONFIG_GUIDE.md)。

### ⏰ 定时任务调度

系统内置定时任务调度器，支持间隔任务、Cron 表达式任务和一次性任务。

详细文档请查看 [SCHEDULER_USAGE.md](./docs/SCHEDULER_USAGE.md)

---

## 参考

- [NoneBot2 官方文档](https://nonebot.dev/)
- [OneBot V11 标准](https://github.com/botuniverse/onebot-11)
- [VRChat 社区 API 文档](https://vrchat.community)
- [NapCatQQ](https://github.com/NapNeko/NapCatQQ)
- [CHANGELOG](./CHANGELOG.md)

## 多群临时委托

以下均为演示账号和目标：

```text
/lp user 123456 permission settemp vrc.group.kick true 30m vrc_group_id=grp_alpha
/lp user 123456 permission settemp vrc.group.kick true 30m vrc_group_id=grp_beta
#gkick grp_alpha usr_target
#gkick grp_beta usr_target
```

是否限定来源 QQ 群由授权者选择；额外添加 group_id 上下文即可。没有本地临权等级，也不因用户不在 SUPERUSERS 而否决已经获得的业务节点。
