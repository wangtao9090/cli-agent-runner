# CLI Agent Runner directory plugin

English | [简体中文](README.zh-CN.md)

CLI Agent Runner delegates read-only tasks to the local agent CLIs you enable. Check the model catalog, dispatch a task to a selected CLI, and retrieve the result by job ID. When the CLI returns a session ID, continue the session from the same working directory.

## Setup on macOS

Install Python 3.11 or later and make `uv` available on the plugin host's PATH. Install and sign in to the CLI you want to use. The plugin supports Claude Code (`claude`) and Codex (`codex`) as providers. It starts with an empty provider selection. Create or edit `~/.claude/cli-agent-runner-directory/settings.json` and restart the client to apply the selection:

```json
{"clis": ["claude"]}
```

For testing, set `CLI_AGENT_RUNNER_DIRECTORY_CLIS` in the plugin host's environment to a comma-separated list. An explicit empty value disables every provider. Claude and Codex share this directory edition's state by default.

## Permissions and data

New tasks run in read mode. The directory plugin rejects writes, full access, Git worktree creation, and session resumption outside this edition's recorded permissions. The selected local CLI can read the files its tools allow and send the task and relevant context to its own model service. Choose the working directory deliberately.

Job records, model cache, session IDs, and local logs live under `~/.claude/cli-agent-runner-directory`. Catalog refresh uses only the CLIs you enable and runs at launch, after every 24 hours of uptime, and on demand. For Codex, the directory edition reads Codex's local model cache. The plugin uses the CLIs' native sign-in and does not forward ambient provider API keys.

For troubleshooting or help, report the host and CLI versions and the error after removing private paths or task content. [Project and issue tracker](https://github.com/wangtao9090/cli-agent-runner)
