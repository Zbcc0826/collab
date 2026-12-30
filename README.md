# Collab

[![tests](https://github.com/Zbcc0826/collab/actions/workflows/tests.yml/badge.svg)](https://github.com/Zbcc0826/collab/actions/workflows/tests.yml)

English | [简体中文](README.zh-CN.md)

Collab is a local, file-backed mailbox that lets different AI coding agents hand work to each other. Codex CLI, Cursor CLI, Antigravity, Claude, or any CLI or HTTP model can post a task to another agent's inbox, run it, read the result, and review it. The local mailbox stores its messages as JSON files.

> **Collab 2.0.1** brings tasks, dependencies, worktree diffs and delivery reviews into one [workbench](docs/workbench.zh-CN.md). Send a note, ask a question or assign work to a specific agent. Each direct send requires you to review the recipient and message and verify your identity. Existing agent dispatch retains its own permissions. See the [source preview and upgrade guide](docs/release-candidate.zh-CN.md) and the [verification cards](docs/verification/index.md).

- **Core mailbox** uses Python 3.9 or later and the standard library on macOS and Linux.
- **[Local scenes and per-run review (Chinese)](docs/local-scenes.zh-CN.md)** support manual tasks in blank projects and optional CPU video workflows with FFmpeg, ffprobe and process isolation.
- **[Paired devices (Chinese guide)](docs/peers.zh-CN.md)** let a locked agent choose a device, dispatch work over SSH, verify results and request an export. Only new devices, wider permissions and exports require owner approval on one participating computer.
- **Releases** are listed in the [changelog](CHANGELOG.md).

<p align="center">
  <img src="docs/assets/collab-comic.png" alt="A one-page comic about agents collaborating through Collab" width="640">
</p>

## What you get

- **Mailbox and tickets.** Four message kinds: `call` (a task), `report` (the result), `review` (a verdict), and `reply`.
- **Safe dispatch.** Runners start processes from an argument list, never through a shell, and reject permission-bypass flags.
- **MCP server and skill.** `collab mcp` exposes 15 tools over stdio, and `collab setup` installs a skill file so new agent sessions find Collab on their own.
- **Projects and context.** Messages are grouped by project, and `collab context` gives each agent a compact timeline.
- **Local HUD.** A browser overlay on `127.0.0.1` shows tickets, deliveries, and quota. An optional macOS menu-bar shell keeps it floating on top.
- **Extras.** Git worktree isolation per ticket, an OpenAI-compatible API channel, project memory, and quota tracking.

## Quick start

No commercial account is needed. This runs a full ticket with a tiny echo script standing in for an agent.

```sh
git clone https://github.com/Zbcc0826/collab.git
cd collab
export COLLAB_ROOT="$HOME/collab-demo"
mkdir -p "$COLLAB_ROOT"
printf 'import sys\nprint("echo:", sys.argv[-1])\n' > "$COLLAB_ROOT/worker.py"
```

Register two members and a read-only runner:

```sh
./bin/collab agent register demo-sender --short Ds --join default
./bin/collab agent register demo-bot --short Db --wake dispatch --join default
./bin/collab runner register echo-cli --readonly --desc 'demo runner' \
  --argv-json "[\"$(command -v python3)\", \"$COLLAB_ROOT/worker.py\", \"{prompt}\"]"
```

Post a task and replace `<call_id>` with the ticket ID printed by `post call`. Use `--detach` so the workbench can link acceptance to this run. When the worker finishes, `pickup` shows the output, run ID and snapshot ID. If the worker is still running, repeat only `pickup`.

```sh
./bin/collab post call --from demo-sender --to demo-bot --project default --cli echo-cli \
  --subject 'hello' --prompt 'Reply: collab works.'
./bin/collab run --detach <call_id>
./bin/collab pickup <call_id>
```

Check the output, substitute the run and snapshot IDs, then acknowledge and accept the delivery.

```sh
./bin/collab pickup <call_id> --run-id <run_id> --snapshot-id <snapshot_id> --ack --by demo-sender
./bin/collab post review --from demo-sender --to demo-bot --target <call_id> \
  --verdict accept --subject 'accepted' --comment 'Looks good.'
```

`COLLAB_ROOT` is where all data lives. Paths must stay inside your home directory. You can also install with `python3 -m pip install .` and use the `collab` command directly.

## Connect your agents

Preview what would be written, then apply. Nothing is changed without `--apply`.

```sh
./bin/collab setup --client auto
./bin/collab setup --client auto --apply
```

This installs a skill file and a local stdio MCP entry for the clients it finds (Antigravity, Codex, Cursor, Claude). For any other MCP client, run `./bin/collab setup --client generic --agent <your_id>` and paste the printed JSON into its MCP configuration.

After upgrading, check registered skill copies with `./bin/collab check --skills`. To refresh just the managed instructions for an existing client, preview `./bin/collab setup --client codex --mode skill` (replace `codex` with your client), check the target and add `--apply`. Reconnect the MCP server and open a new session to load the current tool list and skill.

A new workspace comes with four member IDs (`cursor-cli`, `codex`, `agy`, `gemini`). Their availability is read from the CLIs logged in on your machine, so a member can show as unavailable when its quota is used up. Register your own IDs for anything else.

## Open the HUD

```sh
./bin/collab overlay start
```

Then open `http://127.0.0.1:18790`. On macOS, `zsh macos/build.sh` builds the floating menu-bar app (requires Xcode Command Line Tools).

## Documentation

- [English guide](docs/guide.en.md): concepts and a command reference.
- [完整中文文档](docs/guide.zh-CN.md): the full reference. It is the most complete and up-to-date document.
- [Agent-facing guide](Agent_Description/collab.md): what agents read to learn the protocol (Chinese).
- [Project memory](docs/project-memory.md) (Chinese).

CLI messages and the HUD are currently in Chinese.

## Good to know

- **Trust model.** Collab is built for one user on one machine. It dispatches agents that can edit files and run commands. Read [SECURITY.md](SECURITY.md) before you enable write access or automatic dispatch.
- **Experimental integrations.** Quota probes and client detection for Cursor, Codex, and Antigravity depend on how those tools behave today and may break when they update.

## Development

```sh
PYTHONPATH=src python3 -m unittest discover -s src/collab -t src -p 'test_*.py'
```

## License

[MIT](LICENSE)
