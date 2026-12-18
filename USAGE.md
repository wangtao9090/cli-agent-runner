# Track usage and control job dispatch

The ordinary server stores job usage in `usage.sqlite3` on each machine that runs jobs. The default data directory is `~/.claude/cli-agent-runner`. The first usage query or budget request recovers available counts from jobs that have already ended. Runner tracks each job and attempt once. Directory mode exposes only two local tools and does not collect usage.

## Query usage

The JSON examples below are arguments for `agent_usage`. Call it without arguments to see all 13 CLI adapters on the local machine. To narrow the results, specify a CLI and a time range. Use Unix seconds or ISO 8601 timestamps, preferably with a time zone. Runner filters by job start time, including `since` and excluding `until`.

```json
{"cli":"codex","since":"2026-12-01T00:00:00Z","until":"2027-01-01T00:00:00Z"}
```

You can also filter by `job`, `session`, `model`, or `profile`. Remote job and session IDs include the node identity. Pass them back unchanged. When filtering by job or session, query the node that owns it. Filters apply to job statistics. Runner still reports the current account quota and policies for the node.

To refresh Codex usage on the local machine and every enabled SSH node, use the request below. If a node is unreachable, its entry contains an error and the other nodes still return results.

```json
{"node":"all","cli":"codex","refresh":true}
```

| Field | How to read it |
| --- | --- |
| `usage.jobs`, `usage.attempts` | Counts of distinct jobs and execution attempts. A job that runs twice counts as one job and two attempts. Cancelled, failed, and timed-out jobs can still incur usage. |
| `usage.metrics` | CLI-reported input, output, cache read, cache write, reasoning, and total tokens, plus paid requests, AI credits, and costs in USD. Runner prefers native totals. Input and output counts may already include cached or reasoning tokens. Avoid adding them twice. |
| `usage.session_costs` | CodeBuddy session totals. Available when the query has no model filter. See [Doubao and CodeBuddy job usage](#doubao-and-codebuddy-job-usage). |
| `usage.observed_attempts`, `usage.unknown_attempts` | The number of attempts that reported each metric and the number with no counters at all. A null value means the amount is unknown. Runner does not infer costs from model pricing. |
| `usage.by_model`, `usage.limit_signals` | Usage by model, with `(default)` for an unknown model, and counts of attempts with structured rate-limit or quota errors. These errors alone do not disable the CLI. |
| `quota` | An account snapshot that can include usage windows, percentages remaining, reset times, and a balance. Timestamps are in Unix seconds. A snapshot is independent of the job totals for the selected period. |
| `policies` | The node's pause state, budget periods and limits, recorded consumption, and missing counts. |

## Check account quotas

Runner uses the existing sign-in on the machine that runs the CLI. It requests usage and the account information needed to interpret it, without starting an inference job. Availability depends on the CLI, account type, and network connection.

| CLI | Quota source |
| --- | --- |
| Codex | The app-server method `account/rateLimits/read` returns quota windows and any available credit information. |
| Claude Code | The `get_usage` control request and quota events emitted during jobs. |
| Copilot | The native `account.getQuota` method returns percentages and usage for each window. If `resetDate` is already in the past when sampled, Runner keeps the current remaining quota, sets `reset_status=unreliable`, clears `resets_at`, and avoids blocking jobs on that basis. A valid future reset time still expires the window when it arrives. |
| Antigravity | If the installed `agy` supports the `usage` subcommand, Runner runs `agy usage --json`. Use `group` and `window_minutes` to identify the five-hour and weekly quotas for each model group. Exhausting one group alone does not disable the entire CLI. |
| DeepSeek | Runner queries the official balance endpoint when `DEEPSEEK_API_KEY` is already set in the execution environment. |
| Doubao, CodeBuddy, Qwen, Kimi, TRAE, OpenCode, Kiro, Grok | Runner has no separate account quota query for these CLIs. See `quota.reason` for details. Runner keeps any job counters and recognized error signals the CLI reports. |

Runner marks usage at 80% as `warning` and at 95% as `critical`. It blocks new jobs with `exhausted` only when a valid snapshot confirms the account cannot run them. Some accounts can still use credits after a quota window fills up.

The status is `unknown` when data is missing, `unsupported` when the CLI has no supported account query, and `stale` when the snapshot is no longer valid. Check `stale_reason` for a failed refresh, a snapshot at least 60 seconds old, or a reset time that has passed. The `last_known` snapshot is for reference only.

### Doubao and CodeBuddy job usage

For Doubao, Runner reads `usage` or `result.usage` from the final response, including native ACP cache and reasoning counters. A text-only result without usage counts toward `unknown_attempts`. Runner cannot recover token counts from the response text.

For CodeBuddy, Runner prefers complete `modelUsage` details for the current call to avoid counting cached history again. It treats a placeholder `total_cost_usd` of zero as missing. If a response includes version 1 of `codebuddy.ai/sessionCost`, Runner stores the session total separately. After an upgrade, Runner can recover those snapshots from retained responses without recording the original jobs twice.

For each session that matches the filters, Runner uses the most recent reported snapshot. Within `usage.session_costs`, `sessions` counts sessions with snapshots, `metrics` totals the reported tokens and native `credits`, and `observed_sessions` counts the sessions that reported each metric. Totals exclude missing values.

**Do not add session totals to job usage.** A session can include turns before the selected period and activity from other clients, even when the query selects a single job. Budgets use only the job records. A model filter omits session totals because Runner cannot reliably attribute them to a particular model.

### Shared quotas across nodes

A request with `node=all` returns results by node in `nodes` and shared quotas in `accounts`. If an entry contains `quota_ref`, read `accounts[quota_ref].quota`. Otherwise, read the entry's own `quota`. Each shared entry lists its member `nodes` and the source `node` for the most recent valid snapshot. Grouping changes how quotas appear. Each node keeps its own jobs, budgets, and pause settings.

- **Automatic grouping** uses the same Codex app-server process to query both the quota and `account/read`. Runner sets `grouped_by=identity` only when at least two nodes have valid snapshots with the same verified service origin, user, and workspace. Each node stores a digest of the combined identity. Cross-node comparisons use a fresh random value for each request. Automatic group IDs are valid only within that response. Matching percentages or reset times alone never establish identity.
- **Manual grouping** takes precedence. Set the same alias on each machine sharing a quota, for example `CLI_AGENT_RUNNER_USAGE_GROUPS='{"codex":"shared-team"}'`. On remote machines, set it in the non-interactive SSH environment. Keep email addresses, keys, and tokens out of aliases. Runner groups by CLI and alias and reports `grouped_by=manual`.
- **Upgrades** preserve access to older nodes and snapshots without identity data as separate entries. Keep the data directories, update both ends, and restart the collector and MCP client. Check the result with `{"node":"all","cli":"codex","refresh":true}`.

## Refresh every minute

At startup, the ordinary MCP server checks for accounts due for a refresh. Every 60 seconds it refreshes account quotas, the local and remote CLI inventories, and the health of enabled SSH nodes. Quota checks run independently of installation and sign-in checks. A manual `refresh=true` leaves the next scheduled refresh unchanged. Runner records job usage as each attempt ends. The model catalog has its own refresh schedule. You can also refresh remote models manually.

To keep collecting usage after the MCP client exits, register the first command below with your operating system's per-user service manager. Use the same user, `PATH`, sign-in environment, and data directory as the MCP server. The second command runs a single check.

```sh
.venv/bin/python agent_service.py
.venv/bin/python agent_service.py --once
```

The collector and MCP clients share one refresh schedule. A single collector suffices for clients using the same data directory. A sleeping or offline machine cannot refresh its data. Refreshes also stop when no collector or MCP server is running.

- Set `CLI_AGENT_RUNNER_USAGE_PROBES=0` to turn off account quota queries while keeping job records, CLI version checks, and sign-in checks. By default, Runner skips automatic quota queries for CLIs with custom executable paths. After verifying the path, set the variable to `1` on the execution machine or request a manual refresh.
- Use a separate `CLI_AGENT_RUNNER_DATA_DIR` for a new account to keep prior jobs and snapshots separate. The database stores counts, models, and session summaries. Job directories retain prompts, native logs, and results. Restrict access to the data directory.

## Pause dispatch and set budgets

Each example below is a separate `agent_manage` request. Run only the actions you need.

Set a daily budget of 100,000 tokens for local Codex and request a warning at 80%.

```json
{"action":"set_budget","cli":"codex","window":"day","metric":"tokens","limit":100000,"threshold":80}
```

Inspect the current policy.

```json
{"action":"show","cli":"codex"}
```

Pause new jobs.

```json
{"action":"pause","cli":"codex"}
```

Resume dispatch without clearing the budget.

```json
{"action":"resume","cli":"codex"}
```

Remove the budget.

```json
{"action":"clear_budget","cli":"codex"}
```

Each CLI and profile scope can have one budget. Setting another replaces it. Periods follow UTC days, weeks starting on Monday, or calendar months. Supported metrics are `tokens`, `jobs`, `requests`, and `cost_usd`. Runner warns at the configured threshold and blocks subsequent jobs, including session continuations, when recorded usage reaches the limit. Pausing and budgeting apply independently.

**A budget cannot guarantee a hard billing cap.** Runner counts only known usage already on record. Jobs in progress and concurrent jobs can incur additional costs.

For Kimi, Kiro, and DeepSeek, set `profile` to `read`, `write`, or `full`. Omit it to cover all profiles for that CLI. Both profile-specific and global policies apply. Other CLIs use `default`. To manage a remote node, specify `node` and enable remote management at both ends. See [SSH node policies](SSH-NODES.md#2-restrict-remote-execution).
