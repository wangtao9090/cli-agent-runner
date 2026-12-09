# CLI Agent Runner directory edition privacy notice

English | [简体中文](#简体中文)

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

## 简体中文

### 数据及处理方式

CLI Agent Runner 在本机运行 MCP，并仅向用户启用的原生 CLI 派发任务。项目没有托管服务、项目遥测接收服务或用户账号数据库。维护者不会通过此插件收取任务数据。

派发时，插件把任务提示、工作目录、模型选项及选定的会话号传给对应 CLI。CLI 可以读取自身工具允许访问的上下文，并将任务及相关内容发给自己的模型服务。调用方也会在自己的会话中收到工具结果。宿主和模型服务各自决定这些数据如何处理、记录和保留。请使用你有权交给相应服务处理的工作目录及任务内容。[Anthropic 隐私政策](https://www.anthropic.com/legal/privacy) · [OpenAI 隐私政策](https://openai.com/policies/privacy-policy/)

请在原生 CLI 内直接登录。每个已启用的 CLI 管理自己的登录状态，并直接向对应服务商认证。Runner 不打开服务商的凭据文件、不从系统钥匙串读取机密，也不接收 CLI 登录令牌。向子 CLI 传递环境变量时，会过滤服务商 API 密钥、令牌和代理变量。

### 网络访问

GitHub 用于安装或更新插件。首次运行时，uv 可能从 PyPI 下载锁定的 Python 依赖。Claude Code 插件要求预装兼容的 Python，启动器禁用自动下载解释器。在 Codex 或其他独立宿主中，受 uv 管理的 Python 可以按需通过 GitHub 下载。模型服务由各 CLI 原生连接。上方表格列出典型域名，Claude 清单披露该插件预计访问的目的地。[Claude Code 网络要求](https://code.claude.com/docs/en/network-config) · [Codex 网络要求](https://help.openai.com/en/articles/9247338-network-recommendations-for-chatgpt-errors-on-web-and-apps)

### 本地保存与清理

插件默认把所选 CLI、模型缓存、任务时间和路径、请求的模型选项、会话号、原生 CLI 输出和答案保存到 `~/.claude/cli-agent-runner-directory`。可以在宿主环境中通过 `CLI_AGENT_RUNNER_DIRECTORY_DATA_DIR` 调整位置。日志和结果可能包含任务提示或文件片段，原生 CLI 也可能单独保留会话记录。

插件不会自动为任务日志设置到期时间。要停止派发，可以清空启用清单后重启宿主。要清理插件数据，请先等待其任务结束或取消任务，再在使用同一份数据的宿主中停止插件，保留需要的记录后清理上述目录。清理会移除插件设置及过往会话登记。CLI、宿主以及模型服务中的独立记录需要通过对应的控制项清理。

可以通过公开的 GitHub Issues 联系项目。分享材料前请删去凭据、私有文件内容及可识别身份的路径。[GitHub Issues](https://github.com/wangtao9090/cli-agent-runner/issues)
