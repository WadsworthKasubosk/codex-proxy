# codex-bridge

让 **OpenAI Codex CLI** 无缝接上 **DeepSeek / 任意 OpenAI 兼容模型**，绕过 OpenAI 账号验证，保留完整的 agentic 工具循环（shell、apply_patch、MCP 等 14 个工具全部可用）。

```
┌──────────────┐   Responses API    ┌──────────────┐   Chat Completions   ┌────────────┐
│  Codex CLI   │ ─────────────────► │  codex-bridge│ ───────────────────► │  DeepSeek  │
│ (gpt-5 风格) │ ◄───── SSE ─────── │   :9090      │ ◄───── SSE ───────── │  (or any)  │
└──────────────┘                    └──────────────┘                      └────────────┘
```

## 为什么存在

Codex CLI 官方只支持两件事：OpenAI 账号登录 + Responses API。这俩在国内都是硬门槛:
- 账号要国外手机号 + 订阅
- Responses API 格式跟主流 OpenAI 兼容接口（Chat Completions）不是一回事，流式事件、tool call、reasoning 都完全不同

`codex-bridge` 做完整的协议层转换，让任何 OpenAI 兼容后端都能开箱跑 Codex CLI：**同一套 TUI、同一套工具、换了个底层模型**。

## 功能

- **双向协议转换**：Responses API ↔ Chat Completions（请求、非流式响应、SSE 流式响应）
- **完整 tool calling 支持**：14 个 Codex 工具原样透传，流式 `function_call_arguments.delta` 事件按 output_index 分发
- **多轮工具循环**：input 里的 `function_call` / `function_call_output` 正确合并进 assistant.tool_calls 和 tool role
- **MCP JSON-RPC 兜底**：stub 掉 Codex 启动时的 `codex_apps` 握手，避免探测账号端点
- **Reasoning item 丢弃**：Codex 带 encrypted reasoning payload，本地模型不需要
- **Debug dump**：`PROXY_DEBUG_DUMP=1` 自动把每次请求/响应落盘方便排查
- **上游错误冒泡**：4xx/5xx 转成 `response.failed` 事件，Codex TUI 能正常显示错误

## 快速开始

```bash
# 1. 装依赖
pip install -r requirements.txt

# 2. 配 API key
cp .env.example .env
# 编辑 .env 填 DEEPSEEK_API_KEY

# 3. 启动代理
bash start.sh
# 监听 http://localhost:9090
```

配置 `~/.codex/config.toml`：

```toml
model = "deepseek-chat"
model_provider = "deepseek"
model_reasoning_effort = "xhigh"

[model_providers.deepseek]
name = "DeepSeek"
base_url = "http://localhost:9090"
env_key = "DEEPSEEK_API_KEY"
wire_api = "responses"
requires_openai_auth = false
```

然后 `codex` 直接跑，享受 agentic 工具循环。

## 换其他后端

只要后端是 OpenAI Chat Completions 兼容的，改 `.env` 即可：

```bash
DEEPSEEK_BASE_URL=https://api.moonshot.cn/v1   # Kimi
PROXY_MODEL=moonshot-v1-32k
DEEPSEEK_API_KEY=sk-xxx
```

或 Qwen、智谱、硅基流动、Ollama、vLLM、任何 OpenAI 兼容推理服务。

## 协议转换要点

| Responses API (Codex 侧)            | Chat Completions (DeepSeek 侧)      |
| ----------------------------------- | ----------------------------------- |
| `instructions`                      | `messages[0]` role=system           |
| `input[].type=message`              | `messages[]` role=user/assistant    |
| `input[].role=developer`            | 转成 `system`                       |
| `input[].type=function_call`        | 合并到 `assistant.tool_calls`       |
| `input[].type=function_call_output` | `messages[]` role=tool              |
| `input[].type=reasoning`            | 丢弃                                |
| `tools[].type=function` (扁平)      | `tools[].function={}` (嵌套)        |
| SSE `response.output_text.delta`    | `delta.content`                     |
| SSE `function_call_arguments.delta` | `delta.tool_calls[].function.arguments` |

## 已知限制

- `codex_apps` MCP 启动时会报 `rmcp` 握手失败警告（不影响功能，它连的是 `chatgpt.com/backend-api`，本地拦不住）
- DeepSeek 的 tool calling 稳定性弱于 GPT-4/5，复杂任务偶尔会降级成纯文本回答
- 暂不支持 `reasoning.encrypted_content` 回传（本地模型不需要）

## 路线图

- [ ] 多 provider 抽象：`providers/{deepseek,kimi,qwen,ollama}.py`
- [ ] Docker 镜像 + compose
- [ ] 用量 / tokens 统计面板
- [ ] 模型池 + 自动故障切换

## License

MIT
