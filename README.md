# CLI Agent Runner

CLI Agent Runner is an MCP server that runs over stdio. It sends tasks to AI CLIs on the local computer or a registered SSH node, including Codex, Copilot, Antigravity, Doubao, Claude Code, and CodeBuddy. The caller chooses the CLI, model, and reasoning effort, then decides how to verify and use the result.

## First-time setup and CLI detection

When you first connect to the ordinary server, you can run jobs locally, set up SSH nodes, or decide later. Runner keeps existing node registrations. It registers an SSH host only after you select it.

Call `agent_nodes` with `{"action":"inventory"}` to check the local machine. To include every enabled SSH node, use the following request.

```json
{"action":"inventory","node":"all"}
```

Runner supports 13 CLI adapters. Each machine's installed executables, versions, sign-in state, and permissions determine which CLIs you can use there. The ordinary server and the standalone collector refresh the inventory every 60 seconds while running.

[First-time setup](SSH-NODES.md#first-time-setup) · [Read the CLI inventory](SSH-NODES.md#check-available-clis) · [Set up and verify SSH nodes](SSH-NODES.md)

## Usage and account quotas across nodes

The ordinary server runs jobs locally by default. Use `agent_nodes` to check the CLI, working directory, and permissions on a remote machine. Pass its name as `node` to `agent_models` or `agent`. Every new remote job requires an explicit `mode`.

Use `agent_usage` to check job usage and account quotas. Runner refreshes supported quotas every 60 seconds. To refresh the local machine and all enabled SSH nodes immediately, call `agent_usage` with the following arguments.

```json
{"node":"all","refresh":true}
```

- **Codex** quotas appear once in `accounts` when Runner verifies that multiple nodes share the same service, user, and workspace. Each node's `quota_ref` points to that entry. Job counts and budgets remain separate for each node.
- **Antigravity** reports the remaining five-hour and weekly quotas for each model group.
- **Copilot** quota snapshots retain the latest remaining amount even when the CLI reports a reset time in the past. Runner flags that timestamp as unreliable.
- **Doubao and CodeBuddy** report usage from job results. Runner cannot query their account quotas separately. CodeBuddy session totals appear under `usage.session_costs`.

Use `agent_manage` to pause or resume dispatch and set budgets. See [Usage, background collection, and budgets](USAGE.md). Directory mode provides only the local, read-only tools `agent` and `agent_models`.

After upgrading, reconnect your MCP client and check `serverInfo.version` in the initialization response to confirm which version is running.

## Installation

For any macOS host that can start a local stdio MCP server, use the locked, read-only package. It includes setup for Antigravity, CodeBuddy Code, WorkBuddy, Doubao Work, and DeepSeek Harness, plus a sample task you can use to check the connection. [Local MCP installation](https://github.com/wangtao9090/cli-agent-runner/blob/main/packaging/HOSTS.md)

WorkBuddy Desktop 5.12.3 and Doubao Work 2.38.20 were tested on macOS with the `plugins-v0.8.2` package and a signed-in Codex CLI. Both dispatched a real read-only background task, retrieved its result by job ID, and continued it using the same session ID.

### Ordinary server and Claude Desktop extension

The ordinary server targets macOS and requires Python 3.11 or later. Install and sign in to the CLIs you plan to use. The Antigravity executable is named `agy`. On the local machine, established adapters default new jobs to `full` when the caller omits `mode`. Experimental adapters require an explicit mode.

Run these commands from the source repository root.

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
repo=$(pwd -P)
claude mcp add --scope user cli-agent-runner -- "$repo/.venv/bin/python" "$repo/server.py"
codex mcp add cli-agent-runner -- "$repo/.venv/bin/python" "$repo/server.py"
```

When upgrading from `ai-crew` 0.6.x, rename the existing server registration in Claude Code and Codex to `cli-agent-runner`. Reuse your launch command, checkout path, and environment variables. Update any project permissions that refer to the full tool names. In Claude Code, these are `mcp__cli-agent-runner__agent` and `mcp__cli-agent-runner__agent_models`. Open a new client session to load the renamed server.

Reuse your data directory across an upgrade to keep existing job IDs and sessions. You can resume with the original CLI, session ID, and effective working directory.

For Claude Desktop, install [`cli-agent-runner-0.12.1.mcpb`](dist/cli-agent-runner-0.12.1.mcpb). If you have the `ai-crew` extension installed, disable it before installing the new one. The bundle includes the server and its dependency declaration. Install `uv` before opening it so the extension can start the server and resolve its Python dependencies.

Run `bash build-mcpb.sh build/mcpb-check` to rebuild into a separate folder and `.venv/bin/python -m unittest discover -s tests -v` to run the offline tests.

## Read-only plugins for Claude Code and Codex

Install either plugin from the [GitHub marketplace](https://github.com/wangtao9090/cli-agent-runner/tree/plugin-distribution). The plugins use read-only task permissions, separate state, and the same Python dependency lock.

To build the plugins for local development, run the following commands.

```bash
python3.11 build-directory-plugins.py
claude plugin validate --profile directory build/directory-plugins/claude
claude --plugin-dir build/directory-plugins/claude
```

For Codex, add the built marketplace and install its plugin:

```bash
codex plugin marketplace add ./build/directory-plugins
codex plugin add cli-agent-runner@cli-agent-runner-local
```

Select the local CLIs the plugin may use before dispatching a task. [Directory plugin setup](https://github.com/wangtao9090/cli-agent-runner/blob/main/packaging/README.md)

## Try the offline demo

From a source checkout after installing the requirements above, run:

```bash
.venv/bin/python examples/offline_demo.py
```

The demo starts the real MCP server with a simulated Codex CLI and temporary data. It lists a model, dispatches a read-only background job, retrieves the result by job ID, then sends a follow-up using the returned session ID. The demo uses no model account or API key.

For a real run, install and sign in to the CLI you want to use, then try the read-only example below. [Demo source](https://github.com/wangtao9090/cli-agent-runner/tree/main/examples)

## Experimental CLIs

These adapters are **untested with real accounts**. They are available in the ordinary server and require explicit `read`, `write`, or `full` mode for new jobs. Install and authenticate with the selected CLI before using it. They can return a native session ID for follow-ups after successful runs.

| Agent ID | CLI executable | Account setup or model selection |
| --- | --- | --- |
| `qwen` | `qwen` | Sign in through Qwen Code and use its native model ID. |
| `kimi` | `kimi` | Use the current Kimi Code CLI with ACP. Set `KIMI_CODE_HOME` to `<runner data directory>/profiles/kimi` when signing in. |
| `trae` | `traecli` | Use TRAE CLI 2.0. Use its interactive `/model` list to find model IDs. |
| `opencode` | `opencode` | Use a stable OpenCode 2.x version starting at 2.2.6. Model IDs use `provider/model`. |
| `kiro` | `kiro-cli` | Use a stable Kiro CLI 3.x version starting at 3.9.0. Sign in with `KIRO_HOME` set to `<runner data directory>/profiles/kiro` for the dedicated profile. |
| `grok` | `grok` | Use the current Grok Build CLI. Sign in with `GROK_HOME` set to `<runner data directory>/profiles/grok`, or supply `XAI_API_KEY` to the ordinary server. |
| `deepseek` | `dsh` | Use DeepSeek Harness `0.2.3-alpha.4` with Node 24.22.3+ in the 24.x line or Node 26.13.1+. Supply `DEEPSEEK_API_KEY` to the ordinary server. Omit task-level `model` and `effort` to use the headless profile's defaults. |

For a new Kimi or Kiro profile, submit a job in the intended mode once so the runner can create its permissions file. If the CLI asks you to sign in, authenticate under the profile path for that mode, then retry the job.

Install the supported Harness release with `npm install -g @deepseek-ai/dsh@0.2.3-alpha.4`. The runner keeps separate headless profiles under `<runner data directory>/profiles/`. It uses `deepseek` for `read`, `deepseek-write` for `write`, and `deepseek-full` for `full`. Set the API key in the server's launch environment and use a working directory without a `.env` file. The native file tools can read files outside the working directory.

`agent_models` marks these entries with `account_tested: false`. A CLI-reported list describes the scope in its `coverage` field. An unknown list leaves model selection to the installed CLI. For Kimi and Kiro, the catalog reflects the read profile. Each separate `write` or `full` profile checks model and reasoning options at dispatch.

## Running and retrieving jobs

A new `agent` job requires `cli`, a complete `prompt`, and an absolute `cwd`. The established adapters are `codex`, `copilot`, `antigravity`, `doubao`, `claude`, and `codebuddy`. The ordinary server also accepts the [experimental adapter IDs](#experimental-clis). Set `model` and `effort` to select a model and reasoning effort. The CLI can choose its defaults when these are omitted. When no model is specified, Codex first checks the top-level `model` setting in its local configuration.

```json
{"cli":"codex","mode":"read","cwd":"/absolute/project","prompt":"Read the README, summarize the local verification steps, and identify what still lacks verification.","wait_sec":0}
```

The response provides a job ID. `wait_sec` defaults to 30 seconds and accepts values from 0 to 1500. The job continues running after a wait ends or the caller stops waiting. The job runtime limit is configured separately. Use the job ID to check progress, wait again, or cancel.

```json
{"job":"ag-YYYYMMDD-HHMMSS-xxxxxx","wait_sec":30}
```

```json
{"job":"ag-YYYYMMDD-HHMMSS-xxxxxx","cancel":true}
```

If the CLI returns a session ID, use the same `cli`, the effective `cwd` from the response, that ID as `session`, and a new prompt to resume. Omit `mode` to reuse the saved permission mode. Start a new job to change permission modes. Use `mode=read` and describe the scope in the prompt for source inspection and code review.

```json
{"cli":"codex","cwd":"/absolute/effective-directory","session":"previous-session-id","prompt":"Continue investigating the verification gaps you identified."}
```

The text result includes the CLI, permission mode, job ID, status, and any available session ID, model, requested reasoning effort, usage, and file changes. For responses longer than 80 lines, it shows the first 40 lines and the path to the full output.

MCP clients can read `job_id`, `state`, `session_id`, and `orphaned` from `structuredContent`. A successful query can return a job whose state is `failed`, `timeout`, `cancelled`, or `lost`. A failed tool call, such as a request for an unknown job, returns `isError: true` with a text explanation.

## Permissions and Git worktrees

**A new local job for an established adapter defaults to `full` if you omit `mode`.** A new SSH job requires an explicit mode. Full mode uses the CLI's native full-access option and may let it access the network or write outside the working directory. Define the task scope in the prompt. Commits, pushes, and deployments are up to the caller.

**`write` enables editing under the selected CLI's native permissions.** Depending on the CLI and its local configuration, it may allow writes outside the working directory, command execution, or network access. The runner reports Git changes it detects within the worktree. A Git worktree provides a separate checkout. Use `read` for tasks that only need to inspect files.

| CLI | `read` | `write` | `full` |
| --- | --- | --- | --- |
| Codex | `read-only` | `workspace-write` allows writes in the working directory and the job's private `TMPDIR`. Writes to `/tmp` are blocked and network access is disabled by default. | `danger-full-access` |
| Copilot | Native read-only tool list | Native sandbox with automatic tool approval. Locally configured MCP tools can remain available. | `--allow-all` |
| Antigravity | `plan`. Certain tool denials can trigger one retry for a text-only result within the original time limit. | `accept-edits` and the native terminal sandbox. File tools follow the CLI's workspace permissions. | `--dangerously-skip-permissions` |
| Doubao | Native ACP approvals allow reads and deny writes and command execution. | Native ACP approves reads and file edits once per request. Shell approvals are disabled. | Native full-access options |
| Claude Code | Safe Mode, native read-only tool list, and non-interactive permission handling | Safe Mode, `acceptEdits`, and the native command sandbox. Sandbox initialization was confirmed. A previous write test was blocked by the quota limit. | `--dangerously-skip-permissions` |
| CodeBuddy | Disables user settings and MCP servers and provides native read-only file tools. | `acceptEdits` with an explicit file-editing tool list. Shell tools are disabled. | `--permission-mode bypassPermissions` |

The experimental adapters use these native editing and full-access options. Their permission modes and the newly enabled Doubao and CodeBuddy `write` paths still need real-account verification.

| CLI | `write` | `full` |
| --- | --- | --- |
| Qwen Code | Safe Mode with `auto-edit` and the native sandbox. Shell tools are excluded. | Safe Mode with `yolo` approval and the sandbox disabled. |
| Kimi Code | ACP approves file edits within the working directory. Sign in with `KIMI_CODE_HOME` set to `<runner data directory>/profiles/kimi-write`. | ACP uses the native file and shell tools with automatic approvals. Sign in with `KIMI_CODE_HOME` set to `<runner data directory>/profiles/kimi-full`. |
| TRAE CLI | `workspace-write` with the native `:workspace` permission preset. | Native approval and sandbox bypass. |
| OpenCode | A dedicated agent allows native edit tools and denies external-directory access, shell tools, and extensions. | A dedicated agent allows native file, shell, and network tools. |
| Kiro CLI | ACP applies the native workspace editing policy. Sign in with `KIRO_HOME` set to `<runner data directory>/profiles/kiro-write`. | ACP uses the native `allow-all` policy for file and shell operations. Network permissions still follow the native sandbox policy. Sign in with `KIRO_HOME` set to `<runner data directory>/profiles/kiro-full`. |
| Grok Build | The native `workspace` sandbox with the `search_replace` editing tool. Shell tools are disabled. | The native sandbox is disabled and automatic approvals are enabled. |
| DeepSeek Harness | The native `workspace-write` permission mode with file-editing tools. Shell tools and MCP are disabled. | The native `danger-full-access` mode with file and shell tools. MCP stays disabled in the dedicated profile. |

Each CLI is subject to its account and organization policies.

`write` requires a Git repository. `full` also works in a regular directory. In Git repositories, these two modes are mutually exclusive per worktree. When the job finishes, the server reports the changes visible between the before and after snapshots. Changes made by another process in the same worktree may appear too. Change tracking is available only inside Git worktrees.

For an established adapter, set `worktree=true` to create a branch named `cli-agent-runner/<job-id>` and a worktree from the current `HEAD`. The new worktree is kept for inspection and contains the committed state at `HEAD`. The result includes its path and branch. Use the same worktree path when resuming.

```json
{"cli":"copilot","cwd":"/absolute/project","mode":"write","worktree":true,"prompt":"Fix the text validation logic described in the task and run the tests."}
```

## Model catalog

`agent_models` lists model IDs, display names, published reasoning efforts, defaults, and lookup status. Depending on the CLI, it can report models available to an account, models exposed in a session, or candidates for selection. If only CLI-wide reasoning efforts are known, the catalog marks them as global. The CLI may also check models outside the catalog or enforce organization permissions. For Antigravity families that publish separate model IDs by effort level, pass the base model and `effort` to select a matching variant. If the requested variant is missing, the server refreshes the catalog before reporting available levels.

The server refreshes each CLI's catalog in the background every time it starts, even if the cache is still valid. While it is running, it refreshes every 24 hours from startup. CLI version changes and unknown models can trigger additional lookups. To refresh a single CLI or all CLIs, use one of the following requests. These manual refreshes leave the schedule anchored to startup.

```json
{"cli":"codebuddy","refresh":true}
```

```json
{"refresh":true}
```

Omitting `refresh` reads the cache. If a refresh fails, the server keeps the last successful catalog and reports the latest status and reason. Codex reports `candidates` for its CLI model list, which can include cached or bundled models. A direct read of the Codex disk cache reports `coverage: "cached"` and gives the original fetch time in `source_fetched_at` when available. Reading that file does not advance `last_success`. Codex and any CLI with a stale catalog make the final decision on model and reasoning-level availability.

## Local data and configuration

| Environment variable | Purpose |
| --- | --- |
| `CLI_AGENT_RUNNER_DATA_DIR` | Local path for jobs, logs, registered sessions, and the catalog cache. New installations default to `~/.claude/cli-agent-runner`. |
| `CLI_AGENT_RUNNER_TIMEOUT` | Maximum runtime for a job, in seconds. Defaults to 3600. |
| `CODEX_BIN`, `COPILOT_BIN`, `AGY_BIN`, `DOUBAO_BIN`, `CLAUDE_BIN`, `CODEBUDDY_BIN`, `QWEN_BIN`, `KIMI_BIN`, `TRAE_BIN`, `OPENCODE_BIN`, `KIRO_BIN`, `GROK_BIN`, `DSH_BIN` | Overrides the executable found on `PATH` for the corresponding CLI. |

The server expands `~` in custom data paths and uses the same resolved path for jobs and the catalog. For upgrades, the old variables `AI_CREW_DATA_DIR` and `AI_CREW_TIMEOUT` are used when their corresponding new variables are unset or empty. With no overrides, an existing `~/.claude/ai-crew` directory is used until `~/.claude/cli-agent-runner` exists.

To migrate the default directory, stop the MCP server in each client, back up the old directory, and rename it to `~/.claude/cli-agent-runner` when the destination does not exist. If any retained job worktree or session working directory is inside the old directory, keep that path and configure it with `CLI_AGENT_RUNNER_DATA_DIR` to preserve the working directory.

Claude Code and Codex each run their own MCP server process. If both use the same data directory, they share job records, registered sessions, and the model catalog cache. Configure separate data directories for hosts that run the same CLI under different accounts.

## License

[MIT](LICENSE).
