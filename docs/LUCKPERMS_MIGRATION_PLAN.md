# LuckPerms 接入实施契约

## 范围与边界

本轮由用户授权自主推进。目标是替换旧数字等级和全局临时角色体系，不重写 LuckPerms 计算器。仅离线实现与测试，不安装或启动真实服务，不连接 QQ/VRChat，不读写真实凭据与运行用户数据，每轮可验证阶段独立普通签名提交，不推送或部署。既有审查报告和 IDE 修改保持原样。

依据为用户提供仓库的 0.2.3 源码及 Wiki；只读副本位于独立缓存。已确认公开接口 register_node、require、check_permission_result、register_context_provider、ContextSet；官方后端负责继承、上下文及期限计算。SUPERUSERS 引导仅赋予 luckperms.* 管理能力，不自动赋予业务 vrc.* 节点。

## 授权契约

1. 一个动作注册表定义命令到业务节点、允许的事件类型、是否需要明确的 VRC 目标以及功能开关分类。未注册动作拒绝。
2. 业务授权只接受本次 LuckPerms 检查结果，不按 QQ 角色数字放行，不增加原生 OR 兜底。
3. 系统认证使用独立节点，限私聊仅为保护凭据；身份授权完全交给 OBLP，不再重复要求本地 SUPERUSERS。
4. 群管理目标先从显式参数解析，省略时使用当前 QQ 群默认映射。二次确认和每次执行按固定目标重新授权，允许明确跨群，不再要求目标等于默认映射。
5. 用户绑定是业务事实，不是角色。可信上下文提供者提供 vrc_account_bound、本次已解析的 vrc_group_id，以及映射管理的 target_qq_group_id；目标选择不是身份声明，不允许覆盖平台来源和角色。
6. 旧 permission 整数只作为迁移提示，不继续用于决策，不自动翻译或导入真实授权。旧开关与绑定数据可兼容读取，但错误读取必须阻止相应业务，不能清空后回退开放策略。
7. 黑白名单由使用者运行时定义。实现明确的“业务允许 AND 不受限制”接入方式时，限制节点是正向限制标记，不把单节点 false 当全局绝对拒绝；限制检查故障拒绝。需要文档说明其与通配授权的交互，不能混用旧本地名单计算。
8. 临时节点、继承与权限管理统一交给 /lp；旧 #bot 数字权限、全局临权和本地黑名单写入入口停止使用，给出明确迁移提示而非静默改变含义。#bot 保留业务配置管理，须自身节点授权。
9. 通知不是用户主动命令。修复 matcher 注册并明确自动欢迎的业务策略；不能直接把无 sender 的 Notice 交给默认消息身份解析器。当前自动欢迎仅执行已有管理员通过节点授权保存的欢迎配置，并检查全局/群开关；不把新成员看成主动调用者，也不伪造消息角色。新成员名单过滤是否应适用于自动欢迎仍是待确认产品策略，不自动接入消息授权解析器。注册方式以隔离检查验证。
10. Cookie 验证不得先改共享会话：独立候选客户端成功后切换，失败保留原状态，候选资源必须关闭；凭据不能在群消息或日志回显。

## 节点组织建议

- vrc.auth.login、vrc.auth.verify、vrc.auth.inspect
- vrc.instances.read、vrc.users.locate、vrc.users.binding.read
- vrc.binding.create、vrc.binding.confirm、vrc.binding.remove、vrc.binding.force
- vrc.group.members.read、vrc.group.invite、vrc.group.kick、vrc.group.ban、vrc.group.unban
- vrc.group.roles.assign、vrc.group.requests.read、vrc.group.requests.accept、vrc.group.requests.reject
- vrc.group.announcements.create、vrc.group.announcements.delete、vrc.group.audit.read
- vrc.group.binding.read、vrc.group.binding.manage
- vrc.welcome.read、vrc.welcome.manage、vrc.config.manage

节点名由动作注册表固定，不通过群配置任意替换。运行时在官方后端授予节点并限定 group_id 或 vrc_group_id；全局允许项会扩大作用域，迁移说明必须提醒。

## 测试与验收

- 离线替代 LuckPerms 查询与 OneBot 发送边界，不导入真实服务入口或初始化实际后端。
- 权限矩阵覆盖 true/false/undefined/fault、黑名单限制标记、群/私聊、角色与绑定独立、未知动作、群范围、命令开关、总开关、目标变更及等待期间撤权。
- 验证每个敏感 handler 和确认阶段调用授权适配；注册错误不再通过业务插件加载盲区隐藏。
- 认证故障不改变旧会话，成功才切换；测试不使用真实 Cookie。
- 文档说明手工授予业务节点、旧数据不自动迁移、首次上线默认拒绝、服务故障提示、管理员恢复及回滚边界。
- 不声称真实后端、部署或线上业务验证通过。

## 执行顺序

先完成动作与授权适配的离线测试，再迁移业务处理器，接着替换管理入口和通知逻辑，最后审查迁移兼容与凭据边界并整理说明。按用户追加要求，每轮完成可验证阶段后独立普通签名提交，不改写历史，不混入既有审查报告和 IDE 修改。
