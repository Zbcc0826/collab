# Changelog / 变更记录

All notable changes to Collab are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/). While the version is 0.x, minor releases may change commands and file formats.

本文件记录 Collab 的重要变更。版本号遵循语义化版本；0.x 阶段的次版本可能调整命令和文件格式。发版时同步更新 `src/collab/__init__.py` 里的 `__version__`，并打 `v<版本号>` 标签。

## [Unreleased]

### Changed

- macOS overlay: clicking an agent avatar on the collapsed pill now grows the window toward the expand direction and shows only the quota panel. Clicking outside it (including other apps), clicking the same avatar again, pressing Esc, or clicking × returns to the pill. 收起状态点头像：窗口朝展开方向长出，只显示用量窗；点窗外、再点同一头像、按 Esc 或点 × 收回胶囊。

- Overlay: messages from before today now show the date next to the time (`12-14 13:32:41`; the year is added for earlier years). 今天之前的消息在时间前显示日期，跨年再加年份。

### Fixed

- Overlay: long tags such as the worktree branch badge are now truncated inside the card at narrow widths; the full branch name is in the tooltip. 窄窗口下长标签（如 Worktree 分支标记）在卡片内省略，完整分支名见悬停提示。
- macOS overlay: expanding from the pill now lands on the newest message instead of the middle of the feed. 从胶囊展开后落到最新一条消息。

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

[Unreleased]: https://github.com/Zbcc0826/collab/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Zbcc0826/collab/releases/tag/v0.1.0
