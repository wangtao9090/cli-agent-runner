# CLI Agent Runner 只读版设置

[English](README.md) | 简体中文 | [通用 MCP 安装](HOSTS.zh-CN.md) | [隐私说明](PRIVACY.md#简体中文)

CLI Agent Runner 向你在 Mac 上启用的 Claude Code 或 Codex 派发只读任务。调用方可以查询模型清单，再按任务号取回结果。所选 CLI 返回会话号时，你可以在原工作目录继续提问。各 CLI 独立使用自己的登录状态、可用模型和配额。

## 在 macOS 安装

安装 Python 3.11 或更高版本，并让插件宿主能在 PATH 中找到 `uv`。安装并登录准备接收任务的 CLI，两个 CLI 均建议使用当前版本。Claude Code 插件需要 2.1.328 或以上版本。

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

也可以使用当前版本的标签锁定安装来源。[GitHub 安装说明](https://github.com/wangtao9090/cli-agent-runner/tree/plugin-distribution)

Antigravity、CodeBuddy Code、WorkBuddy、豆包 Work 等能启动本地 MCP 的 macOS 宿主，可以通过 stdio 接入同一个只读服务。 [通用 MCP 安装](HOSTS.zh-CN.md)

已在 macOS 上用 `plugins-v0.8.2` 和真实 Codex CLI 实测 WorkBuddy 桌面端 5.12.3 和豆包 Work 2.38.20。两个宿主均完成只读派发、按任务号取回结果，并使用原会话号续聊。 [验收步骤](HOSTS.zh-CN.md#验收接入)

## 启用本机 CLI

默认没有启用任何 CLI。创建或编辑 `~/.claude/cli-agent-runner-directory/settings.json`，填写要启用的 CLI，然后重启宿主。

```json
{"clis": ["codex"]}
```

用 `"claude"` 启用 Claude Code，也可以同时填写两个名称。使用同一份目录版数据时，各宿主共享这项设置。也可以在宿主环境中设置以逗号分隔的 `CLI_AGENT_RUNNER_DIRECTORY_CLIS`。显式设置为空会覆盖配置文件并禁用所有 CLI。

## 三个可复现示例

以下示例把任务交给 Codex。先在终端运行 `codex login`，再按上文启用 Codex。用以下命令创建只含测试文本的临时目录，并把每个调用中的 `<ABSOLUTE_FIXTURE_DIR>` 换成打印出来的绝对路径。

```sh
sample_dir="$(mktemp -d)"
printf 'CLI_AGENT_RUNNER_SAMPLE\n' > "$sample_dir/example.txt"
(cd "$sample_dir" && pwd -P)
```

在宿主中调用 CLI Agent Runner MCP 提供的同名工具。你可以使用宿主的 MCP 调用工具，也可以让宿主按下面的参数调用。

### 1. 刷新模型清单

调用 `agent_models`。

```json
{"cli":"codex","refresh":true}
```

返回值包含 Runner 发现的模型 ID、推理档位、来源和刷新状态。Codex 的数据来自本机缓存。如果缓存还没有生成，先用自己的登录在官方 Codex CLI 里运行一个简短的测试提示，再刷新。实际调用模型仍受该 CLI 的账号资格和配额约束。

### 2. 派发只读任务并取回结果

调用 `agent` 发起任务。等待时间为零时，提交后立即返回任务号。

```json
{"cli":"codex","cwd":"<ABSOLUTE_FIXTURE_DIR>","mode":"read","prompt":"读取当前目录的 example.txt，报告第一行，不要修改文件。","wait_sec":0}
```

再次调用 `agent`，使用刚才返回的任务号查询。任务尚在运行时可以继续查询。完成的结果应包含 `CLI_AGENT_RUNNER_SAMPLE`。如果 CLI 返回会话号，结果中也会显示。

```json
{"job":"<JOB_ID>","wait_sec":30}
```

### 3. 在原会话继续提问

再次调用 `agent`，沿用同一个 CLI 和绝对路径，填入上一步的会话号。子代理应从上一轮的上下文中回答 `CLI_AGENT_RUNNER_SAMPLE`。

```json
{"cli":"codex","session":"<SESSION_ID>","cwd":"<ABSOLUTE_FIXTURE_DIR>","mode":"read","prompt":"根据上一轮对话重复你返回的样例文本，不要重新读取文件。","wait_sec":30}
```

## 权限与数据

任务使用所选 CLI 的原生只读限制。目录版拒绝写入、全权运行、创建 Git 工作树，以及续聊未经本版只读策略登记的会话。模型清单只刷新已启用的 CLI，刷新发生在服务启动时、持续运行每满 24 小时以及手动触发时。所选 CLI 可把任务内容和相关文件内容发给它的模型服务，请选择适合由该服务处理的输入及工作目录。[数据处理、网络域名和本地清理](PRIVACY.md#简体中文)

反馈时请说明宿主与子代理 CLI 版本，分享错误输出前删去其中的私人路径和任务内容。[支持与问题追踪](https://github.com/wangtao9090/cli-agent-runner/issues)
