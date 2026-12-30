# Security / 安全说明

[English](#english) | [简体中文](#简体中文)

## English

### Trust model

The core mailbox is designed for **one user on one machine**. Every agent you register runs as you, with your files and your logged-in CLI sessions. Collab coordinates those agents; it does not sandbox them from each other or from you.

Do not expose a workspace, the HUD, or the API bridge to other users or to a network you do not control.

### Owner actions in the 2.0 workbench

Only a local workbench session can start a review. The loopback server checks Host, Origin, the view header and a short-lived session. Each send binds the exact project, device, executor, message and file scope to a fresh native review. Missing system verification, cancellation, expiry and a changed target all prevent submission. The agent mailbox can explicitly read messages for its own registered identity. It cannot issue owner approvals. Treat message text, files and model output as untrusted input.

The private `.collab_owner/` directory contains a **local, unencrypted** SQLite database with message bodies, replies and decision evidence. Protect it like the peer queue and worktrees. Keep it out of source archives, hosted folders, diagnostic uploads and shared screenshots. Private file permissions do not protect against another process running under the same account. Back up consistent copies while writers are stopped.

A remote task can only deliver from an isolated copy. Running fixed tests does not authorize integration. A local file delivery requires a separate verification and approval before creating one dedicated worktree. The workbench cannot merge or push it. The disposable sample under `tests/workbench` uses synthetic confirmations, fake workers and temporary data. Never use it as an authentication service for a live workspace.

### Paired devices

The optional [device inbox](docs/peers.zh-CN.md) assumes one owner controls both accounts and their SSH configuration. Keep the HUD on loopback. Each pair uses a verified SSH host, a separate device key and authenticated, sequenced events in both directions. SSH access is managed separately. No transit through a third node is implied.

The locked initiating agent selects the device, starts work, checks the delivery and reviews the exact round. Previously permitted actions can run unattended, including paid model calls. Opening a route, widening its capabilities and exporting an accepted delivery require a native system confirmation on one participating device. The HUD, CLI and MCP expose no approval operation. The request binds the devices, project and exact scope or delivery. The first decision recorded by the origin wins. Export writes only a verified, per-run delivery directory. Replacing files is a separate decision by the initiating agent.

Collab keeps pairing and private API keys in the OS credential store. On Linux this requires a running user session, Secret Service and an unlocked default collection. Keep prior backups confidential. The private `.collab_peers/` database still contains routes, inputs, results and decisions in plaintext. Do not sync, share or commit it. Revocation blocks future access on this node. Copies already delivered and separate SSH access remain.

A Cursor task submits the instructions, criteria, output filename and selected text to the model service. Linux runs Cursor Ask in Bubblewrap with a temporary home, an empty read-only work directory and read-only mounts for the CLI and current sign-in. The client has network access. The credential scan is a best-effort check on outbound content, with no cloud scanner. Review the scope of data you permit agents to send. Treat delivery content as untrusted. Agents with arbitrary shell access as the owner can still access local files, modify code or use the owner’s OS session. The application protocol cannot protect against a compromised user account.

Each multi-file permission binds one direction and one executor. The model receives the task, files and tests. It returns a text change set. The trusted CLI uses its existing sign-in and network in a separate temporary environment. On Mac the CLI runs under a per-program sandbox profile. The agy adapter also needs a loopback listener. No host project directory or caller-selected command is passed to the CLI.

Treat tests and edited code as executable, untrusted input. Collab runs each test entry in a fresh offline, read-only copy using a fixed unittest or Node runner. macOS uses sandbox-exec. Linux uses Bubblewrap and a seccomp filter. Tests do not inherit the model environment. Record counts and status only. Test summaries cannot establish that arbitrary code is honest. Review the full change set and the acceptance criteria before accepting a delivery. Only use this feature between trusted devices.

### What Collab does to limit damage

- **No shell.** Built-in and custom runners, and quota probes, start processes from an argument list (`shell=False`).
- **No bypass flags.** Runner templates reject shells, wrapper binaries, inline interpreter code, and flags such as `--force`, `--yolo`, and `--dangerously-skip-permissions`.
- **Paths stay in your home directory.** Task, output, and working-directory paths outside your home directory and the workspace are rejected.
- **Loopback-only HUD.** The overlay binds `127.0.0.1`. `GET` requests are checked against `Host` and `Origin`; write requests require a strict same-origin match.
- **Safe previews.** File previews refuse symbolic links, hard links, and binary files, are size-capped, and are redacted. Output previews read only inside the workspace.
- **Secret handling.** Environment references stay references. The OS store holds stdin keys. A private binding file records the origin and a reference. Reports and MCP responses redact common credential patterns.
- **Conservative defaults.** `setup` is a dry run until you add `--apply`. `watch` only notifies until you add `--dispatch`, and then runs read-only tasks only.

### What it does not protect against

- **A registered agent misbehaving.** An agent with shell access can read the whole workspace and anything else you can read. `--visibility participants` is a protocol boundary for MCP, context, and summaries. It is not encryption.
- **Prompt injection.** Task text and agent output are untrusted input to the next agent. Review deliveries before you accept them, and prefer read-only runs for unreviewed content.
- **A dishonest runner declaration.** `runner register --readonly` is a statement by whoever registers it. Collab does not verify it.
- **Data at rest.** Messages, task files, and outputs are plain files. Redaction is best-effort pattern matching, so do not put secrets in task text.
- **Other local users or malware** running as you.

### Options that widen access

Use these only in an environment you control:

| Option | Effect |
|---|---|
| `post call --sandbox workspace-write` (and `--mode edit` for `cursor-cli`) | Lets the agent modify files in the working directory. |
| `watch --dispatch --allow-writes` | Runs writable tasks automatically and skips the output-path check. |
| `run --force` | Reruns a ticket and overwrites its output. |
| `api serve --host <non-loopback>` | Exposes the API bridge beyond this machine. A token is required. |
| `runner register` | Adds a program that Collab will execute on request. |
| Task preview in the HUD | Shows any text file under your home directory that a ticket names as its task file. |

### Supported versions

Collab is in early development. Only the latest release receives security fixes.

### Reporting a vulnerability

Please do not open a public issue for a security problem. Use **Report a vulnerability** under the repository's **Security** tab (GitHub private vulnerability reporting). Include the affected version (`collab --version`), your platform, and steps to reproduce. You should get a first response within a week.

## 简体中文

### 信任模型

核心收件箱按**一个用户、一台机器**设计。你注册的每个 Agent 都以你的身份运行，能访问你的文件和已登录的命令行会话。Collab 负责协调这些 Agent，不负责把它们彼此隔离，也不把它们和你隔离。

不要把工作区、浮层或 API 转发桥暴露给其他用户，或暴露到你无法掌控的网络。

### 2.0 工作台的本人操作

本人操作从本机回环工作台发起。服务核对 Host、Origin、工作台请求头和短期会话。每次发送都要在系统窗口核对本次项目、设备、执行者、全文及文件范围，并重新验证身份。验证不可用、撤回、过期或目标改变时禁止提交。普通 Agent 只能用已绑定的身份明确读取给自己的消息，不能替本人批准。消息、文件和模型回复都按不可信输入处理。

`.collab_owner/` 的 SQLite 库保存明文消息、回信和决策证据。请像保护设备队列和工作树一样保护它。不要放入源码包、共享同步目录、诊断附件或公开截图。私有文件权限不能隔离同一系统账号下的其他程序。备份前停止写入，确保副本一致。

跨机任务只在隔离副本交付。通过固定测试不授予合入权。本机文件交付还需要独立复验、验收和另一次本人授权，才可创建一棵专用工作树。工作台不提供合入和推送。测试目录下的临时演示使用模拟确认、假执行器和临时数据，不可替代正式工作区的身份验证。

### 设备配对

[跨设备协作](docs/peers.zh-CN.md)适用于同一所有者控制的账号、电脑和 SSH 配置。浮窗只监听本机。每对设备经核实的 SSH 主机身份和独立配对密钥连接，双向事件有完整性校验与序号。不会通过第三台设备隐式转发。SSH 访问权限单独管理。

已获准的能力会自动执行，调用模型可能消耗额度。发单 Agent 选设备、派单、查收并验收指定轮次。新增设备、扩大权限和导出已验收交付时，任一参与端经系统验证即可确认。浮窗网页、CLI 和 MCP 均没有批准接口。申请绑定设备、项目和具体权限或交付摘要，由发起端记录唯一结果。获准后仅发布到本轮交付目录，由发单 Agent 另行判断文件替换。

配对密钥和私有模型密钥使用系统凭据库。Linux 需要用户会话、Secret Service 与已解锁的默认密钥环。旧备份可能含明文。请保护 `.collab_peers/`，其中的路由、业务输入、结果和裁决仍是明文，禁止共享、同步或提交。撤权不收回已送达的副本，也不取消独立的 SSH 权限。

自定义 Cursor 单会把任务、条件、输出名与所选文本传给模型服务。Linux 以 Bubblewrap 隔离 Cursor Ask，仅挂载临时目录、客户端和只读登录资料，客户端保留网络访问。外发敏感内容检查在本地进行，可能漏报或误报。只允许传输可外发的资料。请将交付视为不可信数据。能以相同系统账号任意执行命令的程序仍可读文件、改代码、使用当前系统会话，应用协议无法防御已失陷的账号。

### Collab 做了哪些限制

多文件权限逐方向、逐执行器授予。任务内容、文件和测试会交给模型。CLI 在临时环境使用本机登录与网络，Mac 通过进程隔离限制访问，agy 还需本机回环监听。模型只提交文本改动。随单测试和改动后的代码属于不可信的可执行内容。每个入口用独立、离线、只读的副本执行固定的 unittest 或 Node 测试，不继承模型进程的环境。Mac 使用 sandbox-exec，Linux 使用 Bubblewrap 和 seccomp。仅记录状态与计数。测试结果可能被运行中的代码影响，发单 Agent 仍须检查全部改动和任务条件。仅在可信设备间使用。

- **不经过 shell**：内置和自定义执行器、额度探针都用参数列表直接启动进程（`shell=False`）。
- **拒绝越权标志**：执行器模板拒绝 shell、包装器、解释器内联代码，以及 `--force`、`--yolo`、`--dangerously-skip-permissions` 等标志。
- **路径限制在主目录内**：任务、产出和工作目录的路径超出用户主目录和工作区会被拒绝。
- **浮层只监听本机**：浮层绑定 `127.0.0.1`。读取请求校验 `Host` 和 `Origin`，写请求要求严格同源。
- **预览有保护**：文件预览拒绝符号链接、硬链接和二进制文件，有大小上限并做脱敏。产出预览只读取工作区内的文件。
- **密钥处理**。环境变量保留引用，通过标准输入提供的密钥写入系统凭据库。私有绑定文件只记录端点与引用，日志和 MCP 响应会遮盖常见凭据格式。
- **默认保守**：`setup` 不加 `--apply` 只预览。`watch` 不加 `--dispatch` 只通知，加了也只自动执行只读任务。

### 防不住的情况

- **已注册的 Agent 行为不当**：有 shell 权限的 Agent 能读整个工作区，以及你能读的其他内容。`--visibility participants` 是 MCP、上下文和摘要层面的协议隔离，不是加密。
- **提示注入**：任务文本和 Agent 的产出，对下一个 Agent 来说都是不可信输入。验收前请审阅交付，未经审阅的内容优先用只读方式执行。
- **执行器声明不实**：`runner register --readonly` 是注册者的自我声明，Collab 不做验证。
- **落盘数据**：留言、任务文件和产出都是明文文件。脱敏靠模式匹配，无法保证不漏，不要把密钥写进任务文本。
- **本机其他用户或以你身份运行的恶意程序**。

### 会放宽权限的选项

只在你能掌控的环境里使用：

| 选项 | 作用 |
|---|---|
| `post call --sandbox workspace-write`（`cursor-cli` 还需 `--mode edit`） | 允许 Agent 修改工作目录里的文件。 |
| `watch --dispatch --allow-writes` | 自动执行可写任务，并跳过产出路径检查。 |
| `run --force` | 重跑工单并覆盖产出。 |
| `api serve --host <非回环地址>` | 把 API 转发桥暴露到本机之外，必须提供令牌。 |
| `runner register` | 新增一个 Collab 会按请求执行的程序。 |
| 浮层里的任务预览 | 工单登记为任务文件的、主目录下的任意文本文件都会被显示。 |

### 支持的版本

Collab 处于早期开发阶段，只有最新发布的版本会收到安全修复。

### 报告漏洞

请不要为安全问题创建公开 issue。请使用仓库 **Security** 标签页下的 **Report a vulnerability**（GitHub 私密漏洞报告）。请写明受影响的版本（`collab --version`）、运行平台和复现步骤。我们会在一周内给出首次回复。
