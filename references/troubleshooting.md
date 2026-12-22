# codebuddy-proxy 故障排查参考

本文件记录 workbuddy2api 代理服务的已知故障模式、根因与处置方法。供诊断时按需加载。

## 服务基本信息

- 启动命令：`uv run --with workbuddy2api python -m codebuddy_proxy --log-file "$HOME/.workbuddy2api/codebuddy-proxy.jsonl"`
- 监听地址：`http://127.0.0.1:8787`
- 端点：`/v1/models`、`/v1/chat/completions`、`/v1/messages`、`/v1/responses`、`/health`
- 管理页：`http://127.0.0.1:8787/admin`（仅本地）；管理 API 需 `X-Account-Manager: 1` 请求头
- 数据目录：`~/.workbuddy2api/`
  - `proxy.log` — 请求/上游错误日志
  - `console.log` — 控制台输出
  - `codebuddy-proxy.jsonl` — 结构化事件日志（route_response / route_failed）
  - `accounts/` — 账号数据、索引、模型路由、会话 SQLite

## 错误码对照表

| 现象 | HTTP / code | 根因 | 处置 |
|---|---|---|---|
| `cannot unmarshal object into Go struct field Request.tool_choice of type string` | 400 / 11101 | Anthropic 标准 `{"type":"auto"}` 对象未转成字符串，上游 Go 后端要求 string | 应用 `patch_tool_choice.py` 补丁并重启 |
| `该模型没有可用的候选账号` | 409 | 两类：① `quota_exhausted` 上游配额；② `balance_stale`/零余额且该模型启用自动分配（零余额跳过只作用于自动分配） | 查 cooldowns 的 status：① 等待或换模型；② 加零余额白名单（见故障二变体） |
| `checksum mismatch`（安装时） | — | Git Bash(MSYS) 下 `sha256sum -b` 对二进制输出带前导 `\`，安装脚本解析失败 | 见下方「安装期 checksum 问题」 |
| `模型服务暂时异常，已自动重试多次` | 409 retryable | 客户端对上游 409 的封装展示 | 按 409 根因处理，重试无效 |

## 故障一：tool_choice 转换缺陷（最常见）

### 症状
- 换任何模型都失败，所有带工具的对话 100% 报错。
- 不带工具的简单请求成功。

### 根因
workbuddy2api 2.0.9（PyPI 最新版，无更新可升）的 `_normalize_tool_choice()` 只处理 OpenAI 的
`{"type":"function","function":{"name":"X"}}`，未处理 Anthropic 的 `{"type":"auto"/"any"/"none"}`。
这些对象被原样透传给上游 Go 后端（`Request.tool_choice` 为 string 类型），触发 400。

### 判定方法
```bash
# 复现：带 tool_choice 对象 + 工具
curl -sS -X POST http://127.0.0.1:8787/v1/messages \
  -H "Content-Type: application/json" -H "X-Session-Id: diag-1" \
  -d '{"model":"glm-5.2","max_tokens":16,"tool_choice":{"type":"auto"},"tools":[{"name":"get_time","description":"t","input_schema":{"type":"object","properties":{}}}],"messages":[{"role":"user","content":"hi"}]}'
# 400 + code 11101 => 确认此故障
```
对照：`tool_choice` 用字符串 `"auto"` 或去掉该字段则成功。

### 处置
```bash
python scripts/patch_tool_choice.py          # 自动定位 uv 缓存、备份、打补丁、验证
# 停止旧服务 -> 重新运行启动命令
python scripts/diagnose_proxy.py             # 复现验证应返回 200
```

### 补丁持久性
补丁打在 uv 缓存的第三方包源码中。以下事件会使其失效，需重新打补丁：
- `uv cache clean`
- 包版本升级（缓存目录按内容哈希寻址，路径改变）
- uv 重新下载/校验缓存

重启服务本身不会丢失补丁（已验证 `uv run` 加载修复后代码）。

## 故障二：409 无可用候选账号

### 症状
`/health` 正常，但某模型请求返回 409 `该模型没有可用的候选账号`；结构化日志中 `status: quota_exhausted`、`can_attempt: false`。

### 排查
```bash
curl -sS "http://127.0.0.1:8787/admin/api/model-routing/cooldowns?model=deepseek-v4.1-flash"
curl -sS http://127.0.0.1:8787/admin/api/accounts
# 实时查询账号积分（区分缓存过期与真实为零）
curl -sS -H "X-Account-Manager: 1" \
  "http://127.0.0.1:8787/admin/api/accounts/<账号ID>/credits"
```

### 处置
- 清除冷却：`POST /admin/api/model-routing/cooldowns/clear-quota`，需 `X-Account-Manager: 1` 头
  ```bash
  curl -sS -X POST http://127.0.0.1:8787/admin/api/model-routing/cooldowns/clear-quota \
    -H "Content-Type: application/json" -H "X-Account-Manager: 1" \
    -d '{"model":"<模型>","provider":"workbuddy","account_id":"<账号ID>"}'
  ```
- 若返回 `cleared:false`：状态由上游实时判定，本地无法强制清除，需等待配额恢复或换模型。
- 对比测试其他模型可确认账号与上游整体可用（区分「单模型问题」与「全局故障」）。

### 变体：balance_stale（零余额 + 自动分配跳过）

**症状**：cooldowns 中 status 为 `balance_stale`（余额待刷新）或 `quota_exhausted`，`can_attempt=false`，但**其他模型正常**。积分接口返回 `remaining: 0`。

**根因**：账号积分缓存为零时，代理的零余额跳过逻辑**只作用于自动分配与故障切换**。`/admin/api/model-routing` 响应中 `auto_assign` 字段列出的模型（如仅 `{"deepseek-v4.1-flash": true}`）会被跳过而 409；固定分配模型不受影响。若该模型本身是免费额度（成功响应中 `usage.credit: 0`），上游实际允许零余额调用，属本地误跳过。

**处置（零余额白名单，推荐）**：
```bash
curl -sS -X PUT http://127.0.0.1:8787/admin/api/zero-balance-models \
  -H "Content-Type: application/json" -H "X-Account-Manager: 1" \
  -d '{"scope":"workbuddy-domestic","upstream":"<原始模型ID>","enabled":true}'
```
- scope 取值：`workbuddy-domestic`、`workbuddy-global`、`trae`、`loomy`、`qoder-cn`、`qoder-global`、`dumate`、`codearts`。传 `workbuddy` 会报 400「模型映射参数无效」。
- 白名单列表在 `GET /admin/api/model-routing` 的 `zero_balance_models` 字段中读取；单独 `GET /admin/api/zero-balance-models` 不存在（404）。
- 加白后复测：返回 200 且 `usage.credit: 0` 说明模型免费、可长期保留；若上游返回额度类错误，说明模型真实消耗积分，应 `enabled:false` 回滚，等待积分恢复或换模型。
- 备选：关闭该模型的 auto_assign 改固定分配，同样绕过零余额跳过，但改变路由行为。

**已验证案例（2026-12-22）**：`deepseek-v4.1-flash` 为唯一 auto_assign 模型，账号积分 `remaining=0`（user_center 实时确认）；加白名单后 OpenAI 与 Anthropic+工具请求均 200（`credit: 0`），cooldowns 恢复 `ready / can_attempt=true`。

## 故障三：安装期 checksum mismatch

执行 `curl -LsSf https://astral.sh/uv/install.sh | sh` 报 checksum mismatch，且期望值与实际值仅差一个前导 `\`。
这是 Git Bash 下 `sha256sum -b` 对二进制文件输出带 `\` 前缀导致，非下载损坏。

处置：临时在前置 PATH 目录放一个 `sha256sum` 兼容层（去掉前导 `\`），再运行安装脚本：
```bash
mkdir -p /tmp/uv-shim
cat > /tmp/uv-shim/sha256sum <<'EOF'
#!/bin/sh
/usr/bin/sha256sum "$@" | sed 's/^\\//'
EOF
chmod +x /tmp/uv-shim/sha256sum
PATH="/tmp/uv-shim:$PATH" sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
```
校验未被跳过，完整性仍被验证。

## 关于 PATH 遮蔽

PATH 中可能存在多个 uv（例如 WorkBuddy 内置的 `AppData/Local/hermes/bin/uv` 与官方安装的 `~/.local/bin/uv`）。
`uv run --with` 在较旧版本下也可正常工作；启动命令解析到哪个版本通常不影响代理运行。若要确认，可用 `uv --version` 与 `command -v uv` 查看。

## 账号切换的影响

补丁位于 uv 缓存的包源码（`__main__.py`），账号数据位于 `~/.workbuddy2api/accounts/`，二者完全隔离。
切换账号只改变后者，不影响补丁代码，切换后补丁依然有效。
唯一风险仍是「补丁持久性」中列出的缓存失效事件，与账号切换无关。
