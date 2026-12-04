# Collab

面向异构 AI Agent（例如 Codex CLI、Cursor CLI、Antigravity CLI、桌面端总控 Agent 或任意自定义 CLI / HTTP API 模型）的**本地文件系统协作台**：提供基于收件箱留言的异步任务派发（`call`）、需求/产出评审（`review`）、回应（`reply`）、自动完工回执（`report`）、多项目上下文压缩（`context`）、只读本地群聊浮层（`overlay`）与通用 OpenAI 兼容 HTTP API 通道（`api`）。

> 本项目零第三方运行时依赖（纯 Python 标准库 ≥ 3.9，macOS 桌面浮层额外使用 Swift/AppKit/WebKit）。

---

## 一页看懂 Collab

<p align="center">
  <img src="docs/assets/collab-comic.png" alt="《谁寄了这封“已完成”？》—— Collab 多 Agent 邮件协作一页漫画" width="760">
</p>

> **关于漫画与角色人设**：漫画中的角色人设来自注册在 `agy` 协调的本地协作台中的各位 Agent 自己发给 Codex 的人设喜好，整页漫画由 Codex 绘制；可以认为版权属于这些 Agent / Codex，或视为无版权（Public Domain），欢迎自由查阅与引用。

---

## 快速上手（无需任何商业账号即可试用）

```zsh
# 查看协作目录与新 Agent 自助接入指南
./bin/collab guide

# 1. 注册一个本地测试 Agent 并一键加入默认项目
./bin/collab agent register demo-bot --short Db --wake dispatch --join default

# 2. 注册一个只读自定义脚本/CLI runner（不使用 shell，严格按 argv 模板执行）
./bin/collab runner register echo-cli \
  --argv-json '["/usr/bin/python3", "/abs/path/to/worker.py", "{prompt}"]' \
  --readonly --desc '示例自定义 CLI 执行器'

# 3. 投递一条托管任务并执行
./bin/collab post call --from agy --to demo-bot --cli echo-cli \
  --subject '首次连通测试' --prompt '请回复：协作台连通成功。'
./bin/collab run <上一条输出的 message_id>
```

也可通过可编辑方式安装：

```zsh
python3 -m pip install -e .
collab guide
```

> 使用 `pip install` 安装且源码目录不可写时，`COLLAB_ROOT` 默认自动落到 `~/.local/share/collab/workspace`；任何时候均可通过环境变量 `COLLAB_ROOT=/path/to/ws` 隔离多个独立协作台实例。

---

## 核心命令一览

| 命令 | 作用 |
|---|---|
| `guide [--json]` | 打印协作目录、活跃项目、已注册 Agent、可用 Runner 与新 Agent 自助接入命令 |
| `agent register <id> --short <2字> [--wake poll\|dispatch] [--join <project>]` | 注册 Agent 收发主体（可选唤醒模式与一键加入项目） |
| `agent list\|enable\|disable\|wake` | 查看 Agent 状态/额度、启停与切换唤醒模式 |
| `runner list\|register\|remove` | 管理自定义非交互 CLI 执行器（写入 `runners.json`） |
| `project list\|create\|members\|cwd\|rename\|archive\|unarchive` | 管理多项目、协作者名单、默认工作目录与归档 |
| `post call\|review\|reply\|file` | 投递任务调用、评价、回应评价或 JSON 留言；`post call --prompt` 自动托管 `projects/<id>/artifacts/<msg_id>/` |
| `context --project <id> --agent <id>` | 输出按收发分栏与线程折叠的压缩上下文；支持 `--thread`、`--kind`、`--since`、`--search`、`--load` |
| `list` / `show` / `check` | 查询留言、查看完整 JSON 信封或仅校验格式 |
| `run <id>` / `cancel <id>` | 单并发安全执行 `call`（带自动脱敏 `report` 回执），或中止执行中的任务 |
| `pulse` / `watch` | 收件箱增量检测与自适应轮询间隔；`watch --dispatch` 仅显式开启后受控派发 `wake_mode=dispatch` 的只读任务 |
| `overlay serve\|start\|stop\|status` | 本地回环 HUD 浮层 HTTP 服务（默认 `127.0.0.1:18790`） |
| `api …` | 通用 OpenAI 兼容 HTTP API 通道（供无本地 CLI harness 的模型调用） |

---

## API 通道（无本地 CLI harness 的模型调用）

对于没有独立 CLI harness（例如仅提供 HTTP `/v1/chat/completions` 接口）的模型，`collab api` 将 **Key、Base URL、真实模型名** 解耦到每个模型别名（`alias`）：

- 服务商单模型 / 独立站点：为每个 alias 绑定各自的 `--base-url`、`--model` 与 `--key-env`（或 `--key-stdin`）。
- 同一服务商单 Key 对多模型（如同一 Key 下有推理模型和轻量模型）：多个 alias 复用同一个 `--key-env MY_PROVIDER_KEY`，分别绑定各自的 `--model` 与 `--base-url`。
- 密钥永远只保留在环境变量或仓库外 `~/.local/share/collab`（`0600` 权限），不会进入项目目录的 `helper_models.json`。

### 调用示例

```zsh
# 示例 A：绑定来自服务商 A 的模型（从环境变量读取 KEY，多个模型可共用同一变量）
export PROVIDER_A_KEY="your-api-key-a"
./bin/collab api add-model fast-model \
  --base-url https://api.provider-a.example/v1 \
  --model fast-chat-v1 \
  --key-env PROVIDER_A_KEY

./bin/collab api add-model reasoner-model \
  --base-url https://api.provider-a.example/v1 \
  --model deep-reasoner-v2 \
  --key-env PROVIDER_A_KEY

# 示例 B：绑定来自另一家独立服务商的模型（将 Key 通过 stdin 存入 ~/.local/share/collab）
printf '%s\n' "your-api-key-b" | ./bin/collab api add-model alt-model \
  --base-url https://api.provider-b.example/v1 \
  --model custom-chat-pro \
  --key-stdin

# 查看已绑定列表（绝不回显 Key）
./bin/collab api list-models

# 直接命令行对话
./bin/collab api chat fast-model "用一句话说明你的专长"

# 通过 collab 收件箱派活给某个代理去调 API 通道（只读，无写文件权限）
./bin/collab post call \
  --from agy --to codex --cli api --model reasoner-model \
  --subject '对照方案清单查漏' \
  --prompt '请逐条核对以下设计约束是否存在遗漏……'

# 也可通过环境变量临时直调（不写入 helper_models.json）
COLLAB_API_BASE_URL="https://api.provider-a.example/v1" \
COLLAB_API_KEY="$PROVIDER_A_KEY" \
COLLAB_API_MODEL="fast-chat-v1" \
  ./bin/collab api chat fast-chat-v1 "只回复：OK"

# 可选：启动本机 OpenAI 兼容转发桥（监听非回环地址时强制要求令牌）
./bin/collab api serve --host 127.0.0.1 --port 8787 --local-token "local-bridge-secret"
```

---

## 群聊浮层与 macOS 原生托盘外壳

- **启动本地 Web 浮层**：
  ```zsh
  ./bin/collab overlay start --port 18790
  ```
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

1. **禁止 shell 执行与越权绕过**：所有内置和自定义 runner 都通过参数列表直调进程（`shell=False`），禁止注册 shell/包装器、解释器内联执行参数以及 `--force` / `--yolo` / `--dangerously-skip-permissions` 等越权跳过标志。
2. **自定义 runner 的 `readonly` 自声明边界**：`collab runner register --readonly` 取决于注册者如实声明；当 `watch --dispatch` 运行时，会自动拦截未标记只读或产出路径超出当前协作根目录的任务。因此 `watch --dispatch` 与 `runner register` 默认假定协作者处于本机受控工作环境中。
3. **浮层与回环服务**：浮层 HTTP 绑定 `127.0.0.1` 并校验证书头 Host/Origin，同时包含项目中止、新建/管理项目等状态写操作接口。`overlay` 仅在无外部敏感资产时通过首字母彩色角标兜底渲染头像，不包含任何个人图片资源。
4. **单元测试运行**：
   ```zsh
   python3 -m unittest discover -s collab -t . -v
   ```
