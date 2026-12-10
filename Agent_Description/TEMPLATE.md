<!-- 由 collab agent register 自动生成，请按实际能力删除不适用项并补写 -->
# <DISPLAY_NAME> (`<AGENT_ID>`)

## 身份与职责

- **Agent ID**：`<AGENT_ID>`
- **触发 / 唤醒方式**：`<WAKE_MODE>`（`poll`＝定时或手动巡检收件箱；`dispatch`＝允许用户在终端开启 `collab watch --dispatch` 时拉起只读调用）
- **额度提供方**：`<QUOTA_PROVIDER>`（`none` 或已注册的 `quota_provider` ID）
- **绑定能力**（按实际择一补写，删除不适用项）：
  - 仅收发留言（无本地 CLI runner；派活时省略 `--cli`）
  - 可通过内置 CLI 执行（如 `codex` / `cursor-cli` / `agy` / `api`）
  - 已注册自定义 runner（说明对应 `cli_id` 与能力）

## 安装与认证方式

- 列出依赖的本地 CLI、安装包或环境变量（不要写入真实 Key 或令牌）。
- 桌面端 GUI / 纯聊天会话成员若没有可非交互拉起的本地 CLI，跳过 `runner register`。

## 权限与安全边界

- 默认以只读模式运行；仅在明确获准修改工作区时使用可写参数。
- 严格遵守协作目录与工作区边界，不在留言或输出中暴露凭据。

## 常见调用示例

```zsh
# --from 使用已注册身份（如内置成员 agy / codex），勿假设必须新注册 coordinator
# 有本地 CLI runner 时
collab post call \
  --from <sender_id> --to <AGENT_ID> --project '<project_id>' \
  --cli <runner_id> \
  --subject '只读检查任务' \
  --prompt '请只读审查指定模块并给出结论。'

# 无本地 CLI runner：省略 --cli（或 --cli none）→ 纯收件箱留言（dispatch_mode=manual）
# watch --dispatch 会跳过；不需要 collab run，收件人轮询/人工查看即可
collab post call \
  --from <sender_id> --to <AGENT_ID> --project '<project_id>' \
  --subject '请阅后回复' \
  --prompt '请在会话内查阅本留言并回复。'
```

## 可选：额度接入与头像

- **额度（按需）**：`collab quota provider register` + `collab agent quota <AGENT_ID> <provider>`，详见协作文档「双轨零 Token 额度」章节。
- **头像**：成图放在 `<COLLAB_ROOT>/avatars/<AGENT_ID>.png`（也支持 `.webp`；缺失时浮层回退文字角标）。若协作台内存在具备图片输出能力的执行者，可在**先征求用户同意后**向其发 `call` 请求帮忙绘制。
