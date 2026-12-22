# workbuddy2api-proxy

> 一键部署并自验证 [workbuddy2api](https://pypi.org/project/workbuddy2api/) 本地代理，让 WorkBuddy / CodeBuddy 支持的模型可被 **ZCode、Claude Code、Cursor、Cline、Continue、WorkBuddy** 等任意 Anthropic / OpenAI 兼容客户端调用。
>
> 同时提供一份 Agent Skill（`SKILL.md`），让 AI 编程助手能自动完成部署、诊断与故障修复。

---

## 为什么需要它

`workbuddy2api` 提供本地代理 `codebuddy-proxy`，把 Anthropic / OpenAI 协议请求转发到上游 CodeBuddy 后端。实际使用中存在两类高频问题：

| 问题 | 现象 | 本仓库的解法 |
|---|---|---|
| `tool_choice` 转换缺陷（workbuddy2api 2.0.9） | 带工具的任何请求 100% 返回 400 `cannot unmarshal object into Go struct field Request.tool_choice of type string`，**换任何模型都无效** | 幂等补丁脚本 `scripts/patch_tool_choice.py` |
| 409 无可用候选账号 | 某模型返回 `该模型没有可用的候选账号`（`quota_exhausted` / `balance_stale` / 零余额误跳过） | 诊断 + 零余额白名单 或 冷却排查，见 `references/troubleshooting.md` |

本仓库把"安装 → 启动 → 客户端接入 → 验证 → 排障"固化为可重复、可机器断言的流程。

---

## 前置条件

- Python 3.10+ 与 [uv](https://docs.astral.sh/uv/)（`curl -LsSf https://astral.sh/uv/install.sh | sh`）
- 一个 WorkBuddy / CodeBuddy 账号（在代理管理页完成关联，凭据仅保存在本机）

---

## 安装

本仓库有两种用法，按你的情况选一种：

| 你想做什么 | 选哪种 | 怎么装 |
|---|---|---|
| 让 AI 助手帮你安装、启动、排障（推荐） | **作为 Agent Skill** | 把下面那句话发给 AI |
| 只想自己跑脚本，不装 skill | **直接运行脚本** | `git clone` 后跑 `python scripts/start_and_verify.py` |

### 方式一：把下面这句话发给你的 AI 助手（推荐）

复制下面整段，发给 **WorkBuddy、ZCode、Claude Code、Cursor** 等能执行命令或支持 Skill 的 AI 助手，它会自行完成安装、启动与验证：

```text
请安装并启动 workbuddy2api 本地代理技能：把 https://github.com/benyichan/workbuddy2api-proxy 克隆到你的 skills 目录（WorkBuddy 为 ~/.workbuddy/skills/workbuddy2api-proxy；不支持 skills 的产品克隆到任意目录即可），阅读其中的 SKILL.md，然后运行 python scripts/start_and_verify.py 完成启动与 6 项验证；如果提示账号未关联，把 http://127.0.0.1:8787/admin 发给我；最后逐项汇报验证结果。
```

AI 实际会做四件事：① 克隆仓库到 skills 目录 → ② 阅读 `SKILL.md` → ③ 运行 `scripts/start_and_verify.py`（自动打 `tool_choice` 补丁、启动服务、执行 6 项断言验证）→ ④ 汇报结果。
唯一需要你亲自动手的是**账号关联**：浏览器打开 `http://127.0.0.1:8787/admin` 登录你的 WorkBuddy / CodeBuddy 账号；关联后再让 AI 跑一次 `--verify-only` 即可。

### 方式二：手动作为 Skill 安装

```bash
git clone https://github.com/benyichan/workbuddy2api-proxy.git ~/.workbuddy/skills/workbuddy2api-proxy
python ~/.workbuddy/skills/workbuddy2api-proxy/scripts/start_and_verify.py
```

若产品不支持 Skill（如部分编辑器），克隆到任意目录后运行其中的 `scripts/start_and_verify.py` 即可，脚本不依赖 Skill 机制。

### 方式三：直接运行脚本（不装 Skill）

```bash
git clone https://github.com/benyichan/workbuddy2api-proxy.git
cd workbuddy2api-proxy
python scripts/start_and_verify.py
```

脚本会依次：检查/应用 `tool_choice` 补丁 → 启动服务（已在运行且补丁未变时不会重启）→ 执行 6 项断言的端到端验证。退出码 `0` 表示全部通过；`1` 有检查失败；`2` 环境或启动失败。

关联账号后重跑只读验证：

```bash
python scripts/start_and_verify.py --verify-only
```

期望输出全部 `PASS`，且 `health` 中 `authenticated: true`。

### 附：纯手动启动（不用脚本）

```bash
uv run --with workbuddy2api python -m codebuddy_proxy \
  --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

验收：`curl -sS http://127.0.0.1:8787/health` → `{"status":"ok","authenticated":true,...}`

---

## 客户端接入

代理同时兼容两套协议，按客户端支持的方式二选一即可。**API Key 填任意非空字符串**（本地代理不校验，但客户端通常要求非空）。

| 项目 | 方式 A：Anthropic Messages（推荐） | 方式 B：OpenAI Chat Completions |
|---|---|---|
| Base URL | `http://127.0.0.1:8787`（部分客户端需 `http://127.0.0.1:8787/v1`） | `http://127.0.0.1:8787/v1` |
| 路径 | `/v1/messages` | `/v1/chat/completions` |
| API Key | 任意非空，如 `local` | 任意非空，如 `local` |
| 模型 | `/v1/models` 中的任一 id | 同左 |

> 带工具调用（tools / tool_choice）前请确认已执行补丁脚本，否则 Anthropic 协议会 400。

### ZCode 及其他 OpenAI / Anthropic 兼容客户端

1. 在客户端的「模型 / 自定义提供商」中新增自定义模型或自定义端点。
2. 协议优先选 `Anthropic Messages`；仅支持 OpenAI 的客户端选 `OpenAI Compatible`。
3. 按上表填写 Base URL 与 API Key。
4. 模型名手动输入 `/v1/models` 返回的 id（如 `deepseek-v4.1-flash`、`glm-5.2`、`hy4flash-free`）；部分客户端不会自动拉取模型列表。
5. 先用无工具对话验证连通，再开启工具调用。

### Claude Code

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
export ANTHROPIC_AUTH_TOKEN="local"
export ANTHROPIC_API_KEY="local"
claude
```

### WorkBuddy

- Base URL：`http://127.0.0.1:8787/v1`
- API 格式：`Anthropic Messages (/v1/messages)`
- API Key：任意非空字符串

### 可用模型

以实时列表为准：

```bash
curl -sS http://127.0.0.1:8787/v1/models
```

常见 id：`auto`、`hy4flash-free`、`glm-5.2`、`deepseek-v4.1-flash`、`kimi-k3.1-pro`。模型的可用性取决于你的账号积分与上游路由配置。

---

## 脚本参考

### `scripts/start_and_verify.py` — 幂等「启动 + 自验证」

```bash
python scripts/start_and_verify.py                    # 确保补丁+服务就绪，然后全量验证
python scripts/start_and_verify.py --verify-only      # 只读验证已在运行的服务
python scripts/start_and_verify.py --restart          # 停止 + 启动 + 验证
python scripts/start_and_verify.py --stop             # 停止服务
python scripts/start_and_verify.py --fix-zero-balance # opt-in：零余额误跳过自动加白名单复测
python scripts/start_and_verify.py --json             # 结构化 JSON 报告
```

验证断言（每项都有机器可断言的验收点）：

| 断言 | 通过条件 |
|---|---|
| `tool_choice_patch` | 补丁脚本退出码 0（经 uv import 校验，不是读文件自证） |
| `health` | `/health` 返回 200 且 `status=ok` |
| `authenticated` | `authenticated=true`（未关联账号时为 FAIL 并提示去 `/admin`） |
| `model_catalog` | `/v1/models` 返回模型数 > 0 |
| `tool_choice_e2e` | Anthropic + 工具 + `tool_choice:{"type":"auto"}` → HTTP 200 |
| `auto_assign:<model>` | 每个自动分配模型最小请求 → 200；409 且零积分记 WARN |

### `scripts/diagnose_proxy.py` — 一键诊断

检查健康、补丁状态、模型列表、`tool_choice` 复现、冷却状态与近期错误。支持 `--base-url`、`--model` 与 `--json`。

### `scripts/patch_tool_choice.py` — 幂等补丁

```bash
python scripts/patch_tool_choice.py            # 检测 + 必要时打补丁
python scripts/patch_tool_choice.py --check    # 只查状态，不改文件
python scripts/patch_tool_choice.py --restore  # 从最新备份恢复
```

补齐 Anthropic 标准 `tool_choice` 对象到字符串的转换：`{"type":"auto"}` → `"auto"`、`{"type":"any"}` → `"required"`、`{"type":"none"}` → `"none"`。自动通过 `uv run` 定位真实加载路径，不硬编码缓存哈希；修改前自动备份，打完后经 uv import 复核。

---

## 作为 Agent Skill 使用

安装方式见上方「[安装](#安装)」。装好后，当你说出以下任意一句，AI 助手会自动调用本技能：

- 启动 / 重启 workbuddy2api 代理
- 让 ZCode / Claude Code / Cursor / Cline 用上 WorkBuddy 的模型
- 报错"模型服务暂时异常已自动重试多次"或"该模型没有可用的候选账号"
- 带工具的对话全部失败 / 换任何模型都不行
- 检查账号切换后代理是否还正常

`SKILL.md` 包含决策树、通用客户端接入、故障修复与脚本用法；`references/troubleshooting.md` 是错误码对照与根因参考。

---

## 已知故障速查

| 现象 | 根因 | 处置 |
|---|---|---|
| 400 `cannot unmarshal object ... tool_choice ... string` | Anthropic `tool_choice` 对象未转字符串 | `python scripts/patch_tool_choice.py` 后重启，或直接跑 `start_and_verify.py` |
| 409 `该模型没有可用的候选账号` | 上游配额耗尽，或零余额时自动分配模型被本地跳过 | 见 `references/troubleshooting.md` 故障二（含 `--fix-zero-balance`） |
| 换任何模型都失败 | 同 400，与模型无关 | 同上 |
| `checksum mismatch`（uv 安装） | Git Bash 下 `sha256sum -b` 输出带前导 `\` | 见 `references/troubleshooting.md` 故障三 |

补丁持久性：`uv cache clean`、包版本升级或缓存重新校验会导致补丁失效，重新运行 `start_and_verify.py` 即可自动重新应用。

---

## 目录结构

```
workbuddy2api-proxy/
├── SKILL.md                      # Agent Skill 主文档（决策树 / 客户端接入 / 故障修复）
├── references/
│   └── troubleshooting.md        # 错误码对照、根因与处置
└── scripts/
    ├── start_and_verify.py       # 幂等启动 + 6 项断言自验证
    ├── diagnose_proxy.py         # 一键诊断（含带工具的端到端探测）
    └── patch_tool_choice.py      # tool_choice 转换补丁（幂等 / 备份 / 可回滚）
```

---

## 安全与免责声明

- 代理凭据与账号数据仅保存在本机 `~/.workbuddy2api/`，**请勿将 `~/.workbuddy2api/accounts/` 下的任何文件提交或分享给他人**。
- `.gitignore` 已排除相关路径与本地日志。
- 本项目仅提供部署、接入与故障修复工具，不提供任何账号、密钥或上游服务。使用时应遵守上游服务的条款与当地法律法规，风险自负。

## License

[MIT](LICENSE)
