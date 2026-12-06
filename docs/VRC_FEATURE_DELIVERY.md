# WS与目标解析分支交付

## 分步提交与边界

本文件按两个普通签名提交逐步更新。第一步仅WS模块、WS测试、bot接线、startup测试及对应四份文档；目标解析仍是已审查工作树，不混入WS提交。基线Core提交db3ac430731a1ab0213fe3748b352fdd4f757437。真实网络/运行凭据访问为0，未启动真实Bot、Java、QQ或VRChat；未push/amend/rebase。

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

WS提交前完整集成61项测试通过3.385秒，退出0；git diff --check退出0（实际使用相同discover范围的-q减少输出）。WS审查SHA256=45CF13AF736ECD2EAF54E90FD0628045CBB1524FA0ADEDDD66F9D3E5BD790119；test_ws=DD1BF42C249ABDECDB91884366BA9D07DA99605ED12E6AC6AD2B83565CBC1DAF；bot=5FBFDA688C7D2F90982D9615A057B1ADA58EF62499A91E771121971908CACB71；startup=E884BF92A228C89F0BD38A460CF6A93567BBEBC650F810362FA747570CCB2427。
