# Changelog / 变更记录

All notable changes to Collab are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

本文件记录 Collab 的重要变更。发版时同步更新 `src/collab/__init__.py` 中的 `__version__`，并打 `v<版本号>` 标签。

## [Unreleased]

## [2.0.1] - 2026-12-30

### MCP guide and managed skills / MCP 指引与托管 Skill

- Generate the managed tool list and count from the MCP definitions. Document how to read an owner note and propose one local scene action in both installation modes.
- `collab_guide(include_scenes=true)` now summarizes visible project presets, including intentionally blank presets, and reports an empty selection. The general project list also respects scene visibility.
- 托管 Skill 按 MCP 定义列出全部 15 个工具，补齐 `collab_owner_read` 和 `intent` 的用法、权限与查收边界。旧副本的刷新方法见[接入说明](README.zh-CN.md)。
- 场景指引区分内置目录和已配置的项目。没有可见配置时明确提示。已选择「空白」的项目单独显示。通用项目列表同步限制场景配置的可见范围。

## [2.0.0] - 2026-12-30

### Workbench and direct messages / 工作台与直发

- Trace a task through its dependencies, individual runs, worktree changes and delivery reviews. Send a note, question, task or follow-up to a chosen agent on this device or a compatible paired device.
- Review the recipient and content and verify your identity for each direct send. Paired 1.0 clients keep their original job protocol. Both endpoints need 2.0 for direct messages.
- The workbench now caches small thumbnails for larger local avatars. Private pictures stay on their original device.

- 新增独立任务工作台、任务依赖、列表与看板、工作树关系图和本轮差异。执行、交付、验收和合入分别显示。
- 所有者可定向留言、排队追加、提问和提交任务。逐次核对目标、正文和权限并通过本机系统验证。已配对的升级端协商支持范围，旧端保留原有工单协议。
- 文件任务交付后可查收、复验和评审。本机工作树另行授权，跨设备交付仅留在隔离副本，不自动合入。
- 新增功能验收卡、证据校验、可重放状态测试和错误索引。运行数据、配对和系统凭据不进入源码包。
- 长时间断线后补齐已读、交付和验收回执。已过期的请求不会重新执行。消息旧页随筛选和权限变化更新。
- 本机、跨设备与混排列表初次显示近 7 天的工单。向上滚到顶部每次加载 10 张更早的卡片。自动轮询保留阅读位置，收起后展开或手动刷新回到最近 7 天。
- 工作台按顺序解码本地头像，复用小缩略图。修复部分超过 2 MiB 的有效头像只显示简称的问题。缺图时保留简称。
- 从源码试用或升级前，请阅读[兼容与备份说明](docs/release-candidate.zh-CN.md)。本次发布包含下列 1.0 阶段的跨设备协作功能。

## 1.0.0 - 2026-12-28 (integration milestone / 集成里程碑)

### Device collaboration / 跨设备协作

- Locked agents select a paired executor over SSH, dispatch, collect and review an exact round. The read-only device HUD groups retries and supports device, direction and title filters.
- 「全部项目」按时间混排本机和跨设备工单，标注所属项目。最新派单在底部，重发移到最新，回复、查收和验收保持原位。
- 新增设备、扩权和合入导出由任一参与设备经系统验证确认。Cursor 自定义任务仅写独立副本，批准导出后由发单 Agent 判断文件替换。
- Pair keys and private model credentials use the OS credential store. Outbound task text and deliverables pass through a local credential check. The video workflow measures all 120 frames before acceptance.
- Linux 浮窗支持标题双击、拖动与保存交付包。保留本机每周单窗口额度识别和 4 小时的显式工单超时上限。
- See [device setup and limits](docs/peers.zh-CN.md). Pairing and new execution actions are opt-in. Existing inboxes stay in place.

### Local scenes / 本机场景

- An opt-in video or blank preset controls which tools appear when posting a task. Each action needs a separate local confirmation. Existing projects keep their previous behavior.
- 可选视频和空白预设。逐单核对输入、执行步骤和工具版本。支持媒体探测、CPU 样片合成、独立复建和同帧审片。
- Attach each manifest and verdict to one run. An earlier report, a receipt or a retry cannot approve a newer delivery. See the [preview guide](docs/local-scenes.zh-CN.md) for workspace compatibility.
- 文件按轮次保存，查收和通过分开记录。旧客户端跳过新式工单及其回执、验收和回应。

## [0.2.0] - 2026-12-21

### Added

- **Call threads** group reports, reviews, replies and linked follow-up calls. Expand a Call to inspect past runs and their deliveries, including retries after timeouts. Threads stay open as the feed refreshes.
- **Call 分组**默认折叠。点击 Call 可查看回执、评审、回复和明确关联的后续工单，也可以逐轮查看超时重跑的交付结果。刷新时保留展开状态。

### Changed

- The macOS pill rotates status counts every five seconds. Scroll across the pill to reach every agent, then click an avatar to open its quota panel without expanding the feed. Press Esc or click outside to return.
- macOS 胶囊每 5 秒轮换任务状态。横向滚动可查看全部通道，点击头像可单独打开用量窗，按 Esc 或点击窗外即可收回。
- The HUD uses a lighter layout with clearer status labels. Stale quotas use amber bars. Older messages show the date alongside the time.
- 浮窗更新了浅色布局和状态标签。过期额度条改为琥珀色，今天以前的消息显示日期。
- The CLI, MCP server, Python package and macOS build now share one version number.
- 命令行、MCP 服务、Python 包和 macOS 构建统一使用同一版本号。

### Fixed

- Keep the title within reach when dragging the macOS window across screen edges. Expanding the pill returns to the latest activity.
- 修复 macOS 浮窗拖拽时标题栏可能移出屏幕的问题。从胶囊展开后定位到最近的活动。
- Preserve horizontal scroll position on refresh and keep long tags inside narrow cards. Hover over a clipped branch name to read it in full.
- 刷新时保留头像栏的横向滚动位置。窄窗里的长标签不再撑出卡片，悬停可查看完整分支名。

## [0.1.0] - 2026-12-14

First tagged release. 首个带版本标签的发布。

### Added

- File-backed mailbox with four message kinds (`call`, `report`, `review`, `reply`) and immutable messages.
- Ticket lifecycle: `post call`, `run` (blocking or `--detach`), `pickup` with explicit `--ack`, `followup`, `cancel`, and `post review` / `post reply`.
- Multiple runs per ticket with immutable delivery snapshots (`run_id`, `snapshot_id`).
- Agent registry (`agent register|list|enable|disable|wake|quota|rename|remove`) and custom runners (`runner register`), started from an argument list without a shell.
- Projects with members, default working directory, archive, auto-redacted summaries, and per-agent compact context (`context`).
- Message visibility (`project` or `participants`) enforced for MCP, context, and summaries.
- Stdio MCP server with 14 tools, locked and shared identity modes, bounded waits, and async escalation.
- `setup` to preview, install, or remove a skill file and MCP entry for Antigravity, Codex, Cursor, Claude, generic, and custom clients; registered skill copies with version checks.
- Git worktree isolation per ticket (`post call --worktree`, `worktree list|diff|cleanup`).
- OpenAI-compatible API channel (`api add-model|chat|serve`) with keys kept outside the workspace.
- Project memory (`memory query|record|resolve`) backed by SQLite.
- Shared wiki (`wiki`) through an external engine, with API and Cursor CLI backends.
- Quota tracking without model tokens (`quota provider|report|refresh|show`) in `builtin`, `push`, `command`, and `slash` modes.
- Inbox change detection (`pulse`, `watch`) with opt-in automatic dispatch.
- Local HUD overlay on `127.0.0.1` with ticket cards, delivery drawer, previews, worktree diff, project management, an all-projects view, and run / rerun / cancel actions.
- macOS menu-bar shell (`CollabOverlay.app`): floating panel, capsule mode toggled by double-clicking the title, and launch at login.
- `collab --version`, with the version defined once in `src/collab/__init__.py`.
- GitHub Actions running the unit tests on Linux and macOS.
- English and Chinese READMEs, an English guide, `SECURITY.md`, and this changelog.

### Changed

- The detailed Chinese documentation moved from `README.md` to `docs/guide.zh-CN.md`.

### Known limitations

- Windows is not supported.
- CLI messages and the HUD are in Chinese only.
- Integrations with Cursor, Codex, and Antigravity are experimental.

[Unreleased]: https://github.com/Zbcc0826/collab/compare/v2.0.1...HEAD
[2.0.1]: https://github.com/Zbcc0826/collab/releases/tag/v2.0.1
[2.0.0]: https://github.com/Zbcc0826/collab/releases/tag/v2.0.0
[0.2.0]: https://github.com/Zbcc0826/collab/releases/tag/v0.2.0
[0.1.0]: https://github.com/Zbcc0826/collab/releases/tag/v0.1.0
