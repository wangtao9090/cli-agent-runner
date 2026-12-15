# CLI Agent Runner plugins

Version `0.12.0` · [Source](https://github.com/wangtao9090/cli-agent-runner)

These plugins run on macOS and require `uv` and Python 3.11 or later.
They dispatch read-only tasks to the local CLIs you enable.
Follow the setup guide after installation to select a CLI.

## Claude Code

```sh
claude plugin marketplace add 'wangtao9090/cli-agent-runner#plugins-v0.12.0'
claude plugin install cli-agent-runner@cli-agent-runner-local
```

[Setup and examples](claude/README.md) · [Privacy](claude/PRIVACY.md)

## Codex

```sh
codex plugin marketplace add wangtao9090/cli-agent-runner --ref plugins-v0.12.0
codex plugin add cli-agent-runner@cli-agent-runner-local
```

[Setup and examples](codex/README.md) · [Privacy](codex/PRIVACY.md)

## Other local MCP hosts

Clone this version and point your host at the `stdio/` directory.

```sh
git clone --branch plugins-v0.12.0 --depth 1 https://github.com/wangtao9090/cli-agent-runner.git cli-agent-runner-mcp
```

[Host setup](stdio/HOSTS.md)
