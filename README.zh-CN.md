# CLI Agent Runner

[English](README.md) | 简体中文

CLI Agent Runner 是一个 stdio MCP 服务。它把任务书派给本机的 Codex、Copilot、Antigravity、豆包、Claude Code 或 CodeBuddy。调用方决定用哪个 CLI、选择什么模型和推理强度，以及如何验收和使用结果。

## 安装

任何能在 macOS 上启动本地 stdio MCP 的宿主都可以按通用说明接入锁定依赖的只读包。说明包含 Antigravity、CodeBuddy Code、WorkBuddy、豆包 Work 的配置方式，以及用于验证连接的样例任务。 [通用 MCP 安装](https://github.com/wangtao9090/cli-agent-runner/blob/main/packaging/HOSTS.zh-CN.md)

已在 macOS 上用 `plugins-v0.8.2` 和已登录的 Codex CLI 实测 WorkBuddy 桌面端 5.12.3 和豆包 Work 2.38.20。两个宿主均成功派发真实只读后台任务、按任务号取回结果，并使用同一个会话号续聊。

### 普通服务和 Claude 桌面端扩展

普通版面向 macOS，需要 Python 3.11 或更高版本。按需安装并登录要使用的 CLI。Antigravity 的命令名是 `agy`。普通版在新任务省略 `mode` 时默认使用 `full`。

在源码仓库根目录运行。

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
repo=$(pwd -P)
claude mcp add --scope user cli-agent-runner -- "$repo/.venv/bin/python" "$repo/server.py"
codex mcp add cli-agent-runner -- "$repo/.venv/bin/python" "$repo/server.py"
```

从 0.6.x 的 `ai-crew` 升级时，将 Claude Code 和 Codex 中已有的注册键改为 `cli-agent-runner`，沿用启动命令、仓库路径和原有环境变量。项目权限中使用完整工具名的条目也要同步改名，例如 Claude Code 的 `mcp__cli-agent-runner__agent` 和 `mcp__cli-agent-runner__agent_models`。重开客户端会话后即可使用新名称。

升级时沿用同一个数据目录，即可用原任务号查询任务，并用原 CLI、会话号和有效工作目录续聊。

Claude 桌面端可安装 [`cli-agent-runner-0.8.1.mcpb`](dist/cli-agent-runner-0.8.1.mcpb)。已安装 `ai-crew` 扩展时，先停用旧扩展，再安装新版。包内包含 MCP 服务和依赖声明。安装扩展前请先装好 `uv`，扩展会用它启动服务并安装 Python 依赖。

用 `bash build-mcpb.sh build/mcpb-check` 打包到单独目录。用 `.venv/bin/python -m unittest discover -s tests -v` 运行离线测试。

## Claude Code 和 Codex 只读插件

可以从 GitHub 安装两款插件。插件任务使用只读权限，运行数据单独存放，两套包共用同一份 Python 依赖锁。 [GitHub 安装说明](https://github.com/wangtao9090/cli-agent-runner/tree/plugin-distribution)

本地开发时可以运行以下命令构建插件。

```bash
python3.11 build-directory-plugins.py
claude plugin validate --profile directory build/directory-plugins/claude
claude --plugin-dir build/directory-plugins/claude
```

在 Codex 中添加刚构建的本地市场，再安装插件。

```bash
codex plugin marketplace add ./build/directory-plugins
codex plugin add cli-agent-runner@cli-agent-runner-local
```

派发前先选择允许插件使用的本机 CLI。 [目录版设置](https://github.com/wangtao9090/cli-agent-runner/blob/main/packaging/README.zh-CN.md)

## 试运行离线演示

按上面的源码安装步骤装好依赖后，在仓库根目录运行：

```bash
.venv/bin/python examples/offline_demo.py
```

演示启动真实的 MCP 服务，并使用模拟 Codex CLI 和临时数据。它先查询模型，再派发只读后台任务，按任务号取回结果，最后用返回的会话号续聊。演示无需模型账号或 API 密钥。

要试真实任务，先安装并登录所选 CLI，再运行下方的只读示例。 [演示源码](https://github.com/wangtao9090/cli-agent-runner/tree/main/examples)

## 派发与取回任务

`agent` 新任务需要 `cli`、完整 `prompt` 和绝对 `cwd`。`cli` 可用 `codex`、`copilot`、`antigravity`、`doubao`、`claude`、`codebuddy`。用 `model` 和 `effort` 指定模型和推理强度，省略时由 CLI 自己决定。Codex 未指定模型时先读本机配置的顶层 `model`。

```json
{"cli":"codex","mode":"read","cwd":"/absolute/project","prompt":"阅读 README，整理本地验证步骤，并指出尚无验证证据的地方。","wait_sec":0}
```

响应给出任务号。`wait_sec` 默认 30 秒，取值 0–1500，等待窗口与任务时限独立。等待窗口结束时，已派任务继续运行。凭任务号查询、继续等待或取消：

```json
{"job":"ag-YYYYMMDD-HHMMSS-xxxxxx","wait_sec":30}
```

```json
{"job":"ag-YYYYMMDD-HHMMSS-xxxxxx","cancel":true}
```

CLI 返回真实会话号时，可用相同 `cli`、返回的有效 `cwd`、`session` 和新任务书续聊。省略 `mode` 会沿用已登记的权限。切换档位要发新任务。读代码和评审使用 `mode=read` 并在任务书指定审查范围。

```json
{"cli":"codex","cwd":"/absolute/effective-directory","session":"上次任务的会话号","prompt":"继续核对上次提到的缺失证据。"}
```

结果包括 CLI、档位、任务号、状态，以及能够取得的会话、模型、推理强度、用量和改动。答复超过 80 行时显示前 40 行和全文文件位置。推理强度的回显是调用请求；CLI 没有报告实际用了多少推理时，结果不推断它。

## 权限和工作树

**新任务省略 `mode` 时使用 `full`。** 这个档位使用 CLI 的原生全权限方式，可能联网或写工作目录以外。调用方在任务书写清任务范围，并自行处理提交、推送和部署。CLI Agent Runner 不会替任务自动执行这些操作。

| CLI | `read` | `write` | `full` |
| --- | --- | --- | --- |
| Codex | `read-only` | `workspace-write`，允许工作目录和任务私有 `TMPDIR`，禁止写 `/tmp`，默认无网络 | `danger-full-access` |
| Copilot | 原生只读工具清单 | 原生沙箱、路径和临时目录限制 | `--allow-all` |
| Antigravity | `plan`，特定工具拒绝会在原任务剩余时限内尝试一次文本结果 | `accept-edits` 和原生沙箱。已核对启动参数，仓外写入限制仍待端到端验证 | `--dangerously-skip-permissions` |
| 豆包 | 原生 ACP 默认审批，允许只读，拒绝写入和命令执行 | 当前版本无法限制仓外写入，启动前拒绝 | 原生全权限参数 |
| Claude Code | Safe Mode、原生只读工具清单、非交互权限提示关闭 | Safe Mode、`acceptEdits` 和原生命令沙箱。已确认初始化开启沙箱，写入实测曾受配额限制 | `--dangerously-skip-permissions` |
| CodeBuddy | 禁用用户设置与 MCP，给原生只读文件工具 | 当前版本的编辑工具可以越界写，启动前拒绝 | `--permission-mode bypassPermissions` |

各 CLI 仍受自己的组织和账号规则限制。

`write` 要求 Git 仓库。`full` 可以用在普通目录。两档在 Git 仓库里按工作树互斥，完成后报告从任务前后快照看到的改动；同一工作树里来自其他进程的改动也可能列出。普通目录及 Git 仓库之外的改动无法统计。

传 `worktree=true` 会从当前 `HEAD` 新建 `cli-agent-runner/<任务号>` 分支和工作树，并保留工作树供核对。原检出未提交的内容不会进入新工作树。结果会给出路径和分支，续聊沿用该路径。

```json
{"cli":"copilot","cwd":"/absolute/project","mode":"write","worktree":true,"prompt":"按任务书修复文本校验逻辑并运行测试。"}
```

## 模型目录

`agent_models` 列出模型 ID、显示名、CLI 公布的可用推理强度、默认值和查询状态。不同 CLI 可报告账号目录、会话目录或候选项。资料只够判断全局档位时，目录标记为全局。部分 CLI 会自行校验目录外模型或组织权限。Antigravity 已公布同族档位变体时，基础模型加 `effort` 只选择实际存在的变体。缺少该档时先刷新目录，再报告可选档。

每次 MCP 服务启动，即使缓存仍有效，也在后台向各 CLI 刷新目录。持续运行时以本次启动为起点，每满 24 小时再刷新。CLI 版本变化或派发遇到未知模型时会额外尝试查询。手动刷新可以针对指定 CLI 或全部，不会重置定时周期：

```json
{"cli":"codebuddy","refresh":true}
```

```json
{"refresh":true}
```

省略 `refresh` 时读取缓存；查询失败时保留上次成功目录，并附最近刷新状态和原因。所有模型和推理强度数据来自本机 CLI，更新清单无需升级 CLI Agent Runner。

## 本地数据与配置

| 环境变量 | 用途 |
| --- | --- |
| `CLI_AGENT_RUNNER_DATA_DIR` | 任务、日志、会话登记和目录缓存的本机位置。新装默认 `~/.claude/cli-agent-runner` |
| `CLI_AGENT_RUNNER_TIMEOUT` | 每个任务的最长执行秒数，默认 3600 |
| `CODEX_BIN`、`COPILOT_BIN`、`AGY_BIN`、`DOUBAO_BIN`、`CLAUDE_BIN`、`CODEBUDDY_BIN` | 按需覆盖 PATH 中的可执行文件 |

自定义数据路径中的 `~` 会展开，任务和模型目录使用同一个解析后的路径。升级时，若新变量未设或为空，仍可读取对应的旧变量 `AI_CREW_DATA_DIR` 和 `AI_CREW_TIMEOUT`。未配置数据目录时，已有的 `~/.claude/ai-crew` 会继续使用，直到 `~/.claude/cli-agent-runner` 存在。

迁移默认目录前，先停止各客户端的 MCP 服务并备份旧目录。确认目标目录不存在后，将旧目录改名为 `~/.claude/cli-agent-runner`。如果旧目录内仍有要保留的任务工作树或会话工作目录，请保留原路径，通过 `CLI_AGENT_RUNNER_DATA_DIR` 指定该路径，以便继续使用原工作目录。

Claude Code 与 Codex 的 MCP 服务各自运行。两边使用同一数据目录时，共享任务记录、会话登记和模型目录缓存。

## 许可证

[MIT](LICENSE)。
