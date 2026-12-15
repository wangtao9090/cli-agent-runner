# 通过 SSH 在指定机器上运行 CLI Agent

普通版的 `agent` 接受 `node`。新任务省略它或填 `local` 时在本机执行。选择已登记的远端节点时，Runner 通过系统 OpenSSH 启动远端 `agent_remote.py`，用标准输入传递任务。远端使用自己的 CLI、账号、工作目录和任务记录。**仓库、未提交的改动和登录凭据不会自动同步。** 目录版（`--directory-mode`）仅支持本地只读任务。

以下机器名、路径、任务号和会话号均为示例。代码块上方标出 MCP 工具名，调用时只传对应 JSON 对象。

## 首次配置

普通版启动时读取当前用户的设置。有已登记节点（含停用节点）或用户已选择仅本机时，沿用原配置。新用户会在 MCP 初始化说明中收到配置指引。能否直接显示指引由客户端决定。初始化和列出工具都不会弹窗、等待输入或读取 SSH 别名。如果客户端没有展示指引，可以直接要求助手“配置 CLI Agent Runner 的执行节点”。

以下操作均通过 `agent_nodes` 调用。先查看状态，省略 `interactive` 时仅查询。支持 MCP 表单的客户端可用第二个请求打开选择界面，拒绝、取消或超时都不保存。客户端不支持表单时，请用户在对话中选择，再显式提供 `choice`。

```json
{"action":"setup"}
```

```json
{"action":"setup","interactive":true}
```

```json
{"action":"setup","choice":"local"}
```

| 选择 | 效果 |
| --- | --- |
| `local` | 仅在本机开始使用，后续仍可主动添加节点。 |
| `ssh` | 返回配置步骤。用户要求查看候选时调用 `discover`，逐台确认具体机器、权限和远端路径后才调用 `register`。 |
| `later` | 本次仍可使用本机，下次启动继续提供引导。 |

选择首启选项不会变更已登记节点的授权。停用已有节点请用 `disable`。请勿在 MCP 参数中提供密码、密钥或令牌。SSH 身份验证由用户自己的 SSH 客户端负责。

## 查看可用 CLI

调用 `agent_nodes` 的 `inventory`，默认查看本机。下例按需刷新所有已启用机器，也可将 `all` 换成具体节点名。传 `cli` 可筛选返回条目。

```json
{"action":"inventory","node":"all","refresh":true}
```

- `clis` 只列出当前可见且在允许范围内的可执行文件。缺少条目可能表示未安装、路径不可见或策略未授权。模型目录与账本仍能显示适配器及历史记录。
- `inventory` 以 CLI 名称索引。检查 `installed`、`runnable`（版本命令是否成功）、`version` 和 `supported`（是否通过已知的版本要求）。`auth` 只解析 Codex 和 Claude Code 原生登录命令的明确信号，返回 `logged_in`、`unavailable` 或 `unknown`。其他 CLI 保持 `unknown`。超时或无法判断时保留未知值。
- `checked_at` 是本次完整清单的 Unix 时间，`stale` 表示超过 60 秒或没有完整检查。旧版远端若仅提供名称，其他字段保持未知。离线节点单独返回错误。需要确认具体项目和权限时，继续用 `check` 传入 `cli`、`cwd` 和 `mode`。
- 每分钟的清单检查仅运行版本命令及受支持的登录状态命令，不发起模型任务。探测会补齐常见的绝对安装路径，忽略相对路径。只在可信的 CLI 环境中启用服务。
- 首次选择保存在 `node-setup.json`，节点登记保存在 `nodes.json`。本机与远端的检测结果分别缓存在 `inventory.json` 和 `node-inventory.json`，均位于用户的 Runner 数据目录。远端可见范围由执行端的 `remote-policy.json` 决定。部署时不要复制用户数据目录。已有节点若升级到新路径，请保留原数据目录和节点身份。

## 1. 准备远端

在发起端安装[普通版服务](README.md#ordinary-server-and-claude-desktop-extension)，将以下别名示例按实际情况加入 `~/.ssh/config`。用运行 MCP 的同一系统用户配置 SSH。已有桌面远控连接的设备仍需单独配置 OpenSSH。

```sshconfig
Host lab-linux
    HostName linux.example.invalid
    User dev
    IdentityFile ~/.ssh/id_ed25519

Host lab-win
    HostName windows.example.invalid
    User dev
    IdentityFile ~/.ssh/id_ed25519
```

先通过可信渠道核对 SSH 主机指纹，并完成首次登录。确认发起端可以免交互连接。Runner 强制核对已知主机密钥，关闭 SSH Agent 转发、端口转发和终端分配。

```sh
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes lab-linux "python3 --version"
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes lab-win "python.exe --version"
```

在实际执行环境安装 Python 3.11 或更高版本、Git 和所需 CLI。用该环境的运行账号登录 CLI，准备项目目录。非交互 SSH 的 `PATH` 可能与桌面终端不同。可在执行端运行 `codex login status` 核对 Codex 登录。

**部署同一版本的代码。** 已有完整源码时，登记时指定包含 `agent_remote.py` 的目录即可。也可从发起端的源码根目录生成一份仅含运行文件的副本。以下命令适用于首次安装，远端用户主目录中尚无 `.cli-agent-runner`。按需选择一个复制目标。

```sh
bundle=$(mktemp -d)
python3.11 stage_mcp_server.py "$bundle"
target=lab-linux   # Windows 改为 lab-win
scp -r "$bundle" "$target":.cli-agent-runner
```

远端无需常驻 MCP 服务。不要只复制单个脚本，入口还会读取相邻的 `pyproject.toml`、适配器和运行模块。升级时保留原数据目录及 `node-id`，待运行中的任务结束后再切换代码。

| 执行环境 | 运行方式与注意事项 |
| --- | --- |
| macOS / Linux | `runtime=posix`，默认解释器为 `python3`。按实际系统填写绝对路径。 |
| 原生 Windows | `runtime=windows`，默认解释器为 `python`。任务目录限本地盘符路径。使用原生 `.exe`，不接受 `.cmd` 或 `.bat` 包装器。若只找到包装器，在远端 SSH 环境把 `CODEX_BIN` 指向实际的 `codex.exe`。 |
| Windows SSH → WSL | `runtime=wsl`，必须指定 `distro`。Runner 通过 `wsl.exe --distribution … --cd ~ --exec` 启动。代码、Python、Git、CLI 登录、策略和项目均放在该发行版内，使用 Linux 路径。在 WSL 源码根目录可运行 `python3 stage_mcp_server.py "$HOME/.cli-agent-runner"`。若直接连接的是 WSL 内的 SSH 服务，选 `posix`。 |

## 2. 限制执行范围

在**执行端数据目录**创建 UTF-8 编码（无 BOM）的 `remote-policy.json`。默认目录为 `~/.claude/cli-agent-runner`，Windows 为 `%USERPROFILE%\.claude\cli-agent-runner`。设置了 `CLI_AGENT_RUNNER_DATA_DIR` 或沿用旧版目录时，以远端进程实际解析的路径为准。数据目录与上面的安装目录分开。

Linux 示例仅允许在指定项目中派发 Codex 只读任务。

```json
{
  "clis": ["codex"],
  "modes": ["read"],
  "roots": ["/home/dev/projects/sample"],
  "max_jobs": 2,
  "allow_manage": false
}
```

- 缺少策略文件时，远端默认只允许 `read`，允许全部已支持的 CLI，未限定项目根目录和并发数，远程管理关闭。`roots` 为空也表示未限定项目。建议按需缩小范围。
- `roots` 校验工作目录及其真实路径。CLI 能读取哪些文件、使用哪些工具，仍取决于系统账号权限和原生沙箱。不要把密钥、任务历史或其他敏感资料放进授权项目。
- 新任务权限取本机登记的 `modes` 与远端策略的交集。`write` 要求 Git 工作树。`full` 可能修改仓库外文件。`max_jobs` 为正整数，远端达到上限时拒绝新派发。
- `agent_manage` 的远程操作（含 `show`）要求两端均显式允许 `allow_manage=true`。只查看用量可直接使用 `agent_usage`。

### Windows 10 原生只读兼容配置

优先使用已完成配置的 `elevated` 沙箱。若 Windows 10 上无法使用它，且组织策略允许，可在专用低权限账户、无敏感资料的项目中评估下面的兼容配置。

```json
{
  "clis": ["codex"],
  "modes": ["read"],
  "roots": ["C:\\Projects\\sample"],
  "max_jobs": 1,
  "allow_manage": false,
  "windows_shell": "cmd",
  "windows_sandbox": "unelevated"
}
```

`windows_shell=cmd` 会在 Codex 任务书里提示使用 `cmd.exe` 和 `login=false`，不会修改 SSH 服务的默认 shell，也不能保证每次操作都遵循提示。`windows_sandbox` 由 Runner 传给 Codex。`unelevated` 的网络隔离较弱，且不支持设置拒绝读取的路径。Windows 10 的兼容性有限，不能仅靠 `read` 和 `roots` 隔离敏感文件。详见 [OpenAI 的 Windows 沙箱说明](https://learn.chatgpt.com/docs/windows/windows-sandbox)。

## 3. 登记和选择节点

用 `agent_nodes` 查看本机 `~/.ssh/config` 中直接写出的 `Host` 别名。发现操作不扫描网络，不展开 `Include` 或通配符，也不自动登记。

```json
{"action":"discover"}
```

用 `agent_nodes` 登记所需节点，每次选一个示例。`node` 为本地名称，可用 1–48 个英文字母、数字、下划线或连字符，保留名为 `local` 和 `all`。`host` 省略时沿用 `node`。账号、端口及密钥写在 SSH 配置中。`runner` 可填远端绝对目录或 `agent_remote.py` 的完整路径，`python` 接受 Python 命令名或解释器绝对路径，不接受附加命令。

```json
{"action":"register","node":"linux1","host":"lab-linux","runtime":"posix","runner":"/home/dev/.cli-agent-runner","python":"python3","modes":["read"]}
```

```json
{"action":"register","node":"win1","host":"lab-win","runtime":"windows","runner":"C:\\Users\\dev\\.cli-agent-runner","python":"python.exe","modes":["read"]}
```

```json
{"action":"register","node":"wsl1","host":"lab-win","runtime":"wsl","distro":"Ubuntu-24.04","runner":"/home/dev/.cli-agent-runner","modes":["read"]}
```

登记完成即启用。服务运行时每分钟尝试刷新启用节点的用量及健康信息，首次成功握手会将远端 `node_id` 绑定至本地登记。`agent_nodes` 的 `list` 默认读取缓存，传 `refresh=true` 可主动检查启用节点。

```json
{"action":"list","refresh":true}
```

选定节点后用 `agent_nodes` 检查实际的 CLI、权限和工作目录。`timeout` 为检查超时秒数，默认 10，可设 1–120。

```json
{"action":"check","node":"win1","cli":"codex","mode":"read","cwd":"C:\\Projects\\sample","timeout":30}
```

| 查看字段 | 如何判断 |
| --- | --- |
| `enabled`、`health.status`、`health.stale` | 节点应已启用且为 `online`。未检查或缓存达到 5 分钟时需重新核实。`unreachable` 时查看 `health.error`。 |
| `health.clis`、`health.running`、`health.max_jobs` | 确认目标 CLI 可见、并发未满。结合 `load`、`cpu_count`、`memory_available` 选择机器。部分系统不会报告全部指标。 |
| `health.preflight.ready` | `true` 表示本次预检通过，仍需真实任务验证。`false` 时读 `reason`。`null` 表示信息不足。当前 Codex 和 Claude Code 可核验登录状态。例行刷新会清除旧预检，按需重新 `check`。 |

任务由调用方选择节点，Runner 不会自动切换。用 `agent_models` 查询该节点的模型目录。

```json
{"node":"win1","cli":"codex","refresh":true}
```

用 `agent_usage` 查看消耗和账号额度。`node=all` 仅用于汇总用量。

```json
{"node":"all","cli":"codex"}
```

## 4. 派发、取回和续聊

本节均调用 `agent`。第一次检查可用一份已知内容的示例 README。真实任务可能消耗远端账号额度。新任务明确指定 `mode` 及远端绝对 `cwd`。

```json
{"node":"win1","cli":"codex","mode":"read","cwd":"C:\\Projects\\sample","prompt":"只读 README.md，返回首行标题。不要修改文件。","request_id":"sample-read-001","wait_sec":0}
```

若使用支持独立工作树的适配器，`worktree=true` 会在远端从当前 `HEAD` 创建分支和工作树，保留在远端供核查。即使任务为只读，创建工作树也会写入 Git 元数据。纯只读检查请省略该选项。

保存返回的 `job_id`、`request_id`，以及成功时可能提供的 `session_id`。`wait_sec` 为本次等待时间，范围 0–1500 秒，默认 30。设为 0 可在受理后返回。远端执行时限由 `CLI_AGENT_RUNNER_TIMEOUT` 单独控制，默认 3600 秒。

**查询或等待。** 把示例里的整个 `rj:…` 替换为返回的 `job_id`，保留前缀和节点身份。后续调用可省略 `node`。

```json
{"job":"rj:win1:0123456789abcdef0123456789abcdef:read:ag-20260101-120000-abc123","wait_sec":60}
```

**分页取回。** 正文较长时，等任务结束再读取 `page.text`。`offset` 以字符计，从 0 开始。`limit` 默认 16384，范围 1–65536。下一页使用 `page.next_offset`，直至值为 `null`。

```json
{"job":"rj:win1:0123456789abcdef0123456789abcdef:read:ag-20260101-120000-abc123","offset":0,"limit":4096}
```

**续聊。** 使用原 CLI、返回的有效工作目录和完整 `session_id`，沿用原权限。每轮使用新的请求号。跨节点或更改权限需另开任务。

```json
{"cli":"codex","cwd":"C:\\Projects\\sample","session":"rs:win1:0123456789abcdef0123456789abcdef:read:11111111-2222-4333-8444-555555555555","prompt":"继续只读检查，列出 README.md 的二级标题。","request_id":"sample-read-002","wait_sec":0}
```

**取消。** 对尚在运行的任务传 `cancel=true`，不要同时传分页参数。确认返回的 `state`，已结束的任务保留原结果。取消不会回滚已产生的文件改动或用量。

```json
{"job":"rj:win1:0123456789abcdef0123456789abcdef:read:ag-20260101-120000-abc123","cancel":true}
```

## 5. 断线和故障处理

**未收到任务号时，先查原请求。** `request_id` 可由调用方预先生成，允许 1–96 个英文字母、数字、下划线或连字符。省略时由发起端生成。建议每个新任务预先记录唯一编号。调用 `agent` 时仅提供原节点、请求号和可选等待时间即可查询回执。

```json
{"node":"win1","request_id":"sample-read-001","wait_sec":0}
```

| 现象 | 处理 |
| --- | --- |
| SSH 中断、超时、未确认受理 | 恢复连接后按原请求号查回。若有 `job_id` 或 `connection_error`，按任务号再查。状态未确认前不要换号重发。已登记的相同请求号会校验任务参数。确认启动前已失败后，修复原因再用新编号。 |
| 主机密钥或节点身份变化 | 核对目标机器、SSH 用户及数据目录。不要跳过密钥检查。确需更换节点时建议用新名称登记，旧任务和会话仍属于原节点。 |
| CLI 找不到、登录未知、模型目录为空 | 检查执行账号的非交互环境和二进制路径。WSL 与原生 Windows 分别登录。重新检查目标 CLI 和项目，再发真实只读任务。 |
| Windows 拒绝启动独立监督者 | 检查 Python 执行权限及 SSH 宿主的 Job Object 限制。无法脱离宿主时本次派发会失败。可另行评估 WSL 节点。 |
| 返回 `failed`、`timeout`、`lost` 或 `orphaned=true` | 查看远端任务错误和日志。`lost` 表示远端报告任务中断。若监督者已丢失且进程可能仍在，调用取消并复核结果。 |
| 暂停、预算达限、并发已满 | 检查目标节点的用量和策略，等待空位或预算重置。未知或过期额度不能按 0 计算。 |

**维护节点。** 收紧权限或停用节点前，先取回结果或取消未完成的任务。查询和取消也要通过当前权限校验。用 `agent_nodes` 的 `disable` 暂停访问，`enable` 恢复，`remove` 删除本地登记。停用及删除均不会结束远端任务或清理远端数据。修改登记参数需要先移除再登记。

```json
{"action":"disable","node":"win1"}
```

```json
{"action":"enable","node":"win1"}
```

```json
{"action":"remove","node":"win1"}
```
