# 所有者直发的本机执行器

`collab.owner_runner` 负责一次受限执行。只有本机所有者服务完成身份校验、授权、预算核对和请求去重后才能调用。SSH 接入端、普通 Agent 的 CLI、MCP 与公开 HTTP 接口都没有新增执行入口。执行器不接收自报身份、命令、环境变量、模型覆盖、主机文件路径或指定工作目录。

## 选择目标

`targets(root, project)` 返回当前项目的 `agent`、`action`、`model`、`policy`、`modes` 和 `busy`。`project` 使用执行设备的本地项目 ID。跨设备消息使用配对 UID，服务先核对设备和 UID，再换成该设备绑定的本地项目。跨设备只发布经授权的非空 `*.project` 动作，传输接口见[已配对设备的用户直发](peer-direct.zh-CN.md)。

| 设备 | 执行者 | 所需注册成员 | 动作 | 模型来源 |
| --- | --- | --- | --- | --- |
| Mac | `codex` | `codex` | `codex.project` | CLI 默认 |
| Mac | `agy` | `agy` | `agy.project` | `peer_mac.MODELS` 中的固定模型 |
| Mac | `cursor-grok` | `cursor-cli` | `cursor-grok.project` | `peer_mac.MODELS` 中的固定模型 |
| Mac | `cursor-claude` | `cursor-cli` | `cursor-claude.project` | `peer_mac.MODELS` 中的固定模型 |
| Linux | `cursor-cli` | `cursor-cli` | `cursor.project` | CLI 默认 |

- 沿用 1.0 中两个 Mac Cursor 执行者共用一个注册账号、各有独立模型和动作权限的规则。如果执行者别名也单独登记，别名还必须启用并加入项目。不会按昵称或相近模型替换目标。
- 单独收留言和追加说明需要执行者有自己已登记的消息身份。仅有共享账号时，模型别名只能接提问和新任务，模型不可用时不列出。不会把发给别名的留言交给共享账号或自动改为执行。
- 只列出已启用并属于该项目的成员。不存在、已归档或身份有歧义的项目没有可用目标。缺少受限 CLI 的成员、通用 API 或其他自定义执行器保留 `note` 和 `append`。场景项目仍只允许非执行消息。未映射到平台动作的成员返回空 `action`。
- 可执行的目标增加 `question` 和 `task`。发现阶段检查本机安装条件，不启动模型或查询登录、额度。实际运行时仍可能因登录失效或隔离运行环境不可用而失败。纯文字任务不依赖测试解释器。多文件任务必须另过原有隔离测试环境检查。
- `policy` 是本地项目、注册账号、唤醒模式、执行者、动作、模型选择和可用消息方式的稳定摘要。`busy` 变化不会使授权自动失效。服务应在确认时绑定策略、正文、附件、设备、项目和轮次，在调用前核对最新值。显示「CLI 默认」时不宣称已知服务商最终分配的模型。
- 未配对的本机也可运行。Linux 已有的本机 Cursor 停用设置继续生效。跨设备发起时，服务还需核对当前配对、操作方向和权限，发现能力本身不授予任何执行权。

## 一次执行

`run(root, project, agent, action, mode, body, bundle, cancelled)` 只接受精确执行者和动作。`cancelled` 是本机服务提供的无参函数，取消、过期或撤权时应及时返回真。调用者应先持久记录本轮正在发起，避免进程重启后重复消费。执行器在取得互斥锁、即将启动 CLI、运行过程中和交付前复核当前成员与策略。

| 输入 | 执行范围 | 返回内容 |
| --- | --- | --- |
| `question`，`bundle=None` | 只用批准的正文回答，不使用工具 | `answer` 为最终文本，`changes=None`，`results=[]` |
| `task`，`bundle=None` | 只生成文本，不创建业务文件 | 同上 |
| `task`，`bundle` 为 `peer_project.build` 生成的规范字节串 | `body` 必须与 `prompt` 完全一致。只允许清单内增删改，测试文件始终只读 | `answer` 为摘要，`changes` 是相对路径到完整文本的映射，删除值为 `null`，`results` 保留逐项测试状态和计数 |

留言和追加说明不能启动此执行器。无文件输入按固定 JSON 提示模板传给受限适配器。多文件输入经 `peer_worker.project_answer` 处理。两种方式复用 1.0 的空只读工作目录、固定参数、临时环境和既有标准输入协议。AGY 只接收一个 `user` 事件。模型调用可能联网并消耗 CLI 账户额度。不会自动切换 API、模型或其他执行器。

仅解析最终应答。检测到工具调用事件、输出不完整、疑似凭据或主机路径会拦截交付。结果按紧凑 UTF-8 JSON 计算，整体不超过 320 KiB，超限时拒绝整份结果。`peer_checks.run` 对每个测试入口重建独立只读副本，复核内容完整性，不返回原始测试日志。失败、跳过、空测试、超时、超限和测试异常保留在报告中，供验收端核对。

执行器不会写入原项目或 WT、生成旧版 `peer work` 副本、保存归档、发回执或判定验收。调用者负责独立复验和持久保存。工作区私有目录 `.collab_peers` 中的 `execution.lock` 仅用于互斥，不含业务正文。没有配对时不会创建队列数据库。原守护进程的 `executor.lock` 仍只表示服务存活。旧工单在认领前先获取同一执行锁，若所有者任务正在执行则留在队列中。

## 返回异常

| 异常 | 对应状态 |
| --- | --- |
| `Reject(ValueError)` | 入参、成员、能力、敏感信息、隔离环境或互斥检查不通过，本次未启动调用 |
| `Cancelled(RuntimeError)` | 已观察到取消。已启动的模型可能消耗额度 |
| `Uncertain(RuntimeError)` | 已进入模型适配器，不能保证未发生费用。`kind=timeout` 表示模型超时，`kind=blocked` 表示内容被拦截，`kind=unknown` 包含执行中断、协议异常或授权状态变化 |

错误消息使用固定文本，不包含原始异常、路径、提示词、模型事件或 stderr。执行器没有自动重试逻辑。已进入适配器后出现异常时应保留本轮状态并核实结果，不能把相同请求自动再发一次。测试超时由 `results` 记录，和模型调用超时分开处理。

## 本地回归

`PYTHONPATH=src python3 -B -m unittest collab.test_owner_runner` 在临时根验证四种消息方式和五个目标。合成 CLI 子进程实际接收标准输入、输出各家的模拟事件。测试运行器使用真实的副本构建和完整性检查，测试入口进程由固定的本地假程序代替。没有读取真实凭据、使用模型、调用网络或触碰生产项目。

| 验收项 | 代表用例，位于 `test_owner_runner.Restricted` |
| --- | --- |
| 发现、启用、项目成员和方向授权 | `test_discovery_is_read_only_and_binds_platform_model_and_policy`、`test_catalog_uses_exact_existing_direct_contract_and_scoped_grants`、`test_disabled_archived_scene_removed_and_alias_membership_are_enforced` |
| 本机无配对、五种受限适配、零工具输出检查 | `test_local_unpaired_all_five_fixed_adapters_use_only_protocol_input`、`test_tool_events_suppressed_for_all_cli_families` |
| 多文件与失败证据 | `test_project_runner_rebuilds_separate_readonly_copies_and_keeps_failures`、`test_timeouts_empty_and_limits_do_not_turn_into_passing_tests` |
| 取消、时限、异常不重发和旧执行器互斥 | `test_cancelled_before_start_during_model_and_during_checks`、`test_timeout_and_other_failures_are_distinct_and_never_retry`、`test_owner_and_peer_share_one_slot_independent_of_daemon_liveness` |

在 `a907790` 的独立开发工作树上，Python 3.9.6 与 3.12.14 各通过 20 项执行器用例。另各运行 212 项跨设备用例，207 项通过，5 项按既有开关跳过。把 Linux 模型可用性临时改为一律可用后，停用用例失败。临时关闭工具事件检查后，五个执行者的对应子用例均失败。两次修改仅存在于测试进程。真实模型、两台电脑互测、系统身份验证、桌面操作和用户验收不在此组证据范围。
