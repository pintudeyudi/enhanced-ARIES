# Trace 端到端复核：必须能解释慢在哪一层

2026-10-29。目标是让一次任务能定位到 Agent、模型客户端、模型服务、分离式通信、Sandbox 服务或命令进程。本文结合实际源码、release34 双云 A 实测的 release35 冻结快照，以及本日复核的官方资料。**审计已完成；模型流/身份、Provider 传输、初始化/启动及 OTLP 组件分组已随 release36 通过五项 ECS 工程验证，同 Tape 双云回放、独立评分及清理通过。模型 index 事件 ID 冲突已在 release37 修复，两云原件重分析、初始化归属及新边界对账 PASS；实际双 Trace 后端已通过，[新版页面已验收交付](VALIDATION_AND_REPRODUCE.md#jiuwen-dashboard-v48)，不宣称生产级归因已完成。详见[当前回执](VALIDATION_AND_REPRODUCE.md#jiuwen-gap5-reanalysis)。** 下方数值仍是明确标注的历史批次，不混入新样本。

## 1. 先说明当前问题

当前已经有可信的局部时长、精确动作身份和同快照双 Trace 出口，但缺少统一的组件解释层。累计时长、同域覆盖、嵌套窗口、算术差额在页面上过于接近，容易被读成一张可相加的时间账。仅调整表格或增加 Span 都不能解决。

应保留 `AnalysisSnapshot → Perfetto / OTLP` 主干；完善公共边界、组件角色和诊断规则。沿四角色 Runner 演进，A/B placement、模型模式、真实工具、评分与停止隔离语义不变。

## 2. 本次实证：还有哪些 gap

以下两组均为同 Tape、A 模式、4 vCPU / 8 GiB、取消录制模型等待的 Workload 回放。每云仅一个样本，不作总体云性能排名。

| 观察位置 | 华为 A | E2B A | 本轮能确认到哪里 |
| --- | ---: | ---: | --- |
| 八阶段之外的旧差额 | 6.308 s | 6.312 s | **已定位其中 6.045 / 6.061 s 是 MockLLM 会话初始化**，内部校验/深拷贝尚未分项；剩余约 0.262 / 0.251 s 未分项 |
| Agent 启动 | 41.266 s | 36.574 s | 已知属于容器准备、bootstrap、服务就绪与建会话的总窗口；内部比例未采集 |
| Agent 原生模型调用覆盖 | 70.960 s | 70.501 s | 同组模型服务 HTTP 累计为 5.426 / 5.222 s；两个窗口范围不同，不能把差额直接叫网络 |
| 原生 Agent 中未被模型或工具覆盖 | 16.257 s | 15.974 s | **各由 129 个间隔累计**，最长 0.358 / 0.379 s，没有一个超过 1 s；不是连续卡住 16 s |
| Tool 累计减关联 Worker 累计 | 11.153 s | 27.105 s | 涉及 78 个 Tool 与 110 次 Worker；是跨层累计差，需要逐请求分析，不能当新阶段 |
| Bridge 准备 | 3.301 s | 17.880 s | 能定位到启动远程服务这一步，内部阶段仍粗；与任务执行期的网络耗时分开 |

初始化的直接依据是 `newServer` 开始的单调时钟到 `session_started.observed_offset_ns`。它覆盖 Tape 校验、整份 Tape 复制及观察器初始化，发生在 `task.e2e` 之前，不是首个模型请求，也不是 Sandbox 执行。[源码](../../internal/modelreplay/server.go)、[边界回执](../../.cache/observability-gap-3/session-initialization-audit.json)

129 个间隔由冻结快照中同一个原生 root、LLM/Tool 的精确父关系和同域区间并集计算，和当前页面 `other_ns` 精确一致。最长几个出现在 Tool 结束与下一次 LLM Span 开始之间；这只是位置，不证明都在等待调度。[只读审计回执](../../.cache/observability-gap-3/current-gap-audit-20261029.json)

已能排除一个方向：E2B Bridge 正文复制累计 38.063 s，其中读取累计 38.050 s、本机写回约 0.010 s。主要时间不在该段本机写回；读取同时包含等待 Sandbox 产出和链路返回，不能直接命名为网络。

本次进一步从已有 Snapshot 提取单请求、同域且唯一配对的 HTTP 回调，不新增云运行：

| Bridge → 云端的边界 | 华为 A | E2B A | 诊断意义 |
| --- | ---: | ---: | --- |
| 获取连接，112 次累计 | 0.725 s | **0.106 ms** | E2B 112 次取得连接回调均标记复用；本次业务 RPC 的主要等待不在获取连接 |
| 请求写完 → 响应头首字节，112 次累计 | 20.454 s | **25.157 s** | 已定位到发出请求之后的响应等待，仍包含服务端/网关与链路，不能只叫网络 |
| Bridge 本机写回累计，含 Flush | 0.011 s | **0.010 s** | 本机返回写入不是本次大额时间来源 |

这些是请求累计，不是互斥任务阶段。DNS/TCP/TLS 连接尝试有各自的回调分母，不能相加再叠加到“获取连接”；E2B 本段未出现 DNS/TCP/TLS 回调不等于整个任务没有建立连接。华为一组 TLS 回调不满足本次配对条件，仍留在原事件中。新分段目前是审计旁证，尚未升级 Snapshot 版本或放进 Dashboard 主表。

## 3. 借鉴哪些成熟机制

| 官方实践 | 对本系统的具体应用 |
| --- | --- |
| OpenTelemetry 明确区分 HTTP client/server，要求说明客户端在响应头或正文后的结束边界 | 每跳记录发送方和接收方真实边界；协议完成、正文 EOF、直接子进程退出分别命名。[HTTP 语义](https://opentelemetry.io/docs/specs/semconv/http/http-spans/) |
| OTel 用传播上下文及 Span Links 表达调用关系 | 保留既有 ToolCall/invocation ID 和原生 trace/span ID；跨服务显式关联，异步或旁支使用 Link，不用命令和时间猜关联。[上下文传播](https://opentelemetry.io/docs/concepts/context-propagation/) |
| Go `httptrace` 提供 DNS、连接、TLS、写请求、首响应字节等回调 | 复用已经接入的 Bridge 回调，按单次请求细化；多次重连没有可靠配对时不强配。[Go 官方说明](https://go.dev/blog/http-tracing)、[回调边界](https://pkg.go.dev/net/http/httptrace) |
| aiohttp `TraceConfig` 提供连接池排队、连接创建/复用、DNS 和请求事件 | 在现有 Provider 的 ClientSession 接入原生 hook；不另写 HTTP 客户端、不顺手改变连接复用策略。[aiohttp tracing](https://docs.aiohttp.org/en/stable/tracing_reference.html) |
| Perfetto 使用显式时钟映射 | 本地单调时间可直接做分段；跨主机绝对时间对齐需映射和误差依据。[ClockSnapshot](https://perfetto.dev/docs/concepts/clock-sync) |
| Dapper 强调公共库中的低开销观测 | 重点补 HTTP、模型迭代、任务初始化和服务就绪边界；不靠记录每个 chunk、每个小函数制造海量 Span。[Google Dapper](https://research.google/pubs/dapper-a-large-scale-distributed-systems-tracing-infrastructure/) |

以上是设计依据，不代表安装自动埋点后就具备完整诊断。具体钩子须与项目固定依赖版本、流式读取路径对照并验证；不为追随最新文档升级依赖。

## 4. 统一成一条能解释的调用链

```mermaid
flowchart LR
  AT[一次 Attempt] --> INIT[模型会话与任务初始化]
  AT --> LIFE[准备 / 启动 / Runtime / 停止 / 评分 / 清理]
  LIFE --> AG[Agent 循环]
  AG --> MC[模型客户端及流消费]
  MC --> MS[MockLLM 或真实模型入口]
  AG --> TOOL[具体 ToolCall]
  TOOL -->|A 分离式| PC[Provider 客户端]
  PC --> BR[Bridge 转发]
  BR --> GW[云网关 / 网络路径]
  GW --> WK[Sandbox Worker]
  WK --> OP[真实文件操作 / 命令进程]
  TOOL -->|B 一体式本地工具| OP
```

这是调用关系图，不是假装对齐的时间线。A 的通信层在 B 本地工具路径中不适用；B 对模型的远程调用仍可存在。

每个指标必须能回答：**谁、哪次调用、从哪里计到哪里、按什么聚合、采到多少、缺什么、证据在哪**。沿现有 Snapshot 字段补齐，不另建通用指标框架。统一三种呈现：

- **任务分账：** 同一窗口中互不重叠的实际阶段及余量；原八阶段不回写，新识别的初始化放在旧差额的解释中。
- **组件耗时：** 分别显示单次、累计、同域覆盖；只能在明确同父、同域、无重复的子集合上求未覆盖时间。它不自动等于 CPU 时间。
- **诊断差额：** 配对请求的差异用于定位，明确估计范围；没有真实起止的累计量不画成 Span。身份关联与时间对齐分别判断。

## 5. 怎样判断“分离式网络慢”

**不能把未对齐时钟当作永远无法诊断的理由。** 每端的持续时间、DNS/连接耗时不依赖两台机器绝对时钟一致。跨主机时间戳直接相减得到单向网络时延，才需要额外校准。

| 要区分的慢点 | 必须使用的证据 | 页面可给出的结论 |
| --- | --- | --- |
| Agent 本地处理 / 排队 | Tool 前调度、连接池排队、参数与结果处理的本地边界 | 排队或 Agent 处理耗时较长；不把它算给 Sandbox |
| DNS / 建连 / TLS | 同一次实际连接的原生回调；连接复用独立展示 | 具体到哪一跳的解析、连接或握手慢 |
| 云网关 / 链路往返 | 同 invocation 的客户端请求窗口、Worker 完整请求窗口，补齐接收/解析边界；必要时独立小请求对照 | 客户端等待长、Worker 短时，定位到服务外通信路径；网关不可见时写“网关/链路额外等待”，不冒称纯线路延迟 |
| Sandbox 文件操作或命令执行 | Worker handler 与进程生命周期直接计时 | 某次文件操作或某条 cmd 慢；命令墙钟时间仍不等于 CPU 时间 |
| 流消费 / 返回端背压 | 客户端读取、解析、交付给消费者的等待；服务端写出与 Bridge 写回 | 等待产出、消费处理和写回阻塞分别呈现 |

成对比较使用**同一次 RPC**，不拿 78 个 Tool 减 110 次 Worker。只有两端窗口、终态和流式范围相容时，才报告“服务处理以外的往返开销估计”；该估计包含传输、网关和未单独测量的边界开销，不单独画网络 Span。负差值或边界不相容要保留诊断原因，不截成零。流式产生、消费可重叠，不能强行排成串行加法。

不必等到 perf/eBPF 才达到上述组件级定位。云网关内排队等厂商不可见范围保留为路径范围；需要进一步区分时再结合网关指标或独立诊断，不阻塞先定位慢在哪一跳。

## 6. 源码复核时的缺口与整改目标

此表保留补点前的审计起点，当前实施与实测状态见[验证记录](VALIDATION_AND_REPRODUCE.md#jiuwen-gap5-reanalysis)，避免把历史缺口描述误读为最新完成状态。

| 顺序 / 关联问题 | 当前真实缺口 | 最小整改与验收 |
| --- | --- | --- |
| 1 · R04 | 已有初始化原始计时没进入正式快照；启动 36–41 s 内部太粗 | 将初始化计时纳入 Snapshot；在 `External.Start` 的容器准备、bootstrap、就绪与建会话边界补点。原阶段总值及历史证据不改 |
| 2 · R03 | 模型客户端生命周期包含流消费；原生 call 和 HTTP 请求尚未真实贯通 | 完成已在开发的实际取流/消费者间隔观测及精确 call→request 关联；真实双云验证后才能解释约 70 s。受控 Python 检查已通过，整合和云实测未完成 |
| 3 · R01/R07 | Provider、Bridge、Worker 的入口/终态定义不同；连接诊断未形成易读结论 | 先利用已有 Bridge 证据，再补 Provider 原生 hook 和 Worker 入站前处理；对同 RPC 对账，业务终态与传输取消分开 |
| 4 · R09/R10 | OTLP 区间普遍为 `Kind:1`，放在 `aries-offline`；原生另放一个服务。数据可查询，但组件角色不清晰 | Snapshot 明确实际组件及位置，再映射合理的 service/SpanKind；保留原生身份。不能只改名称就声称有服务拓扑或因果归因 |
| 5 · R09 | Perfetto 每 operation 一个 track，可保留并发但查看费力；页面突出跨层差额 | 按组件组织可折叠视图，保留并发真实泳道；总览只放任务分账与组件对比，差额和原始检查下钻。Trace 查询保持同一 Snapshot |
| 6 · R05/R09 | 新组全链 `incomplete`，页面却硬编码 `unknown` | 审计当时已修候选页面并通过窄浏览器测试；随后 v4.8 已完成正式交付，v4.7 原档保留 |

对应源码：[`External.Start`](../../pkg/harness/jiuwenswarm/external.go)、[`_Remote._frames`](../../pkg/harness/jiuwenswarm/remote/provider.py)、[`RemoteBridge`](../../pkg/harness/jiuwenswarm/remote_bridge.go)、[`Worker.call`](../../pkg/harness/jiuwenswarm/remote/worker.py)、[`ProjectOTLP`](../../pkg/performance/otlp.go)、[`ProjectTraceDomain`](../../pkg/performance/trace.go)、[页面同域分账](../dashboard/jiuwen-pptx-huawei-a/groups.py)。

## 7. 验收必须证明“定位对了”

先利用当前证据完成离线分解，再在 ECS 的隔离测试链路分别注入：网络路径延迟、Worker 执行等待、客户端消费等待、连接池排队。每次只改变一处，核对相应观测项增长、其他层不被误归因。注入结果只作诊断正确性测试，不混入真实云性能样本。

随后以相同 Tape、规格、版本和观测等级串行做华为/E2B A 实测，并检查 B 本地工具路径的正确表达。必须能够从一个慢动作定位到具体组件，再打开该动作对应 Trace、事件和命令。每个新增阶段要对账来源、完整性、导出值与实际查看器；已知失败和缺采保留。

不以“所有数字加起来看似等于总耗时”或“Jaeger 能打开”作为归因通过标准。不引入新 Trace 后端，不扩写 I/O 协议；保持现有两出口与版本化快照。

## 8. 本次审计证据范围

- 冻结快照 SHA：华为 `eccda65d5426e131ec27aebf5c016768cc5a0ecd7396082a78110efec6b2469b`；E2B `20960e48708112c9fd04f09e12278a3c52cf9f296bb852f99c8e0722b55e7da6`。
- [间隔审计](../../.cache/observability-gap-3/current-gap-audit-20261029.json)来自 ECS 只读分析；[初始化审计](../../.cache/observability-gap-3/session-initialization-audit.json)记录原件 SHA、单调计时与范围。
- [覆盖状态窄验](../../.cache/obs-overview-v8/trace-coverage-browser-validation.json)仅证明组选取与缺失回退正确，不背书未完成归因。随后 v4.8 的正式交付另见[交付记录](VALIDATION_AND_REPRODUCE.md#jiuwen-dashboard-v48)。
- 现有双 Trace 同源与后端查询通过的证据继续见[正式验证记录](VALIDATION_AND_REPRODUCE.md#jiuwen-native-llm-r35-backends)。历史八阶段、Tape、评分、失败状态与逐字时间说明均未改写。

## 9. v4.8 交付后的主线

release36 两云真实运行与 release37 解析已把初始化、启动、模型流及 Provider 连接边界贯通至统一 Snapshot、双 Trace 后端与页面。下一步沿已经缩小的范围推进，不重复处理已验收身份或改造 I/O：

1. **模型取流内部。** 两云获取下一片段累计约 47.7 / 48.0 秒，已与约 24 秒的消费者间隔分开；继续在固定 SDK 的 HTTP/读取/解析与回调边界判断成本。使用已贯通的 call/request ID，不以服务端约 5 秒累计相减猜网络。
2. **启动健康就绪内部。** 约 36.8 / 33.0 秒已定位到 health 等待；区分 AgentServer 自身初始化与探测/等待机制，避免把整个窗口归给 Sandbox 创建或网络。
3. **原生步骤与分离式往返。** 约 16 秒原生 root 余量有步骤位置但尚非函数成本；逐 RPC 继续核对 Provider、Bridge、Worker 相容窗口和终态，只有范围相容时才给“服务处理之外的往返开销”，不把它改名纯线路延迟。

以上仍待实施与验证。已有受控测试和真实两云结果保留；新增观测须在 ECS 用实际边界和受控延迟证明归因方向，再用同 Tape 实测接入 Dashboard。当前不宣称可观测专项或生产能力全部完成。

### 模型取流的下一层边界（候选已实现，真实双云验证待执行）

ECS 固定环境为 httpx 0.28.1、httpcore 1.0.9、OpenAI SDK 3.17.0。已读实际安装的 `AsyncClient.send` 与 `AsyncStream.__stream__`：取下一模型片段包含 HTTP 读取、SSE/JSON 解码及 SDK 数据对象构造；不能把原有约 48 秒的 pull 累计全部称为网络等待。只读源码证据位于 `/opt/aries-artifacts/observability-gap-6/model-sdk-inspection-3/sdk-source.txt`。

候选采用 HTTPX 的原生 `trace` 扩展观察连接、TLS、请求发送和响应头读取；异步客户端使用异步回调，保持已有回调与请求语义。取得客户端和收尾使用固定版本 OpenAI 客户端的私有 factory / `_send_request`，不能称全程公共 API。官方提示事件集合会随 HTTPCore 版本变化，因此仍绑定当前依赖版本。[HTTPX 扩展](https://www.python-httpx.org/advanced/extensions/)、[HTTPCore 扩展](https://www.encode.io/httpcore/extensions/)。

响应体另保留实际“获取下一批字节”的累计耗时、字节数与终态；消费者两次拉取之间的间隔仍单列。`receive_response_body.started → complete` 的跨度可能包含消费者停顿，不能直接当作纯接收等待。SDK 的解码/数据构造只有在实际插点后才能归因；相减余量继续注明未分项。每请求汇总，避免为数万 SSE 帧逐一增加 Trace Span。

OTel 的通用 HTTP Client Span 允许在响应头读完后结束，并不保证包含响应体。因此面板必须标明其具体边界，与完整模型流生命周期分别展示。[OTel HTTP Client Span 时长约定](https://opentelemetry.io/docs/specs/semconv/http/http-spans/#http-client-span-duration)。目前尚无新云样本可以替换历史约 48 秒的数字。

2026-10-29 候选进展：固定 image10 的 11 项 HTTP 检查、10 项原迭代器检查通过。另从实际生产者取得 22 份安全样本（含真实 loopback httpcore、重试、取消、未完成关闭），逐一通过 Go 类型校验；其中 21 份已结束 SDK Span 的样本通过统一 Snapshot、Perfetto、OTLP 投影，另 1 份 live 属性只有校验，不伪造 SDK 结束。相关三个 Go 包完整测试通过；这些是受控验证，不是云性能成绩。

证据：`/opt/aries-artifacts/observability-gap-8/model-http-validation-3/receipt.json`、`produced-http-go-1/receipt.json`。生产者样本 SHA `bdad1860528a4f87e9e2e58781cb04a7ee60e90de752a2293d8c1ea9fb777904`。逐 HTTP 请求使用独立 ID，并在已鉴权的模型入口记下同 ID 和 native LLM call ID；重试不会合并成一次请求。新的 HTTP 明细只适用于已插桩的 `Model.stream`，历史记录和非流式调用不会自动补出计时。

### 真实启动补点已缩小的范围

045 第一次真实运行的 Agent 启动为 41.272 秒，其中健康就绪窗口 37.404 秒。188 次健康调用本身累计仅 0.0968 秒，重试等待累计 37.306 秒；这不能解释成 37 秒网络慢。Agent 自身独立时钟记录：工作区准备 7.351 秒、handler 导入 12.280 秒、请求 execv 到原生 extension 入口 15.868 秒。这些是有边界的初始化墙钟区间，不能进一步冒称全为 CPU 或单一 import 函数。

同次运行原生 96 Span / 24,220 事件，报告丢失 0，producer 开始、结束和导出对账一致。Snapshot 的全局 coverage 仍为 `unknown`：原生未插桩操作、部分独立分母、跨主机时钟和进程后代/pipe EOF 边界没有因此全部证明。它与已证实没有 SDK 事件丢失是两项不同结论。原业务结果 30/31 保留；澄清非公式证据规则后的第二次真实运行为 31/31，详见[045 归档](../benchmarks/jiuwen-workspace-cases-20261029.md)。
