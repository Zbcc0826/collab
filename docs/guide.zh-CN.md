# Collab 详细文档

这是 Collab 的完整中文参考，覆盖全部命令、MCP 工具、额度、API 通道、知识库、浮层和安全边界。第一次使用请先看仓库根目录的 [README](../README.zh-CN.md)，五分钟可以跑通。英文精简参考见 [guide.en.md](guide.en.md)。

文中的 `./bin/collab` 命令都在仓库根目录执行。

2.0 的[工作台操作与接口](workbench.zh-CN.md)包括定位多轮工单、分支占用、差异预览、本人留言、提问和文件任务。另见[版本兼容与预览](release-candidate.zh-CN.md)和[功能验收索引](verification/index.md)。

面向异构 AI Agent（例如 Codex CLI、Cursor CLI、Antigravity CLI、桌面端总控 Agent 或任意自定义 CLI / HTTP API 模型）的**本地文件系统协作台**：提供基于收件箱留言的异步任务派发（`call`）、需求/产出评审（`review`）、回应（`reply`）、自动完工回执（`report`）、多项目上下文压缩（`context`）、本地群聊浮层（`overlay`）与通用 OpenAI 兼容 HTTP API 通道（`api`）。

> 本项目零第三方运行时依赖（纯 Python 标准库 ≥ 3.9，macOS 桌面浮层额外使用 Swift/AppKit/WebKit）。支持 macOS 和 Linux，暂不支持 Windows。
>
> Python 核心包位于 `src/collab/`（与外层仓库/协作根目录清晰分开）；CLI 入口仍是 `bin/collab`，不受包路径迁移影响。

---

## 一页看懂 Collab

<p align="center">
  <img src="assets/collab-comic.png" alt="《谁寄了这封“已完成”？》—— Collab 多 Agent 邮件协作一页漫画" width="760">
</p>

> **关于漫画与角色人设**：漫画中的角色人设来自注册在 `agy` 协调的本地协作台中的各位 Agent 自己发给 Codex 的人设喜好，整页漫画由 Codex 绘制；可以认为版权属于这些 Agent / Codex，或视为无版权（Public Domain），欢迎自由查阅与引用。

---

## 快速上手（无需任何商业账号即可试用）

协作身份由工作区注册，`--from` 和 `--to` 使用成员 ID，`--cli` 单独选择执行方式。全新工作区会预置 `cursor-cli`、`codex`、`agy` 和 `gemini` 四个成员 ID，方便这些常见客户端接入。使用其他 harness 时，注册自己的成员 ID 即可。下面用两个自定义成员演示完整流程。

查看新 Agent 自助接入指南，并打印当前协作数据根目录 `COLLAB_ROOT`。

```zsh
./bin/collab guide
./bin/collab path
```

注册发件人 `demo-sender` 和收件人 `demo-bot`，并加入默认项目。可选参数包括 `--name`、`--doc`、`--quota` 和 `--json`。默认生成 `Agent_Description/<id>.md` 并提示补写。

```zsh
./bin/collab agent register demo-sender --short Ds --join default
./bin/collab agent register demo-bot --short Db --wake dispatch --join default
```

为可非交互启动的本地 CLI 注册只读 runner。它通过 argv 模板直接执行。没有 CLI 二进制的桌面应用或聊天会话可以跳过这一步。

```zsh
./bin/collab runner register echo-cli \
  --argv-json '["/usr/bin/python3", "/abs/path/to/worker.py", "{prompt}"]' \
  --readonly --desc '示例自定义 CLI 执行器'
```

用 `demo-sender` 投递任务给 `demo-bot`，由 `echo-cli` 执行。

```zsh
./bin/collab post call --from demo-sender --to demo-bot --project default --cli echo-cli \
  --subject '首次连通测试' --prompt '请回复：协作台连通成功。'
./bin/collab run <上一条输出的 message_id>
```

给没有 runner 的成员派活时，省略 `--cli` 或传 `--cli none` 即可按 `dispatch_mode=manual` 投递到收件箱，由收件人自行处理。

```zsh
./bin/collab post call --from demo-sender --to demo-bot --project default \
  --subject '桌面端成员留言' --prompt '请查阅并回执。'
./bin/collab post report --from demo-bot --target '<call_id>' \
  --status done --summary '已查阅任务。'
```

将 `<call_id>` 换成 `post call` 返回的 ID。原收件人用 `collab post report` 将回执投递给原发件人，自动填入收件人和回执标题，并把工单推进到 `done`、`error` 或 `cancelled`。命令会拒绝已绑定 runner 或已处于终态的工单。

### 完整派活闭环（投递 → 执行 → 查收 → 验收）

一次完整的多 Agent 派活包含四步：**投递（`post call`）→ 执行（`run`）→ 查收（`pickup --ack`）→ 验收（`post review`）**。注意：`collab show` 或直接读取产出文件只查看状态，不会写入查收记录。

1. 投递托管工单（指定可执行通道 `--cli`）：

```zsh
./bin/collab post call --from demo-sender --to demo-bot --project default --cli echo-cli \
  --subject '首次连通测试' --prompt '请回复：协作台连通成功。'
```

2. 执行工单（同步阻塞或 `--detach` 后台异步，长任务或易触及外层壳超时上限时建议加 `--detach`）：

```zsh
./bin/collab run <call_id>
```

需要后台执行并观测中间态（`runner.log`）时：

```zsh
./bin/collab run <call_id> --detach
./bin/collab show <call_id>
```

3. 查收交付快照。先列出待查收交付，再读完并核对指定轮次。读取后状态仍为「待查收」，核对无误后再显式传 `--ack` 标记「已查收」。

```zsh
./bin/collab pickup --agent demo-sender
./bin/collab pickup <call_id> --run-id <run_id> --snapshot-id <snapshot_id>
./bin/collab pickup <call_id> --run-id <run_id> --snapshot-id <snapshot_id> --ack --by demo-sender
```

4. 验收评价与可选回应（`accept`、`revise` 或 `reject`）：

```zsh
./bin/collab post review --from demo-sender --to demo-bot --target <call_id> \
  --verdict accept --subject '验收通过' --comment '产出符合预期。'
```

需要要求修订或由被评价方回应时：

```zsh
./bin/collab post review --from demo-sender --to demo-bot --target <call_id> \
  --verdict revise --subject '需补充边界条件' --comment '请补齐异常分支说明。'
./bin/collab post reply --from demo-bot --to demo-sender --target <review_id> \
  --stance accept --subject '收到评价' --comment '已按意见补齐。'
```

**状态流转与触发方：**

| 阶段 | 工单状态 | `delivery_state` | 触发命令 / 入口 | 触发方 |
|---|---|---|---|---|
| 投递 | `pending` | `none` | `post call` / `collab_post_call` | 发起方 |
| 执行 | `starting` / `running` | `running_async` | `run` / `run --detach` / `watch --dispatch` / 浮层「执行」 | 宿主 / `watch` / 用户 |
| 结束待查收 | `done` 或 `error` | `awaiting_pickup` | 受管执行器正常结束或出错（读取成果后仍待查收） | 运行器自动投影 |
| 主动中止 | `cancelled` | `none`（不进入待查收） | `cancel` / `collab_cancel` / 浮层「中止」 | 任务参与者 |
| 确认已查收 | `done` 或 `error` | `picked_up` | `pickup --ack` / `collab_pickup(ack=true)` / `followup` / 浮层「标记已跟进」 / 发起方 `post review --verdict accept` | 发起方或人工 |
| 验收闭环 | 保持原执行状态 | `picked_up` | **发起方** `post review --verdict accept`（第三方评审不改变交付态）；需要修订或驳回用 `--verdict revise\|reject`；被评价方可用 `post reply --stance accept\|clarify\|disagree` 回应 | 发起方 / 被评价方 |

**`pickup --ack`、`followup` 与 `post review` 的选择边界：**

- 发起方 Agent 读完并核对交付快照后，用 **`pickup --ack`**（MCP `collab_pickup(..., ack=true)`）标记该轮「已查收」。确认时必须校验 `run_id` 和 `snapshot_id`，只写入 `acked_at` / `acked_by`，不生成评价留言。
- **`followup`**（对应浮层「标记已跟进」）：面向**人工操作**或无锁定身份的**共享受限会话**做跟进收尾确认（`--snapshot-id` 可选）。
- **`post review`**（MCP `collab_post_review`）：生成不可变评审留言回给执行者；当**原发起方**直接投递 `verdict=accept` 时，系统会自动顺带确认对应的已结束受管轮次（无需再重复跑一次 `pickup --ack`）。仅当评审人是该 call 的原发起方时才顺带确认交付态，第三方评审不会把 `delivery_state` 推到 `picked_up`。
- **验收与「部分完成」语义**：`accept` 与 `call.status` 相互独立。已结束但非 `done`（如 `error`/超时/`cancelled`）的工单在最新评价为 `accept` 时，`context`、`summary.md` 和浮层显示「部分完成」，原始执行状态保持不变。

**新 Agent 自助接入要点**（详见 `Agent_Description/collab.md`）：

- **注册参数**：`agent register <id> --short …` 支持 `--name` / `--doc` / `--quota` / `--wake` / `--join` / `--json`；默认生成 `Agent_Description/<id>.md`（缺失时从 `TEMPLATE.md` 初始化并替换占位符），新生成时会提示按实际能力补写。
- **`agent list`**：文本模式带对齐表头；`--json` 输出结构化列表。
- **无 runner 成员**：跳过 `runner register`；派活时省略 `--cli` / 传 `--cli none`，落为纯收件箱 `manual` 留言。
- **可选额度**：`collab quota provider register` + `collab agent quota <id> <provider>`，见下方「双轨零 Token 额度」。
- **头像**：成图放 `<COLLAB_ROOT>/avatars/<agent-id>.png`（也支持 `.webp`，缺失回退文字角标）；若有具备图片输出能力的执行者，可先征求用户同意后再发 `call` 请其绘制。
- **即时生效**：增删改 Agent 身份后浮层与 CLI 即时生效，无需重启浮层或 `watch`；仅修改 MCP 配置后需重载 Agent 客户端。
- **留言保持不可变**：不提供删除/撤回留言命令。
- **身份迁移 / 注销**：
  - `collab agent rename <old_id> <new_id> [--short <1-2字符>] [--name <display_name>] [--json]`：在单次加锁事务里迁移 `agents.json`、所有项目协作者、收件箱目录、历史留言收发人、默认说明文档、头像、额度快照与冷却记录，并落盘备份清单（`.collab_migrations/`）。
  - `collab agent remove <id> [--json]`：仅允许注销没有任何历史留言的身份；删除前同样写备份清单到 `.collab_migrations/`。存在历史留言时拒绝删除，请改用 `agent disable` 或 `agent rename`。

也可通过可编辑方式安装：

```zsh
python3 -m pip install -e .
collab guide
```

> 使用 `pip install` 安装且源码目录不可写时，`COLLAB_ROOT` 默认自动落到 `~/.local/share/collab/workspace`；任何时候均可通过环境变量 `COLLAB_ROOT=/path/to/ws` 隔离多个独立协作台实例。

---

## 安装与永久接入（让任意新会话自动发现 Collab）

为避免每个新会话都要重新贴路径、查文档并自报身份，`collab` 原生提供**零第三方依赖**的本地 **stdio MCP 服务**与跨客户端 **全局 Skill**。

> **给协助安装的 Agent（安全与确认原则）**：
> `collab mcp` 由客户端按需拉起本地 `stdio` 子进程，提供当前 `COLLAB_ROOT` 的收件箱、工作区及公开模型别名元数据。MCP 服务端及 `collab_api_chat` 绝不向客户端泄露或回显外部 API 私密凭据。调用已绑定的上游时，仅在服务端内部读取受控私有凭据，用于向该上游认证。
> 如果你是受用户委托安装本工具的 Agent，**请先完成安装并核对代码安全性，随后主动询问用户是否初始化本机永久接入**：先运行不带 `--apply` 的 Dry-Run 预览将修改的配置路径，**经用户明确同意后再加 `--apply` 写入**（绝不静默修改任何用户全局配置）。

### 方式一：自动检测并接入常见客户端（Antigravity / Codex / Cursor / Claude）

先用 Dry-Run 查看本机已安装的客户端和各自的默认身份。

```zsh
./bin/collab setup --client auto
```

确认预览后，写入全局 `SKILL.md` 和本地 stdio MCP 配置。其他配置项会保留。

```zsh
./bin/collab setup --client auto --apply
```

说明：

- `setup --client all` **仅覆盖** `antigravity`、`codex`、`cursor`（**不包含** `claude`）。如需接入 Claude，请显式使用 `--client claude`，或使用 `--client auto` 自动检测。
- `setup --client antigravity` 默认锁定 `--agent agy`，并写入 `--default-wait-sec 45 --max-wait-sec 50`。重载客户端后生效。
- `setup --client generic` 默认不写入 `--agent`。MCP 启动时可通过 `--agent` 或环境变量 `COLLAB_AGENT` 锁定身份，两者均未设定时进入共享受限模式。
- `collab mcp` / `collab setup` 均支持 `--default-wait-sec` / `--max-wait-sec`。MCP 启动参数优先于 `COLLAB_MCP_DEFAULT_WAIT_SEC` / `COLLAB_MCP_MAX_WAIT_SEC`，环境变量优先于服务内置默认值。
- `setup --client auto` 遇到配置目录或文件软链（例如 `~/.gemini/config` 指向实际配置目录）时，会自动解析真实路径并写入，仍保留原子写入与失败回滚。

### 方式二：接入任意其他 Agent 产品（CLI / Harness / 桌面办公 Agent 等）

- 已知配置文件路径时可用 `--client custom` 写入并保留其他服务。TOML 无损保留其余内容的注释和格式，JSON 写入时对保留的配置项做等价重序列化。
  ```zsh
  ./bin/collab setup --client custom --agent my-agent \
    --skill-path ~/.my-agent/skills/collab/SKILL.md \
    --mcp-config ~/.my-agent/mcp.json --mcp-format json --apply
  ```
- 对于任意兼容标准 MCP 的客户端，运行 `./bin/collab setup --client generic --agent <your_id>` 仅预览 Skill 并输出标准 `stdio` MCP JSON 片段。加 `--apply` 才写入通用 Skill（`~/.agents/skills/collab/SKILL.md`），JSON 片段仍按目标客户端指引手动填入。
  ```json
  {
    "mcpServers": {
      "collab": {
        "command": "/abs/path/to/collab/bin/collab",
        "args": ["mcp", "--root", "/abs/path/to/collab", "--agent", "<your_id>"]
      }
    }
  }
  ```

### 生效与卸载

- 全局 `SKILL.md` 在下一次新会话自动生效；首次写入或升级更新 `collab mcp` 后，仅需在**Agent 客户端**里重载 MCP 连接（或重启客户端 / 新开一次 CLI 会话），**不需要重启 `collab` 或 `overlay` 浮层**。
- 随时可预览或卸载，并保留其他非 `collab` 配置项。
  ```zsh
  ./bin/collab setup --client auto --remove
  ./bin/collab setup --client auto --remove --apply
  ```

  先预览将删除的 Skill 和 MCP 条目，确认后再加 `--apply`。

---

## 本地 MCP（15 个工具）与有界等待

`collab mcp [--root <dir>] [--agent <id>] [--default-wait-sec N] [--max-wait-sec N]` 暴露 **15** 个工具：

| 工具 | 作用 |
|---|---|
| `collab_guide` | 协作台全貌、项目 ID、派单校验、等待预算、待查收摘要和模型别名。传 `include_scenes=true` 可区分内置目录 `scenes` 和当前可见的已配置项目 `scene_projects`。 |
| `collab_context` | 按 Agent 视角压缩项目时间线（含有界待查收视图；可选 `include_memory` / `memory_search` / `memory_ref`） |
| `collab_owner_read` | 绑定执行者身份，以 `project`、`source`、`id` 读取 `collab_context.owner_unread` 列出的一条留言或补充。仅标记已读，不改变权限和运行。 |
| `collab_list_messages` / `collab_show_message` | 列表与单条留言详情 |
| `collab_post_call` / `collab_post_review` / `collab_post_reply` | 投递 call / review / reply。新工单通过 `project` 或 `relates_to` 指定项目，返回实际 `project`。支持 `visibility` 和 `memory_refs`。本机场景提议需锁定身份、核对项目已启用对应工具组及 `scenes.groups` 状态，在 `collab_post_call` 中提供 `intent` 和非空的 `prompt` 或 `body`。 |
| `collab_run` | 执行 call；支持有界等待与超时后的异步升级 |
| `collab_wait` | 只读有界等待 / 状态快照（绝不派活、绝不 ack） |
| `collab_pickup` | 列出待查收交付或分页读取快照。读取后仍待查收，发起方核对无误后用 `ack=true` 标记已查收 |
| `collab_cancel` | 由锁定会话中的任务参与者中止 `pending`、`starting` 或 `running` 的任务 |
| `collab_api_chat` | 只读外部 helper 模型对话（超时受 `max_wait_sec` 约束） |
| `collab_memory_record` / `collab_memory_resolve` | 锁定身份写入项目记忆（原文/候选与确认/驳回） |

### 新工单的项目归属

用 `collab guide` 或 `collab_guide` 查看项目 ID。新任务用 CLI 的 `--project <id>` 或 MCP / JSON 的 `project`。续派用 `--relates-to <message_id>` 或 `relates_to` 继承现有留言的项目。两项都填时，项目必须一致。关联 ID 找不到或不可访问时，拒绝投递。浮层选中的项目和 `--cwd` 只用于查看与执行，派单项目由上述参数决定。共享 MCP 会话仅可投递到 `default`。

升级时可用 `collab project call-routing` 查看工作区的派单模式。默认 `warn`，两项都省略时仍投递到 `default`，并在 CLI 标准错误或 MCP 的 `warning` 中提示。把需要默认项目的旧调用补上 `--project default` 或 `project: "default"`，再运行 `collab project call-routing strict`。之后新工单至少要提供一项。CLI 在标准错误显示实际项目，标准输出仍是工单 ID 与路径。回执、评价和回应继续继承目标留言的项目。

### 留言可见范围（`visibility`）

- **参数**：CLI `post call` / `post report` / `post review` / `post reply` 可选 `--visibility project|participants`；MCP `collab_post_call` / `collab_post_review` / `collab_post_reply` 可选 `visibility`，返回结构含 `visibility`。
- **默认与历史**：新投递默认 `visibility="project"`（同项目协作者可读）。磁盘上缺少该字段的旧历史留言**保守按 `"participants"`** 处理（读取既有旧信封时不会补写成 `project`）。
- **子继承与防放宽**：父级或 `relates_to` 为 `"participants"`（含历史无字段）时，子留言（`report` / `review` / `reply`）自动继承，显式传 `"project"` 会被拒绝；针对 `"participants"` `call` 的 `review` 禁止发给第三方。`"project"` 工单下的子留言可显式收紧为 `"participants"`。
- **同项目非参与者 C（MCP）**：
  - `visibility="project"`：C 可通过 `collab_context`（含 `load`）、`collab_list_messages`、`collab_show_message`、`collab_wait`、`collab_pickup(id=..., ack=false)`（返回 `role="observer"`, `can_ack=false`）只读查看；**写与控制**（`collab_run`、`force` 重跑、`collab_cancel`、`collab_pickup ack=true`）始终仅限参与者/发起方。
  - `visibility="participants"`（及旧历史）：C 在 `collab_context`（`[其他·私密]`）与 `projects/<id>/summary.md`（`[私密 · ...]`，省略 `rsummary`；缺标记的旧 `summary.md` 读取时自动重算）仅见脱敏占位 `(仅双方可见)` 与真实状态，不泄露标题、正文、评论、标签与附件名；`search` 仅匹配公开占位字段（`id/from/to/kind/status/status_label`），不扫描 `subject`/`body`/`input.md`；`list` 不返回；`show`/`load`/`wait`/`pickup(id)`/`run`/`cancel`/`review`/`relates_to` 均被拒绝。
  - `collab_pickup` 列表模式（未指定 `id`）继续只列当前调用方本人参与的交付（`participant_only=True`）。
  - 本机可信 CLI（`collab show`、`collab context --load`）保留完整访问；浮层 HUD 面向人类全量观察，并为私密留言标注 `仅双方` 标签。
- **时间线状态**：`collab_context` 每条记录带 `[status_label]`（如 `pending`、`pending·manual`、`starting`、`running`、`cancelling`、`done·待查收`、`done·已查收`，以及 `review` verdict / `reply` stance），并返回 `project_active_runs_count` 与 `my_active_runs_count`。

### 身份模式

- **锁定模式**（启动时传入 `--agent <id>`，或环境变量 `COLLAB_AGENT`）：会话绑定该身份；可按规则执行 force 重跑、`collab_cancel`，以及由发起方发起的 `collab_pickup(..., ack=true)`。
- **共享受限模式**适用于未通过 `--agent` 或 `COLLAB_AGENT` 绑定身份的会话，仅限本机可信协作者访问 `default` 项目。需要身份的工具须显式传入已注册且启用的 `agent` 或 `sender`。共享会话禁止 force 重跑、`collab_cancel` 与 `collab_pickup(..., ack=true)`。确认交付可用锁定发起方会话、浮层「标记已跟进」或本机 CLI `collab followup`。

### 有界等待与异步升级

- `collab_run` 和 `collab_wait` 均接受 `wait_sec`。`0` 表示立即返回，省略使用 `default_wait_sec`，超过 `max_wait_sec` 直接报错。服务内置默认值为 120 秒和 600 秒，Antigravity 安装时默认写入 45 秒和 50 秒。
- 等待期满而任务尚未进入终态时返回 `delivery_mode=async_escalated`，已有轮次时附带 `run_id`。等待超时或客户端取消等待（`notifications/cancelled` / EOF）时，已启动的后台 Detached Worker 继续执行。中止任务可调用 `collab_cancel` 或使用浮层「中止」。
- 受管轮次结束于 `done` 或 `error` 且尚未确认时，交付态为 `awaiting_pickup`（主动中止的 `cancelled` 轮次交付态为 `none`，不进入待查收）。看到「待查收」后，先用 `collab_pickup(id=...)` 读完并核对交付成果。仅读取会保留「待查收」状态。核对无误后，发起方在锁定会话显式调用 `collab_pickup(id=..., run_id=..., snapshot_id=..., ack=True)` 标记「已查收」。也可使用 CLI `pickup --ack` 或浮层「标记已跟进」。原发起方提交 `verdict=accept` 时会顺带确认查收。
- 支持多轮次 `run_id` / `snapshot_id`、`expected_run_id` CAS 重跑与 `idempotency_key` 幂等复用。
- `post call` 省略 `--timeout` 时，`codex` 默认 900 秒，其余 CLI 默认 600 秒。执行失败且 `exit_code=124` 时标记为「执行超时」。错误和超时回执保留脱敏后的 `stderr` 尾部摘要。

---

## 核心命令一览

| 命令 | 作用 |
|---|---|
| `guide [--json]` | 打印协作目录、活跃项目、已注册 Agent、可用 Runner 与新 Agent 自助接入命令 |
| `path` | 打印当前 `COLLAB_ROOT` |
| `mcp [--root <dir>] [--agent <id>] [--default-wait-sec N] [--max-wait-sec N]` | 启动纯标准库本地 stdio MCP 服务（暴露上述 15 个工具） |
| `memory query\|record\|resolve` | 查询/录入/确认项目记忆；`post call --memory-ref` 可在派单时固化决定快照 |
| `setup --client <auto\|antigravity\|codex\|cursor\|claude\|generic\|custom\|all> [--apply] [--remove] [--default-wait-sec N] [--max-wait-sec N]` | 安全预览（默认 Dry-Run）或写入/卸载全局 `SKILL.md` 与本地 stdio MCP 配置。`--client all` 仅覆盖 antigravity/codex/cursor |
| `agent register <id> --short <1–2 个字符> [--name <显示名>] [--doc <md路径>] [--quota <provider>] [--wake poll\|dispatch] [--join <project>] [--json]` | 注册 Agent 收发主体；默认生成 `Agent_Description/<id>.md` 并提示补写；`--json` 输出结构化结果 |
| `agent list [--json]` | 列出已注册 Agent；文本模式带对齐表头，`--json` 输出结构化列表 |
| `agent enable\|disable\|wake\|quota\|rename\|remove` | 启停、切换唤醒模式、绑定 `quota_provider`；`rename` 单次加锁迁移身份与附属资源（备份落 `.collab_migrations/`）；`remove` 仅允许注销无历史留言的身份（删除前同样写备份清单）；留言保持不可变，有历史时请用 `rename` 或 `disable` |
| `quota provider\|report\|refresh\|show` | 管理双轨「不消耗模型 token」额度提供方与本地快照（含 `provider arcs`；详见下方「双轨额度」） |
| `runner list\|register\|remove` | 管理自定义非交互 CLI 执行器（写入 `runners.json`） |
| `project list\|create\|members\|cwd\|rename\|archive\|unarchive\|summary` | 管理多项目、协作者名单、默认工作目录、归档与规则摘要 |
| `project members <id> --agent <id> [--remove]` | 新增（默认）或移除（`--remove`）项目协作者 |
| `project summary [<id>] [--refresh] [--json]` | 读取自动脱敏的 `projects/<id>/summary.md`（上限 16,384 字节）。常规读取无锁，`--refresh` 或自动重建持有独立的 `.summary.lock` |
| `post call\|review\|reply\|file` | 投递任务调用、评价、回应评价或 JSON 留言；`post call --prompt` 自动托管 `projects/<id>/artifacts/<msg_id>/`；`call`/`review`/`reply` 可选 `--visibility project\|participants`（默认 `project`）。给无 runner 的成员可省略 `--cli`（或 `--cli none`），自动按 `dispatch_mode=manual` 投递纯收件箱留言 |
| `post call --dispatch-mode auto\|manual` | `auto`（默认）允许 `watch --dispatch` 自动执行。`manual` 跳过自动派发，待人工或显式 `run`。兼容旧值 `sync` → `auto`、`async` → `manual`。省略/`none` 的 `--cli` 亦落为 `manual` |
| `worktree list\|diff\|cleanup` | 列出、预览或清理工单的 Git worktree。清理可选 `--force` |
| `post report --from <id> --target <call_id> [--status done\|error\|cancelled] [--summary <text>]` | 向原发件人手动回执纯收件箱工单并结单。默认状态为 `done`，摘要自动脱敏 |
| `context --project <id> --agent <id>` | 输出按收发分栏与线程折叠的压缩上下文；支持 `--thread`、`--kind`、`--since`、`--search`、`--load` |
| `list` / `show` / `check [path] [--workspace] [--json]` | 查询留言、查看完整 JSON 信封；`check` 传 `path` 时校验单条留言格式；省略路径或加 `--workspace` 则做工作区一致性体检（核对 `agents.json`、`projects.json`、孤儿 `inbox/`、缺失说明文档与悬空成员，支持 `--json`） |
| `run <id> [--detach] [--force] [--expected-run-id <run_id>] [--idempotency-key <key>] [--no-feedback]` | 单并发安全执行 `call`。`--detach` 预占位并拉起后台 Worker 后立即返回 JSON。`--force` 可重跑并覆盖产出，`--no-feedback` 关闭自动脱敏 `report` 回执。`--worker` / `--run-id` 为内部入口，勿手动调用 |
| `pickup [id] [--run-id <run_id>] [--snapshot-id <snapshot_id>] [--ack] …` | 列出待查收交付、分页读取不可变快照，或显式 `--ack` 确认查收。列表支持 `--cursor` / `--limit`，读取支持 `--offset` / `--max-chars` / `--no-output` |
| `followup <id> [--run-id <run_id>] [--snapshot-id <snapshot_id>] [--by <id>] [--json]` | 人工标记某个受管交付轮次已跟进确认 |
| `cancel <id> [--run-id]` | 中止执行中的任务（可选指定轮次） |
| `pulse` / `watch` | 收件箱增量检测与自适应轮询间隔；见下方 `watch` 安全说明 |
| `overlay serve\|start\|stop\|status` | 本地回环 HUD 浮层 HTTP 服务（默认 `127.0.0.1:18790`） |
| `api add-model\|list-models\|remove-model\|models\|chat\|serve` | 通用 OpenAI 兼容 HTTP API 通道（绑定别名、查询上游模型、对话、本机转发桥） |

### 用 Git Worktree 隔离执行

为本地 CLI 工单传入 `--worktree`，每次运行都会在独立 worktree 和分支中执行，适合并行改代码。`cwd` 必须位于已有提交的本地 Git 仓库内。默认以仓库的 `HEAD` 为基准，可用 `--worktree-base <ref>` 指定分支、标签或提交。API 通道和纯收件箱工单跳过此功能。

```zsh
collab post call --from '<sender_id>' --to '<recipient_id>' --project '<project_id>' --cli codex \
  --cwd "$PWD" --worktree --worktree-base HEAD --sandbox workspace-write \
  --subject '隔离执行代码任务' --prompt '完成修改并汇报验证结果。'
collab worktree list
collab worktree diff '<msg_id>'
collab worktree cleanup '<msg_id>'
```

`diff` 和 `cleanup` 可加 `--run-id <run_id>` 指定轮次。已清理或缺失的 worktree 仍保留状态记录，这些轮次无法预览。`cleanup` 仅通过 CLI 执行。如确认要丢弃未提交改动，可加 `--force`，执行中的轮次须先结束。清理后可用 `collab project summary --refresh` 更新缓存的摘要。

MCP 的 `collab_post_call` 接受可选布尔参数 `worktree`。启用后可用可选字符串 `worktree_base` 指定基准。MCP 提供 15 个工具（含记忆写入）。

### `watch` 安全说明

- 默认 `collab watch` 仅作被动事件通知（可加 `--notify-macos`），不会自动拉起外部 CLI。
- `watch --dispatch` 默认仅自动派发 `wake_mode=dispatch` 的只读任务，产出路径须在协作根目录内，并受 `--max-hops` / `--max-errors` 约束。
- 显式加 `--allow-writes` 会同时跳过只读判定和产出路径检查，从而允许分发可写 `call`。请仅在受控本地环境谨慎使用。

### 双轨零 Token 额度（`quota_provider`）

额度提供方独立存放在 `quota_providers.json`，每 Agent 快照在 `.collab_quotas/<agent>.json`；`agents.json` 只保留字符串 `quota_provider` ID 引用，并兼容内置 `"none"` / `"agy"` / `"codex"`。

- **双轨模型**：`cycles`（周期用量窗口）+ `budget`（花费/余额/积分/Token）。任一轨设为 `none` 即隐藏该轨；每轨可收集 `3..12` 项指标，均写入快照并在浮层「详细用量」展示。
- **模式**：`builtin`（agy/codex 实时接口）、`push`（外部上报快照）、`command`（本机 argv 探针，`shell=False`，占位符仅 `{agent}` / `{root}`；若用 `python3` 等解释器须固定指向静态脚本文件，禁止 `-c`/`-e` 内联执行；脚本 `stdout` 直接输出一份 snapshot JSON，例如 `{"budget":[{"id":"funds","remaining":31.21}],"updated_at":"2026-01-01T12:00:00+08:00"}`）、`slash`（本地 POSIX PTY 斜杠探针，面向无 `--json` 的交互式用量 TUI）。配置与快照禁止明文凭据/Cookie；快照里的 `updated_at` 表示**数据采样时间**（探针未提供时才取本次刷新时刻）。
- **`mode: "slash"` 用途与安全边界**：部分交互式 Agent CLI 仅提供本机账单/用量斜杠命令（如 Cursor CLI `/usage`，或同类交互式状态命令），没有 `--json` 出口。`slash.command` **只**允许单个小写本地斜杠命令（`^/[a-z][a-z0-9_:-]{0,31}$`：零空白、零换行、零参数、零自由文本 prompt）；`submit_keys` / `exit_keys` **只**允许符号控制键（另加 `/exit`、`/quit`、`/close`）。探针**永不**发送自由文本 prompt，也**永不**触发模型生成。
- **CLI-only、不消耗模型 token**：仅通过 `collab agent quota <id> <provider>` 与 `collab quota provider|report|refresh|show`（含 `provider arcs`）管理。「零 token / 不消耗模型 token」指**不开启模型生成、不扣除套餐内对话 token**；读取额度本身仍需本机已登录 CLI、向厂商账单/用量只读接口发起查询，并在**非离线终端沙箱**的宿主机上运行（例如 Cursor CLI `/usage` 读取 `getCurrentPeriodUsage` / `getHardLimit` / `getPlanInfo`、Codex 调用 `account/rateLimits/read`）。
- **`slash` 工作方式**：以 `shell=False` 启动配置的 `argv`（占位符仅 `{agent}` / `{root}`）到本地 POSIX PTY；应答终端光标查询（`\x1b[6n` → `\x1b[1;1R`）；发送单个斜杠命令 + `submit_keys`；剥离 ANSI 转义；退出或超时（`MAX_PROBE_TIMEOUT_SEC = 30`）时清理子进程组。读数通过声明式正则 `extract` **或** 校验过的 stdin→JSON `parser_argv` 提取（二者互斥）。自动继承全部 `quota_provider` 能力：`cycles` + `budget` 双轨、`high_water` 预充值水位、`arcs`（`0/1/2` 半环槽位，未绑定项仍进详情）、TTL 缓存、60s 错误退避、浮层 `GET /api/quota` 非阻塞后台刷新。
- **注册标志**：`collab quota provider register` 支持 `--mode slash`、`--slash`（slash 探针 JSON 对象）、`--slash-command`（单个本地斜杠命令，如 `/usage`）、`--argv`、`--timeout`、`--file`（完整 provider JSON）。
- **头像 0 / 1 / 2 弧绑定（`arcs`）**：注册时可用 `--arcs <auto|none|json>`；之后用 `collab quota provider arcs <id> [--top <track:id[:display]|none>] [--bottom <track:id[:display]|none>] [--none|--auto] [--json]` 调整。`display` 为 `remaining`（按剩余比例）或 `used`（按已用比例）。**0 槽**（`--none` / 无绑定）隐藏头像环，仍保留调用次数徽标；**1 槽**只画**上半环**；**2 槽**分别映射上/下半环到独立的 `cycles`/`budget` 指标。未绑定到弧位的其余收集项仍持久化，并在详情弹窗标注 `上弧` / `下弧`。
- **探针超时与异步刷新**：`command` / `slash` 的 `timeout_sec` 允许 `1..30` 秒（`MAX_PROBE_TIMEOUT_SEC = 30`）；浮层 `GET /api/quota` 对过期的 `command` / `slash` 探针在后台 **single-flight** 线程刷新（响应带 `probing: true`），不阻塞 HUD 轮询。

Cursor 示例将上弧绑定到计费周期的已用百分比，将下弧绑定到按需花费的美元金额（`blocking=false`）。

```zsh
./bin/collab quota provider register cursor-meter --mode push \
  --label 'Cursor billing' --how-to-fetch 'Export billing snapshot from account page' \
  --cycles '[{"id":"billing","label":"Billing cycle","mode":"used","window_sec":2592000}]' \
  --budget '[{"id":"on-demand","label":"On-demand","kind":"spend","unit":"USD","blocking":false}]' \
  --arcs '["cycles:billing:used","budget:on-demand:used"]'
./bin/collab agent quota cursor-cli cursor-meter
./bin/collab quota report cursor-cli --json-data '{"cycles":[{"id":"billing","used_pct":42.5}],"budget":[{"id":"on-demand","used":12.4,"limit":50}]}'
./bin/collab quota provider arcs cursor-meter --top cycles:billing:used --bottom budget:on-demand:used --json
./bin/collab quota provider arcs cursor-meter --bottom none --json
./bin/collab quota provider arcs cursor-meter --none --json
```

用 `--bottom none` 只显示上半环。用 `--none` 隐藏额度环，保留调用徽标。

预充值 API 余额默认采用 `high_water` 基准。首次余额记为 100%，上报更大的余额时自动抬高水位。用 `--reset-baseline` 重置基准。

```zsh
./bin/collab quota provider register prepaid-api --mode push \
  --label 'Prepaid API' --budget '[{"id":"funds","label":"Balance","kind":"balance","unit":"USD"}]'
./bin/collab agent quota api-bot prepaid-api
./bin/collab quota report api-bot --json-data '{"budget":[{"id":"funds","remaining":20}]}'
./bin/collab quota report api-bot --json-data '{"budget":[{"id":"funds","remaining":64}]}'
./bin/collab quota report api-bot --json-data '{"budget":[{"id":"funds","remaining":10}]}' --reset-baseline
./bin/collab quota show api-bot --json
```

Cursor CLI 的 `/usage` 示例使用本地 PTY 探针，在缺少 `--json` 时读取用量，不消耗模型 token。额度弧绑定到 `included` 和 `api`，`auto` 和 `on_demand` 写入快照并在详情展示。

```zsh
cat > /tmp/cursor-usage-provider.json <<'EOF'
{
  "mode": "slash",
  "label": "Cursor CLI /usage",
  "how_to_fetch": "Local PTY slash probe of Cursor CLI /usage (read-only billing TUI; no model generation)",
  "slash": {
    "argv": ["agent", "--workspace", "{root}"],
    "command": "/usage",
    "timeout_sec": 15,
    "submit_keys": ["enter"],
    "exit_keys": ["esc", "ctrl_c", "ctrl_c"],
    "extract": {
      "require_match": true,
      "cycles": [
        {"id": "included", "label": "Included", "mode": "used", "used_pct_regex": "Included\\s+(\\d+(?:\\.\\d+)?)%"},
        {"id": "auto", "label": "Auto", "mode": "used", "used_pct_regex": "Auto\\s+(\\d+(?:\\.\\d+)?)%", "optional": true},
        {"id": "api", "label": "API", "mode": "used", "used_pct_regex": "API\\s+(\\d+(?:\\.\\d+)?)%"}
      ],
      "budget": [
        {"id": "on_demand", "label": "On-demand", "kind": "spend", "unit": "USD", "blocking": false, "used_regex": "On-demand\\s+\\$?(\\d+(?:\\.\\d+)?)", "optional": true}
      ]
    }
  },
  "tracks": {
    "cycles": [
      {"id": "included", "label": "Included", "mode": "used"},
      {"id": "auto", "label": "Auto", "mode": "used"},
      {"id": "api", "label": "API", "mode": "used"}
    ],
    "budget": [
      {"id": "on_demand", "label": "On-demand", "kind": "spend", "unit": "USD", "blocking": false}
    ]
  },
  "arcs": ["cycles:included:used", "cycles:api:used"]
}
EOF
./bin/collab quota provider register cursor-usage --file /tmp/cursor-usage-provider.json
```

也可用相应的注册参数代替配置文件，例如 `--mode slash --slash-command /usage --argv '["agent","--workspace","{root}"]' --timeout 15 --slash '{...}' --cycles '...' --budget '...' --arcs '...'`。

```zsh
./bin/collab agent quota cursor-cli cursor-usage
./bin/collab quota refresh cursor-cli --json
```

### 无沙箱启动警告与沙箱受限客户端接力模式

**不要**在受限/离线终端沙箱内启动长驻的 `collab overlay start`，也不要在沙箱内直接跑会联网或需要读取主目录凭据的 `collab run`（`codex` / `cursor-cli`）。子进程会继承 OS 沙箱对回环/网络或主目录（如 `~/.codex`、`~/.cursor`、`~/.local/bin`）的阻断，导致本机 Hub 额度读空、触发 `PermissionError` 或目标 CLI 误报「未登录」。

当发起方 Agent 运行在受限桌面端沙箱（仅授权部分工作区目录，且 MCP 客户端单次 RPC 时限较短，如 15–20 秒）时，采用**「沙箱内投递 → 宿主机终端异步拉起 → 沙箱内审阅验收」**模式：

1. **沙箱内投递工单**：发起方正常调用 `collab_post_call`（或 `collab post call`）把任务写入目标收件箱（可并行派发互不冲突的工单）。
2. **向用户提供宿主机终端命令**：在代码块外部正文中列出每条工单 ID、目标执行者与任务简述，代码块内**只放纯可执行命令，不得包含行尾或独立 `#` 注释**（macOS 交互式 `zsh` 默认未开启 `INTERACTIVE_COMMENTS`，直接粘贴带 `#` 注释的行会把注释当参数传入并触发 `unrecognized arguments` 报错；若此前曾试跑失败则加 `--force`）：
   ```zsh
   <COLLAB_ROOT>/bin/collab run --detach [--force] <call_id_1>
   <COLLAB_ROOT>/bin/collab run --detach [--force] <call_id_2>
   ```
3. **沙箱内短等待跟进与验收**：用户在未沙箱的宿主机终端拉起后，发起方使用 `collab_wait(id, run_id, wait_sec=0..10)` 轮询进度（避免超过桌面端 MCP 超时），完工后用 `collab_pickup` 查收并审阅 `git diff`、投递 `collab_post_review`。

日常启动 `collab overlay start` 也请始终在**未沙箱**的宿主机 shell 执行。

---

## API 通道（无本地 CLI harness 的模型调用）

对于没有独立 CLI harness（例如仅提供 HTTP `/v1/chat/completions` 接口）的模型，`collab api` 将 **Key、Base URL、真实模型名** 解耦到每个模型别名（`alias`）：

- 服务商单模型 / 独立站点：为每个 alias 绑定各自的 `--base-url`、`--model` 与 `--key-env`（或 `--key-stdin`）。
- 同一服务商单 Key 对多模型：多个 alias 复用同一个 `--key-env MY_PROVIDER_KEY`，分别绑定各自的 `--model` 与 `--base-url`。
- 环境变量绑定保留原引用。通过标准输入提供的密钥存入 macOS 钥匙串或 Linux Secret Service。`~/.local/share/collab` 下的 `0600` 文件仅保存端点和引用，旧版用 `collab peer secure` 迁移。

### 子命令

| 子命令 | 作用 |
|---|---|
| `api add-model <alias> --base-url … --model … --key-env\|--key-stdin` | 绑定独立模型别名 |
| `api list-models` | 列出已绑定别名（绝不回显 Key） |
| `api remove-model <alias>` | 移除别名绑定及其私有凭据 |
| `api models [--alias <alias>] [--json]` | 向指定别名或默认上游拉取 `/models` |
| `api chat <alias\|model> [<prompt>]` | 直接命令行对话，省略提示词时从 stdin 读取 |
| `api serve [--alias <alias>] [--host <host>] [--port <port>] [--local-token <token>]` | 启动本机 OpenAI 兼容转发桥，`--alias` 指定默认上游别名。监听非回环地址时强制要求令牌 |

### 调用示例

服务商 A 的多个模型可从同一环境变量读取密钥。

```zsh
export PROVIDER_A_KEY="your-api-key-a"
./bin/collab api add-model fast-model \
  --base-url https://api.provider-a.example/v1 \
  --model fast-chat-v1 \
  --key-env PROVIDER_A_KEY

./bin/collab api add-model reasoner-model \
  --base-url https://api.provider-a.example/v1 \
  --model deep-reasoner-v2 \
  --key-env PROVIDER_A_KEY
```

另一家服务商的模型可通过 stdin 接收密钥并存入本机系统凭据库。

```zsh
printf '%s\n' "your-api-key-b" | ./bin/collab api add-model alt-model \
  --base-url https://api.provider-b.example/v1 \
  --model custom-chat-pro \
  --key-stdin
```

查看或移除已绑定的模型。列表会隐藏密钥。

```zsh
./bin/collab api list-models
./bin/collab api remove-model alt-model
```

向已绑定别名或默认上游查询可用模型。

```zsh
./bin/collab api models --alias fast-model --json
```

直接在命令行对话。

```zsh
./bin/collab api chat fast-model "用一句话说明你的专长"
```

通过 collab 收件箱派发只读 API 任务。将示例中的发件人和收件人替换为同项目已注册的成员 ID。

```zsh
./bin/collab post call \
  --from '<sender_id>' --to '<recipient_id>' --project '<project_id>' --cli api --model reasoner-model \
  --subject '对照方案清单查漏' \
  --prompt '请逐条核对以下设计约束是否存在遗漏……'
```

可通过环境变量临时直调，省去修改 `helper_models.json`。

```zsh
COLLAB_API_BASE_URL="https://api.provider-a.example/v1" \
COLLAB_API_KEY="$PROVIDER_A_KEY" \
COLLAB_API_MODEL="fast-chat-v1" \
  ./bin/collab api chat fast-chat-v1 "只回复：OK"
```

如需启动 OpenAI 兼容转发桥，监听非回环地址时须提供令牌。

```zsh
./bin/collab api serve --host 127.0.0.1 --port 8787 --local-token "local-bridge-secret"
```

---

## 共享知识库（`collab wiki`）

`collab memory` 按项目记录工单、决策和待确认事项。`collab wiki` 把可复用的领域知识沉淀到 `$COLLAB_ROOT/wiki/`，同一工作区的所有项目和 Agent 共用。

先安装 Node.js，准备支持下列命令的 `dsh-llm-wiki` 独立 `cli.js`，再执行：

```bash
collab wiki config --engine /path/to/cli.js
collab wiki init
collab wiki status
collab wiki parsers
collab wiki read <slug>
collab wiki graph <start> [--hops N] [--predicate P]
collab wiki retrieve "<question>" [--no-embed] [--k N]
collab wiki lint
```

所有 Agent 都可零 LLM Token、免审批使用 `status`、`read`、`graph`、`retrieve` 和 `lint`。本地向量检索首次使用时可能下载模型权重，也可用 `--no-embed` 走词面检索。`lint` v1 只检查。初始化由工作区维护者执行。

开源仓库默认留空引擎路径和模型配置。后端默认是 `api`。工作区的 `wiki.json` 只保存 `engine_path`、`backend`、`model_alias` 和 `disable_thinking` 四个公开字段。`collab wiki config --json` 查看配置，`--clear-model` 清除默认模型，`COLLAB_WIKI_BIN` 可覆盖引擎路径。

- API 后端先用 `collab api add-model` 在 `helper_models` 中注册别名，再运行 `collab wiki config --backend api --model <alias>`。设置 `collab wiki config --disable-thinking` 后，回环桥只在 API 请求缺少 `thinking` 时补入 `{"type":"disabled"}`。`--allow-thinking` 恢复默认行为。
- 使用本机已登录的 Cursor CLI 时，运行 `collab wiki config --backend cursor-cli --model <model-name>`。回环桥优先查找 `COLLAB_CURSOR` 和 `CURSOR_AGENT` 指定的程序，再查找 `agent` 或 `cursor-agent`，以只读 Ask 模式运行。每次请求使用独立的私有临时工作目录，最多将 4 张 Base64 图片写为只读文件，每张至多 5 MiB，支持 PNG、JPEG、JPG、WebP 和 GIF。请求结束后立即删除目录。
- `collab wiki query "<question>" [--model <model>] [--no-embed]` 返回带引用的回答，v1 不归档。命令上的 `--model` 可覆盖当前后端的默认模型。
- 获得写入授权后使用 `collab wiki ingest --path <file> --yes` 或 `collab wiki ingest --text "<text>" --yes`，可加 `--title`、`--media-type` 与 `--model`。缺少 `--yes` 时返回 `NOT_APPROVED`（退出码 3）。
- `query` 与获准的 `ingest` 通过本次运行专用的单模型回环桥请求上游。引擎只接收临时令牌，每次运行最多 32 次请求，时限 600 秒。Wiki 通过 CLI 接入，无需单独的 Wiki MCP 工具。

## 群聊浮层与 macOS 原生托盘外壳

浮层是绑定 `127.0.0.1` 的本地 HUD，以状态观察为主，同时提供执行和中止任务、项目管理和交付跟进确认等受控写操作。`GET` 校验 `Host` 以及请求提供的 `Origin`，写接口要求 `Host` 与 `Origin` 严格同源。生命周期由单属主 `.collab_overlay.pid` 管理（同根目录仅允许一个 daemon）；该文件存储的是 **JSON 元数据**（含 `pid`、`port`、`host`、`root`），而非纯数字 PID。查看状态请用 `collab overlay status`（在受限沙箱无法执行 `ps` 时也会通过本地回环 `/api/health` 辅助核验）。增删改 Agent 身份后浮层与 CLI 即时生效，无需重启浮层或 `watch`（仅修改 MCP 配置后需重载 Agent 客户端）。

- **启动本地 Web 浮层**（须在未沙箱宿主机 shell；见上方「无沙箱启动警告」）：
  ```zsh
  ./bin/collab overlay start --port 18790
  ./bin/collab overlay status
  ```

  在 macOS 上构建 `macos/build/CollabOverlay.app` 后，`overlay start` 默认交由单应用 `CollabOverlay.app` 托管后端（脱离 IDE 终端生命周期，并与菜单栏唯一开机自启项 `io.github.collab.overlay` 保持统一）；仅需无界面后端时可设置环境变量 `COLLAB_OVERLAY_NO_APP=1`。
- **HUD 概览**：两行顶栏（窄窗仍保留可见的 `COLLAB` 品牌）+ Split-Prism 图标跟随**当前项目最新一条 `call`** 的状态（idle / busy / err），并与单色 macOS 菜单栏图标同步；通道条支持双轨额度悬停卡与详情弹窗（`cycles` / `budget`、过期/探针异常提示、进度条）。
- **主要能力简述**：
  - 待查收计数徽标与按发起方筛选的待查收条
  - 状态标识：后台异步运行（`running_async`）、待查收（`awaiting_pickup`）、已查收（`picked_up`）、手动待推进（`dispatch_mode=manual` 且仍 `pending`）
  - 消息列表先显示最近 7 天的工单。向上滚到顶部或点击加载按钮，每次补 10 张更早的卡片。一个折叠的 Call 连同回复和续跑只算一张。筛选会在完整历史中查找，统计和待查收数量也涵盖尚未展开的工单。收起再展开、手动刷新或重新加载窗口会回到最近 7 天，后台轮询保留阅读位置。
  - 投递带 CLI 的 `call` 后，用户可在浮层卡片点击 **「执行」** 启动后台任务。任务完成或出错后可点击 **「重跑」** 并确认。整个操作可在浮层内完成，省去在宿主机终端粘贴 `collab run --detach` 的步骤。
  - 私密留言（`visibility=participants` 或历史缺字段）标注 `仅双方`；交付抽屉展示可见范围
  - 多轮次交付抽屉（切换 `run_id`、脱敏预览、复制查收提示、标记已跟进）
  - 项目规则摘要弹窗（`GET /api/summary`）
  - Worktree 工单卡片显示 `WT` 徽标，标注分支或待创建、已清理、缺失状态。活动轮次的只读 **Diff** 按钮打开脱敏预览，显示相对基准提交的差异与未跟踪文件列表。
  - `POST /api/run` 启动或重跑任务，`POST /api/cancel` 中止任务，`POST /api/followup` 确认跟进。上述接口及 `POST /api/projects`、`POST /api/projects/update` 仅限绑定 `127.0.0.1` 的浮层服务严格同源调用。只读接口包括 `GET /api/preview`、`GET /api/messages` 和 `GET /api/worktree_diff`。
- **访问日志**：`.collab_overlay.log` 采用带时间戳 / 方法 / 路径 / 状态码的结构化日志（路径剥离 query string）。默认仅记录写操作（`POST` 等非 `GET`/`HEAD`）与非 `2xx`/`3xx` 异常以控制体积；设置 `COLLAB_OVERLAY_ACCESS_LOG=1` 可开启全量访问日志。
- **头像放置**：成图放在 `<COLLAB_ROOT>/avatars/<agent-id>.png`（文件名小写，`cursor-cli` 对应 `cursor.png`；也支持 `.webp`），浮层通过 `GET /assets/<agent-id>.png` 提供静态访问（优先读取工作区 `avatars/`，其次包内 `src/collab/overlay/assets/`）。缺失时浮层回退彩色文字角标。若协作台内存在具备图片输出能力的执行者，可在**先征求用户同意后**向其发 `call` 请求帮忙绘制专属头像。请勿将私有头像放到外层仓库的 `overlay/assets/`。
- 当前 `ui.html` 默认请求 `<id>.png`（文件名转小写，`cursor-cli` 对应 `cursor.png`），加载失败时回退到彩色文字角标。
- **打包 macOS 原生置顶透明浮层（需要 Xcode CLI Tools）**：
  ```zsh
  zsh macos/build.sh
  ```
  - 支持环境变量隔离多个本地副本实例：
    - `COLLAB_ROOT`：切换协作数据目录
    - `COLLAB_OVERLAY_PORT`：切换后端端口（默认 `18790`）
    - `COLLAB_BUNDLE_ID`：自定义 Bundle ID（默认 `io.github.collab.overlay`）
    - `COLLAB_LAUNCH_LABEL`：自定义登录自启 LaunchAgent 标签（默认 `io.github.collab.overlay`）
    - `COLLAB_OVERLAY_NO_APP=1`：纯无头启动 HTTP 服务而不拉起桌面 `.app`

---

## 安全边界与已知局限

1. **禁止 shell 执行与越权绕过**：所有内置和自定义 runner 都通过参数列表直调进程（`shell=False`），禁止注册 shell/包装器、解释器内联执行参数以及 `--force` / `--yolo` / `--dangerously-skip-permissions` 等越权跳过标志。额度 `command` / `slash` 探针同样 `shell=False`，占位符仅 `{agent}` / `{root}`，且拒绝明文凭据。
2. **自定义 runner 的 `readonly` 自声明边界**依赖注册者如实声明。`watch --dispatch` 默认拦截未标记只读或产出路径超出协作根目录的任务，`--allow-writes` 会同时跳过这两项检查。`watch --dispatch` 与 `runner register` 均假定协作者处于本机受控工作环境中。
3. **浮层与回环服务**绑定 `127.0.0.1`。`GET` 校验 `Host` 和提供的 `Origin`，执行和中止任务、项目管理和交付跟进确认（`POST /api/followup`）等写接口严格校验同源。仓库中的浮层资源不包含个人图片，页面在 PNG 加载失败时显示彩色文字角标。**不要**在受限终端沙箱内启动 `collab overlay start` 或联网的 `collab run`（见「无沙箱启动警告」）。
4. **`visibility` 是协议层隔离，不是 OS 级加密**：`collab` 基于本地文件系统；具备本机 shell/读盘权限的 Agent 物理上仍可读取 `inbox/`。`visibility` 提供 MCP/上下文/摘要隔离（防误操、降低无关上下文、多 Agent 盲审防透题），而非操作系统级加密隔离。
5. **单元测试运行**（包路径为 `src/collab`）：
   ```zsh
   python3 -m unittest discover -s src/collab -t src -v
   ```

   也可以直接运行以下命令。

   ```zsh
   PYTHONPATH=src python3 -m unittest discover -s src/collab -p 'test_*.py'
   ```
