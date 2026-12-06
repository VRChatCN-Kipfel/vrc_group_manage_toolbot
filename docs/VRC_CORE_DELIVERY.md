# Core阶段交付与后续接口

## 范围和验收边界

Core基础、OneBot迁移、确认与最终发送生命周期已通过独立审查和队长离线验收。此交付冻结后续WS及命令分支使用的公共接口，不宣称真实VRChat/QQ部署、长期负载或远端额度已验收。真实请求及运行凭据访问为0，未启动Bot、Java、QQ或VRChat服务；Pydantic旧Config弃用警告仍存在，不是测试失败。

认证阶段提交为2864f712fcd37cf6041de5c5e6d62abbc34b6946；此前认证文档是该阶段记录。本阶段保留AuthSession候选fresh OBLP、CAS和私有Cookie存储，仅增加同租约发送及非敏感状态通知。社区规格固定d035dcbf38058efd149e8cabe1942aba41808737，社区维护而非官方支持，离线mock不是实时服务事实。

实现：[Core](<../services/vrc_core.py>)、[OneBot适配](<../services/vrc_adapter.py>)、[最终发送](<../services/message_utils.py>)、[认证租约](<../utils/VRC/auth_session.py>)。配置及使用见 [配置指南](<../CONFIG_GUIDE.md>) 和 [README](<../README.md>)。

## 请求到发送

1. 适配器从真实bot/event建立SourceRef，固定operation/action及canonical目标，JSON规范化并冻结参数。用户文本、WS帧不能构造身份或自报method/path/headers/auth。
2. submit立即返回是否受理；受理不等于执行成功。单worker FIFO，等待及退避计入pending名额；满载拒绝，不为每请求建立无限等待队列。
3. 每次尝试先检查取消/期限和等待，再恢复会话、获取固定generation的租约；fresh OBLP授权之后同步复查取消、期限、确认和当前generation，再同租约单次发送。
4. Core解析登记的HTTP/schema，释放租约后形成真实执行证据。wait交付再次fresh授权，受控超时/容量；撤权或关闭时data=None/withheld，但不改写已执行结果。
5. handler最终send/finish及长消息每段经ProtectedMatcher，再次同来源/action/canonical授权。DeliveryLifecycle追踪授权和transport，timeout或stop不得泄露旧payload。

默认目标映射不当隔离名单；入队不重选目标，不增加本地SUPERUSER或伪system旁路。绑定/配置操作没有现有VRChat远端调用的文件未为凑迁移而修改。

## 有界预算与读写策略

| 本地参数 | 默认 |
|---|---|
| 总pending / 同来源 | 32 / 4（含在途及退避） |
| 参数bytes | 16384 |
| 结果bytes / 顶层items | 262144 / 1000 |
| 内存回执条数 / TTL | 128 / 300秒 |
| 安全事件邮箱 | 128 |
| 单尝试 / 请求最长deadline | 30秒 / 120秒 |
| 最小业务发送间隔 | 1.5秒 |
| READ最多尝试 / fallback cap | 3 / 30秒 |
| 最终发送pending / 授权与transport各自timeout | 128 / 10秒 |

这些是内部Limits/DeliveryLifecycle本地预算，不是新环境变量、服务器额度或硬实时保证。非法/非有限/零预算拒绝。Core结果交付任务也受receipt_entries数量与attempt_timeout限制。有效Retry-After数字或HTTP日期不提前截断；超过请求期限不继续等待或发送。

READ只有固定登记GET可按临时状态/网络异常有限重试，每次重新授权并保持同generation。WRITE默认一次；发送后的超时、断连或不明确响应是outcome_unknown，不重放、不称未执行。NotSentError只供能证明零业务字节发送的内部sender使用；即便启用安全重试也有有限尝试。取消未发送请求可回收名额；发送后取消只记录cancel_requested，不是远端回滚。

## 回执与消息

CoreResult含request_id、status、operation_key、canonical_target、data、safe_error_code、retry_after、attempt_count、session_generation、execution_evidence、cancel_requested、delivery_status。执行证据为not_sent、rejected、confirmed、unknown；delivery_status为pending、allowed、withheld。succeeded不等于已经公开结果，withheld也不等于远端未执行。

inspect(request_id,source)仅同原bot/actor/来源可查队列状态或安全元数据，无data、请求参数、Cookie或token。回执只内存保存，128条/300秒TTL，不是磁盘持久化、不跨重启恢复。repr不含业务数据；日志/提示不能放原始响应、认证材料或异常详情。

ProtectedMatcher使用DeliveryLifecycle，closed/满载在创建任务之前拒绝；授权超时返回安全withheld，transport超时安全停止。close标记停止后取消并await全部登记授权/发送任务，关闭后payload及withheld均不发送。调用方仍应按framework正常结束语义使用handler，不把False当发送成功。

## OneBot兼容影响

现有group_admin、group_manager、user_bind远端业务调用走call_vrc；原ApiGuard缺可信_context拒绝，缓存/双重重试禁用。call_vrc绑定方法仅作受控标签，绝不执行任意callable。操作与OBLP action来自固定注册表，未知操作拒绝。

- kick/ban原pre在首次目标提示前prepare_confirmation绑定source、operation、canonical、不可变参数摘要和原monotonic deadline；got传原InteractionProof，缺失、过期、来源或参数变更零发送，不在yes之后重新签发新证明。
- 申请接受/拒绝参数为decision，固定transport生成JSON action，不能自报授权action。
- 邀请使用/groups/{g}/invites，审计使用/auditLogs分页对象并转换旧列表，实例请求不添加无规格依据n/offset。旧列表展示并不承诺完整性，完整分页另阶段。
- 旧grole整表roleIds PUT停用，角色增删另阶段；旧按ID删除公告停用，不悄悄改为删除当前公告。旧创建公告实际替换当前公告，handler已提示此影响，保留现有确认策略。
- vrcCheck保留网络/协议/限速或withheld分类，不把任意失败说成认证过期；认证候选仍单独管理，最终成功含用户信息的提示也需fresh授权。

停机顺序为close_vrc_core先close_deliveries（Core尚未创建也执行），再Core.close，bot finally关闭HTTP。Core取消待发项，给在途工作grace_timeout默认5秒，之后取消并等待；未知写返回ShutdownReport.unknown_request_ids。HTTP等旧租约退役，不提前关闭在途client。本地关闭不调用远端logout。

## 冻结公共接口与文件隔离

| 接口 | 后续分支约束 |
|---|---|
| source(bot,event) → SourceRef | 只由真实适配层建立，不接受用户/WS身份字段 |
| register_operation(OperationSpec) / freeze_registry() | 内部固定action、kind、路径/schema，重复/冻结后拒绝；新增业务节点另审批 |
| submit(CoreRequest) → Submission / execute(request) → CoreResult | 单canonical目标，规范参数快照、monotonic deadline、可选proof/expected_generation；禁止自由endpoint |
| ResultHandle.wait() | 并发wait共用在途交付任务；超时/close/容量withheld，不覆盖执行事实 |
| cancel(request_id,source) / inspect(request_id,source) | 原来源身份匹配，inspect仅安全元数据 |
| inspect_session() → SessionSnapshot | generation、state、revision；无jar/token |
| wait_session_changed(snapshot) | 新WS必须传完整已观察SessionSnapshot含revision；参数名仍为after_generation，整数仅旧兼容，不能表达已观察同代状态版本 |
| lease() | 固定HTTP会话租约；业务只能经Core，不因此公开自由发送权限 |
| open_ws_handshake(generation) → HandshakeToken | 有界单次GET /auth，不进业务队列，无伪system授权；HTTP租约取得并在返回前释放 |
| publish_ws_event(SafeEvent) / next_ws_event() | allowlist安全元数据、generation复查，满邮箱丢弃计gap，close返回None；不按事件授权写操作 |
| close(grace_timeout=5) → ShutdownReport | 本地幂等停止及收齐，含unknown_request_ids、安全关闭错误 |

HandshakeToken仅局部token与generation且repr脱敏。HandshakeError字段为error_code、generation、http_status、retry_after，401/403→auth_blocked，429→rate_limited保留等待，网络→network_error，schema/其他HTTP→protocol_error，换代→session_changed，并发→busy。后续WS将握手5xx按暂态故障处理，不能误当auth_blocked或HTTP过期；不读取异常文本、Cookie、内部active或复用旧generation token。

后续WS消费者使用上述Core公开端口和完整revision快照，独立supervisor/socket生命周期另阶段实现。命令分支只通过受控operation登记/适配及真实来源使用Core，不绕入AuthSession内部。共享Core、AuthSession、VRCClient、adapter、message_utils和bot由集成阶段协调；WS与目标解析分别在各自新模块/测试工作，不并行修改共享文件，接口缺失先报告，不私自读内部状态补洞。短码/角色/分页尚未交付，各阶段独立审查、队长验收和签名提交。

## 离线证据与修复链

| 证据 | 发现→修复 | 路径 |
|---|---|---|
| t10/37实际适配 | 申请action冲突→decision固定JSON；vrcCheck误分类→安全error | adapter、group_manager、集中授权测试 |
| 公共Core复审t41 | 类型化握手、同代状态revision等待、交付timeout/stop、读错误字段透传 | Core、AuthSession、Core矩阵 |
| 迁移接线复审t43 | 原pre/got证明、最终/逐段fresh发送、授权及transport任务有限并收齐 | adapter、ProtectedMatcher、三个handler及集中矩阵 |

独立Core复审45项通过2.358秒；迁移最终复审45项通过19.858秒；队长验收45项通过13.963秒，均exit0及diff检查通过。此前42项/早轮验证不是最终字节验收。实际MockTransport/SessionPort、D:/.cache虚构材料仅证明列出的协议/竞态/停机场景，不能证明真实VRChat Cookie/QQ发送、服务端限额、全平台或长期稳定性。

最终集成命令：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p 'test_*.py' -v
git diff --check
```

最终集成完整45项通过（2.508秒，退出码0），git diff --check退出码0。审查字节：Core SHA256 5650D5DFA198AB593A571BA45A44EC26BD5D276EE505E2490CD439C02E2A7AE4；AuthSession 42FFCB9633CE320F260DE4E46EA0265C0508D52D85619949BCDAB028037F2124；adapter FBA6363DB6C70E4D3070161DD03C33A2303E3701EF7529696AB8D5FB74355332；message_utils 5D6ECFA06649C71D7B8A97D5719271E8B26199CCCB9B902EB730B4DC7DE80BFE；test_authorization F7BD7FEFB945698E9C072FC5F2D730CDC36B4D4D730F8EEB83E11CFCB0D87A0A。
