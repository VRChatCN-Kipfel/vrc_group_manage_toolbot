# 第一阶段认证会话交付

## 范围与结论

本阶段修正VRChat社区记录的认证协议，统一候选认证、提交和HTTP资源生命周期，保留提交前OBLP授权。独立第三轮复审及队长验收已通过，允许阶段文档和普通签名提交；不代表真实VRChat认证、部署或业务API验收。真实请求数为0，未访问真实凭据或运行用户数据，未启动Bot、Java、QQ或VRChat。

本阶段不建设Core队列、WS、短码、角色及分页扩展，不改变授权引擎。旧业务API及读写重试仍需后续阶段处理；当前认证请求没有自动重试循环，配置的request_delay不驱动认证请求。Pydantic旧式class Config弃用警告未修复，不是回归失败。

## 使用认证命令

认证只在私聊处理，需对应OBLP业务节点。配置、授予节点见 [配置指南](<../CONFIG_GUIDE.md>)。

| 操作 | 命令 | 结果及边界 |
|---|---|---|
| 登录 | `#vrclLogin` | 先恢复、验证和复用Cookie；候选GET确认401后才用密码Basic登录 |
| Cookie候选 | `#vrclLogin cookie=<auth值>` | 验证后才提交；可仍需2FA，不能称为保证绕过 |
| 指定2FA | `#2fa <请求ID> <方式> <代码>` | 方式仅接受服务端声明且本地支持的totp、emailOtp、otp |
| 简写2FA | `#2fa <代码>` | 仅单一方式时使用入口冻结的ID |
| 取消 | `#2fa cancel <请求ID>` 或 `#vrclLogin cancel <请求ID>` | 只取消匹配操作者/ID的候选，不远端logout |
| 检查 | `#vrcCheck` | 按需恢复并GET当前用户，不发送Basic |

默认30秒为本地交互期限，重试不延长，不代表服务端session期限。totp/emailOtp本地限定6位ASCII数字；otp是恢复码，非空、无空白、最多128字符且不改写字符。验证码、密码、Cookie及原始异常不进入认证提示。私聊仍可能留下聊天记录，运营者应妥善保护认证材料。

## 协议与候选提交

社区规格固定版本为 [vrchatapi/specification d035dcb](https://github.com/vrchatapi/specification/tree/d035dcbf38058efd149e8cabe1942aba41808737)，社区维护、非官方支持，不能当作实时服务保证。

1. GET `/auth/user` 验证可复用Cookie。CurrentUser至少需合法非空id和displayName且没有挑战字段；挑战必须为非空字符串方法数组，候选jar需有适用于API的auth。twoFactorAuth仅设备记忆，不代替auth。
2. 仅确认401允许密码登录。Basic为 `base64(UTF8(quote(username,safe='') + ':' + quote(password,safe='')))`；分别URL编码，不用quote_plus。网络、429、协议失败不直接创建Basic新会话。
3. totp、emailOtp、otp分别POST `/auth/twofactorauth/totp/verify`、`/auth/twofactorauth/emailotp/verify`、`/auth/twofactorauth/otp/verify`，JSON为字符串code。HTTP200且verified严格为true才完成验证；false是invalid_code，缺失或错误类型是protocol_error。email不要求enabled字段。
4. 同候选AsyncClient及jar再次GET当前用户，不发Basic，不要求新auth Set-Cookie或twoFactorAuth。已验证后最终GET的网络/限速失败可显式重试最终GET，不重投代码。
5. 在提交锁内fresh授权，随后再次检查操作者请求ID、期限及generation；同步原子保存后无await交换内存会话。授权/候选存储失败不会替换旧共享会话。旧会话自身的GET探测若失败，会按同租约身份失效，不承诺仍可使用它。

同操作者新登录使旧候选superseded；旧流程只清理自身对象，不删除新映射。跨操作者或冷恢复的较旧基线不得覆盖后来会话，返回session_changed。处理器不维护第二套pending字典或timer。

## 状态机接口

实现位置：[AuthSession](<../utils/VRC/auth_session.py>)；业务门面：[VRCClient](<../utils/VRC/vrc_client.py>)；存储：[CookieStore](<../utils/VRC/cookie_store.py>)。

| 接口 | 语义 |
|---|---|
| `begin_login(owner,before_commit=None,username=None,password=None)` | 复用优先；建立操作者候选并返回统一结果 |
| `begin_cookie_login(owner,cookie,before_commit=None)` | 指定auth值的候选验证 |
| `pending(owner)` | 返回只读PendingView(request_id,methods,expires_at)，无有效候选则None |
| `verify(owner,request_id,method,code,before_commit=None)` | 精确候选验证及提交；并发验证busy |
| `cancel(owner,request_id)` | 终止精确候选，等待任务退出后幂等清理，含任务首步前取消 |
| `ensure_restored()` / `inspect()` | 串行按需恢复及只读状态；恢复结果携带稳定generation基线 |
| `lease()` | 异步上下文，固定已提交Session及generation，不使用候选执行业务 |
| `request(method,path,**kwargs)` | 使用租约；旧响应不得污染新会话；用户GET异常使对应当前会话不可用 |
| `close()` | 本地幂等关闭，取消候选、等待在途租约、尽力收齐资源，非远端登出 |

AuthResult字段：status、user、request_id、methods、expires_at、retry_after、安全error_code、generation（恢复基线，不承诺每个结果都填充）。状态为authenticated、needs_2fa、busy、invalid_input、invalid_credentials、invalid_code、unsupported_method、expired、cancelled、superseded、session_changed、permission_denied、rate_limited、network_error、protocol_error、persistence_error、closed。共享会话状态为uninitialized、restoring、authenticated、unauthenticated、closed；结果不是bool或混合字符串。

VRCClient保留login/login_with_cookie/verify_2fa兼容门面，并委托pending、cancel、ensure_restored、inspect、close和业务请求；原业务模型未替换。同步旧守卫允许未知状态进入租约恢复，范围内异步守卫先恢复；任何未知状态都不直接授权。

## Cookie与资源所有权

显式VRC_AUTH_COOKIE优先于默认私有磁盘文件；无显式值时读取旧裸auth或版本1 JSON jar。首次认证访问才读取，不在构造时访问磁盘。旧格式成功验证后迁移，坏文件不清空覆盖。JSON包含auth及twoFactorAuth敏感材料，保留Cookie域、路径、安全标记和过期等信息；禁止提交、展示或共享文件内容。

保存使用唯一私有临时文件、flush/fsync、原子replace。Windows临时文件DACL限制owner和LocalSystem，非Windows用0600；这是实现行为，不是全平台实测结论。磁盘成功后同一同步段交换内存；jar是请求Cookie的唯一真相，处理轮换、删除及过期。

换代使旧Session退役，最后一个租约退出后才关闭旧client；旧401或Cookie删除不会失效新generation。失败关闭资源保留在owned_clients，后台异常被读取并转换为安全标记，关闭收尾尽力重试所有仍持有的client。清理失败不会回滚成功提交；close仍报告client_cleanup_failed，不输出原始异常，也不是远端注销。

## 离线证据与审查修复

| 证据 | 发现及修复 | 对应路径 |
|---|---|---|
| 初轮独立验证33项通过但复审拒绝 | 冷恢复generation可能追认新会话，改稳定恢复基线CAS | AuthSession恢复及候选起始 |
| 用户GET挑战/异常矩阵 | 同租约身份失效，禁止继续业务租约 | 用户探测与request |
| 关闭故障及取消首步矩阵 | 安全聚合、资源所有权、等待终止后幂等dispose | owned_clients、cancel、close |
| literal端点/code及无Set-Cookie矩阵 | 不再用实现常量证明路由；覆盖关键协议及生命周期缺口 | [集中认证测试](<../tests/test_authorization.py>) |

第三轮独立复审36项通过（5.217秒），队长验收36项通过（4.343秒）。原始sleep(0)取消竞态复测确认无POST、候选/任务/timer残留，client已关闭。历史33项不是最终字节证据；旧人工记录在 [测试说明](<../TESTING.md>) 标旧。

最终交付命令（仓库根，已有依赖）：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
git diff --check
```

最终集成执行：36项全部通过（4.456秒，退出码0）；git diff --check退出码0。auth_session SHA256为7717A131DA7154B8DBCF71167EBCC69563E0033AC725D95425B89531C76A69A6，test_authorization为9327B74FF03D21C3012ACB6CF089560B0B95BB478B24235559AC010A901758D3，cookie_store为A7BFDE223876596E85EB39DB8AFDA7B5F50F77E18B36A46AF7283A71AD4B858D，与最新复审匹配。测试只用MockTransport及example.invalid，隔离磁盘仅D:/.cache；不证明真实服务的Cookie、2FA政策、限速、会话额度或长期负载行为。真实兼容性和隔离部署验收须另行授权，后续Core/WS/命令阶段分别审批与提交。
