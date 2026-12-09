# CLI Agent Runner read-only setup

English | [简体中文](README.zh-CN.md) | [Local MCP installation](HOSTS.md) | [Privacy](PRIVACY.md)

CLI Agent Runner delegates read-only tasks to Claude Code or Codex on your Mac. It gives the calling client a model catalog and a job ID for retrieving each result. When the selected CLI returns a session ID, you can ask a follow-up in the same working directory. Each CLI uses its own sign-in, available models, and usage limits.

## Install on macOS

Install Python 3.11 or later and make `uv` available on the host's PATH. Install and sign in to the CLI you plan to delegate to. Use a current version of each CLI, including Claude Code 2.1.328 or later for the Claude plugin.

**Claude Code**

```sh
claude plugin marketplace add 'wangtao9090/cli-agent-runner#plugin-distribution'
claude plugin install cli-agent-runner@cli-agent-runner-local
```

**Codex**

```sh
codex plugin marketplace add wangtao9090/cli-agent-runner --ref plugin-distribution
codex plugin add cli-agent-runner@cli-agent-runner-local
```

You can also use the current versioned tag to pin both installs. [GitHub installation guide](https://github.com/wangtao9090/cli-agent-runner/tree/plugin-distribution)

For Antigravity, CodeBuddy Code, WorkBuddy, Doubao Work, and other macOS hosts that support a local MCP process, use the same read-only server over stdio. [Local MCP installation](HOSTS.md)

WorkBuddy Desktop 5.12.3 and Doubao Work 2.38.20 both completed a real read-only Codex CLI task on macOS. Each host dispatched the task, retrieved it by job ID, and resumed the same session with `plugins-v0.8.2`. [Validation steps](HOSTS.md#check-that-it-works)

## Enable a local CLI

The provider selection starts empty. Create or edit `~/.claude/cli-agent-runner-directory/settings.json` to list the exact CLIs you want to use, then restart the host.

```json
{"clis": ["codex"]}
```

Use `"claude"` for Claude Code, or list both names. Hosts share the selection when they use the same directory edition state. You can also set `CLI_AGENT_RUNNER_DIRECTORY_CLIS` in the host environment to a comma-separated list. An explicit empty value disables all providers and overrides the file.

## Try three workflows

These examples use Codex as the delegate. Sign in with `codex login` and enable it as shown above. Use a temporary folder with a synthetic file. Replace `<ABSOLUTE_FIXTURE_DIR>` with the printed path in every call.

```sh
sample_dir="$(mktemp -d)"
printf 'CLI_AGENT_RUNNER_SAMPLE\n' > "$sample_dir/example.txt"
(cd "$sample_dir" && pwd -P)
```

Use the tool names from the CLI Agent Runner MCP server in your host. You can paste these calls using the host's MCP tooling or ask the host to call the tool with the exact arguments.

### 1. Refresh the model catalog

Call `agent_models` with these arguments.

```json
{"cli":"codex","refresh":true}
```

The response describes the model IDs, reasoning settings, source, and refresh status available to the runner. The Codex source is its native local model cache. If it has no model cache yet, open the official Codex CLI and run a small test prompt under your own sign-in, then try the refresh again. The cached statuses describe what was discovered. A model invocation still depends on the CLI account's entitlements and quota.

### 2. Dispatch a read-only task and retrieve its result

Call `agent` to start a job. A zero-second wait returns the job ID as soon as the task is queued.

```json
{"cli":"codex","cwd":"<ABSOLUTE_FIXTURE_DIR>","mode":"read","prompt":"Read example.txt in this directory and report its first line. Do not edit any files.","wait_sec":0}
```

Call `agent` again with the returned job ID. Repeat this lookup if the job is still running. The completed result should include `CLI_AGENT_RUNNER_SAMPLE` and a session ID when the CLI supplies one.

```json
{"job":"<JOB_ID>","wait_sec":30}
```

### 3. Continue the same session

Call `agent` with the same CLI, absolute working directory, and the returned session ID. The prior turn should let the delegate answer with `CLI_AGENT_RUNNER_SAMPLE`.

```json
{"cli":"codex","session":"<SESSION_ID>","cwd":"<ABSOLUTE_FIXTURE_DIR>","mode":"read","prompt":"Without reading the file again, repeat the sample token you reported in the prior turn.","wait_sec":30}
```

## Permissions and data

Tasks run with the selected CLI's native read-only restrictions. The directory edition rejects write and full modes, Git worktree creation, and resumption of sessions that were not registered under this edition's read-only policy. Catalog refresh checks the enabled providers at startup, after every 24 hours of uptime, and on demand. The selected CLI can send task text and relevant file content to its model service, so use a working directory and inputs appropriate for that service. [Data handling, network hosts, and local cleanup](PRIVACY.md)

For help, include the host and delegate versions and remove private paths or task content from any error output you share. [Support and issue tracker](https://github.com/wangtao9090/cli-agent-runner/issues)
