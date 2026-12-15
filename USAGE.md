# 查询用量和控制派发

普通版在每台执行机器的数据目录中维护 `usage.sqlite3`。默认目录为 `~/.claude/cli-agent-runner`。首次查询或设置预算时会从已有终态任务中补录能恢复的计数，之后按任务和尝试去重。目录版不收集这些信息，仍只有两项本地工具。

## 查一次用量

以下代码块是 MCP 参数。调用 `agent_usage`，省略参数查看本机全部 13 个 CLI，也可以指定一个 CLI 和时间范围。时间接受 Unix 秒或 ISO 8601，推荐附时区。统计按任务开始时间，包含起点、不包含终点。

```json
{"cli":"codex","since":"2026-12-01T00:00:00Z","until":"2027-01-01T00:00:00Z"}
```

按 `job`、`session`、`model`、`profile` 可进一步筛选。远端任务号和会话号带节点身份，原样传回即可。筛选只影响任务统计，账号的当前额度和策略仍按执行节点展示。查询所有已启用节点时，个别机器不可达会在其下显示错误。

```json
{"node":"all","cli":"codex","refresh":true}
```

| 字段 | 解释 |
| --- | --- |
| `usage.jobs`、`attempts` | 去重后的任务数和尝试数。重试两次执行会计入两次尝试，仍是一个任务。取消、失败或超时也可能产生用量。 |
| `usage.metrics` | 统计 CLI 上报的输入、输出、缓存读写、推理 token、总 token、付费请求、AI credits 和美元费用。优先使用原生合计。缓存和推理可能已含在输入或输出里，勿重复相加。 |
| `observed_attempts`、`unknown_attempts` | 各指标有数据的尝试数、完全缺少计数的尝试数。空值代表无法确认，不按 0 计费。不根据模型价格估算账单。 |
| `by_model`、`limit_signals` | 按已知模型归类，缺失时记为 `(default)`。结构化错误可标记限流或额度拒绝的尝试次数，不据此停用整个 CLI。 |
| `quota` | 独立的账号快照，可能包含用量窗口、剩余比例、重置时间或余额。时间戳均为 Unix 秒。与任务统计的口径不同。 |
| `policies` | 当前节点的暂停状态、周期预算、已知消耗和缺失计数。 |

账号探测使用执行机器已有登录，仅调用供方的用量接口，不派发推理任务。实际账号是否支持取决于原生 CLI、账号类型和网络。

| CLI | 账号额度来源 |
| --- | --- |
| Codex | app-server 的 `account/rateLimits/read`，读取额度窗口和可用的积分信息 |
| Claude Code | 控制通道 `get_usage` 和任务中的额度事件 |
| Copilot | 原生 `account.getQuota` 返回的请求配额 |
| DeepSeek | 在执行环境已有 `DEEPSEEK_API_KEY` 时查询官方余额接口 |
| Antigravity、豆包、CodeBuddy、Qwen、Kimi、TRAE、OpenCode、Kiro、Grok | 未接入独立账号接口。保留 CLI 返回的任务计数和可识别的错误信号。 |

达到 80% 或 95% 时分别标为 `warning` 和 `critical`。仅在有效快照能确认账号不可用时以 `exhausted` 拦截新任务。额度窗口用满后仍可能允许使用积分。缺少数据、无独立接口或快照失效分别标为 `unknown`、`unsupported` 和 `stale`。失效原因见 `stale_reason`，包括刷新失败、超过 60 秒或已过原生重置时间。此时仅保留 `last_known` 供参考。

## 每分钟刷新

普通 MCP 进程启动时会检查到期账号，之后按 60 秒周期运行，同时更新本机与已启用 SSH 节点的 CLI 清单和节点健康状态。账号额度查询与 CLI 的安装、登录检查各自独立。手动传 `refresh=true` 不改变下一次定时刷新。任务消耗在每次尝试结束时记录。模型目录沿用自身周期，远端模型可手动刷新。

需要在退出 MCP 客户端后持续采集时，可用同一用户、相同 PATH、登录环境和数据目录，将以下第一条命令交给系统的用户级服务管理器。第二条用于单次检查。常驻服务与多个 MCP 客户端共享时钟，无需为每个客户端重复配置。机器休眠、离线或服务停止时无法刷新。

```sh
.venv/bin/python agent_service.py
.venv/bin/python agent_service.py --once
```

- `CLI_AGENT_RUNNER_USAGE_PROBES=0` 关闭账号额度查询，保留任务账本和 CLI 版本、登录状态检测。设置了自定义 CLI 路径时，默认跳过对应的自动探测。确认路径可信后可在执行端设为 `1` 启用，也可以手动刷新。
- 同一账号在多台机器登录时，可在这些机器各自的 Runner 环境中配置相同的 `CLI_AGENT_RUNNER_USAGE_GROUPS='{"codex":"shared-team"}'`。远端应配置在其非交互 SSH 环境内。仅使用别名，勿填写密钥或邮箱。`node=all` 以 CLI 和组名合并快照，优先使用最新有效数据，结果在 `accounts`，各节点以 `quota_ref` 引用。各机任务账本、预算和暂停状态仍独立。
- 新账号建议使用独立的 `CLI_AGENT_RUNNER_DATA_DIR`，避免混入同一目录内旧账号的任务或快照。账本存计数、模型和会话摘要，任务正文、原生日志与结果按原有机制保存在任务目录。请限制数据目录访问权限。

## 暂停和预算

以下均调用 `agent_manage`。下面的示例为本机 Codex 设置每日 10 万 token 的预算，随后分别展示查询、暂停、恢复、清除预算的参数。仅执行实际需要的操作。

```json
{"action":"set_budget","cli":"codex","window":"day","metric":"tokens","limit":100000,"threshold":80}
```
```json
{"action":"show","cli":"codex"}
```
```json
{"action":"pause","cli":"codex"}
```
```json
{"action":"resume","cli":"codex"}
```
```json
{"action":"clear_budget","cli":"codex"}
```

每个 CLI 和配置范围可设置一条预算，再次设置会替换。周期支持 UTC 日、周（从周一开始）和自然月。指标可选 `tokens`、`jobs`、`requests`、`cost_usd`。达到预警阈值会提示，达到预算后阻止后续派发，包括续聊。暂停和预算各自生效，恢复派发不会清除预算。**预算仅计算已入账的已知消耗，无法保证账单硬上限。** 在途和并发任务仍可能产生额外费用。

Kimi、Kiro 和 DeepSeek 可指定 `profile` 为 `read`、`write` 或 `full`，省略时策略覆盖该 CLI 的所有配置，单独配置与全局策略同时生效。其他 CLI 使用 `default`。管理远端需指定 `node` 且两端均允许远程管理，详见 [SSH 节点说明](SSH-NODES.md)。
