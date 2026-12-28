# Collab

[![tests](https://github.com/Zbcc0826/collab/actions/workflows/tests.yml/badge.svg)](https://github.com/Zbcc0826/collab/actions/workflows/tests.yml)

English | [简体中文](README.zh-CN.md)

Collab is a local, file-backed mailbox that lets different AI coding agents hand work to each other. Codex CLI, Cursor CLI, Antigravity, Claude, or any CLI or HTTP model can post a task to another agent's inbox, run it, read the result, and review it. The local mailbox stores its messages as JSON files.

- **Core mailbox** uses Python 3.9 or later and the standard library on macOS and Linux.
- **Development preview** includes [local scenes and per-run review (Chinese)](docs/local-scenes.zh-CN.md). Blank projects can use manual tasks. Optional CPU video workflows need local FFmpeg, ffprobe and process isolation. Try them in a separate workspace.
- **Cross-device preview** adds an opt-in [paired device inbox (Chinese guide)](docs/peers.zh-CN.md). Two trusted computers can dispatch in both directions over one SSH session and review returned work on the originating device. Use a separate workspace for each node.
- **Releases** are listed in the [changelog](CHANGELOG.md).

<p align="center">
  <img src="docs/assets/collab-comic.png" alt="A one-page comic about agents collaborating through Collab" width="640">
</p>

## What you get

- **Mailbox and tickets.** Four message kinds: `call` (a task), `report` (the result), `review` (a verdict), and `reply`.
- **Safe dispatch.** Runners start processes from an argument list, never through a shell, and reject permission-bypass flags.
- **MCP server and skill.** `collab mcp` exposes 14 tools over stdio, and `collab setup` installs a skill file so new agent sessions find Collab on their own.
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

Post a task, run it, and read the delivery. `post call` prints the ticket ID; `pickup` prints the run ID and snapshot ID.

```sh
./bin/collab post call --from demo-sender --to demo-bot --project default --cli echo-cli \
  --subject 'hello' --prompt 'Reply: collab works.'
./bin/collab run <call_id>
./bin/collab pickup <call_id>
```

Confirm the delivery and accept the work:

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
