# Security / 安全说明

[English](#english) | [简体中文](#简体中文)

## English

### Trust model

Collab is designed for **one user on one machine**. Every agent you register runs as you, with your files and your logged-in CLI sessions. Collab coordinates those agents; it does not sandbox them from each other or from you.

Do not expose a workspace, the HUD, or the API bridge to other users or to a network you do not control.

### What Collab does to limit damage

- **No shell.** Built-in and custom runners, and quota probes, start processes from an argument list (`shell=False`).
- **No bypass flags.** Runner templates reject shells, wrapper binaries, inline interpreter code, and flags such as `--force`, `--yolo`, and `--dangerously-skip-permissions`.
- **Paths stay in your home directory.** Task, output, and working-directory paths outside your home directory and the workspace are rejected.
- **Loopback-only HUD.** The overlay binds `127.0.0.1`. `GET` requests are checked against `Host` and `Origin`; write requests require a strict same-origin match.
- **Safe previews.** File previews refuse symbolic links, hard links, and binary files, are size-capped, and are redacted. Output previews read only inside the workspace.
- **Secret handling.** API keys are read from an environment variable or stored under `~/.local/share/collab` with `0600` permissions, never in the workspace. Reports, logs, summaries, and MCP responses redact common credential patterns.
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

Collab 按**一个用户、一台机器**设计。你注册的每个 Agent 都以你的身份运行，能访问你的文件和已登录的命令行会话。Collab 负责协调这些 Agent，不负责把它们彼此隔离，也不把它们和你隔离。

不要把工作区、浮层或 API 转发桥暴露给其他用户，或暴露到你无法掌控的网络。

### Collab 做了哪些限制

- **不经过 shell**：内置和自定义执行器、额度探针都用参数列表直接启动进程（`shell=False`）。
- **拒绝越权标志**：执行器模板拒绝 shell、包装器、解释器内联代码，以及 `--force`、`--yolo`、`--dangerously-skip-permissions` 等标志。
- **路径限制在主目录内**：任务、产出和工作目录的路径超出用户主目录和工作区会被拒绝。
- **浮层只监听本机**：浮层绑定 `127.0.0.1`。读取请求校验 `Host` 和 `Origin`，写请求要求严格同源。
- **预览有保护**：文件预览拒绝符号链接、硬链接和二进制文件，有大小上限并做脱敏。产出预览只读取工作区内的文件。
- **密钥处理**：API 密钥来自环境变量，或存放在 `~/.local/share/collab`（权限 `0600`），不进入工作区。回执、日志、摘要和 MCP 响应会对常见凭据格式脱敏。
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
