# CLI Agent Runner 目录版插件

[English](README.md) | 简体中文

CLI Agent Runner 向你启用的本机 Agent CLI 派发只读任务。你可以先查模型清单，再派发任务、按任务号取回结果。CLI 返回会话号时，可以在同一工作目录继续会话。

## macOS 设置

安装 Python 3.11 或以上版本，并让插件宿主能在 PATH 中找到 `uv`。安装并登录准备使用的 CLI。目录版可选择 Claude Code（`claude`）和 Codex（`codex`），默认不启用任何 CLI。创建或编辑 `~/.claude/cli-agent-runner-directory/settings.json`，然后重启客户端：

```json
{"clis": ["claude"]}
```

测试时也可以在插件宿主的环境中设置 `CLI_AGENT_RUNNER_DIRECTORY_CLIS`，用逗号分隔 CLI 名称。显式空值会禁用所有 CLI。Claude 和 Codex 默认共享目录版状态。

## 权限与数据

新任务使用只读模式。目录版拒绝写入、全权、创建 Git 工作树，以及超出本版已登记权限的续聊。选定的本机 CLI 可以读取其工具允许的文件，并把任务和相关上下文发给对应的模型服务。派发时请明确选择工作目录。

任务记录、模型缓存、会话号和本地日志保存在 `~/.claude/cli-agent-runner-directory`。目录版仅刷新你启用的 CLI，刷新仍有启动、持续运行每满 24 小时和手动三个入口。Codex 的模型目录取自 Codex 本机缓存。插件使用各 CLI 的原生登录，默认不转发宿主环境里的模型 API 密钥。

报告问题时，请附上客户端和 CLI 版本，并删去错误输出中的私有路径和任务内容。 [开源仓库与问题追踪](https://github.com/wangtao9090/cli-agent-runner)
