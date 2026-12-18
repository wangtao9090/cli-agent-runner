# Run CLI agents on SSH nodes

The ordinary server accepts a `node` argument on `agent` calls. To run a new job locally, omit `node` or set it to `local`. To run it remotely, select a registered node. Runner uses the system OpenSSH client to start `agent_remote.py` on that machine and sends the request over standard input.

The remote machine uses its own CLIs, accounts, working directories, and job records. **Runner does not synchronize repositories, uncommitted changes, or sign-in credentials.** Directory mode (`--directory-mode`) supports only local, read-only jobs.

The hostnames, paths, job IDs, and session IDs below are examples. Each section names the MCP tool to call. Pass only the JSON object as its arguments.

## First-time setup

The ordinary server reads the current user's settings at startup. If you have any registered nodes, including disabled ones, or previously chose local execution, Runner keeps that configuration.

For new users, Runner includes setup instructions in the MCP initialization response. Your client decides whether to display them. Initialization and tool listing do not open a form, wait for input, or read SSH aliases. If the instructions are hidden, ask your assistant to “Set up execution nodes for CLI Agent Runner.”

Use `agent_nodes` for the following requests. Start by checking the current state. This request leaves the settings unchanged.

```json
{"action":"setup"}
```

If your client supports MCP forms, use the next request to open the setup form. Declining, cancelling, or letting the form time out leaves the settings unchanged.

```json
{"action":"setup","interactive":true}
```

If forms are unavailable, ask the user to choose in chat and pass their selection as `choice`. For example, use the following request for local execution.

```json
{"action":"setup","choice":"local"}
```

| Choice | Effect |
| --- | --- |
| `local` | Run jobs on this machine. You can add SSH nodes later. |
| `ssh` | Show the setup steps. Call `discover` when the user asks to see candidates. Confirm each machine, its permissions, and its remote paths with the user before calling `register`. |
| `later` | Allow local jobs now and offer setup again at the next startup. |

Setup choices leave permissions for registered nodes unchanged. Use `disable` to suspend access to an existing node. Keep passwords, private keys, and tokens out of MCP arguments. The user's SSH client handles authentication.

## Check available CLIs

Call `agent_nodes` with `action=inventory` to check the local machine by default. The example refreshes the local machine and all enabled SSH nodes. Replace `all` with a node name to check one machine. Add `cli` to filter the results.

```json
{"action":"inventory","node":"all","refresh":true}
```

| Field | What to check |
| --- | --- |
| `clis` | Executables visible to the current account and allowed by policy. A missing CLI may be uninstalled, outside the search path, or excluded by policy. The model catalog and usage records can still list the adapter and its history. |
| `inventory` | Entries keyed by CLI name. Check `installed`, `runnable` (whether the version command succeeded), `version`, and `supported` (whether the version meets known requirements). |
| `auth` | Runner recognizes explicit sign-in signals from Codex and Claude Code. Values are `logged_in`, `unavailable`, and `unknown`. Other CLIs return `unknown`. A timeout or inconclusive check leaves the result unknown. |
| `checked_at`, `stale` | Unix time of the last complete inventory and whether the inventory is missing or at least 60 seconds old. Older nodes may provide only names. Other fields then remain unknown. Offline nodes report individual errors. |

Use `check` with `cli`, `cwd`, and `mode` to verify a specific project and permission mode. The scheduled inventory check runs version commands and supported sign-in checks every minute without starting model jobs. Runner checks common absolute installation paths and ignores relative paths. Run the service only in a trusted CLI environment.

Runner stores the first-time choice in `node-setup.json`, node registrations in `nodes.json`, and local and remote inventory caches in `inventory.json` and `node-inventory.json`. These files belong in the user's Runner data directory. The remote machine controls which CLIs it exposes through `remote-policy.json`. Keep user data out of deployment copies. If you move the code on an existing node, preserve its data directory and node identity.

## 1. Prepare the remote machine

Install the [ordinary server](README.md#ordinary-server-and-claude-desktop-extension) on the machine that initiates jobs. Configure SSH under the same operating system account that runs MCP. Set up OpenSSH separately even if you already have remote desktop access. Adapt the following entries for `~/.ssh/config`.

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

Verify the SSH host key fingerprint through a trusted channel and complete the first sign-in. Then confirm that the initiating machine can connect without prompting. Runner requires a known host key and disables SSH agent forwarding, port forwarding, and terminal allocation.

```sh
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes lab-linux "python3 --version"
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes lab-win "python.exe --version"
```

Install Python 3.11 or later, Git, and the required CLIs in the environment where jobs will run. Sign in to each CLI as the account that will run it and prepare the project directory. A non-interactive SSH session can have a different `PATH` from a desktop terminal. Run `codex login status` in that environment to check Codex sign-in.

**Deploy the same Runner version on both machines.** If the remote machine already has a source checkout, specify the directory containing `agent_remote.py` when you register the node. You can also stage just the runtime files from the local source root. The following commands assume a first installation with no existing `.cli-agent-runner` directory in the remote user's home. Choose one target.

```sh
bundle=$(mktemp -d)
python3.11 stage_mcp_server.py "$bundle"
target=lab-linux   # Use lab-win for Windows.
scp -r "$bundle" "$target":.cli-agent-runner
```

The remote machine does not need a persistent MCP server. Copy the entire staged directory. The entry point reads the adjacent `pyproject.toml` and imports the adapters and runtime modules. For upgrades, preserve the original data directory and `node-id`. Let running jobs finish before switching versions.

| Environment | Runtime and paths |
| --- | --- |
| macOS or Linux | Use `runtime=posix`. The default interpreter is `python3`. Use absolute paths appropriate for the remote machine. |
| Native Windows | Use `runtime=windows`. The default interpreter is `python`. Job directories must use local drive-letter paths. Runner requires native `.exe` files and rejects `.cmd` and `.bat` wrappers. If SSH finds only a wrapper, set `CODEX_BIN` in the remote SSH environment to the actual `codex.exe` path. |
| Windows SSH to WSL | Use `runtime=wsl` and specify `distro`. Runner starts the distribution with `wsl.exe --distribution … --cd ~ --exec`. Keep the code, Python, Git, CLI sign-in, policy, and project inside that distribution and use Linux paths. From a WSL source checkout, run `python3 stage_mcp_server.py "$HOME/.cli-agent-runner"`. If you connect directly to an SSH server inside WSL, use `posix`. |

## 2. Restrict remote execution

Create `remote-policy.json` in the **remote machine's data directory** using UTF-8 without a byte order mark. The default is `~/.claude/cli-agent-runner` on macOS and Linux or `%USERPROFILE%\.claude\cli-agent-runner` on Windows. If you set `CLI_AGENT_RUNNER_DATA_DIR` or use a legacy directory, use the path the remote process resolves. Keep this directory separate from the code installation.

This Linux policy allows only read-only Codex jobs in the specified project.

```json
{
  "clis": ["codex"],
  "modes": ["read"],
  "roots": ["/home/dev/projects/sample"],
  "max_jobs": 2,
  "allow_manage": false
}
```

- Without a policy file, the remote machine allows `read` for all supported CLIs, imposes no project-root or concurrency limit, and disables remote management. An empty `roots` list also leaves projects unrestricted. Limit access to what the jobs need.
- Runner checks the working directory and its resolved path against `roots`. The operating system account and native CLI sandbox determine which files and tools the CLI can access. Keep keys, job history, and other sensitive data outside authorized projects.
- A new job can use only modes allowed by both the local registration and the remote policy. The `write` mode requires a Git worktree. The `full` mode may allow changes outside the repository. Set `max_jobs` to a positive integer to reject new jobs when the remote machine reaches that limit.
- All remote `agent_manage` calls, including `show`, require explicit `allow_manage=true` at both ends. Use `agent_usage` to view usage without enabling remote management.

### Read-only compatibility settings for native Windows 10

Prefer a configured `elevated` sandbox. If it is unavailable on Windows 10 and your organization permits it, evaluate the following settings with a dedicated low-privilege account and a project that contains no sensitive data.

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

Setting `windows_shell=cmd` asks Codex to use `cmd.exe` with `login=false` in its task instructions. The SSH server's default shell stays unchanged. Codex may still use a different shell for some operations.

Runner passes `windows_sandbox` to Codex. The `unelevated` sandbox has weaker network isolation and cannot deny reads for specific paths. Windows 10 support is limited. The `read` mode and `roots` checks alone cannot isolate sensitive files. See [OpenAI's Windows sandbox guide](https://learn.chatgpt.com/docs/windows/windows-sandbox).

## 3. Register and select a node

Use `agent_nodes` to list explicit `Host` aliases in the local `~/.ssh/config`. Discovery reads that file only. It skips `Include` directives and wildcard entries, never scans the network, and leaves registration to you.

```json
{"action":"discover"}
```

Register each approved node with `agent_nodes`. Choose the example that matches the execution environment.

- `node` is the local name. Use 1 to 48 ASCII letters, digits, underscores, or hyphens. The names `local` and `all` are reserved.
- `host` defaults to `node`. Keep the username, port, and identity file in your SSH configuration.
- `runner` accepts an absolute directory on the remote machine or the full path to `agent_remote.py`.
- `python` accepts a Python command name or an absolute path to the interpreter. Omit command-line options and additional commands.

**macOS or Linux**

```json
{"action":"register","node":"linux1","host":"lab-linux","runtime":"posix","runner":"/home/dev/.cli-agent-runner","python":"python3","modes":["read"]}
```

**Native Windows**

```json
{"action":"register","node":"win1","host":"lab-win","runtime":"windows","runner":"C:\\Users\\dev\\.cli-agent-runner","python":"python.exe","modes":["read"]}
```

**Windows SSH to WSL**

```json
{"action":"register","node":"wsl1","host":"lab-win","runtime":"wsl","distro":"Ubuntu-24.04","runner":"/home/dev/.cli-agent-runner","modes":["read"]}
```

Registration enables the node immediately. While the service is running, it tries to refresh each enabled node's usage and health every minute. The first successful handshake binds the remote `node_id` to the local registration. The `list` action reads the cache by default. Set `refresh=true` to check enabled nodes now.

```json
{"action":"list","refresh":true}
```

Once you select a node, use `agent_nodes` to check the CLI, permission mode, and working directory for the job. The `timeout` value is in seconds. It defaults to 10 and accepts 1 to 120.

```json
{"action":"check","node":"win1","cli":"codex","mode":"read","cwd":"C:\\Projects\\sample","timeout":30}
```

| Fields | How to interpret the result |
| --- | --- |
| `enabled`, `health.status`, `health.stale` | Confirm the node is enabled and `online`. Check again if the node has never been checked or its health data is at least five minutes old. If the status is `unreachable`, inspect `health.error`. |
| `health.clis`, `health.running`, `health.max_jobs` | Verify the CLI is visible and the node has capacity. Use `load`, `cpu_count`, and `memory_available` to compare machines when those metrics are available. |
| `health.preflight.ready` | A value of `true` means the checks passed. Run a real job to verify execution. If the value is `false`, read `reason`. A value of `null` means the check was inconclusive. Runner can check sign-in for Codex and Claude Code. Routine refreshes clear previous preflight results, so repeat `check` as needed. |

The caller selects the node. Runner never switches nodes automatically. Use `agent_models` to query the selected node's model catalog.

```json
{"node":"win1","cli":"codex","refresh":true}
```

Use `agent_usage` to check job usage and account quotas. In a usage query, `node=all` combines results from the local machine and enabled SSH nodes. Select a single node when dispatching a job.

```json
{"node":"all","cli":"codex"}
```

## 4. Run a job, retrieve results, and resume a session

Use `agent` for every request in this section. For a first test, use a sample README with a known first line. A real job may consume quota on the remote account. Specify an explicit `mode` and an absolute remote `cwd` for each new job.

```json
{"node":"win1","cli":"codex","mode":"read","cwd":"C:\\Projects\\sample","prompt":"Read only README.md and return its first-line heading. Do not modify any files.","request_id":"sample-read-001","wait_sec":0}
```

For adapters that support separate worktrees, `worktree=true` creates a branch and a worktree from the remote repository's current `HEAD`. Runner keeps the worktree on the remote machine for inspection. Creating it writes Git metadata even for read-only jobs. Omit the option for a strictly read-only check.

Save the returned `job_id` and `request_id`, along with any `session_id` returned on success. The `wait_sec` parameter controls how long to wait for this call. It defaults to 30 seconds and accepts 0 to 1500. Use 0 to return as soon as Runner accepts the job. The remote `CLI_AGENT_RUNNER_TIMEOUT` separately limits the job's runtime and defaults to 3600 seconds.

**Check status or wait.** Replace the entire example `rj:…` value with the returned `job_id`, including its prefix and node identity. You can omit `node` on subsequent calls.

```json
{"job":"rj:win1:0123456789abcdef0123456789abcdef:read:ag-20260101-120000-abc123","wait_sec":60}
```

**Page through long results.** Wait for the job to finish, then read `page.text`. The character offset starts at 0. The default `limit` is 16384 characters and the allowed range is 1 to 65536. Pass `page.next_offset` as the next `offset` until it returns `null`.

```json
{"job":"rj:win1:0123456789abcdef0123456789abcdef:read:ag-20260101-120000-abc123","offset":0,"limit":4096}
```

**Resume a session.** Use the original CLI, the effective working directory from the result, and the complete `session_id`. Runner retains the original permission mode. Use a fresh request ID for each turn. Start a new job to switch nodes or change permissions.

```json
{"cli":"codex","cwd":"C:\\Projects\\sample","session":"rs:win1:0123456789abcdef0123456789abcdef:read:11111111-2222-4333-8444-555555555555","prompt":"Continue the read-only review and list the level-two headings in README.md.","request_id":"sample-read-002","wait_sec":0}
```

**Cancel a running job.** Pass `cancel=true` and omit pagination arguments. Check the returned `state`. If the job already finished, Runner keeps its original result. Cancellation leaves prior file changes and usage in place.

```json
{"job":"rj:win1:0123456789abcdef0123456789abcdef:read:ag-20260101-120000-abc123","cancel":true}
```

## 5. Recover from disconnects and troubleshoot failed jobs

**If you did not receive a job ID, look up the original request first.** A caller-supplied `request_id` can contain 1 to 96 ASCII letters, digits, underscores, or hyphens. The initiating machine generates one if omitted. For reliable recovery, generate and save a unique ID before submitting each new job. To retrieve the receipt, call `agent` with only the original node, request ID, and optional wait time.

```json
{"node":"win1","request_id":"sample-read-001","wait_sec":0}
```

| Symptom | What to do |
| --- | --- |
| SSH disconnected, the call timed out, or acceptance is uncertain | After reconnecting, look up the original request ID. If you have a job ID, use it to check the job again, including after a `connection_error`. Avoid resubmitting with a new ID until you know what happened. Runner checks the job arguments for a previously registered request ID. If you confirm the job failed before launch, fix the cause and try again with a new ID. |
| The host key or node identity changed | Verify the machine, SSH user, and data directory. Keep host key checks enabled. If replacing a node, register the replacement under a new name. Existing jobs and sessions belong to the original node. |
| The CLI is missing, sign-in is unknown, or the model catalog is empty | Check the execution account's non-interactive environment and executable paths. Sign in separately in WSL and native Windows. Check the CLI and project again, then run a real read-only job. |
| Windows cannot start a detached supervisor | Check Python execution permissions and the SSH host's Job Object restrictions. Dispatch fails if the supervisor cannot detach. Consider a WSL node if appropriate. |
| A job reports `failed`, `timeout`, `lost`, or `orphaned=true` | Review the remote job error and logs. The `lost` state means the remote machine reported an interruption. If the supervisor disappeared and the process may still be running, request cancellation and confirm the result. |
| Dispatch is paused, the budget is exhausted, or all job slots are busy | Check the target node's usage and policies. Wait for capacity or a budget reset as appropriate. Treat missing or stale quota data as unknown. |

### Maintain registrations

Retrieve results or cancel outstanding jobs before tightening permissions or disabling a node. Current permissions also apply to polling and cancellation.

Use `agent_nodes` to disable access, re-enable it, or remove the local registration. Disabling or removing a node leaves remote jobs running and remote data intact. To change the registration settings, remove the entry and register the node again.

```json
{"action":"disable","node":"win1"}
```

```json
{"action":"enable","node":"win1"}
```

```json
{"action":"remove","node":"win1"}
```
