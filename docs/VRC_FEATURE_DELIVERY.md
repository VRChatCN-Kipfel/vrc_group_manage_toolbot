# WS与目标解析分支交付

## 分步提交与边界

本文件按两个普通签名提交逐步更新。第一步WS提交a5b795718b3b9db1db1d095c1b2be55284ca5b0b已验证Good signature，仅WS模块、WS测试、bot接线、startup测试及对应四份文档。第二步仅目标解析及其纯授权/登记/handler/测试和对应文档，不混入WS或未审查角色模块。基线Core提交db3ac430731a1ab0213fe3748b352fdd4f757437。真实网络/运行凭据访问为0，未启动真实Bot、Java、QQ或VRChat；未push/amend/rebase。

社区规格为d035dcbf38058efd149e8cabe1942aba41808737，非官方；WS帧经验来自本地VRCX证据，不当作可靠、完整或实时服务保证。Pydantic弃用警告仍存在，非测试失败。

## WS行为与公共端口

实现：[WS监听](<../utils/VRC/vrc_ws.py>)、[集中WS矩阵](<../tests/test_vrc_ws.py>)、[bot接线](<../bot.py>)、[启动回归](<../tests/test_startup.py>)。Core接口见 [Core交付](<VRC_CORE_DELIVERY.md>)。

start幂等启动独立supervisor，不等待网络、不进业务队列、不发业务通知。inspect_session及wait_session_changed传完整generation/state/revision快照；Core.open_ws_handshake取该已提交generation局部token。只使用固定wss://pipeline.vrchat.cloud/及URL编码token，禁redirect/proxy/wire日志，不读取config Cookie，不复用旧token或按事件授权写操作。

| 情况 | 本地行为 |
|---|---|
| 无认证会话 | 完整snapshot等待，同代revision变化可重新观察，不忙循环 |
| 401/403 | auth_blocked绑定generation，revision/认证状态变化不会同代重试 |
| 429有效Retry-After | 不提前截断；预算内generation绑定monotonic not-before，revision不清期限；超预算rate_paused等换代/stop |
| 5xx/网络 | 暂态退避，不推定HTTP认证失效或触发Basic |
| 换代 | 取消旧握手/连接/帧，派发前复查snapshot |
| 关闭未释放socket | 安全本地abort；仍失败则pending所有权保留、SocketCleanupError受控传播，后续close可幂等重试 |

预算：握手10秒、关闭5秒、ping30秒/pong10秒、fallback full-jitter1–60秒（非零地板防忙循环）、稳定60秒重置、帧262144bytes、输入128、Core输出邮箱128，均本地参数而非远端额度。_closing_tasks独立盾化关闭、pending socket持有失败资源，stop接管并收齐，不因历史已恢复错误误抛。bot先WS、再Core/最终发送、最后HTTP，finally保证WS异常后仍清理后层。

SafeEvent只allowlist type/generation和标识元数据，content最多解析一层；未知、格式错误、超预算或满邮箱丢弃计数，不能说无损投递。101和ping/pong不是HTTP Cookie续期、CurrentUser提交或业务授权。没有subscription/hello/游标重放假协议。

## 目标解析与纯授权接口

实现：[目标解析](<../services/group_target.py>)、[固定Core登记](<../services/vrc_adapter.py>)、[业务节点](<../services/authorization.py>)、[纯授权生命周期](<../services/message_utils.py>)；集中证据：[目标矩阵](<../tests/test_group_features.py>)及[适配矩阵](<../tests/test_authorization.py>)。

parse_target只本地解析grp_、3–6位字母数字短码/四位discriminator和两种精确HTTPS链接；拒绝其他host、用户信息、端口、query/fragment/编码路径。不抓用户URL。split_target分开目标和业务参数；resolve_group_target从显式或默认映射得到canonical，短码只经固定Core search_groups_strict GET /groups/strictsearch。每行id/shortCode/discriminator复核，分页最多3×100；多候选、重复页、未命中或预算不足不猜第一项。GroupTargetResolver缓存128条/300秒仅事实；公开入口每次冷/热lookup授权，最终业务action/canonical另检查。

authorize_bounded(bot,event,action,**context)是显式纯授权端口，沿真实OBLP函数、不构造matcher。和发送共享DeliveryLifecycle的128容量/10秒预算，登记整个授权等待；stop取消await，清理await后再次检查closed，不发布旧allow。lookup/selector/instances/绑定初次和GET后提交前均接入；closed/capacity/timeout/unavailable/permission_denied不返回缓存或继续保存。不冒称全部非目标authorize也已统一。

bindgroup支持目标和显式QQ；固定真实来源QQ/目标QQ、GET确认群、提交前fresh授权及旧映射复查，不改业务存储引擎。grp_直接canonical也不因此获得业务权限。当时角色和分页尚未交付，未审查group_roles未进入WS/目标两个提交；最终角色/分页状态见下方分步记录，旧整表角色路径仍不启用。

**lookup公开部署策略未应用：** OBLP注册default=True不支持，节点只default=False声明。运营者确认后可在真实LuckPerms执行 `/lp group default permission set vrc.group.lookup true`，这是部署示例而非本轮执行。只授予查找，不授予管理，仍先检查blocked；可用上下文收窄。无lookup节点的短码查找拒绝，本地不旁路。

目标独立复审t49通过，哈希group_target=F8111DED69B63B31BEFD8D661835B0711F5B98358F43E694B89C1438C8D07C10，message_utils=4694AD81BC5BBACF8CB24F0217B1D9D2F1D47F8FE414240FB7C6DDE1E136EE27，test_group_features=3E33F2C0F1A0F45313834812C142C14088F298182150AC661AB65FB4ECD48795，test_authorization=01E6716B9F4275DBE3F244B743890B930B2400F51125B3383ADB7ED6439020A7。当前工作树哈希已核对，未代实现或扩权限。两个分支使用既定公共Core接口，共享源文件修改归属目标提交，WS四路径单独提交；后续接口修改先由队长协调。

## 最终单角色交付

实现：[角色服务](<../services/group_roles.py>)、[角色插件](<../plugins/group_roles.py>)、[角色测试](<../tests/test_group_roles.py>)。list/show精确ID或名称，歧义拒绝。4固定Core specs在freeze前登记并校验sender spec身份，PUT/DELETE只单角色路径、严格200 roleID数组，保留无关角色；原业务节点不扩大。

RoleService从实际CoreResult.session_generation取得数据来源，后续member/apply/写后观察均固定expected_generation，inspect仅失效旧数据，不洗代。预览绑定原source/operation/canonical/user/role/参数摘要/30秒deadline/token；确认成员漂移、来源/参数变更或generation换代拒绝。ProtectedMatcher最终发送再次fresh授权，revoked/timeout/closed不公开数据。未知write只安全读回观察，不重放/回滚；读回符合目标也不改unknown为成功。set明确不提供，没有CAS、原子整表/批量事务；外部并发仍可能改变最终角色。

角色t60稳定审查与分页t59均pass，t61只读绑定最终73测试3.833秒exit0/diff0，7路径前后无变化。此证据替代旧t22不稳定版本，不重复修复。角色提交前完整工作树73项测试4.149秒通过，测试/diff退出0；仅角色暂存快照在D:/.cache隔离导出后70项5.215秒通过，证明不依赖未提交分页文件。角色提交仅3独立源码测试、共享adapter角色登记/sender增量及四文档；分页参数/n预算校验留后续独立提交，工作树实现未改动。

全部阶段依据：认证t33/t9、Core t41/t43/t27、WS t53和目标t49/t28、最终角色t60与分页t59加稳定验证t61，均需队长阶段验收后独立提交。已提交链：认证2864f712fcd37cf6041de5c5e6d62abbc34b6946 → Core db3ac430731a1ab0213fe3748b352fdd4f757437 → WS a5b795718b3b9db1db1d095c1b2be55284ca5b0b → 目标4fe493bb3308a1a953293a8a778008a487ae582d；均普通签名，不改历史/推送。最终两个提交哈希在任务交付回执提供，避免自引用修改。

真实VRChat/QQ/HTTP/WS部署、ping/pong实帧、长期负载及真实角色/分页操作未授权验收。lookup公开策略未应用；可赋角色白名单/操作者远端能力及欢迎限制策略未决定，不用本地超管/显示名猜测替代。旧按ID删除公告仍停用，公告替换语义保留；Pydantic弃用未处理。缓存/回执不是权限或磁盘持久化，分页不能当全群一致快照。

## 最终分页与成果状态

角色独立签名提交58621b4be7bcc6db296c5d9d7a433c6a8af8b908，parent目标4fe493bb3308a1a953293a8a778008a487ae582d；8文件仅角色3路径、adapter角色hunk及四文档，Good signature。共享adapter分页transport/参数/n超量校验在第二提交，不混入角色；隔离暂存完整70测试通过，未改工作树源码来伪造通过。

成员/申请用已查证n/offset及roleId/sort/blocked远端参数，contains仅当前页本地筛选；page_footer远端行不含contains，下一页命令保留canonical和全部选项。成员排除API调用者，满页仅可能下一页，不报全群总数；稳定ID去重partial，响应大于可信请求n拒绝/不显示超量、不判尾。实例单次响应本地10条分页，不发送远端n/offset；抓取/显示数量与当前页范围明确，无完整快照承诺。Core三态/ProtectedMatcher及角色spec身份保持，分页n检查显式短路角色路径。

分页提交前最终完整73项测试4.537秒通过，测试/diff退出0。分页独立审查t59、角色稳定审查t60、最终绑定t61和队长t29准许离线交付，不是部署批准。认证协议/会话、Core队列/回执、独立WS、目标短码链接、单角色list/show/add/remove和上述分页均已形成分别签名的离线成果；set未提供、ID删公告停用、公开lookup未应用、角色白名单/欢迎限制策略未决定、真实服务及长稳未验收仍需另授权。分页提交hash由最终任务回执提供，其parent为角色提交。

## 离线证据

| 证据 | 发现→修复 | 范围 |
|---|---|---|
| t15/t45探针 | Retry-After截断/同代revision绕等待→完整not-before或安全暂停 | WS与集中矩阵 |
| t53复审 | 401/403同代忙重试、socket close所有权/错误传播→generation暂停及盾化清理 | WS、startup真实模块隔离测试 |
| connector patch及clock | proxy/logger、open/close/ping/size/queue配置，退避[0,1,0]重置 | 无真实socket |

WS独立最终61测试3.847秒通过，队长61测试3.470秒通过，退出均0/diff0。全量命令也运行并行目标测试，这仅是兼容性观察，不证明真实部署，不混入该提交。真实ping/pong帧、VRChat/QQ网络及服务事件验收未执行，不能声称实际服务可用。

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p 'test_*.py' -v
git diff --check
```

目标提交前最终完整61项测试通过3.428秒，退出0，diff检查0；仅第二轮命令屏蔽已记录的DeprecationWarning以减少输出，不屏蔽错误或失败。WS提交前完整集成61项测试通过3.385秒，退出0；git diff --check退出0（实际使用相同discover范围的-q减少输出）。WS审查SHA256=45CF13AF736ECD2EAF54E90FD0628045CBB1524FA0ADEDDD66F9D3E5BD790119；test_ws=DD1BF42C249ABDECDB91884366BA9D07DA99605ED12E6AC6AD2B83565CBC1DAF；bot=5FBFDA688C7D2F90982D9615A057B1ADA58EF62499A91E771121971908CACB71；startup=E884BF92A228C89F0BD38A460CF6A93567BBEBC650F810362FA747570CCB2427。
