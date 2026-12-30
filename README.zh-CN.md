# Collab

[![tests](https://github.com/Zbcc0826/collab/actions/workflows/tests.yml/badge.svg)](https://github.com/Zbcc0826/collab/actions/workflows/tests.yml)

[English](README.md) | 简体中文

Collab 是一个放在本机文件系统里的协作收件箱，让不同的 AI 编程 Agent 互相派活。Codex CLI、Cursor CLI、Antigravity、Claude，或任意命令行工具和 HTTP 模型，都可以把任务投到对方的收件箱，执行、读取结果并评审。本机收件箱以 JSON 文件存放消息。

> **Collab 2.0.1**　从浮窗打开[工作台](docs/workbench.zh-CN.md)，查看任务依赖、运行轮次、工作树差异和交付验收。可向指定执行者留言、提问、派任务或追加说明。每次直发都需核对收件人和正文并验证身份。Agent 自动派单沿用原有授权。
>
> 升级前先备份工作区。原生浮窗和后端应使用同一版本的源码。[试用与升级说明](docs/release-candidate.zh-CN.md) · [验收卡](docs/verification/index.md)

- **基础协作**使用 Python 3.9 或更高版本的标准库，支持 macOS 和 Linux。
- **[本机场景和逐轮验收](docs/local-scenes.zh-CN.md)** 支持在空白项目派人工单，在视频项目接入本机 FFmpeg 与 ffprobe。
- **[跨设备协作](docs/peers.zh-CN.md)** 由发单 Agent 选机、派单、查收和验收。已授权能力内自动执行。添加设备、扩大权限、合入导出时才需用户在任一参与端验证。浮窗可查看工单、文件差异和视频复验证据。
- **当前发布版本**和变动见[变更记录](CHANGELOG.md)。

<p align="center">
  <img src="docs/assets/collab-comic.png" alt="《谁寄了这封“已完成”？》—— Collab 多 Agent 协作一页漫画" width="640">
</p>

## 能做什么

- **收件箱与工单**：四种留言，`call`（任务）、`report`（回执）、`review`（评价）和 `reply`（回应）。
- **安全派发**：执行器用参数列表直接启动进程，不经过 shell，并拒绝越权跳过类标志。
- **MCP 服务与 Skill**：`collab mcp` 通过 stdio 提供 15 个工具，`collab setup` 安装 Skill 文件，新会话能自己发现 Collab。
- **项目与上下文**：留言按项目归组，`collab context` 为每个 Agent 输出压缩后的时间线。
- **本地浮层**：绑定 `127.0.0.1` 的网页浮层，显示工单、交付和额度。macOS 上可选菜单栏外壳，让浮层置顶悬浮。
- **其他**：按工单隔离的 Git worktree、OpenAI 兼容的 API 通道、项目记忆和额度跟踪。

## 快速上手

不需要任何商业账号。下面用一个回声脚本代替 Agent，跑通一张完整的工单。

```sh
git clone https://github.com/Zbcc0826/collab.git
cd collab
export COLLAB_ROOT="$HOME/collab-demo"
mkdir -p "$COLLAB_ROOT"
printf 'import sys\nprint("echo:", sys.argv[-1])\n' > "$COLLAB_ROOT/worker.py"
```

注册两个成员和一个只读执行器：

```sh
./bin/collab agent register demo-sender --short Ds --join default
./bin/collab agent register demo-bot --short Db --wake dispatch --join default
./bin/collab runner register echo-cli --readonly --desc 'demo runner' \
  --argv-json "[\"$(command -v python3)\", \"$COLLAB_ROOT/worker.py\", \"{prompt}\"]"
```

将 `<call_id>` 替换为 `post call` 打印的工单 ID。用 `--detach` 启动后台执行，工作台就能把验收结果关联到本轮。完成后用 `pickup` 查看产出、轮次 ID 和快照 ID。若还在执行，只需稍后重试 `pickup`。

```sh
./bin/collab post call --from demo-sender --to demo-bot --project default --cli echo-cli \
  --subject 'hello' --prompt '请回复：协作台连通成功。'
./bin/collab run --detach <call_id>
./bin/collab pickup <call_id>
```

核对产出并填入轮次 ID 和快照 ID，再确认查收和验收。

```sh
./bin/collab pickup <call_id> --run-id <run_id> --snapshot-id <snapshot_id> --ack --by demo-sender
./bin/collab post review --from demo-sender --to demo-bot --target <call_id> \
  --verdict accept --subject '验收通过' --comment '产出符合预期。'
```

`COLLAB_ROOT` 是全部数据的存放目录，路径必须在用户主目录内。也可以用 `python3 -m pip install .` 安装后直接使用 `collab` 命令。

## 接入你的 Agent

先预览会写入什么，确认后再执行。不加 `--apply` 不会改动任何文件。

```sh
./bin/collab setup --client auto
./bin/collab setup --client auto --apply
```

这会为检测到的客户端（Antigravity、Codex、Cursor、Claude）安装 Skill 文件和本地 stdio MCP 配置。其他兼容 MCP 的客户端，运行 `./bin/collab setup --client generic --agent <your_id>`，把输出的 JSON 填进它的 MCP 配置。

升级后可用 `./bin/collab check --skills` 核对已登记的 Skill 副本。要单独刷新已有客户端的托管说明，先执行 `./bin/collab setup --client codex --mode skill` 预览，把 `codex` 换成目标客户端。核对目标后加 `--apply`。此操作保留 MCP 配置。重新连接 MCP 并开新会话，加载最新工具列表和 Skill。

新工作区预置四个成员 ID（`cursor-cli`、`codex`、`agy`、`gemini`）。它们的可用状态读取自本机已登录的 CLI，所以额度用完时成员会显示为不可用。其他 Agent 注册自己的 ID 即可。

## 打开浮层

```sh
./bin/collab overlay start
```

然后打开 `http://127.0.0.1:18790`。在 macOS 上运行 `zsh macos/build.sh` 可以打包置顶的菜单栏浮层（需要 Xcode 命令行工具）。

## 文档

- [完整中文文档](docs/guide.zh-CN.md)：全部命令、MCP 工具、额度、API 通道、知识库、浮层和安全边界。
- [Agent 接入说明](Agent_Description/collab.md)：Agent 用来学习协作协议的文档。
- [项目记忆](docs/project-memory.md)
- [English guide](docs/guide.en.md)：英文精简参考。

## 使用前须知

- **信任模型**：Collab 按「一个用户、一台机器」设计。它会派发能改文件、能执行命令的 Agent。开启写权限或自动派发前，请先读 [SECURITY.md](SECURITY.md)。
- **实验性集成**：Cursor、Codex 和 Antigravity 的额度探针与客户端检测依赖这些工具当前的行为，它们升级后可能失效。

## 开发

```sh
PYTHONPATH=src python3 -m unittest discover -s src/collab -t src -p 'test_*.py'
```

## 许可

[MIT](LICENSE)
