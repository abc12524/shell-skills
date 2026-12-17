# shell_llm

直连 shell-tool / go-shell 的 HTTP API 服务端（SSE 接口 `POST /chat/stream`），向服务端背后的
LLM 提问，把流式事件聚合成**与 `shell-tool-c` 的 `-j` 输出完全同形**的结果。

## 配置

配置放在技能目录下 `config.json`（模板见 `config.example.json`，已被 `.gitignore` 忽略）：

```json
{
  "url": "http://127.0.0.1:8000",
  "token": "<API_ACCESS_KEY>"
}
```

- `token` 即服务端 `.env` 里的 `API_ACCESS_KEY`，可留空（此时不发 `Authorization` 头）。
- 优先级：环境变量 > 同目录 `config.json` > 默认值。
  - url：`SHELL_TOOL_API_URL` 或 `SHELL_TOOL_URL`；默认 `http://127.0.0.1:8000`。
  - token：`SHELL_TOOL_API_KEY` / `SHELL_TOOL_TOKEN` / `DP_ACCESS_CODE`。
- `config.json` 不存在或损坏不会报错，静默回退。

## 参数

| 参数 | 说明 |
|------|------|
| `question` | 问题文本（必填，非空字符串） |
| `session` | 续聊会话 id（以 `args: ["-s", session]` 传给服务端；与 `new` 互斥） |
| `new` | `true` 新开会话（默认 `false`） |
| `model` | 覆盖服务端默认模型 |
| `timeout` | 请求超时秒数（默认 `900`） |

参数缺失/为空/非字符串、以及 `new` 与 `session` 同时给出时返回 `invalid_argument` 错误信封。

## 输出字段

成功与服务端错误都返回完整同形 dict（经 `ok()` 信封返回），字段顺序固定：

```json
{
  "ok": true,
  "session": "20261216_101010",
  "content": "……",
  "tool_calls": 2,
  "tool_rounds": 1,
  "tokens": {"prompt": 320, "cache_hit": 260, "cache_miss": 60,
             "completion": 23, "total": 343, "cache_hit_percent": 81.25},
  "context": {"used": 1758, "limit": 1000000, "percent": 0.18},
  "currency": "CNY",
  "cost": {"total": 0.0003, "hit": 0.00001, "miss": 0.0002, "completion": 0.00009},
  "balance": {"total": 7.07, "currency": "CNY"},
  "elapsed_ms": 1234,
  "error": null
}
```

- `content` 只拼接 `content` 事件（不包含 `reasoning` / `log`）。
- `tokens.prompt = cache_hit + cache_miss`；`total = prompt + completion`；
  `cache_hit_percent` 为 0~100 的百分比（`round(hit*100/prompt, 2)`）。
- `context.percent` 同为 0~100 百分比（服务端 `context_percent` 是 0~1 比例）。
- `cost` 四项保留 6 位小数；`balance.total` 无法解析时为 `null`（不写成 0）。
- `ok` 仅在收到 `done` 且无 `error` 事件时为 `true`；流中断（无 `done`/`error`）、
  服务端 `error` 事件、HTTP 401/其他状态、连接失败/超时都返回 `ok:false` 与 `error` 说明。

## 用法（大模型耗时不定，尽量放 nohup_run）

大模型输出时间无法确定，尽量在 `nohup_run` 下运行（提交后查日志取结果，不要在对话里干等）：

```
nohup_run run command="python /path/to/shell-tool/cli.py -R run shell_llm '{\"question\":\"...\"}'"
```

本地直接调用：

```bash
python /path/to/shell-tool/cli.py -R run shell_llm '{"question":"用一句话介绍武汉"}'
python /path/to/shell-tool/cli.py -R run shell_llm '{"question":"继续","session":"20261216_101010"}'
```
