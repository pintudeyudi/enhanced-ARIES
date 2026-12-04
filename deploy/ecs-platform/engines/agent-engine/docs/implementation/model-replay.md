# 模型录制与严格回放

模型代理接在 **OpenClaw 的模型 HTTP 入口**，既可由 `aries cloud` 在 Runner
进程内使用，也可通过独立的 `aries-model-replay` CLI 启动。
它替换模型响应，Agent Loop、工具执行及 Sandbox 仍由原组件运行。
它不执行工具、不评分，也不把模型的最终回答当作任务成功。
原来的 `aries-mock-model` 保留，用于脚本工作负载检查。

协议包、每 attempt 的 cloud 接线和 Compose 定义已写入源码；之前的 ECS 完整
单测与 race 已通过。首次真实 A 录制 **FAIL** 的原始证据保留。修正原生 ID 方言和
输入初始化后，第三次包装作业中的真实 A 任务已成功：7 轮 DeepSeek、6 次工具调用，
完整 tape 含 1175 个 SSE 事件；独立验证 12 项公开及隐藏测试全部通过，隔离和清理已确认。
随后 A 在新 E2B 实例中的 recorded 回放也通过：7 轮完整请求匹配、6 次真实工具、
12 项独立测试通过，隔离和清理确认。B 已完成真实录制及独立验收：4 轮 DeepSeek、
3 次本地工具、573 个 SSE 事件，12 项独立测试通过，另有协议校验 PASS。
B 的新实例 recorded 回放也已通过完整请求、工具元数据、候选、12 项测试与清理核验。
B zero 回放也通过；随后 A C1×2、B C1×2、B C2×3 三个批次和三项 W2 组件故障
探针完成验收。W3 汇总五项基线与三个批次、共 12 个已接受任务，不代表全历史成功率、
整个外置 Agent Loop 的断连覆盖、完整观测开销或全局关键路径。
当前结果与范围见[架构指南 §8.4](../architecture-guide.md#84-重复并发和故障路径的实际结果)。
本包的模拟上游测试不能作为该验收证据。所有编译、测试、格式化、服务启动
与实验只在用户指定的远程 Linux ECS 执行；工作站仅编辑和静态审阅。

## 接入位置与会话边界

```mermaid
flowchart LR
    R[ARIES Runner] --> H[真实 OpenClaw Agent]
    H -->|模型 HTTP| P[本 attempt 的模型代理]
    P -->|record| L[真实 DeepSeek]
    T[本 placement 的不可变录制] -->|replay| P
    H -->|真实工具调用| S[E2B Workspace]
    S -->|真实工具结果进入后续模型请求| H
```

A 模式与 B 模式先分别录制、分别回放，不要求共享 tape。
每个 Handler 显式绑定 `run_id`、`attempt_id`、`session_id`、`placement`
和 Harness 版本，并拥有自己的轨迹游标。`aries cloud` 在一次 run 中共享
`127.0.0.1:8082` listener，经 HTTPS ingress 暴露固定的 `/v1` 路径。
它为每个 attempt 独立生成高熵 bearer token，按 token 摘要选择 Handler，
然后由 Handler 再校验认证；不通过 prompt、连接顺序或全局游标猜会话。
临时 token 不能从公开 session ID 推导，也不会记录到 tape/events。
同一 session 同时出现第二个请求会收到 `SESSION_BUSY`，没有隐藏排队。

库接口是 [`modelreplay.New(Options)`](../../internal/modelreplay/server.go)，
返回实现 `http.Handler` 的 `Server`。Cloud app 在 attempt 结束时撤销路由、
取消在途模型请求，再调用 `Close()` 等待已进入 Handler 的请求退出并收尾。
`New` 不启动监听、不读取环境变量，也不改变 Runner 的四角色生命周期。
独立 CLI 是单实例封装，一个 listener 只绑定一个 attempt；先完成 HTTP
shutdown，再调用 `Close()`。它默认绑定 `127.0.0.1:8000`，拒绝非 loopback 地址。
E2B 远端访问使用 [Compose 的 HTTPS ingress](../../deploy/e2b/README.md)，
仍校验每 attempt token；工具不会自动注册域名、建立公网隧道或关闭认证。

当前 ARIES OpenClaw 配置使用 `openai-completions`；原生 pin 为
`2026.7.1`，实际镜像 digest 固定在 `configs/versions.json`。Cloud 保留 DeepSeek 的请求/历史方言，
仅把模型 transport 指向代理。代理接受
`POST /v1/chat/completions`、`stream: true`；A/B 已完成真实多轮录制及云端 recorded 回放。
`GET /v1/models` 是受认证的目录查询，返回配置或 tape 的模型名，不推进轨迹。
Gateway WebSocket 的 `agent` 调用与模型 HTTP 是两个不同的接口。
仅替换 `pkg/model` 的评分客户端不能拦截 Agent 模型流量。

## 原生输入稳定性与实测边界

固定 OpenClaw 版本还不足以让新建实例产生相同模型请求。已直接阅读官方
`v2026.7.1`（commit `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4`）源码，发现：

- 原生 system prompt 的 Runtime 段包含 `sessionKey`、`sessionId` 和 `host`。
  Cloud A/B 的录制与回放现在都使用固定原生输入：session key 为
  `agent:main:aries-workload`，session ID 为
  `8ad5eb11-e541-4cbf-8ae0-1f9e2822c342`。Gateway 原样发送可选 `sessionId`；
  普通 profiles 仍省略该字段，保留原生新会话 ID 生成行为。
  依据：[Runtime prompt](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/src/agents/system-prompt.ts#L1375)、
  [原生会话选择](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/src/gateway/server-methods/agent.ts#L2306)。
- 用户消息默认会加入实际时间前缀。Cloud A/B 现在通过原生
  `agents.defaults.envelopeTimestamp="off"` 在录制与回放两端关闭该前缀，
  普通 profiles 不设置此项。旧 tape 必须重新录制；代理不删除已录请求中的时间。
  依据：[模型消息边界](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/src/agents/embedded-agent-runner/run/attempt.ts#L2635)。
- Linux 的 host 来自真正的 `os.hostname()`，仅设置 `HOSTNAME` 环境变量不会
  固定该值。A 的 cloud harness 请求原生容器 hostname `aries-workload`，
  A 的真实录制与跨实例回放已通过完整请求匹配。B 真实录制和新实例回放均观察到
  hostname `e2b.local`；当前代码没有更改 guest hostname，后续实例仍需核验。
  不能用会关闭原生工具的 raw/none
  prompt 模式替代 Agent 基线。
  依据：[原生主机名读取](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/src/infra/machine-name.ts#L26)。

这些输入只由 cloud wiring 的 `WorkloadInputs` 传入 A/B；每次 attempt 仍启动
独立 Gateway，使用独立 runtime／私有状态目录。原生 session ID 相同不意味着
共享会话状态；ARIES Attempt 身份、模型认证 token、轨迹会话绑定和 Gateway
idempotency key 继续独立唯一。`agent-result.json` 的
`requested_native_session_id` 只证明请求输入，不替代原生实际请求验收。

每次新实例仍须验证原生请求及实际 hostname，发现其他动态字段就明确报告。
工具输出和上下文压缩仍按下面的严格规则处理；不会忽略 system prompt、放宽
严格匹配或改写模型请求。配置接线及新增单测已在 ECS 通过；A/B 的真实端到端
recorded 回放及 B zero 回放已通过，其他时序与故障场景仍需独立验收。

## 严格范围

首版支持文本 Chat Completions、单 Agent、每轮一个 function tool call、
顺序多轮调用。完整 JSON 请求包括模型参数、全部 messages、system/developer
消息、tools/schema、reasoning 历史；对象键顺序和外层 JSON 空白不影响匹配。
重复 JSON 键直接拒绝；数组顺序和字符串内容保持严格一致。

录制时，下一轮必须保留之前的完整历史，并追加上轮 assistant 工具调用及其
真实 tool result。调用 ID 按明确声明的方言核对；函数名、参数、assistant 文本及
DeepSeek reasoning 历史必须对应原响应。回放时每轮对照该轮的**完整实际录制请求**，包括更早的
工具结果；不会只检查最后一轮，也不会使用 `contains` 匹配。

这些情况明确失败或不支持：

- 历史或工具结果变化、模型参数变化、工具 schema 变化：拒绝回放。
- context compaction、额外 user 消息、并行 tool calls、子 Agent、图像、
  非流式请求、非 Chat Completions 协议：`UNSUPPORTED` 或请求偏离。
- 不会忽略 system、tools、时间戳、路径或工具输出。唯一已声明的 ID 方言如下；
  特殊 ID（例如含 `|`）、碰撞、重复原 ID 等仍不支持。

### 固定 OpenClaw 的 Tool Call ID 方言

`model.tool_call_id_dialect`（独立 CLI 为 `--tool-call-id-dialect`）省略时要求
原响应 ID 精确一致。五个 cloud profiles 显式选择 `openclaw-2026.7.1`，仅允许
Harness 版本 `2026.7.1`。声明写入 tape 并纳入 checksum；回放配置必须一致。

该原生版本会在发出下一轮请求时删除 ID 中的非 ASCII 字母数字字符。
本期仅支持原 ID 非空、长度不超过 40、字符属于 ASCII 字母数字及 `_`、`-`，
删除 `_`、`-` 后非空且与全部既有调用 ID 不碰撞的子集。只从原始 SSE ID
推导唯一预期值，assistant 与 tool 两侧都必须精确等于该值。没有“原值或清理值
任选”的后备匹配；不复制原生碰撞哈希、重复编号、时间戳或 pairing repair。
源码依据：[固定 commit 的原生算法](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/src/agents/tool-call-id.ts#L35)。

这只影响录制及 tape 加载时的因果验证，不改写代理收到的请求或返回的 SSE。
回放仍严格比较完整实际请求，因此“不同拼写清理后相同”的 ID 也会偏离。
旧失败 tape 保持 incomplete，不能补字段后冒充成功录制。

ECS `/opt/aries-artifacts/native-protocol-diagnostic-1/` 已在固定镜像、无网络容器中
重现原生转换：第一轮使用真实 A 的原始 72 个 SSE 事件，第二轮两侧 ID 从 32
字符变为 30，其他所检查历史/参数/schema 一致。工具在该容器执行，时序为立即
发送；这不是完整真实轨迹回放，也没有重现正式 A 的 Gateway/SSH/E2B 全链路。
首次正式 A 的第二次原始 HTTP 请求未留存。方言修复已在 ECS
`/opt/aries-artifacts/native-id-dialect-validation-2/` 于 2026-10-22
18:15:27–18:15:33 UTC 通过 modelreplay、cloud app、config、独立 CLI 四包的
race 测试、vet 和 CLI 构建。证据已取回核对，ECS 格式化后的 10 个 Go 文件已同步
工作站；首轮校验的语法错误及失败证据保留。这不是新一轮完整 release 验证。

随后 `/opt/aries-artifacts/native-dialect-roundtrip-1/` 的离线原生往返于
18:18:46–18:19:14 UTC 结束，整体 **FAIL，清理已确认**。录制阶段接受 3 轮请求，
执行 2 次真实本地工具，生成完整 tape；第一轮使用原始 72 个 SSE 事件，后两轮
响应是合成内容。回放在 `turn=1`（第二次模型请求）报 `REPLAY_DIVERGED`，
随后保持 session 失败。整个探针没有创建 E2B 或调用真实模型，不能替代正式 A/B 验收。

只读分析已确认：录制侧原生工具文本与 tape 中的 HTTP 工具文本一致；回放侧
第一个工具文本为 1553 字节，与录制的差异仅出现在 `ls` 展示时间，包括目录自身、
`.git`、原生初始化 Markdown 文件及一个仅以文件名摘要标识的条目。
但完整 replay HTTP 请求没有捕获，拒绝返回的具体字段路径尚未解析，**不能据此
断言时间戳是唯一偏离原因**。原始失败产物保持不变。

第二个离线探针 `/opt/aries-artifacts/native-dialect-roundtrip-2/` 于
18:35:00–18:35:26 UTC **PASS**：record/replay 各接受 3 轮并成功结束，无请求拒绝，
2 次真实本地工具调用完成，4 个进程组、监听端口及容器均确认不存在。
两阶段共用增加原生 `skipBootstrap=true` 的配置，以及固定 mtime 的 3 份公开
输入（含任务 README）和工作目录；`/workspace` 父目录在同一容器内保持不变。
第一轮 72 个原始 SSE 事件未改，后两轮仍为合成响应；没有真实模型、E2B、
Gateway/SSH 或 Verifier。这证明该离线输入组合能严格往返，不能替代跨实例或
正式云端验收，也未执行生产侧新增的环境时间设置脚本。

Cloud 原生 `skipBootstrap` 接线和任务公开输入/目录 mtime 设置已写入生产源码；
这批新改动已在 ECS `/opt/aries-artifacts/native-input-release-1/` 于
18:38:24–18:44:35 UTC 通过完整 `make build/test/test-race/lint/integration`，
以及格式化、Runner 构建和 save/load 身份检查。所有作业进程组已退出，Docker
容器/网络前后集合一致；529 文件的格式化源码归档已取回并核对。
当时镜像为 `aries-e2b-runner:native-inputs-1`，当前已由后续 `bridge-evidence-1`
发布替代并激活；各自不可变 ID 和归档见
[部署记录](../../deploy/e2b/README.md)。这次发布检查没有云端或真实模型调用，
发布检查本身不代表正式实验通过。随后真实 A 任务于 18:53:52 UTC 开始，独立验证通过；
结果在 `/opt/aries-agent-bench/runs/20261022T185352.745645061Z-openclaw-e2b-external-record/`，
作业与清理证据在 `/opt/aries-artifacts/e2b-formal-external-record-3/`。
输入设置不改写请求、SSE 或工具结果，不放宽严格回放。

这份 A3 真录制随后在 ECS 通过离线协议检查，证据位于
`/opt/aries-artifacts/formal-a3-model-protocol-check-1/`，执行时间为
2026-10-22 19:08:34–19:08:51 UTC。原 tape SHA-256 为
`01d761e39ae8b4a20e491d821c3dbf35c5af16431ba407cdc89b024cca6fd3d3`。
`Load` 的 checksum/完整性/因果校验通过；主动损坏 checksum 被拒绝。
7 轮请求及 1175 个原始 SSE 事件分别完成 zero 和 recorded 回放。
修改更早历史、旧 tool result 或 schema 都返回 409，之后继续拒绝请求；
两个并发的独立 Handler 各完成 7 轮及 7 次最新请求重试，游标和身份未串用。
录制时序实测最大 flush 迟到约 2.27 ms；这是这次本机实验的观测值，未设精度 SLO。

这项检查只向本机协议入口提交已录请求，不重新执行 Agent、工具或 E2B；
两个 Handler 使用独立 loopback listener，不能替代共享 cloud 路由的并发验收。
上下文压缩及并行工具仍不支持。子进程组已退出，正式账本前后完全相同（4/4 absent），
没有新模型或云调用。该项历史检查本身不证明真实 Sandbox 回放；后续结果如下。

### 真实 A/B 验收

2026-10-23 的 A 回放 run 为
`20261023T015907.662466731Z-openclaw-e2b-external-replay`，独立验收在
`/opt/aries-artifacts/e2b-formal-external-replay-1/review.json`，六项检查全部通过。
它使用上述 A3 原 tape，在新 E2B 任务与验证沙箱中运行，Replay 不持有 DeepSeek key。
7 轮请求成功完成、1175 个帧事件与源 tape 的字节长度、数量和 recorded offsets 一致；
6 次真实工具的命令、调用 ID、结果正文及错误标记与原生录制证据一致。原轨迹两次
预期工具错误仍保留，最终候选 SHA 一致且独立 12 项测试通过。正向隔离与清理确认，
账本从 4 增至 6，所有记录均 absent，原 tape 不变。完整 replay HTTP 请求和发出的
原始 SSE 未另外归档；严格请求匹配依据实际 Handler 运行及成功会话/观测证据。

B 录制 run 为 `20261023T022605.576605763Z-openclaw-e2b-embedded-record`，
`/opt/aries-artifacts/e2b-formal-embedded-record-1/review.json` 的七项独立检查全部通过。
真实 DeepSeek 完成 4 轮、3 次 native exec、573 个 SSE 帧；一次工具 exit 1 被后续步骤
修复。新验证沙箱的 12 项测试通过，候选文件捕获发生在正向隔离后，账本从 6 增至 8，
所有记录均 absent。B tape 的 checksum/因果及协议回放另已通过。

B recorded 回放 run 为 `20261023T023947.417753785Z-openclaw-e2b-embedded-replay`，
`/opt/aries-artifacts/e2b-formal-embedded-replay-1/review.json` 的七项检查全部通过。
4 个完整请求被严格 Handler 接受，573 个帧事件与原 tape 的录制目标 offset 一致；
3 次原生工具的命令及结果元数据重现，包括原有的一次工具错误。候选哈希与 B 录制
一致，新验证沙箱的 12 项测试通过，隔离与清理确认。账本 8→10、全部 absent，
源录制和已读证据保持不变，回放没有真实模型调用。

B zero 回放 run 为 `20261023T024511.324592751Z-openclaw-e2b-embedded-replay-zero`，
`/opt/aries-artifacts/e2b-formal-embedded-replay-zero-1/review.json` 的七项检查全部通过。
仍使用同一份 B tape：4 个完整请求严格接受，573 个帧的 `timing_source=zero`、
目标 offset 全为 0；3 次工具元数据与原录制一致，包含原有的一次错误。候选哈希、
12 项独立测试、停止隔离与清理均通过，账本 10→12、全部 absent，原证据不变。
zero 只去掉人为模型等待，实际解析、传输、排队和工具开销仍存在。

B 的原生事件记录命令、结果错误标记、退出码和原生时长，未保存完整原生结果正文；
不能声称已独立比对全部 Tool 输出。位置证据是 Gateway 启动时的 guest cgroup/UID
快照、原生 exec 配置与事件，停止证据依赖成功的 Stop 契约；没有每个 Tool 的 PID
快照或单独留存的 `populated=0` 原文。这些单次基线不包含故障注入；后续 W2 组件探针
另行保存正向停止证据，不能追认成每个基线 Tool 的独立观测。A/B 使用不同真实轨迹，
各自通过不能解释为相同工作量下的性能排名。详细窗口和证据目录见[部署记录](../../deploy/e2b/README.md)。

偏离返回 `409 REPLAY_DIVERGED`，提供字段位置；任意自定义字段名以摘要表示，
错误消息不带原始 prompt、工具输出或响应正文。偏离后的 session 终止，不能
偷偷跳过到后续轮次。Replay 模式在构造时禁止上游 URL/key/client，无法 fallback
到 DeepSeek。

## 重试、取消与完整性

只有最近一个**已完整交付**请求的相同语义请求可重试；返回同一响应，不推进
turn，也不再次付费调用上游。更早的请求、改变内容的重试都会偏离。
断连、请求超时或不完整交付使 session 失败；不猜客户端是否收到了最后一帧，
不在原 session 自动恢复。需要新的 attempt/session 明确重跑。

录制集只在 `Close()` 后落盘；正常最终 `stop`、完整 SSE 结束和无 session 失败
才会标记 `complete: true`。中途停止、只完成部分工具调用或断流都产生 incomplete
结果，`Close()` 返回错误，加载器拒绝将其回放。异常进程退出可能没有 tape，
仅有已有 observation 文件；当前没有崩溃恢复协议。

每轮和整份 tape 都有 SHA-256，加载时检查 checksum、版本、因果链、SSE 完整性
和时序。Replay 深拷贝录制集，调用者之后修改原对象不会改变运行中的回放。
Checksum 能发现损坏，不能证明录制者身份或证明上游一定是真实模型。
真实 DeepSeek 验收仍需配置、网络调用和 Agent/Verifier 证据共同支持。

## SSE 与计时

每个 frame 保存原始 SSE 事件字节（含换行）以及从本机请求 admission 到
完整事件收取的单调时间偏移。网络 read 的任意分片会重新组合为 SSE 事件；
这里的 frame **不是 token，也不是原始 TCP 包**。Tool arguments 可以跨事件到达。

| 模式 | 等待行为 | 解释 |
| --- | --- | --- |
| `zero` | 不增加人为等待 | 包含真实 HTTP、程序和观察开销；不能当真实模型节奏 |
| `recorded` | 按录制事件 offset 等待 | 来源是代理实际观察到的上游事件时间，不是模型内部 token 时间 |
| `synthetic` | 首帧 delay + 帧序号 × interval | 人工设置的事件节奏，明确与真实录制区分 |

已经晚于目标时间的帧立即发送；不会为“追赶时钟”丢帧。
每次发送后记录实际 offset 与目标 offset，可以计算发送迟延。
等待受 context 取消约束；HTTP 读写和上游调用有 request timeout。

每次实际交付请求另有以下首次输出事件，缺失就保持缺失：

| 事件 | 触发条件 |
| --- | --- |
| `first_sse` | 首个完整 SSE 事件，可能只是 heartbeat、role 或空 delta。 |
| `first_content` | 首个含非空 `content` 字符串片段的事件。 |
| `first_reasoning` | 首个含非空 reasoning 字符串片段的事件。 |
| `first_tool_call_delta` | 首个含非空 tool ID、函数名或参数片段的事件；不代表参数已完整或工具已开始执行。 |

Record 的这些事件使用 `received_offset_ns`，表示代理收到完整上游事件的时间；
`frame_sent` 另记下游 write/flush 返回后的 `actual_offset_ns`。Record 不把
上游接收时间伪装成计划发送时间。Replay 的首次输出与 `frame_sent` 使用
`target_offset_ns` 和 `actual_offset_ns`，分别表示计划时间和真实 flush 返回时间。
Record 中已完成请求的缓存重试不再次访问上游，帧事件的 `timing_source` 使用
`cached_retry_` 前缀，没有上游接收时间。Cloud 当前为 `cached_retry_zero`；
独立 CLI 使用自身 `--timing` 设置（默认 `recorded`），保留对应 target/actual。

这些 offset 从**本次请求 admission** 开始，包含读取/验证请求的时间；
`observed_offset_ns` 则从 session 创建开始，不能直接当作请求延迟。
`request_started` 事件在请求验证后写出，也不等于前述 admission 锚点。
这是代理边界的首次输出延迟，不是模型内部首 token、TCP 首字节或 Agent 已消费
输出的时间。原始字节数、SSE 帧数都不等于 token 数。首次事件不额外采样
进程资源；事件写入和回放解析仍有观察开销，尚未独立校准。

## 私有产物与凭据

输出目录必须不存在，创建权限为 `0700`；文件为 `0600`，不会覆盖已有录制。

| 文件 | 内容 |
| --- | --- |
| `tape.json`（record） | 版本、原始身份、模型、上游 host、完整请求、原始 SSE 帧、偏移、finish reason、工具调用、checksum、complete |
| `events.jsonl` | 当前身份、请求/重试/拒绝/结束、帧目标与实发时间、字节数、session 完整性与进程资源采样 |

请求 Authorization、Cookie 等任意客户端头不会落盘或透传上游；上游认证由
服务端独立注入。已知 access token/upstream key 出现在 payload 时中止该轮，
不静默改写语义后继续。未知业务秘密无法可靠自动识别，因此 tape 始终是私有
实验资产，不应提交 Git 或作为公共日志。失败上游的任意 HTTP 错误正文不落盘。

协议库不读取环境变量或 `.env`，也不创建子进程。独立 CLI 只读以下命名变量；
cloud CLI 还可用 `--env-file PATH` 从私有文件按字面值读取配置，文件键优先，
缺失键才查进程环境，不执行 shell、不插值、不调用 `os.Setenv`。
不要把完整 `.env` 注入 Agent/Sandbox。OpenClaw 只需要代理 access token；
真正的 DeepSeek key 留在 record 服务。环境变量名称如下，文档不包含值：

- `DEEPSEEK_API_KEY`：仅 record 服务使用。
- `DEEPSEEK_BASE_URL`：record 上游 API root；未配置时为 `https://api.deepseek.com`。
- `DEEPSEEK_MODEL`：用户明确选择的模型，未配置就拒绝启动。
- `ARIES_REPLAY_ACCESS_TOKEN`：独立 CLI 的 bearer token，至少 16 字节。
  Cloud 不用这个共享 token，按 attempt 生成临时值，并以
  `ARIES_MODEL_PROXY_ACCESS_TOKEN` 注入对应 OpenClaw。

资源字段为 **所在进程整体** CPU 累积、Go heap、进程峰值 RSS 与 goroutine
快照。Cloud 内嵌代理时也包含 Runner 的工作；多个 session 共用进程时不能
归因到单个 session，更不能把这些值当代理独占资源。它们在请求/session
事件采样，未在每帧做资源采样，也不代表 Sandbox 指标或准确的区间峰值。
JSONL 写入、解析和资源采样本身有开销，实发时间会反映部分影响；当前没有
专门的 observer-overhead 校准或跨机单向网络时钟校准。

### ECS 独立 Replay 进程成本实测

2026-10-23 在 ECS 使用已发布 Runner 中的 `aries-model-replay`，对同一份真实
B 录制轨迹交错运行 zero、recorded 各 5 次。每次启动独立服务进程，客户端仅
访问 loopback，完整核对 4 轮请求语义和 573 个 SSE 帧的原始字节。
本实验没有启动 Agent、执行工具、创建 Sandbox 或访问真实模型。

| 条件 | 样本数 | 完整进程 CPU 中位数 | 进程峰值 RSS 中位数 |
| --- | --- | --- | --- |
| zero | 5 | 156.275 ms | 35,430,400 bytes |
| recorded | 5 | 214.611 ms | 35,561,472 bytes |

CPU 来自父进程 `wait4` 的 user+system，覆盖轨迹加载、校验、服务启动、请求处理、
日志及退出刷新，不含独立客户端。RSS 是整个进程生命周期的高水位。
recorded 的 5 次运行中，单帧发送相对目标时间的最大延后为 1.862437 ms；
zero 的处理/写出偏移不是录制时序误差。这些是单机、小样本描述统计，不能
从云端 Agent 延迟中直接扣除，也不能据此推断容量或跨机器关键路径。
未做关闭观测的对照，因此尚未分离日志、解析和采样各自的增量开销。

原始请求、响应、事件、实际执行脚本及汇总保存在 ECS
`/opt/aries-artifacts/replay-cost-calibration-1/`，`evidence.json` 状态为
`MEASURED_LOCAL_REPLAY_PROCESS_ONLY`。10 个服务进程均退出 0，进程组和监听均确认
消失；原始 tape、发布证据和 E2B 所有权账本未变。

## ECS 上的检查与运行骨架

完整 Agent/Sandbox 实验使用 `aries cloud` 与
[五个 cloud profiles](../../profiles/cloud/)，见
[配置](../configuration.md#e2b-cloud-workload-profiles)和
[ECS 部署与五项矩阵](../../deploy/e2b/README.md)。五项通常需 10 次创建，另计
SDK smoke 和模板启动验证各 1 次。失败及成功的 A 各创建任务和独立验证沙箱各 1 个，
当时旧配置下记为 **4/4，四个均已删除**；历史记录保持不变。
随后 A 回放、B 录制及 B recorded/zero 回放各增加 2 次创建，累计 12 次、全部 absent。
当前累计创建计数仅用于记账，不设次数上限；并发、TTL、所有权与清理要求仍然有效。
离线协议检查不创建沙箱。SLO 须显式配置，Goodput 还需要稳定产物时间及独立验证通过。

以下是**独立协议 CLI** 的检查和运行骨架，不会替你启动 Agent 或 Sandbox，
也不会自动接入 Compose 固定的 8082 上游。命令只在目标 ECS 执行；目录与
端口由部署方分配，输出目录的父目录先存在。
先使用部署机制只向该服务注入所需环境变量，避免把私有文件整体 `source`
后传给全部服务。下面不展开任何凭据。

```sh
gofmt -w internal/modelreplay cmd/aries-model-replay
GOCACHE=$PWD/.cache/go-build GOMODCACHE=$PWD/.cache/go-mod \
  go test -race ./internal/modelreplay ./cmd/aries-model-replay
GOCACHE=$PWD/.cache/go-build GOMODCACHE=$PWD/.cache/go-mod \
  go vet ./internal/modelreplay ./cmd/aries-model-replay
GOCACHE=$PWD/.cache/go-build GOMODCACHE=$PWD/.cache/go-mod \
  go build -o bin/aries-model-replay ./cmd/aries-model-replay

bin/aries-model-replay --mode record --listen 127.0.0.1:8000 \
  --output runs/record-a --run-id run-a --attempt-id attempt-a \
  --session-id agent-a --placement external \
  --harness-version 2026.7.1 --tool-call-id-dialect openclaw-2026.7.1

bin/aries-model-replay --mode replay --listen 127.0.0.1:8001 \
  --tape runs/record-a/tape.json --output runs/replay-a \
  --run-id replay-a --attempt-id replay-attempt-a --session-id replay-agent-a \
  --placement external --harness-version 2026.7.1 \
  --tool-call-id-dialect openclaw-2026.7.1 --timing recorded
```

两条服务命令分别启动持续服务；真实 Agent 完成后发送 SIGTERM，检查进程退出
状态与 `session_finished`。Record 没有完整最终响应时不会以退出 0 冒充成功。
B 模式使用自身真实录制及 `--placement embedded`。在这个独立 CLI 用法中，
新 attempt 使用新的 output 目录与单会话 listener；不要用上次 session 的
listener 接纳另一个 Agent。Cloud 的共享 listener 则按前述 token 路由隔离。

测试中的 HTTP 上游全部由 `httptest` 构造，是协议 UT。它们覆盖碎片化 SSE、
三种时序、完整历史/schema 篡改、独立并发 session、重试、取消、断流、
完整性校验、凭据保护；不启动 Sandbox，也不证明 OpenClaw 原生集成通过。
真实验收仍按 A/B 各自的 Coding Task、DeepSeek 多轮调用、真实 E2B 工具执行、
独立隐藏测试与清理证据分别判断。五项单次正常路径及 B 通过 HTTPS 访问模型入口
已验收；后续三个重复/并发批次、W2 组件故障探针及 W3 汇总见本文开头。
完整 SSE 取消传播与观测开销仍未独立验证，不能从这些通过项推定。动态路径、时间戳或
原生额外请求若导致历史变化，当前实现会拒绝，不会静默放宽匹配来宣布通过。
`run-result.json` 的 `model_sessions` 与 task 的 Harness/Isolation/Evaluation/
Cleanup 分开记录；模型 session 完整不能替代其他环节的证据。

源码：[录制与服务](../../internal/modelreplay/server.go)、
[tape 校验](../../internal/modelreplay/tape.go)、
[SSE 解析](../../internal/modelreplay/stream.go)、
[CLI](../../cmd/aries-model-replay/main.go)、
[cloud 会话接线](../../internal/app/cloud.go)、
[协议测试](../../internal/modelreplay/server_test.go)、
[首次输出观测测试](../../internal/modelreplay/observations_test.go)。
