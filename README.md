# CLI Agent Runner plugins

Version `0.8.1` · [中文安装说明](claude/README.zh-CN.md) · [Source](https://github.com/wangtao9090/cli-agent-runner)

These plugins run on macOS and require `uv` and Python 3.11 or later.
They dispatch read-only tasks to the local CLIs you enable.
Follow the setup guide after installation to select a CLI.

## Claude Code

```sh
claude plugin marketplace add 'wangtao9090/cli-agent-runner#plugins-v0.8.1'
claude plugin install cli-agent-runner@cli-agent-runner-local
```

[Setup and examples](claude/README.md) · [Privacy](claude/PRIVACY.md)

## Codex

```sh
codex plugin marketplace add wangtao9090/cli-agent-runner --ref plugins-v0.8.1
codex plugin add cli-agent-runner@cli-agent-runner-local
```

[Setup and examples](codex/README.md) · [Privacy](codex/PRIVACY.md)
