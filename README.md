# VRC Group Manage ToolBot

基于 NoneBot2 + OneBot V11 的 QQ Bot，用于通过 QQ 管理 VRChat 群组。

> **授权迁移提示：** 当前权限由 LuckPerms 0.2.3 接入层管理，旧数字等级和本地名单不自动迁移。上线前按 [配置指南](CONFIG_GUIDE.md) 显式授予业务节点；没有节点授权时拒绝。

## 功能概览

| 模块 | 命令数 | 说明 |
|------|--------|------|
| 查询 | 2 | 用户位置、群实例 |
| 群管理 | 12 | 成员/角色/公告/审核/封禁管理 |
| 用户绑定 | 5 | QQ↔VRChat 账号绑定与查询 |
| 群组绑定 | 1 | QQ 群与 VRChat 群组绑定管理 |
| 系统 | 3 | 登录、两步验证、Cookie 直登 |

---

## 快速开始

### 1. 安装依赖

```bash
pip install "nonebot2[aiohttp,fastapi,httpx,websockets]>=2.5.0" "nonebot-adapter-onebot>=2.4.6" "nonebot-plugin-localstore>=0.7.4" nonebot-plugin-htmlkit "nonebot-plugin-apscheduler>=0.5.0" "nonebot-plugin-onebot-luckperms>=0.2.3,<0.3"
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env`，填写以下字段：

```ini
# VRChat API 凭据
VRC_USERNAME="你的VRChat邮箱"
VRC_PASSWORD="你的VRChat密码"

# Bot 管理员 QQ 号
SUPERUSERS=["你的QQ号"]

# 命令前缀（QQ 内 / 会被转成表情，建议用 #）
COMMAND_START=["#", "!", ""]

# Bot 昵称（用于 @Bot 触发）
NICKNAME=["Bot昵称"]
```

配置官方 LuckPerms 服务及 OBLP 连接，参见 [配置指南](CONFIG_GUIDE.md)。SUPERUSERS 只引导权限管理授权，不自动开放业务节点。

### 3. 启动 Bot

在仓库根目录执行（`pyproject.toml` 所在目录）：

```bash
python run.py
```

旧目录布局升级时，请将原 `vrc-group-manage-toolbot/` 下的本地环境配置和 `data/` 一并迁移到仓库根目录，并将启动工作目录改为仓库根目录。不要覆盖或丢弃已有登录及绑定数据。

`python bot.py` 使用同一套初始化逻辑；ASGI 部署可使用 `bot:app`，同样必须以仓库根目录作为工作目录。插件加载失败时入口会报错退出，不继续启动缺少功能的机器人。

调度器启停由 `nonebot-plugin-apscheduler` 管理，默认 `APSCHEDULER_AUTOSTART=true`；若设为 `false`，调度器不会自动运行。不要再为同一调度器重复注册启停钩子。

看到 `Uvicorn running on http://127.0.0.1:40796` 表示服务器已启动，监听地址以实际环境配置为准。

### 4. 配置 NapCatQQ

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
| `#vrclLogin` | 直接发 | 用户名+密码登录，自动检测 2FA |
| `#2fa <验证码>` | `#2fa 123456` | 提交 TOTP 两步验证码 |
| `#vrclLogin cookie=xxx` | `#vrclLogin cookie=authcookie_xxx` | 浏览器复制 cookie 直登，跳过 2FA |
| `#vrcCheck` | 直接发 | 检查当前登录状态，不触发重认证 |

### 查询命令

| 命令 | 用法 | 说明 |
|------|------|------|
| `#whereis <用户ID>` | `#whereis usr_xxx` | 查用户在线状态和位置 |
| `#instances` | 群聊中直接发送 | 查**选定目标**的 VRChat 群组活跃实例 |
| `#whois @某人` | `#whois @QQ用户` | 查已绑定 QQ 用户的 VRChat 状态 |

> `#instances [grp_目标]` 可查询显式目标；省略时使用来源群默认目标，私聊必须指定。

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

> 群管理命令支持首个参数指定 `grp_目标`，群聊和私聊均由 OBLP 根据来源与目标上下文授权。群绑定只是默认选择，不是隔离边界。

### 群管理（需对应节点授权 + Bot 有远端操作权限）

| 命令 | 用法 | 说明 |
|------|------|------|
| `#gmembers [页]` | `#gmembers` 或 `#gmembers 2` | 分页查看**选定目标**的群组成员（20人/页） |
| `#ginvite <用户ID>` | `#ginvite usr_xxx` | 邀请用户加入**选定目标**的群组 |
| `#gkick <用户ID>` | `#gkick usr_xxx` | 从**选定目标**的群组踢出成员（二次确认） |
| `#gban <用户ID>` | `#gban usr_xxx` | 封禁**选定目标**的群组成员（二次确认） |
| `#gunban <用户ID>` | `#gunban usr_xxx` | 解封**选定目标**的群组成员 |
| `#grole <用户ID> <角色>` | `#grole usr_xxx moderator` | 为**选定目标**的群组设置角色（模糊匹配） |
| `#grequests` | 直接发送 | 查看**选定目标**的群组入群申请 |
| `#gaccept <用户ID>` | `#gaccept usr_xxx` | 批准**选定目标**的群组入群申请 |
| `#greject <用户ID>` | `#greject usr_xxx` | 拒绝**选定目标**的群组入群申请 |
| `#gannounce` | `#gannounce`<br>`标题`<br>`内容` | 在**选定目标**的群组发布公告（多行命令，二次确认） |
| `#gdelannounce <公告ID>` | `#gdelannounce ann_xxx` | 删除**选定目标**的群组公告（二次确认） |
| `#gaudit` | 直接发送 | 查看**选定目标**的群组审核日志（最近50条） |

> **执行一致性**：先解析目标，再交给 OBLP 授权；确认与每次执行检查同一个目标。默认映射变更不会偷偷替换已确认目标。

### 配置管理

`#bot` 要求 `vrc.config.manage`，可由运行时用户或权限组授权。保留 `status`、`list`、`enable`、`disable`、`switch`、`reset` 业务开关功能；数字权限、临权和本地黑名单管理已退役。运行时授权统一使用 `/lp`。

详细配置、节点、限时授权和迁移步骤见 [配置指南](CONFIG_GUIDE.md)。

---

## 项目结构

```text
VRChat-Group-Instance-Manage/
├── bot.py                  # Bot 入口
├── run.py                  # 开发启动脚本
├── pyproject.toml          # 项目配置
├── .env                    # 环境配置（不提交）
├── .env.example            # 配置模板
│
├── plugins/                # 命令插件
│   ├── group_manager.py    # 查询命令 + 登录/2FA
│   ├── group_admin.py      # 群管理命令（12个）
│   ├── user_bind.py        # 用户绑定命令（5个）
│   ├── config_manager.py   # 配置管理
│   └── group_bind.py       # 群组绑定命令
│
├── services/               # 服务层（插件 ↔ 后端）
│   ├── api_guard.py        # 速率控制 + 指数退避 + 缓存
│   ├── authorization.py    # LuckPerms 业务授权与上下文
│   ├── permission.py       # 已退役接口的迁移提示
│   ├── message_utils.py    # 消息格式化/分段
│   ├── user_binding.py     # 绑定数据持久化
│   ├── group_config.py     # 每群独立配置
│   ├── html_render.py      # HTML 渲染服务
│   └── scheduler_service.py # 定时任务调度器
│
├── utils/                  # 后端
│   └── VRC/
│       ├── vrc_client.py   # VRChat API HTTP 客户端
│       ├── vrc_config.py   # 配置模型
│       └── vrc_models.py   # Pydantic 数据模型
│
├── docs/                   # 文档目录
│   ├── HTML_RENDER.md            # HTML 渲染使用指南
│   ├── SCHEDULER_USAGE.md        # 定时任务调度器使用指南
│   └── README.md                 # 文档索引
│
└── data/                   # 运行时数据（不提交）
    ├── bindings.json
    └── group_configs.json
```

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

## 速率限制

所有 VRChat API 请求受以下保护：

- 最小请求间隔 1.5 秒
- 遇到 429（限速）自动指数退避重试（2s → 4s → 8s，最多 3 次）
- 401 自动提示登录，403 提示权限不足
- 查询结果默认缓存 60 秒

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
