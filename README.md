# ai-crew — MCP Server for Claude Code

将 **GitHub Copilot CLI**、**Codex CLI**、**Antigravity CLI（agy）** 和 **豆包 CLI** 封装为 Codex、Claude Code 等 MCP 客户端可调用的工具。

各工具的常见用途如下。

```
Antigravity → 技术调研 / 文档生成（长上下文，输出落地文件）
Codex       → 后台子代理：在 git 仓库里写代码改文件、只读分析、审查改动
Copilot     → Code Review（垂直代码训练，冷酷模式极简输出）
豆包        → 中文写作、小说润色（按当前账号选择模型）
Claude      → 决策 + 编码 + 调度（只做高价值事）
```

---

## 工具列表（11 个）

| 工具 | 说明 |
|------|------|
| `copilot` | 通用编程任务：代码解释、重构建议、技术调研 |
| `copilot_review` | 专用 Code Review，预置冷酷 prompt，强制 `[FILE:LINE] SEVERITY:` 格式 |
| `doubao_models` | 查询当前账号的模型列表，包含 ID、名称和每个模型支持的推理强度 |
| `doubao` | 使用豆包 CLI 执行一次文本任务，直接返回全文 |
| `novel_deai` | 小说去 AI 味，支持 Copilot 和豆包。超过 1600 字符时返回后台任务号 |
| `antigravity_models` | 查询 Antigravity CLI 今天可用的模型号和名称 |
| `antigravity_research` | 技术调研，完整报告落地文件，只返回摘要给 Claude |
| `antigravity_analyze_file` | 分析本地文件，结果落地文件 |
| `antigravity_write_doc` | 生成或更新 `.md` 文档，支持覆盖 / 追加 |
| `codex` | 把本机 Codex CLI 当后台子代理：在 git 仓库里直接改文件（`mode=write`，默认）或只读（`mode=read`） |
| `codex_review` | 让 Codex 只读审查未提交改动、某次提交或相对某分支的改动 |

---

## 安装

### 前置条件

- Codex、[Claude Code](https://claude.ai/code) 或其他支持 stdio 的 MCP 客户端已安装
- 以下四个命令行各自装好并登录，用到哪个装哪个：
  - GitHub Copilot CLI（`copilot`）
  - Codex CLI（`codex`）
  - Antigravity CLI（`agy`）
  - 豆包 CLI（`doubao`，需要支持 `model list --json` 和 `-p -`，并运行 `doubao login`）

### 安装步骤

```bash
# 1. 克隆（<AI_CREW_DIR> 是你放它的目录，下文同）
git clone https://github.com/wangtao9090/ai-crew.git <AI_CREW_DIR>

# 2. 创建虚拟环境并安装依赖
cd <AI_CREW_DIR>
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

服务启动时会自己把 `~/.local/bin`、`/opt/homebrew/bin`、`/usr/local/bin` 和系统目录补进 `PATH`，注册时不需要再传 `PATH`。

### 在 Claude Code 里注册

```bash
claude mcp add --transport stdio --scope user ai-crew -- <AI_CREW_DIR>/.venv/bin/python3.11 <AI_CREW_DIR>/server.py
```

### 在 Codex 里注册

在 `~/.codex/config.toml` 中添加：

```toml
[mcp_servers.ai-crew]
command = "<AI_CREW_DIR>/.venv/bin/python3.11"
args = ["<AI_CREW_DIR>/server.py"]
tool_timeout_sec = 1860
```

`tool_timeout_sec` 要比一次调用最长的等待时间（1500 秒）更长，所以填 1860。

### 升级说明

0.5.0 起三个 `gemini_*` 工具改名为 `antigravity_*`（`gemini_research` → `antigravity_research`，`gemini_analyze_file` → `antigravity_analyze_file`，`gemini_write_doc` → `antigravity_write_doc`），底层命令行从 Gemini CLI 换成 Antigravity CLI。凡是引用旧名字的地方（例如技能或提示词里的 `mcp__ai-crew__gemini_write_doc`）都要跟着改。同时新增 `antigravity_models`、`codex`、`codex_review`。

`antigravity_analyze_file` 的 `file_path` 现在必须是文件的绝对路径（可以用 `~` 开头），不能是目录。旧版 `gemini_analyze_file` 会把相对路径原样交给 Gemini CLI，按服务进程的工作目录解析；升级后这种调用会返回 `❌ file_path 需要绝对路径`，要改成绝对路径。

---

## Token 优化策略

**Antigravity 输出强制落地文件**：所有 `antigravity_*` 调研和文档工具的完整输出写入本地 `.md` 文件，Claude 只收到摘要（≤40 行）+ 文件路径，避免长文本撑大 Context Window。

**Copilot 冷酷模式**：`copilot_review` 预置严格 prompt，禁止客套话，只输出可操作的修改意见，大幅减少 Claude 的阅读成本。

**推荐工作流**：

```
需求 → antigravity_research（output_dir 指向项目 docs/）
     → Claude 读摘要，定方案
     → codex（mode=write，交给 Codex 在工作树里实现）
     → Claude 检查改动，自己提交
     → codex_review / copilot_review（审查）
     → Claude 修复
     → 完成
```

---

## Codex 子代理

`codex` 和 `codex_review` 把本机 Codex CLI 当后台子代理用，命令行里的安全约定由工具固定，调用方改不了：

- 不加载用户自己的 Codex 配置，每次都显式指定沙箱，审批策略固定为从不询问。
- `mode=write`（默认）：只能写工作目录和本任务专用的临时目录（TMPDIR），/tmp 不可写，没有网络。这个临时目录是任务目录下的 `tmp`，任务结束后删除。工作目录里的 `.git` 是只读的，所以 Codex 提交不了；改动留在工作区，由调用方检查后自己提交。
- `write` 只能用在 git 仓库或工作树里，同一个仓库同一时间只允许一个写入任务。写入锁按 `cwd` 所在的 git 顶层目录计算：`cwd` 下嵌套的其他仓库或工作树不受这把锁约束，所以不要把写入模式指向包含多个仓库的目录。
- `mode=read`：沙箱只读，不能改文件，任务要的成果（分析、方案、代码、文稿）写在回复里。不要求 git 仓库，多个任务可以同时跑；不改文件的任务、不在 git 仓库里的目录，都用它。
- 写入任务结果里的"改动文件"是任务开始和结束时工作区的差异，期间别人在同一仓库里做的改动也会算进去。任务失败、超时或被取消时也会列出。
- 任务结束时（成功、失败、超时、取消），会结束 Codex 本身、它正在执行的命令，以及运行期间记录到的子孙进程所在的进程组。子孙进程每秒清点一次，按父进程找；用 `&` 或 `nohup` 放到后台、父 shell 随即退出的命令通常记不到，任务结束后不保证被结束。
- 自动告诉 Codex 这是非交互子代理、方案已批准、不要提交推送，并要求它用 `STATUS` / `FILES` / `TESTS` / `NOTES` 四行收尾。
- `codex_review` 永远只读。

### 长任务：取结果和取消

调用会先等 `wait_sec` 秒（默认 30，最多 1500）。没跑完就返回任务号，任务继续在后台运行，不受这次调用结束的影响：

```text
codex({"prompt":"任务书……","cwd":"<项目目录>"})                 # 默认 mode=write，直接改文件
codex({"prompt":"分析……","cwd":"<任意目录>","mode":"read"})      # 只读，成果写在回复里
codex({"job":"返回的任务号","wait_sec":300})        # 继续等，跑完就返回结果
codex({"job":"返回的任务号","cancel":true})          # 取消
codex({"prompt":"接着改……","cwd":"<项目目录>","mode":"write","session":"上次返回的会话号"})   # 续聊
```

任务书要写清：目标、涉及的文件或范围、完成标准、要跑的测试。

### 日志目录

每个任务一个目录，默认在 `~/.claude/reviews/codex_jobs/`，里面有任务描述、事件流、错误输出和结果。任务目录不会自动清理，已经结束的可以随时删除。

---

## 配置

| 环境变量 | 说明 | 默认值 |
|----------|------|--------|
| `CODEX_BIN` | Codex CLI 路径。设置后只用这个值，不再去别处找 | `codex`（从 PATH 查找） |
| `AGY_BIN` | Antigravity CLI（`agy`）路径。设置后只用这个值 | `agy`（从 PATH 查找） |
| `AI_CREW_CODEX_TIMEOUT` | 单个 Codex 任务的最长运行秒数，超时会被终止 | `3600` |
| `AI_CREW_CODEX_JOBS_DIR` | Codex 任务目录（日志和结果）的位置 | `~/.claude/reviews/codex_jobs` |
| `DOUBAO_BIN` | 豆包 CLI 路径，桌面客户端找不到命令时可填写绝对路径 | `doubao`（从 PATH 查找） |

Codex 的默认模型取自 `$CODEX_HOME/config.toml`（`CODEX_HOME` 默认 `~/.codex`）里最上层的 `model`，默认推理强度是 `medium`；调用时用 `model`、`effort` 参数覆盖。Antigravity 的认证由 `agy` 自己管理。

### 通过豆包写作和润色

先调用 `doubao_models({})`。从响应中选择模型的 `id` 或唯一名称，并从该模型的 `efforts` 中选择推理强度。以下为调用示例。

```text
doubao({"model":"Kimi K3.1 Pro","effort":"high","prompt":"按以下章纲写中文正文……"})
novel_deai({"provider":"doubao","model":"Doubao 2.1 Pro","effort":"high","text":"待润色正文……"})
novel_deai({"job":"提交时返回的任务号"})
```

省略豆包模型和强度时使用该账号及模型的默认值。`novel_deai` 省略 `provider` 时沿用 Copilot 和原有默认参数。通用 `doubao` 调用在临时目录中独立运行，直接将素材放进提示词。整章原创可能需要数分钟，可在 Codex 的 `[mcp_servers.ai-crew]` 配置里设置 `tool_timeout_sec = 1860`。

---

## 测试

测试用 `unittest`，全部使用假命令，不会调用真实的 `codex` 和 `agy`：

```bash
cd <AI_CREW_DIR>
.venv/bin/python3.11 -m unittest discover -s tests -v
```

## 打包

```bash
./build-mcpb.sh      # 产物：dist/ai-crew-<version>.mcpb
```

---

## License

MIT
