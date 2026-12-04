# 可观测链路容量复核与修复

此前扩大了 Tape 帧数、下载文件和证据缓冲容量，但漏掉了原生 OTel SDK 的 **每 Span 事件数**，也漏掉了长期 Agent/Worker 进程的传输预算。它们是不同的限制，扩大文件下载额度无法恢复 SDK 在生成文件之前已经丢弃的事件。这是先前整改的覆盖遗漏。

本页的数值来自当前代码和 ECS 固定 image10（OTel Python 1.41.1、protobuf 6.33.6）的检查。MiB 为 1,048,576 字节；数量、文件字节和队列容量不能互相替代。容量检查不修改工具结果、原评分、回放匹配或历史失败。

## 已定位的直接问题

| 问题 | 实际影响 | 修复与验证状态 |
| --- | --- | --- |
| SDK 每 Span 默认 128 个事件 | 054 有 6 个模型 Span 合计丢 20,298 个事件；完整 Tape 不能代替缺失 Trace | L1/L2 首次导入 SDK 前设置官方 `OTEL_SPAN_EVENT_COUNT_LIMIT=262144`，写入运行证明；L0 保持继承行为。实际 SDK 131,074 事件与 Go 收集解析通过，release39 五门禁通过 |
| Agent/Worker 日志缓冲 64 MiB，启动通道默认 16 MiB | 可提前中断承载 Agent/Worker 的命令，不只是日志少几行 | A Agent、B Agent、A Worker 显式使用 64 MiB；三条生命周期的 17 MiB 输出回归已在 ECS 通过 |
| Adapter 将整个 SDK 批次当作一条帧 | 多条合法小帧合计超过 128 Ki 字符时，可能误报非法帧并尝试终止命令 | 改为检查每条完整 NDJSON 帧及未结束尾部；保留真实超长帧拒绝。旧错误已复现，ECS 5 项定向及 62 项适配器回归通过 |
| 原生 OTLP 覆盖状态传播错误 | Snapshot 已判 `incomplete`，部分 OTel 原生资源却写成 `unknown` | 全局状态与各来源状态分别从同一 Snapshot 导出；定向单测和 race 通过，不把部分完整升级成整体完整 |
| OTLP 省略零值计数，被当成未知 | 固定原生 protobuf JSON 的 `droppedEventsCount=0` 会省略字段 | 按已识别格式的 protobuf 默认值读为 0；真正缺失的时间、未知历史分析字段仍保持未知，定向单测和 race 通过 |

054 原始 Snapshot、Tape、评分与失败状态不改写。修复后的新运行另有版本和证据，不能把旧文件中丢失的 20,298 个事件补成“零丢失”。

真实用例 045 已于 2026-10-29 10:19:43 UTC 使用 release39 / image10 在华为 A 启动。`harness/runtime-evidence.json` 已实际记录 `native_observation.span_event_count_limit=262144`；任务仍在运行，不能提前声称本题零丢弃、评分通过或清理完成。

## 实测容量与扰动

实际固定 SDK、原生 Model 回调、BatchSpanProcessor 和文件 exporter，模型客户端使用进程内确定性 chunk 发生器；无真实模型或云请求。

| 对照条件 | 生成事件 | 保留 / 丢弃 | 文件与成本 |
| --- | ---: | ---: | --- |
| 原默认值 128，无实时轨迹消费者 | 80,000 | 128 / 79,872 | 复现原生事件淘汰 |
| 候选上限 262,144，无实时轨迹消费者 | 80,000 | 80,000 / 0 | 原生 JSONL 18,193,231 字节，生产者 ID 与起止时间对账通过；本次流处理约 9.08 秒，进程峰值 RSS 约 540 MB |
| 候选上限，超过旧 65,536 chunk 数量的追加回归 | 131,074 | 131,074 / 0 | 65,537 个真实原生回调 chunk；文件 29,812,567 字节，独立生产者对账及 release39 Go 解析通过。本次流处理约 19.68 秒，不是云性能样本 |
| 候选上限，显式开启 Jiuwen 原生实时轨迹消费者 | 80,000 目标 | 未取得完整终态 | 420 秒受控测试超时，容器已清理。原生逐 chunk 快照复制累计事件，存在明显额外成本；当前任务默认未开启该消费者 |

上面的时间和 RSS 是单次夹具描述，不是云性能结论。80,000 事件文件落在 64 MiB 内，不证明任意 262,144 个大属性事件或多个 Span 的总文件都能落在此预算内。默认关闭的实时消费者也不能按无消费者结果宣称已通过。

## 逐层容量清单

| 层 | 当前容量与单位 | 超限及解释 |
| --- | --- | --- |
| 模型录制 | 请求/响应各 64 MiB；单 SSE 8 MiB；Tape 2,097,152 帧、原始内容 256 MiB、加载文件 512 MiB、最多 1,024 轮 | 显式失败。Bundle 子会话各自检查，**全局总量只在 Close 检查**，尚非运行中共享内存预算 |
| ARIES 事件队列 | Runner 与模型边界各 16,384 条 | 非阻塞溢出有 dropped 与 incomplete；扩大队列不构成零丢失保证。L0 大 Tape 测试不能替代 L1 队列测试 |
| 原生 SDK | L1/L2 候选每 Span 262,144 事件；Span/Event/Link 各 200 属性；128 Links | 数量不是字节。原生属性正文另有 10,240 长度处理，保留原有脱敏语义 |
| SDK 批量导出 | 队列 2,048 个已结束 Span、批次 512、周期 5 秒 | 队满可丢 Span；名义 export timeout 在该固定 SDK 中不构成实际导出截止。依靠独立生产者账本对账，不能只信 flush 返回成功 |
| 原生文件收集 | 最多 16 文件、合计 64 MiB、单行扫描 64 MiB+1 | 超限显式报告，不伪装成功前缀。原生文件 exporter 的落盘错误可能只记 warning，必须对账真实文件 |
| Jiuwen 审计账本 | 262,144 条记录或 64 MiB，单行 64 KiB | 继续统计 started/ended 与 dropped；其实际消费路径**不经过**通用 `identityRows` 的 100,000 行限制，不能仅凭数字不同认定冲突 |
| Worker/进程证据 | Worker 生产与收集各 64 MiB；进程事件收集 64 MiB、index 1 MiB | 进程事件生产端无同等总量限制；过大时收集失败，仍是待处理的容量不一致 |
| 服务日志 | 本次候选 A/B Agent 与 Worker 显式 64 MiB；缓冲 64 MiB | Docker 按单流、云 Adapter 按双流合计；本次没有改变其原生计数语义。超过保留量仍须标明不完整 |
| 普通 exec | Docker 默认每流 16 MiB、可配到 1 GiB；云默认合计 16 MiB、可配到 64 MiB | 不把长期服务修复宣传成所有命令都无限输出 |
| 云执行历史 | 每 Adapter 共享 128 MiB、每 Sandbox 1,024 个历史 job、默认 8 个活跃 job | 已消费结果到 Sandbox 删除才释放；与单条命令预算不同，长任务共享保留压力尚待专项验证 |
| 云文件 | 原始文件 64 MiB；base64 JSON 通道 96 MiB | 上传、下载匹配。管理 API 的 2 MiB 响应限额是另一条控制面路径 |
| Jiuwen Provider→Bridge | 请求为编码后的 JSON 24 MiB | 二进制先 base64，因此单次 native FS 写入小于 18 MiB；不能用云 Upload 的 64 MiB 宣称此路径也相同。需单独对齐与回归 |
| Snapshot 解析 | 通用 JSONL 单行 1 MiB；身份文件 64 MiB | 解析错误标不完整；原生 Span 大文件使用另一条专用解析路径。通用生产/消费单行边界仍需验证 |
| OTLP / Metrics 发送 | 当前整体一次 POST、30 秒超时，响应 4 MiB | 未分批；目标接收端限制单独计。历史 Jaeger 显式配置 128 MiB 仅适用于该次验收实例 |
| Dashboard | 完整数据加载，表格分页 50 行/工具默认展示 8 行 | 分页不是丢数据；大 Trace 解压与哈希仍占浏览器内存。不能用可见行数充当全量分母 |

尚未实施的项目维持待验证状态，不因本次 SDK 修复自动关闭。优先级是先消除会造成当前任务错误终止或真实漏采的问题，再按实际工作负载补容量与成本验证；不把所有限制简单改成无限。

## 证据与复现

- `workspace-cases-20261029/native-event-capacity-validation-2/evidence.json`：4 项 bootstrap 生效/继承检查、默认与候选 80,000 事件检查通过，启用实时消费者的最后一项超时，**整体保留 FAIL**。
- `observability-gap-7/consumer-validation-1/attempt-2/evidence.json`：OTLP 覆盖状态定向检查及 race 通过，SHA `57827bbf48592688bd056138b351fd0d4c0506b531e954e9fac38a4e461cf895`。
- `observability-gap-7/native-counter-validation-1/evidence.json`：零值计数解析及 race 通过，SHA `fc481f465940bf0cce9e33313f21ab8566e93ffe2eacd8a42ef7135d70b5ffb5`。
- `observability-gap-7/adapter-frame-validation-1/receipt.json`：旧帧批次错误复现、修复后定向及适配器回归通过，SHA `ee050bcc26a1bfbac1209f1bd8abb407fbe51b0546f5d368fe3f628ec540965f`。
- `observability-gap-7/final-capacity-validation-1/receipt.json`：三服务旧默认负对照与实际 SDK 大文件 Go 解析通过，SHA `9d3a99eb36982dd3d557b1880108c073803b6d7673cf4617219154b9d047f54d`。
- `/opt/aries-artifacts/release39/evidence.json`：组合版本五项远端发布检查通过，SHA `acf35fd8746fcfd2a7e02d7b4f7d59bb7a544487c8ac1a7cf5f754104ceac2c4`；源码 manifest SHA `646d64273e15807c97598367defdb332561c2b86b96670fc91885ae339b27edf`。此项不等于真实 case 或后端验收。
- `observability-gap-7/backend-coverage-validation-2/receipt.json`：原 054 Snapshot 不变，新 exporter 的 71 个原生 Span 经实际 Jaeger 回读，全部 Resource/Span 属性、父 ID 与时间一致，incomplete 未降为 unknown；后端容器及端口已回收。回执 SHA `8f885d1087da9c0180d4cb5d3bdc544efe2643d5bfb0d091ffe4522065a43fd4`。第一轮因验收脚本在接收后的首次查询遇到短暂 404 直接报错，原 FAIL 保留；第二轮采用有界查询等待，未重发至同一实例或篡改原件。

上述小证据已取回本机 [.cache/observability-gap-7/closeout-1](../../.cache/observability-gap-7/closeout-1/)，无大 Trace 重复打包。

相对路径位于 ECS `/opt/aries-artifacts/`。参考 [OTel Trace SDK 限额规范](https://opentelemetry.io/docs/specs/otel/trace/sdk/) 与 [Python SpanLimits 官方接口](https://opentelemetry-python.readthedocs.io/en/latest/sdk/trace.html)；具体是否生效以固定安装版本和运行证明为准。
