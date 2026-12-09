# 安装通用本地 MCP

[English](HOSTS.md) | 简体中文

宿主应用通过 stdio 在你的 Mac 上启动 CLI Agent Runner。启用 Claude Code 或 Codex 后，Runner 就能把只读任务派给所选 CLI。接入宿主与接收任务的 CLI 可以不同，所选 CLI 使用自己的账号执行任务。

## 获取固定版本

在 macOS 上安装 Git、Python 3.11 或更高版本，以及 `uv`。安装要接入的宿主，并在接收任务的 CLI 中登录。首次启动时，`uv` 可能会从依赖锁指定的索引下载 Python 依赖。

示例固定到首个包含通用包的版本。需要安装较新版本时，可在公开安装指南里找到对应的标签。 [公开安装指南](https://github.com/wangtao9090/cli-agent-runner/tree/plugin-distribution)

```sh
git clone --branch plugins-v0.8.2 --depth 1 https://github.com/wangtao9090/cli-agent-runner.git cli-agent-runner-mcp
runner_root="$(cd cli-agent-runner-mcp/stdio && pwd -P)"
uv_bin="$(command -v uv)"
printf 'Server directory: %s\nuv executable: %s\n' "$runner_root" "$uv_bin"
```

宿主使用期间请保留检出目录。原地升级前，先等待任务结束或取消任务，再退出宿主。在检出目录根目录运行 `git fetch --depth 1 origin tag plugins-vX.Y.Z` 和 `git checkout --detach plugins-vX.Y.Z`，将示例标签换成新版本，再打开宿主。如果移动了目录，需要同步更新宿主中的路径。

## 配置宿主

将示例中的 `/absolute/path/to/uv` 和 `/absolute/path/to/stdio` 换成上面打印的可执行文件和服务目录的绝对路径，再把 `cli-agent-runner` 条目合并到宿主已有的 `mcpServers` 对象。将 `--directory-mode` 保留为最后一个参数，以启动只读服务。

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

如果宿主使用表单，选择 **STDIO**，名称填 `cli-agent-runner`，启动命令填可执行文件的路径，参数按 `args` 的顺序填入。如果参数是一个按 shell 语法解析的单行文本框，请用引号包住含空格的参数。

### Antigravity

在刚设置 `uv_bin` 和 `runner_root` 的终端里执行以下命令。

```sh
agy mcp add cli-agent-runner -- "$uv_bin" run --locked --project "$runner_root" "$runner_root/server.py" --directory-mode
agy mcp list
```

Antigravity App 可通过 **Customizations → Installed → MCP Servers** 的 **Copy Config File Path** 找到配置文件，再加入上面的 JSON 条目。IDE 可在 Agent 面板的菜单里打开 **MCP Servers**，再选 **Manage MCP Servers → View raw config**。CLI 注册步骤已实测。 [Antigravity MCP 文档](https://antigravity.google/docs/mcp/)

### CodeBuddy Code

在同一个终端执行以下命令。健康检查通过时会显示 `Connected`。

```sh
codebuddy mcp add --scope user cli-agent-runner -- "$uv_bin" run --locked --project "$runner_root" "$runner_root/server.py" --directory-mode
codebuddy mcp list
```

已实测注册和本地 MCP 连接。 [CodeBuddy Code MCP 文档](https://www.workbuddy.cn/docs/cli/mcp)

### WorkBuddy 桌面端

打开 **专家 · 技能 · 连接器 → 连接器 → 自定义连接器 → 添加 MCP Server**，在 MCP 配置编辑器中加入上面的 JSON 条目并保存。如果你的版本使用表单，就填写相应的 STDIO 命令和参数。返回服务器列表，如果 WorkBuddy 提示首次连接需要确认，对 CLI Agent Runner 选择 **信任**。 [WorkBuddy 连接器指南](https://www.workbuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Connector) · [连接器格式](https://open.workbuddy.cn/docs/connector)

WorkBuddy 桌面端 5.12.3 已通过下方的任务派发、结果取回和同会话续聊验收。

### 豆包 Work 桌面端

在电脑版豆包切换到 **豆包 Work**，进入 **插件 · 技能 → 插件 → 添加 → 新建自定义连接器**。选择 **STDIO**，命令填上面得到的 `uv` 绝对路径。下面每一行填到单独的参数框。把路径换成固定版本检出中的服务目录，路径无需加引号。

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

实测豆包 Work 2.38.20 会传入不同的 `UV_DEFAULT_INDEX`，使 `--locked` 提示锁文件需要更新。如果宿主找不到 Python，可以在连接器环境变量中把 `UV_PYTHON` 设为本机 Python 3.11 或以上的绝对路径。豆包应用插件市场接入要求远程 HTTP 或 SSE 服务。 [豆包应用插件市场要求](https://open.doubao.com/apps-plugin/docs/release/package-and-submit)

豆包 Work 2.38.20 已使用发布包的锁文件通过下方的任务派发、结果取回和同会话续聊验收。

## 验收接入

两款桌面端都在 macOS 上使用固定版本 `plugins-v0.8.2` 和已登录的 Codex CLI 进行了实测。Codex 读取合成样例文件并返回首行，宿主按任务号取回结果，再用返回的会话号要求复述原文并加上后缀。两个续聊结果均符合预期，测试文件保持原样。

1. 重启宿主或重新加载 MCP 配置。在宿主的工具列表里确认 `cli-agent-runner` 提供了 `agent` 和 `agent_models`。
2. 全新安装默认不启用任何 CLI。按设置说明明确启用 Claude Code、Codex 或两者。上面的宿主配置无需登录令牌或 API 密钥，在所选 CLI 内直接登录即可。 [启用本机 CLI](README.md#enable-a-local-cli)
3. 用示例中的临时目录刷新模型清单、派发只读任务、按任务号取回结果，再用会话号续聊。宿主和所选 CLI 都可能处理任务文本和结果，验收时请使用样例数据。 [三个可复现示例](README.md#try-three-workflows) · [隐私说明](PRIVACY.md#简体中文)
