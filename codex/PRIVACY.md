# CLI Agent Runner directory edition privacy notice

## Data and processing

CLI Agent Runner starts a local MCP process and delegates only to the native CLI you enable. The runner has no hosted service, project telemetry endpoint, or user account database. Its maintainers do not receive task data through the plugin.

For a delegated task, the runner passes the task prompt, working directory, model options, and any selected session ID to the chosen CLI. The CLI can read context allowed by its tools and send the prompt and relevant context to its model service. The caller receives tool results in its own session. The model provider and host govern their own processing, logs, retention, and account controls. Use project files and prompts that you are permitted to share with those services. [Anthropic privacy policy](https://www.anthropic.com/legal/privacy) · [OpenAI privacy policy](https://openai.com/policies/privacy-policy/)

Sign in directly in the native CLI. Each enabled CLI manages its own saved sign-in and authenticates directly with its provider. The runner does not open provider credential files, read secrets from the system keychain, or receive the CLI's sign-in tokens. It filters provider API keys, tokens, and proxy variables from the environment it passes to delegated CLIs.

## Network

| Use | Typical hosts |
| --- | --- |
| Install or update the public plugin repository | `github.com` |
| Fetch the locked Python dependencies when absent locally | `pypi.org`, `files.pythonhosted.org` |
| Download a compatible Python interpreter when uv manages it in Codex or a standalone host | `github.com`, `release-assets.githubusercontent.com` |
| Claude Code model traffic and native sign-in | `api.anthropic.com`, `claude.ai`, `claude.com`, `platform.claude.com` |
| Codex model traffic and native sign-in | `chatgpt.com`, `auth.openai.com`, `api.openai.com` |

The Claude Code plugin requires a compatible Python interpreter to already be installed. Its launcher disables automatic Python downloads and uses the dependencies recorded in the bundled lockfile. Native CLIs and the calling host manage their own connections. The Claude manifest lists expected destinations for that package. [Claude Code network requirements](https://code.claude.com/docs/en/network-config) · [Codex network requirements](https://help.openai.com/en/articles/9247338-network-recommendations-for-chatgpt-errors-on-web-and-apps) · [uv package indexes](https://docs.astral.sh/uv/configuration/indexes/)

## Local storage and cleanup

The default directory is `~/.claude/cli-agent-runner-directory`. Set `CLI_AGENT_RUNNER_DIRECTORY_DATA_DIR` in the plugin host environment to use a separate directory. The state includes provider selection, model cache, job timestamps and paths, configured model options, session IDs, and CLI logs and answers. Logs and results can contain excerpts from prompts or files. The native CLI may also keep its own session history.

The runner has no automatic expiration for its local job logs. To stop delegation, set the CLI list to empty and restart the host. To remove the runner's local data, first allow any jobs to finish or cancel them, then stop the plugin in all hosts that share its state. Remove the directory identified above, or your configured override, after keeping any records you want to retain. This also clears the runner's settings and its ability to locate prior sessions. For separate CLI, host, or model-service data, use the controls offered by each provider.

Report questions about the plugin through the issue tracker. GitHub issues are public. Remove secrets, file contents, and identifying paths from anything you post. [GitHub Issues](https://github.com/wangtao9090/cli-agent-runner/issues)
