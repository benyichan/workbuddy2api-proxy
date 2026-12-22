---
name: workbuddy2api-proxy
description: 部署、配置、诊断和修复 workbuddy2api 的 codebuddy-proxy 本地代理服务，让 WorkBuddy（CodeBuddy）支持的模型可被任何 Anthropic / OpenAI 兼容客户端调用（WorkBuddy、ZCode、Claude Code、Cursor、Cline、Continue 等）。当用户要求启动/重启代理、配置 Base URL 与 API 格式、接入第三方客户端、排查"模型服务暂时异常已自动重试多次"、"该模型没有可用的候选账号"(409)、"cannot unmarshal object into Go struct field Request.tool_choice of type string"(400)、换任何模型都失败、或检查账号切换后代理是否仍可用时，应使用本技能。也适用于 uv 安装 checksum mismatch 的排查。
---

# workbuddy2api-proxy

## Overview

workbuddy2api 提供本地 HTTP 代理（`codebuddy-proxy`），把 Anthropic/OpenAI 协议的请求转发到上游 CodeBuddy 后端，从而让 WorkBuddy 支持的一组模型可被任意兼容客户端使用。本技能把其部署、客户端接入、诊断与已知故障的修复固化为可复用流程，避免每次从零排查。

## Quick Start

首次使用：把本仓库克隆到 skills 目录（WorkBuddy 为 `~/.workbuddy/skills/workbuddy2api-proxy`；其他产品克隆到任意目录），然后执行 `python scripts/start_and_verify.py` 一键完成打补丁、启动与验证。

服务启动命令（后台运行）：

```bash
uv run --with workbuddy2api python -m codebuddy_proxy --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"
```

验收：`curl -sS http://127.0.0.1:8787/health`，期望 `status: ok` 且 `authenticated: true`；首次使用需打开 `http://127.0.0.1:8787/admin` 关联自己的 WorkBuddy / CodeBuddy 账号。

## 通用客户端接入（ZCode / Claude Code / Cursor / Cline …）

代理同时兼容两套协议，任意客户端按其支持的方式二选一即可。**API Key 填任意非空字符串**（本地代理不校验，但多数客户端要求该字段非空）。

### 方式 A：Anthropic Messages（推荐，工具调用最完整）

- Base URL：`http://127.0.0.1:8787`（部分客户端要求写 `http://127.0.0.1:8787/v1`，以客户端字段提示为准）
- 协议 / 格式：`Anthropic Messages`（路径 `/v1/messages`）
- API Key：任意非空字符串，如 `local`
- Model：`/v1/models` 返回的任一 id（如 `deepseek-v4.1-flash`、`glm-5.2`、`hy4flash-free`）
- 环境变量方式（适用于 Claude Code 风格客户端）：
  ```bash
  export ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
  export ANTHROPIC_AUTH_TOKEN="local"
  export ANTHROPIC_API_KEY="local"
  ```

### 方式 B：OpenAI Chat Completions

- Base URL：`http://127.0.0.1:8787/v1`
- 协议 / 格式：`OpenAI Chat Completions`（路径 `/chat/completions`）
- API Key：任意非空字符串，如 `local`
- Model：同上

### ZCode 等客户端内的配置要点

1. 在「模型 / 自定义提供商」中新增自定义模型（或自定义 OpenAI / Anthropic 端点）。
2. 协议选择：优先 `Anthropic Messages`；仅支持 OpenAI 的客户端选 `OpenAI Compatible`。
3. Base URL、API Key 按上方对应方式填写；模型名需**手动输入** `/v1/models` 中的 id，部分客户端不会自动拉取模型列表。
4. 先用无工具请求验证连通，再启用工具（带工具前请确认已打 tool_choice 补丁，见下文）。

### 验证连通

```bash
curl -sS http://127.0.0.1:8787/health
curl -sS http://127.0.0.1:8787/v1/models | head -c 400
```

或直接运行 `python scripts/diagnose_proxy.py`，它会输出健康、补丁、模型数与带工具的端到端探测结果。

## WorkBuddy 客户端配置（设置页）

- Base URL：`http://127.0.0.1:8787/v1`
- API 格式：`Anthropic Messages (/v1/messages)`
- API Key：任意非空字符串（本地代理不强校验）

## Workflow Decision Tree

按用户诉求选择路径：

1. **"启动/部署代理"** → 执行 Quick Start，确认 `/health` 正常、日志目录已建。
1b. **"在 ZCode / Claude Code / Cursor / Cline 等客户端接入"** → 见 [通用客户端接入](#通用客户端接入zcode--claude-code--cursor--cline-)。
2. **"换模型都失败 / 400 tool_choice / 模型服务暂时异常"** → 走 [修复 tool_choice 缺陷](#修复-tool_choice-缺陷)。
3. **"409 没有可用候选账号"** → 走 [排查 409 账号不可用](#排查-409-账号不可用)。
4. **"账号切换后还能用吗 / 检查是否正常"** → 运行 `diagnose_proxy.py`，并参见 [账号切换的影响](#账号切换的影响)。
5. **"uv 安装 checksum mismatch"** → 参见 troubleshooting.md 的「安装期 checksum 问题」。
6. **"一键启动 / 脚本化 / 自动验证"** → 运行 `scripts/start_and_verify.py`（见下节）。

不确定时先运行诊断脚本（`scripts/diagnose_proxy.py`），它一次性给出健康、补丁、模型、tool_choice 复现、冷却状态与近期错误。

## 修复 tool_choice 缺陷

这是最常见的故障：workbuddy2api 2.0.9 未把 Anthropic 标准的 `{"type":"auto"}` 对象转成字符串，上游 Go 后端要求 string，导致所有带工具的对话返回 400 / code 11101。**与模型无关，换模型无效。**

步骤：

1. 确认故障：运行诊断脚本，或手动复现（`{"type":"auto"}` + 工具 → 400；字符串 `"auto"` 或去掉字段 → 成功）。
2. 打补丁（幂等，自动定位 uv 缓存路径、备份、验证）：
   ```bash
   python scripts/patch_tool_choice.py
   ```
   输出 `[OK] patch already applied` 表示已打过，无需重复。
3. 重启服务：停止旧进程，重新运行启动命令。
4. 验证：`python scripts/diagnose_proxy.py`，期望 `health OK`、`patch PATCHED`、`tool_choice OK (HTTP 200)`。

补丁持久性：`uv cache clean`、包版本升级、缓存重新校验会使补丁失效，届时重新执行第 2 步。重启服务本身不会丢失补丁。详细根因与错误码见 `references/troubleshooting.md`。

## 排查 409 账号不可用

1. 查询冷却状态：
   ```bash
   curl -sS "http://127.0.0.1:8787/admin/api/model-routing/cooldowns?model=<模型名>"
   ```
   关注 `status`（`quota_exhausted`）、`can_attempt`、`cooling`。
2. 对比其他模型（如 `auto`、`glm-5.2`）：若都成功，则是单模型/账号问题，非全局故障。
3. 尝试清除冷却（需管理头）：
   ```bash
   curl -sS -X POST http://127.0.0.1:8787/admin/api/model-routing/cooldowns/clear-quota \
     -H "Content-Type: application/json" -H "X-Account-Manager: 1" \
     -d '{"model":"<模型>","provider":"workbuddy","account_id":"<账号ID>"}'
   ```
4. 若返回 `cleared:false` 或仍 409：状态由上游实时判定，本地无法强制恢复，需等待配额恢复或换模型。此情形与 tool_choice 补丁无关，不要混为一谈。

## 账号切换的影响

补丁位于 uv 缓存的包源码（`codebuddy_proxy/__main__.py`），账号数据位于 `~/.workbuddy2api/accounts/`，二者完全隔离。切换账号只改后者，不影响补丁代码，**切换后补丁依然有效**。用 `diagnose_proxy.py` 可在切换后快速确认。唯一风险是缓存失效事件（见上）。

## 一键启动与自验证（脚本化工作流）

`scripts/start_and_verify.py` 把「补丁 → 启动 → 验证」固化为幂等脚本，每阶段有机器可断言的验收点，退出码表达成败（0 通过 / 1 有失败 / 2 环境或启动失败）：

```bash
python scripts/start_and_verify.py                 # 确保补丁+服务就绪，然后全量验证
python scripts/start_and_verify.py --verify-only   # 只读验证已在运行的服务
python scripts/start_and_verify.py --restart       # 停止+启动+验证
python scripts/start_and_verify.py --stop          # 停止服务
python scripts/start_and_verify.py --fix-zero-balance  # opt-in：零余额误跳过自动加白名单复测
python scripts/start_and_verify.py --json          # 结构化报告
```

验证断言：补丁标记（经 uv import 校验）、`/health status=ok`、`authenticated=true`、模型数 >0、Anthropic+工具+`tool_choice` 对象请求 200、每个 auto_assign 模型最小请求 200（409 且零积分记 WARN 并给出白名单处置提示）。服务已在运行且补丁未变时**不会重启**，不打断在用会话；仅当新打了补丁或显式 `--restart` 才重启。账号关联无法脚本化（需浏览器在 /admin 完成），未关联时该项记 FAIL 并提示。

## Resources

### scripts/
- `patch_tool_choice.py` — 幂等补丁。--check 仅查状态；--restore 从最新备份恢复。自动定位 uv 缓存路径，不硬编码哈希。
- `diagnose_proxy.py` — 一键诊断。检查健康、补丁、模型列表、tool_choice 复现、冷却状态、近期错误；支持 --base-url 与 --model。
- `start_and_verify.py` — 幂等「启动+自验证」。默认确保就绪后全量断言；--verify-only / --restart / --stop / --fix-zero-balance / --json；退出码 0/1/2。

### references/
- `troubleshooting.md` — 错误码对照表、三类故障的详细根因与处置、PATH 遮蔽说明、账号切换说明。诊断深入时按需加载。
