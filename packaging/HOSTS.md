# Install the local MCP server

The host app starts CLI Agent Runner over stdio on your Mac. The runner can delegate read-only tasks to Claude Code or Codex when you enable one of them. You can use any compatible host while the selected CLI handles the task in its own account.

## Get a pinned version

Install Git, Python 3.11 or later, and `uv` on macOS. Install the host you want to use. Install and sign in to the CLI you want to receive tasks. When you first launch the server, `uv` may download Python dependencies from the package indexes in the lockfile.

The example pins the first version with a standalone package. Use the tag in the [published installation guide](https://github.com/wangtao9090/cli-agent-runner/tree/plugin-distribution) to install a newer version.

```sh
git clone --branch plugins-v0.8.2 --depth 1 https://github.com/wangtao9090/cli-agent-runner.git cli-agent-runner-mcp
runner_root="$(cd cli-agent-runner-mcp/stdio && pwd -P)"
uv_bin="$(command -v uv)"
printf 'Server directory: %s\nuv executable: %s\n' "$runner_root" "$uv_bin"
```

Keep the checkout in place while the host uses it. Before upgrading in place, let running jobs finish or cancel them and quit the host. From the checkout root, run `git fetch --depth 1 origin tag plugins-vX.Y.Z` and `git checkout --detach plugins-vX.Y.Z` with the new tag, then reopen the host. If you move the checkout, update the paths in the host configuration.

## Configure the host

The example uses absolute paths. Replace `/absolute/path/to/uv` with the executable path above and `/absolute/path/to/stdio` with the printed server directory. Add the `cli-agent-runner` entry to your host’s existing `mcpServers` object. Keep `--directory-mode` as the last argument to launch the read-only server.

```json
{
  "mcpServers": {
    "cli-agent-runner": {
      "command": "/absolute/path/to/uv",
      "args": [
        "run",
        "--locked",
        "--project",
        "/absolute/path/to/stdio",
        "/absolute/path/to/stdio/server.py",
        "--directory-mode"
      ]
    }
  }
}
```

If the host provides separate fields, select **STDIO**, name the server `cli-agent-runner`, put the executable path in **Command**, and enter the values from `args` in order. For a single shell-style arguments field, quote any argument containing spaces.

### Antigravity

For the CLI, run the following in the shell where you set `uv_bin` and `runner_root`.

```sh
agy mcp add cli-agent-runner -- "$uv_bin" run --locked --project "$runner_root" "$runner_root/server.py" --directory-mode
agy mcp list
```

For the Antigravity App, open **Customizations → Installed → MCP Servers** and use **Copy Config File Path** to find the file for the JSON entry. For the IDE, open **MCP Servers** from the agent panel menu, then choose **Manage MCP Servers → View raw config**. CLI registration was tested. [Antigravity MCP documentation](https://antigravity.google/docs/mcp/)

### CodeBuddy Code

Run the following in the same shell. A successful health check displays `Connected`.

```sh
codebuddy mcp add --scope user cli-agent-runner -- "$uv_bin" run --locked --project "$runner_root" "$runner_root/server.py" --directory-mode
codebuddy mcp list
```

Registration and the local MCP connection were tested. [CodeBuddy Code MCP documentation](https://www.workbuddy.cn/docs/cli/mcp)

### WorkBuddy desktop

Open **Experts · Skills · Connectors → Connectors → Custom connectors → Add MCP Server**. Add the JSON entry in the MCP configuration editor and save it. If your version uses a form, fill in the STDIO command and arguments. Return to the server list and select **Trust** for CLI Agent Runner if WorkBuddy asks for first-connection approval. [WorkBuddy connector guide](https://www.workbuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Connector) · [Connector format](https://open.workbuddy.cn/docs/connector)

WorkBuddy Desktop 5.12.3 passed the dispatch, result retrieval, and same-session follow-up checks below.

### Doubao Work desktop

In the desktop app, switch to **Doubao Work** and open **Plugins & Skills → Plugins → Add → New Custom Connector**. Choose **STDIO** and use the absolute `uv` command. Add each line below in its own argument field. Replace the paths with the directory from the pinned clone and enter them without quotes.

```text
run
--directory
/absolute/path/to/stdio
--project
/absolute/path/to/stdio
--frozen
--no-config
/absolute/path/to/stdio/server.py
--directory-mode
```

Doubao Work 2.38.20 set a different `UV_DEFAULT_INDEX` in our test. The `--locked` launcher reported that the lockfile needed an update. If the app cannot find Python, set `UV_PYTHON` in the connector to the absolute path of an installed Python 3.11 or later. The Doubao app plugin marketplace requires a remote HTTP or SSE server. [Doubao marketplace requirements](https://open.doubao.com/apps-plugin/docs/release/package-and-submit)

Doubao Work 2.38.20 passed the dispatch, result retrieval, and same-session follow-up checks below using the published lock.

### DeepSeek Harness

In DeepSeek Harness Desktop or the local Web UI, open **Plugins → Connectors** and add a custom MCP server. Choose **stdio**, enter `cli-agent-runner` as the name, and use the absolute command and arguments in the generic configuration above. Test the connection, then enable it. The custom connector UI is available from `0.2.3-alpha.3`. [Connector release notes](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.2.3-alpha.3)

For the Harness CLI, save this Cordis patch as `cli-agent-runner.cordis.yml` and substitute the actual absolute paths.

```yaml
- insert:
    - id: cli-agent-runner-mcp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: cli-agent-runner
        transport: stdio
        command: /absolute/path/to/uv
        args:
          - run
          - --locked
          - --project
          - /absolute/path/to/stdio
          - /absolute/path/to/stdio/server.py
          - --directory-mode
```

Pass `--patch` before the profile's own arguments. Set `DEEPSEEK_API_KEY` in the shell that runs this example for the host's own model calls. Enable Codex or Claude Code in the Runner directory settings before submitting a task.

```sh
dsh --profile headless --patch ./cli-agent-runner.cordis.yml \
  --permission-mode read-only --approval-policy never --json \
  'Use CLI Agent Runner to list the enabled models.'
```

DeepSeek Harness `0.2.3-alpha.4` discovered `agent` and `agent_models` over local stdio in both the headless CLI and the Web host. Model-driven calls and the Desktop connector UI still need account-based verification. [Official MCP configuration](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.3-alpha.4/packages/mcp/mcp-client/README.md)

## Check that it works

The WorkBuddy Desktop and Doubao Work tests used the pinned `plugins-v0.8.2` package on macOS and a signed-in Codex CLI. Each delegate read a synthetic file and returned its first line. The host retrieved that result by job ID and used the returned session ID to ask for the same text with a suffix. Both follow-ups returned the expected text and the test files stayed unchanged.

1. Restart the host or reload its MCP configuration. In the host’s tool list, look for `agent` and `agent_models` under `cli-agent-runner`.
2. A fresh installation has no delegates enabled. Follow the setup guide to explicitly enable Claude Code, Codex, or both. The Runner connector configuration takes no API keys or login tokens. Authenticate in the host and sign in to the selected CLI separately. [Enable a local CLI](README.md#enable-a-local-cli)
3. Use the temporary sample directory in the walkthrough. Refresh the model catalog, submit a read-only task, use its job ID to retrieve the result, and pass the returned session ID to continue the conversation. Both the host and the selected CLI may process the task text and result, so keep the example input synthetic. [Three sample workflows](README.md#try-three-workflows) · [Privacy](PRIVACY.md)
