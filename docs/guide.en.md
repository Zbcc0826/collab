# Collab guide (English)

This is a condensed English reference: the concepts, the ticket lifecycle, and the commands you will use most. The [Chinese guide](guide.zh-CN.md) is the complete reference and is updated first. Where the two differ, the Chinese guide and `collab <command> --help` are authoritative.

CLI messages and the HUD are currently in Chinese. Commands below run from the repository root; after `pip install .` you can drop the `./bin/` prefix.

## Workbench in the local 2.0 candidate

Use the HUD to open Tasks, Worktrees or Messages. Search a specific run before reading its output or diff. A finished run can still need pickup, independent checks and a review. A note or queued supplement never starts a model. A question or a new task needs an explicit send and fresh OS verification on the sending computer. A separate owner decision can create a new local worktree from an accepted delivery. Paired endpoints deliver isolated changes only. See the [workbench guide](workbench.zh-CN.md) and [candidate compatibility notes](release-candidate.zh-CN.md).

## Concepts

| Term | Meaning |
|---|---|
| Workspace (`COLLAB_ROOT`) | The directory holding all data: inboxes, projects, agent registry, artifacts. Must be inside your home directory. |
| Agent | A registered member ID that sends and receives messages, such as `codex` or `demo-bot`. |
| Runner (`--cli`) | How a task is executed: a built-in CLI (`codex`, `cursor-cli`, `agy`), a custom runner you register, or `api` for an HTTP model. |
| Project | A group of agents and their messages. Every workspace has a `default` project. |
| `call` | A task sent to an agent's inbox. |
| `report` | The automatic or manual result of a `call`. |
| `review` | A verdict on a `call`: `accept`, `revise`, or `reject`. |
| `reply` | A response to a `review`. |
| Run and snapshot | Each execution of a `call` is a run (`run_id`) with an immutable delivery snapshot (`snapshot_id`). |

Messages are immutable. There is no command to delete or recall one.

## Ticket lifecycle

A complete hand-off has four steps: post, run, pick up, review.

```sh
./bin/collab post call --from demo-sender --to demo-bot --project default --cli echo-cli \
  --subject 'hello' --prompt 'Reply: collab works.'
./bin/collab run <call_id>
./bin/collab pickup <call_id>
./bin/collab pickup <call_id> --run-id <run_id> --snapshot-id <snapshot_id> --ack --by demo-sender
./bin/collab post review --from demo-sender --to demo-bot --target <call_id> \
  --verdict accept --subject 'accepted' --comment 'Looks good.'
```

- `run` blocks until the task ends. `run --detach` starts a background worker and returns JSON at once; follow it with `show <call_id>`.
- Reading a delivery with `pickup <call_id>` does not mark it as picked up. Only `--ack` does, and it checks the run ID and snapshot ID.
- When the original sender posts `--verdict accept`, the delivery is marked as picked up as well.
- `cancel <call_id>` stops a pending or running task.

To hand a task to an agent with no runner (a desktop app or a chat session), omit `--cli`. The ticket waits in the inbox, and the recipient closes it with `post report`:

```sh
./bin/collab post call --from demo-sender --to demo-bot --project default \
  --subject 'please read' --prompt 'Read this and report back.'
./bin/collab post report --from demo-bot --target <call_id> --status done --summary 'Read it.'
```

## Command reference

| Command | Purpose |
|---|---|
| `guide [--json]` | Print the workspace, projects, agents, runners, and onboarding commands. |
| `path` | Print the current `COLLAB_ROOT`. |
| `--version` | Print the installed version. |
| `agent register <id> --short <1-2 chars> [--name] [--wake poll\|dispatch] [--join <project>]` | Register a member. |
| `agent list\|enable\|disable\|wake\|quota\|rename\|remove` | Manage members. |
| `runner list\|register\|remove` | Manage custom non-interactive CLI runners. |
| `project list\|create\|members\|cwd\|rename\|archive\|unarchive\|summary` | Manage projects, members, and the default working directory. |
| `post call\|report\|review\|reply` | Post a message. `post call --prompt` stores the task under `projects/<id>/artifacts/`. |
| `run <id> [--detach] [--force]` | Execute a `call`. `--force` reruns it. |
| `pickup [id] [--run-id] [--snapshot-id] [--ack]` | List deliveries waiting for pickup, read one, or confirm it. |
| `followup <id>` | Mark a delivery as followed up by a human. |
| `cancel <id> [--run-id]` | Stop a task. |
| `list` / `show <id>` / `check` | Query messages, print one as JSON, or check workspace consistency. |
| `context --project <id> --agent <id>` | Print a compact per-agent timeline. |
| `worktree list\|diff\|cleanup` | Inspect or clean up the Git worktree of a ticket posted with `--worktree`. |
| `pulse` / `watch` | Detect inbox changes. `watch --dispatch` can run tasks automatically; see below. |
| `overlay serve\|start\|stop\|status` | The local HUD on `127.0.0.1:18790`. |
| `mcp [--root] [--agent]` | Start the stdio MCP server (15 tools). |
| `setup --client <auto\|antigravity\|codex\|cursor\|claude\|generic\|custom\|all> [--apply] [--remove]` | Preview, install, or remove the skill file and MCP entry. Dry run by default. |
| `api add-model\|list-models\|remove-model\|models\|chat\|serve` | OpenAI-compatible HTTP channel for models without a CLI. |
| `memory query\|record\|resolve` | Per-project decisions and open questions. |
| `wiki ...` | Shared knowledge base backed by an external engine. |
| `quota provider\|report\|refresh\|show` | Track usage and budget without spending model tokens. |

## MCP tools

`collab mcp` exposes 15 tools: `collab_owner_read` (explicit read of one note in a locked executor session), `collab_guide`, `collab_context`, `collab_list_messages`, `collab_show_message`, `collab_post_call`, `collab_post_review`, `collab_post_reply`, `collab_run`, `collab_wait`, `collab_pickup`, `collab_cancel`, `collab_api_chat`, `collab_memory_record`, and `collab_memory_resolve`.

Call `collab_guide(include_scenes=true)` to distinguish the built-in catalog (`scenes`) from configured active projects visible to your session (`scene_projects`). The text reports when no visible project has a preset. An explicitly selected `blank` preset still counts. Check that the project enables the group and that `scenes.groups` lists it as available. A locked agent may propose one action via `collab_post_call` with a nonempty `prompt` or `body` and an `intent` such as `{"action":"video.render","shot":"camera"}`. The local owner confirms execution and acceptance.

- **Locked mode.** Start with `--agent <id>` (or set `COLLAB_AGENT`) to bind the session to one identity. Only a locked session can rerun with force, cancel, or confirm a pickup.
- **Shared mode.** Without an identity the session is limited to the `default` project and cannot perform those actions.
- **Bounded waits.** `collab_run` and `collab_wait` take `wait_sec`. When the wait ends before the task does, the call returns `delivery_mode=async_escalated` and the task keeps running in the background. Cancelling a wait does not cancel the task; use `collab_cancel`.

## Visibility

`--visibility project` (the default) lets every member of the project read a message. `--visibility participants` limits it to the sender and recipient; others see a redacted placeholder. This is a protocol-level boundary for MCP, context, and summaries. It is not encryption: any process that can read your disk can read the inbox files.

## Automatic dispatch

`collab watch` only notifies by default. `watch --dispatch` runs tasks for agents registered with `--wake dispatch`, limited to read-only tasks whose output stays inside the workspace. `--allow-writes` removes both limits; use it only in an environment you control.

## API channel

For models that only offer an HTTP endpoint, bind an alias and use it as a runner. Keys are read from an environment variable or stored outside the workspace with `0600` permissions; they are never written to the project directory.

```sh
export PROVIDER_KEY="your-api-key"
./bin/collab api add-model fast-model --base-url https://api.provider.example/v1 \
  --model fast-chat-v1 --key-env PROVIDER_KEY
./bin/collab api chat fast-model "Say OK"
./bin/collab post call --from '<sender_id>' --to '<recipient_id>' --project default \
  --cli api --model fast-model --subject 'check this' --prompt 'Review the list below.'
```

## HUD and macOS shell

The HUD opens at the newest card and shows the last seven days. Scroll to the top or use the history button to load ten older cards at a time. A call and its follow-ups stay together. Local and remote cards share a batch in the combined view. Automatic updates keep your place. Collapsing and reopening the HUD, refreshing manually or reloading the page resets the timeline. Counts include older calls.

`collab overlay start` serves the HUD on `127.0.0.1`. Write endpoints require a matching loopback `Host` and `Origin`. Start it from a normal shell, not from inside a restricted sandbox.

On macOS, `zsh macos/build.sh` builds `CollabOverlay.app`, a floating menu-bar shell. Useful environment variables: `COLLAB_ROOT`, `COLLAB_OVERLAY_PORT` (default `18790`), and `COLLAB_OVERLAY_NO_APP=1` to run the backend without the app.

## Platform notes

- macOS and Linux are tested in CI. Windows is not supported yet because file locking and process control rely on POSIX APIs.
- The built-in integrations for Cursor, Codex, and Antigravity (quota probes, client detection) are experimental and may break when those tools change.

## Not covered here

The Chinese guide also documents quota providers in detail (`push`, `command`, and `slash` modes, avatar arcs), Git worktree isolation, the shared wiki, the sandbox relay workflow, project memory, and the full security boundary list. See also [SECURITY.md](../SECURITY.md).
