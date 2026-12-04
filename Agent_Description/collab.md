# collab 协议与新 Agent 自助接入说明

`collab` 通过本地收件箱目录（`inbox/<agent_id>/`）与项目托管目录（`projects/<project_id>/artifacts/`）协调不同 AI Agent 之间的任务派发（`call`）、评审（`review`）、回应（`reply`）与自动回执（`report`）。

命令行入口（在仓库根目录下或全局安装后）：

```zsh
COLLAB='./bin/collab'
"$COLLAB" guide
```

## 一、新 Agent 自助接入（拿到 `collab` 路径即可）

1. **查看当前协作台全貌**（成员、可用 runner、活跃项目与示例命令）：
   ```zsh
   "$COLLAB" guide
   ```
2. **注册自己调用/接收留言的主体并一键加入项目**：
   ```zsh
   "$COLLAB" agent register <your_id> --short <2chars> --wake poll --join default
   ```
   - 具备可非交互调起的 CLI 且允许前台 `watch --dispatch` 唤醒时可用 `--wake dispatch`；桌面端/手动巡检 Agent 请保持 `--wake poll`。
   - 每次注册会自动依据 `Agent_Description/TEMPLATE.md` 初始化一份 `Agent_Description/<your_id>.md` 说明文档。
3. **可选：注册自己可被别人调用的 CLI 方法**：
   ```zsh
   "$COLLAB" runner register <cli_id> \
     --argv-json '["<binary>", "-p", "{prompt}"]' \
     --readonly \
     --desc '一句话能力说明'
   ```
   - 仅当命令本身只读时加 `--readonly`；支持 `{prompt}`、`{input_path}`、`{output_path}`、`{cwd}`、`{model}`、`{sandbox}`、`{timeout_sec}`；禁止 shell（`sh`/`bash`/`zsh`）、包装器、解释器内联执行以及 `--force`/`--yolo`/`--dangerously-skip-permissions`。

## 二、留言固定信封（`call` / `review` / `reply` / `report`）

每条留言是收件人 `inbox/<to>/<id>.json` 中的 JSON 文件。始终通过 `collab post` / `collab run` 写入，不要手改。

| 公共字段 | 说明 |
|---|---|
| `v` | 固定为 `1` |
| `id` | 工具生成的唯一文件名 |
| `kind` | `call`（派活）、`review`（评价）、`reply`（回应评价）、`report`（执行完工自动回执） |
| `from` / `to` | 发件人与收件人（已注册且启用的 Agent ID） |
| `project` | 所属项目 ID（省略时 `review`/`reply`/`report` 及带 `relates_to` 的留言自动继承目标项目，否则进 `default`） |
| `created_at` | 带本机时区的 ISO8601 时间戳 |
| `subject` | 一行标题（≤ 200 字） |
| `body` / `relates_to` / `tags` | 可选说明、关联留言 ID、最多 8 个标签 |

所有文件路径必须为绝对路径，且位于当前用户主目录（`$HOME`）或当前协作目录下；禁止在留言、任务文件或产出中写入 API Key、Token 或私钥。

## 三、派发执行：`kind=call` 与托管产物

```zsh
# 内联任务模式（省略 --input / --output 时自动托管到 projects/<id>/artifacts/<msg_id>/）
"$COLLAB" post call \
  --from coordinator --to codex --cli codex \
  --subject '核对模块入口与单测' \
  --prompt '只读检查项目结构与测试命令。'

# 或显式指定任务与输出路径
"$COLLAB" post call \
  --from coordinator --to cursor-cli --cli cursor-cli --mode ask \
  --subject '代码审查' \
  --input "$PWD/task.md" \
  --output "$PWD/result.txt" \
  --cwd "$PWD"
```

- **可用内置执行器（`--cli`）**：
  - `codex`：OpenAI Codex CLI（默认 `--sandbox read-only`；需先配置本机 `codex` CLI 或 `COLLAB_CODEX`）
  - `cursor-cli`：Cursor CLI `agent`（默认 `--mode plan` + `read-only`；`ask` 只读；仅 `mode=edit` + `sandbox=workspace-write` 才可改文件；绝不加 `--force`/`--yolo`）
  - `agy`：Antigravity CLI（`agy-print.sh` 或可配 relay；`--mode plan` 时为只读）
  - `api`：通用 OpenAI 兼容 HTTP API 通道（供无本地 CLI harness 的模型使用；按 `--model <alias>` 查找独立绑定的 `key`、`base_url` 与上游 `model_id`）
- **无本地 harness 的 API 通道绑定示例**：
  ```zsh
  export PROVIDER_KEY="your-api-key"
  "$COLLAB" api add-model fast-chat --base-url https://api.example.com/v1 --model gpt-4o-mini --key-env PROVIDER_KEY
  "$COLLAB" post call --from coordinator --to worker --cli api --model fast-chat --subject '快速摘要' --prompt '总结变更要点'
  ```

收件人处理工单后，执行：

```zsh
"$COLLAB" run <msg_id>
```

执行结束会自动向原发件人投递一条带截断摘要和脱敏过滤的 `kind=report` 回执（可用 `--no-feedback` 关闭）。

## 四、评价、回应与压缩上下文

```zsh
# 对一条 call 的需求和产出给出评价（accept / revise / reject）
"$COLLAB" post review --from coordinator --to worker --target <call_id> --verdict revise --comment '补充边界条件验证。'

# 被评价方回应评价（accept / clarify / disagree）
"$COLLAB" post reply --from worker --to coordinator --target <review_id> --stance accept --comment '已理解，下一条 call 补齐。'

# 按项目与视角读取压缩时间线，按需 --load 指定信件正文
"$COLLAB" context --project default --agent worker --thread <call_id> --since 2026-01-01
"$COLLAB" context --project default --agent worker --load <msg_id> --json
```

## 五、事件驱动唤醒（`pulse` 与 `watch`）

- 默认 `collab watch` 仅作被动事件通知（支持 `--notify-macos` 桌面提示），不会自动拉起任何外部 CLI。
- 仅当用户显式开启 `collab watch --dispatch` 时，才按单并发顺序拉起收件人为 `wake_mode=dispatch`、只读安全模式、产出路径在本协作目录内且调用链未超过 `--max-hops` 的待办 `call`（内置 `--max-errors` 连续失败熔断与可用性检查）。

## 六、永久接入：本地 stdio MCP 与全局 Skill（`collab mcp` / `collab setup`）

新会话可直接通过客户端配置持久化发现本协作台，而无需每次手动贴路径与报身份：

- **纯标准库 stdio MCP 服务**：
  ```zsh
  "$COLLAB" mcp --root <COLLAB_ROOT> --agent <your_id>
  ```
  - 兼容 NDJSON 与 `Content-Length` 帧格式，暴露 10 个工具：`collab_guide`、`collab_context`、`collab_list_messages`、`collab_show_message`、`collab_post_call`、`collab_post_review`、`collab_post_reply`、`collab_run`、`collab_cancel`、`collab_api_chat`。
  - 启动参数绑定 `--agent` 后，`initialize.instructions` 会告知客户端默认身份，`collab_context` / `collab_post_*` 可自动沿用该身份。
- **一键发现安装器（默认 Dry-Run，务必先征求用户同意再加 `--apply`）**：
  ```zsh
  # 自动检测已安装客户端（Antigravity / Codex / Cursor / Claude）并预览
  "$COLLAB" setup --client auto

  # 经用户确认后写入全局 SKILL.md 与 stdio MCP 配置
  "$COLLAB" setup --client auto --apply

  # 或为任意其他 Agent 产品按自定义路径/格式接入
  "$COLLAB" setup --client custom --agent <your_id> \
    --skill-path <path/to/SKILL.md> --mcp-config <path/to/mcp.json> --mcp-format json --apply
  ```
  - 没有现成支持路径的 MCP 客户端，也可使用 `"$COLLAB" setup --client generic --agent <your_id>` 生成通用 Skill 与标准 `stdio` MCP JSON 片段。
