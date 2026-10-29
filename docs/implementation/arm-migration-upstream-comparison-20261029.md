# ARM sandbox 迁移前：本地与上游五个提交的比较（2026-10-29）

**当前 CCE 的 Console／自定义提示词回放，和同事最近提交的 Jiuwen 回放，是共同基线上的两套增量。上游有值得整合的修复，但不能只替换 binary 或复制几份文件，就认为迁移已完成且测试含义不变。**本次迁移保留归档基线，后续另建整合版本。本文只比较源码，没有 merge、rebase、部署或云端实验。

## 1. 比对对象

| 对象 | 本次读取的状态 |
| --- | --- |
| 本地比对时的 HEAD | `f6f23d6f7a884dfb919e4e268b5b30d0d26bac11`，另有 CCE、Console、自定义任务和迁移相关工作区改动 |
| `origin/main` | `bd43c05a397ca2ebf4f9937d5acc5056fc457b72` |
| `personal/main` | 与上述 `origin/main` 相同 |
| 基线之后的上游增量 | 5 个提交，75 个文件，新增 5,150 行、删除 244 行；包含大量文档和看板代码 |
| 两边同时修改的文件 | 9 个，详见第 5 节 |

下文“上游”固定指 `bd43c05`，不是未来变化的 main；“本地”指本次归档的 CCE 实现，包含此次为迁移补充的 `jiuwen-prompt-context-v2` 窄兼容更新。该更新没有合并上游 matcher。最终源码提交／构建哈希以迁移包 provenance 为准。上游文档中的真实实验结果是它已提交的验收说明，本次没有重新运行或独立重验这些任务。

复核命令均为只读：

```bash
git log --reverse --format='%h %ad %s' --date=iso-strict f6f23d6..bd43c05
git diff --stat f6f23d6..bd43c05
git diff f6f23d6..bd43c05 -- internal/modelreplay pkg/harness/jiuwenswarm
git show bd43c05:internal/modelreplay/replay_policy_jiuwen.go
git show bd43c05:internal/modelreplay/bundle.go
```

## 2. 五个提交的用途

### cc1ce55：支持 Jiuwen 子 Agent 和非流式 JSON 录制／回放

提交时间为北京时间 2026-10-27 21:19:24；34 个文件，新增 1,500 行、删除 83 行。

旧模型入口主要处理一条流式 Chat Completions 历史。原生 `task_tool` 可以启动子 Agent：它有独立历史，可能使用 `stream=false`，不能直接塞进主 Agent 的同一个游标。上游新增显式 `model.session_protocol="jiuwen-tool-branches-v1"`，形成以下链路：

1. `pkg/harness/jiuwenswarm/model_branches.py` 在真实 `TaskTool.invoke` 的 `tool_call_id` 上建立异步上下文，经原生 `BEFORE_MODEL_HTTP` hook 加入 `X-Aries-Model-Branch` 请求头，标识 `main/调用ID/...`。
2. `internal/modelreplay/bundle.go::Bundle` 按明确的分支 ID 管理独立 Server／历史／游标。子分支必须对应父分支已返回的真实 `task_tool` 调用，不能按提示词或时间猜分支。并行子会话可以交错请求。
3. `json_completion.go` 校验、保存并交付原始 JSON 响应字节，记录完整接收和 flush 边界；不把 JSON 伪造成 SSE，也不虚构流式 TTFT。
4. `tape.go` 增加 v3 JSON 响应表示和 v4 `children` bundle；`internal/app/cloud.go` 选择 `NewBundle`，并核对 profile 与 Tape 的 session protocol。收尾会检查录制过的分支是否全部执行；失败或遗漏不能形成完整成功回放。

这个提交也修复 SSE 终帧：录制先确认上游尾部完整，再交付终止帧；全部原帧 flush 成功后，客户端正常关闭不再反向把请求判为失败。写入／flush 错误仍失败。证据在 `server.go::record/replay` 和 `terminal_delivery_test.go`。

**与本地的差别：**本地没有 Bundle、`session_protocol` 和非流式子 Agent 支持。现有短任务／自定义 PPT 跑通，不意味着所有原生子 Agent 工作流都支持。上游 `docs/implementation/model-replay.md` 还明确记载：成功的华为 A/B `record-3` v4 Tape 子分支数、JSON 完成数均为 0，因此这两次真实录制成功也不能证明真实云端子 Agent 路径已验收。独立 `aries-model-replay` CLI 仍为单轨迹入口，分支通过 `aries cloud` 接入。

### 04824f5：修复公开路由端口误脱敏导致的 Trace 损坏

提交时间为北京时间 2026-10-27 22:18:11；11 个文件，新增 188 行、删除 25 行。

旧逻辑把全部 guest header 值加入秘密词典，连 `e2b-sandbox-port` 的公开数字也包括在内。Trace ID、时间戳或输出只要碰巧含同样数字，就可能被替换，破坏观测证据。

`pkg/harness/credentials.go::AddGuestHeaders` 排除这个公开端口 header；认证和未知 header 仍保护。Jiuwen embedded、Jiuwen remote bridge、OpenClaw embedded 三条路径改用该方法，`credentials_test.go` 覆盖回归。

**与本地的差别：**本地尚未包含这项修复。它影响测量正确性，不是 sandbox 计算加速，适合优先评估整合。应成组处理方法、三个调用点和测试，不能通过关闭脱敏解决。该提交时的华为 B record4 回归仍在进行，其提交说明未声称完成。

### 7d473cc：为 Jiuwen 显式 Workload 放行限定的原生提示上下文变化

提交时间为北京时间 2026-10-27 23:09:56；28 个文件，新增 1,087 行、删除 124 行。

上游解除 Jiuwen 只允许 Strict 的校验，并扩展 Workload 比较器：除了对应 tool 消息的字符串正文，还允许经过原生格式检查的系统日期、私有运行目录、初始用户消息 timestamp 不同。

关键路径：

- `internal/modelreplay/replay_policy.go::replayRequestDifference`；
- 新增 `replay_policy_jiuwen.go` 及负例测试；
- `boundaries.go` 与 `pkg/performance/snapshot_model_policy.go` 的 `prompt_context_differences`；
- 四个 `profiles/cloud/*pptx-workload-replay.json` 示例。

比较只操作私有副本，不改变实际请求、Tape、模型回复或真实工具输出；Strict 不放宽。工具差异与提示上下文差异分别记录路径、UTF-8 字节数和双方 SHA-256，不把正文带入分析投影。

**与本地的差别：**上游接受本轮自然生成的限定上下文变化；本地在新 Harness 中重建录制时的上下文，使请求继续精确匹配。两者虽都写 `workload`，允许字段集合和处理层次不同。该提交本身仍将真实 PPT Workload 云验收标为待完成。

### 9ab9ace：补齐跨环境匹配、Trace 下载／采集修复及六组报告看板

提交时间为北京时间 2026-10-28 02:26:40；29 个文件，新增 1,842 行、删除 26 行。

该提交包含三个实际运行行为变化，不只是增加看板：

1. `replay_policy_jiuwen.go::jiuwenLinuxEnvironment` 在经过结构校验的原生 Linux Environment 块中允许 **内核版本**不同；平台、shell 和其他内容仍比较。仅在指定 Jiuwen 主 Agent history dialect 的显式 Workload 下适用。
2. `adapters/e2b/server.py::create_sandbox` 使用 SDK 公开的 `http_version="1.1"` 选项，针对真实 native Trace 下载被旧传输中断的问题；下载失败只记录异常类型和状态码，不输出凭据 URL 或文件正文。它是 E2B 创建路径的修复，不等于华为自有 create 路径切换了相同协议。
3. `pkg/harness/jiuwenswarm/embedded.go::Stop` 去掉 native 观测采集固定 5 秒上限，改用 cleanup 剩余时间并保留退出余量，减少长 Trace 被过早截断。

`docs/dashboard/jiuwen-pptx-huawei-a/` 是已有归档的六组结果展示：两云各自的实时模型、zero 和 recorded；区分全局阶段、Agent Tool、Sandbox Worker、命令进程，说明区间包含关系。`docs/jiuwen-pptx-workload-performance-20261027.md` 保留成功／失败样本及各组验收边界，明确这些回放是 Workload、不是 Strict。

**与本地的差别：**上游这个看板负责查看既有实验，不是本地启动任务的 CCE Console。不能用它替代 Console／Controller 的恢复，也不能拿上游 x86 结果当内部 ARM 验收。不同任务、Tape、image、release、资源配置的数据不能直接合并比较。

### bd43c05：用无损引用去重 E2B 重复资源历史

提交时间为北京时间 2026-10-28 03:17:44；14 个文件，新增 582 行、删除 35 行。

E2B 一次 metrics RPC 可能返回已经返回过的历史读数。每轮重复写入既增加控制端开销，也容易把旧读数算成新采样。

`internal/app/wiring/cloud/metrics.go::writeSample` 对 `e2b_sdk` 写 schema 2：首次保留内联 JSON，重复项以 `reading_references` 指向前面成功写入的行号／reading index，原调用响应仍保持不变。若发生部分写入，停止产生新引用，避免指向错误行。

`pkg/performance/snapshot_resources.go::E2BMetricReadingKey` 以有效 RFC3339 timestamp 和完整 JSON 值建立身份，保留原 timestamp 字符串及数字写法，仅忽略对象键序／空白；不是“只看时间戳删除重复”。解析器验证只能引用更早的同 owner/source 内联项，分别统计 RPC、返回读数、唯一读数、重复读数和无法建立身份的读数。

华为 `agentsphere_gateway_envd_metrics` 仍写 schema 1，不因此变成 E2B 同口径。旧 schema 1 的样本形态保持，历史文件不改写。`AnalysisParserVersion` 从本地 `aries-analysis-v1.16.0-jiuwen-process-timing` 升到上游 `aries-analysis-v1.18.0-provider-reading-references`，顶层 `AnalysisSchemaVersion` 却仍为 1，不能只看这个整数判断兼容。

**与本地的差别：**本地没有引用写入／读取能力。以后比较 E2B 时应成组升级 writer 与 parser。该修复减少的是观测重复写入，并未减少真实工具工作；本轮仅用内部华为 ARM 时，优先级低于连通、依赖和 Trace 正确性。

## 3. 两种 Workload 方案的精确区别

| 项目 | 当前本地 CCE 实现 | 上游 bd43c05 |
| --- | --- | --- |
| Jiuwen Workload 准入 | 只对 `custom-prompt-v1` 显式开放；其他 Jiuwen workload 仍 Strict | Jiuwen profile 可显式选择 Strict／Workload |
| 工具返回 | 允许对应 `role=tool` 字符串 `content` 不同 | 同样允许 |
| 日期／用户时间／私有目录 | 从 Tape 提取，在新且独立拥有的 Harness 内重建原上下文 | 使用本轮自然上下文，只在比较副本中允许规定字段不同 |
| 核心实现 | `internal/app/cloud_replay_context.go`、`pkg/harness/jiuwenswarm/replay_prompt_context.py` | `internal/modelreplay/replay_policy_jiuwen.go` |
| 原生函数 | 校验两个模块文件 SHA，克隆两处 formatter；限定 datetime 绑定，v2 另在原生系统提示构造中绑定录制 kernel label | 不修改原生提示生成函数或其时钟 |
| 系统／工具／测量时钟 | 均保持真实运行，不回拨整机时间 | 均保持真实运行 |
| Linux 内核文字 | v2 在原生提示构造时重建录制 label；真实平台与工具执行保持当前环境，比较器没有 kernel 例外 | 指定原生 Environment 块中的 kernel-version 可变 |
| Strict | 完整请求比较；借助本地上下文重建减少输入漂移 | 完整请求比较，不使用 Workload 上下文例外 |
| 子 Agent | 无 bundle 路由 | 显式协议支持；主 Agent 上下文例外不自动继承给子 Agent |
| 差异证据 | 工具正文差异，另有 `jiuwen-prompt-context-v2` 准备证明；早期 v1 不含 kernel label 绑定 | 工具正文与 `prompt_context_differences` 分别记录 |

双方都保留原 Tape、实际工具执行及模型响应，不用录制工具输出冒充本轮执行，不自动切换策略或真实模型兜底；调用 ID、工具名、参数、顺序、模型参数和非允许内容仍受校验。上游并没有忽略整个 system prompt，本地也没有把 Strict 改成模糊比较。

本地还限制 prompt context 为指定的普通 web 输入、无上传附件、稳定日期／时间和唯一合法私有路径，见 `jiuwenReplayPromptContext`。这些限制不能在整合时无意丢掉，也不能在支持范围未扩展前宣传成任意历史任务兼容。

**本次归档补充的 v2：**同为 x86、使用同一个 Harness 镜像，也不保证 Pod 看到的宿主内核一样。早期 v1 只固定日期、输入时间和私有目录，新节点 kernel 文字变化仍可能在第一轮触发 `REPLAY_DIVERGED`。本次更新从原 Tape 提取且验证唯一、稳定的 Linux kernel label，在原生系统提示构造函数的私有绑定中重建该文字；不修改进程全局 `platform` 模块、`sys.modules`、真实内核或 sandbox 工具结果。见 `internal/app/cloud_replay_context.go`、`pkg/harness/jiuwenswarm/replay_context.go` 与 `replay_prompt_context.py::clone_with_clock`。更新继续保留原生模块 SHA 校验，拒绝非法／不稳定上下文，匹配器仍沿用本地原有精确比较及显式 tool-string Workload 例外。

这个 v2 是本次迁移的窄兼容修复，**不是引入上游 `replay_policy_jiuwen.go`，也不是声称任意内核／ARM 环境已验收**。ARM 只放在 sandbox 内不直接改变外置 Harness 的平台，但新的 CCE 内核、ARM 工具依赖和输出仍需记录真实信息。离线 `--validate-replay` 校验已有输入，不证明未来原生请求一定匹配；需要内部真实预检确认，不能通过改 Tape 消除差异。

## 4. 不能直接混用的组合

| 组合 | 判断／操作要求 |
| --- | --- |
| 上游 v3／v4 Tape → 当前 CCE binary | 不支持：本地 `validateTape` 仅接收 v1/v2，请求要求 `stream=true`。不可改 version 数字或剥离 children 假装旧 Tape |
| 带 `session_protocol` 的 profile → 当前 binary | 本地没有该 schema 字段，严格 JSON 解码会拒绝；删除字段也不会获得分支能力 |
| 旧 v1/v2 Tape → 上游引擎 | 格式层仍支持，但整个任务还需 workload／profile／placement／native 版本等兼容，不能等同当前 Console 可直接切换 |
| 旧 Tape + 强行启用 branches protocol | 上游 cloud admission 比对 `Tape.SessionProtocol()`；v1/v2 返回空，不能直接配置为 v4 协议 |
| 当前 custom-prompt profile → 未整合的上游 | 这五个提交未包含本地 custom-prompt schema、产物捕获和 Console，不能只替换可执行程序 |
| 上游资源 schema 2 → 本地 parser | 旧解析器不能解释引用语义；不能把 `null` 当资源为零或丢失 |
| 新 parser 重算历史 | 保留为新的分析投影并记录 parser／源码哈希，不覆盖旧报告、验收状态及来源 |
| 上游六组报告 → 自定义 PPT／内部 ARM | 不同 Tape、任务、镜像、release、资源和观测条件必须分别标记，不混成同组实验 |

当前迁移以选定 Tape 的物理文件 SHA 为锚点；新 AgentSphere 模板／endpoint 在目标 profile 中记录，原 Tape 不变。Console 现有“回放本次任务”克隆原 resolved profile，并不接受任意模板覆盖；迁移重绑定应走显式目标配置及 provenance，不改写历史记录假装原环境已变化。

部署包中的 Git commit、Go binary、Adapter／Harness 镜像、分析器及配置分别记录版本。“源码升级”不意味着节点已导入的镜像和 Controller 挂载的 binary 自动同步。

## 5. 九个直接重叠文件及整合责任

| 文件 | 本地职责 | 上游新增职责 |
| --- | --- | --- |
| `internal/app/cloud.go` | 自定义 replay admission、prompt context 传递 | SessionProtocol 匹配、Bundle 构造 |
| `internal/app/wiring/cloud/cloud.go` | Kubernetes Harness 后端、context options | ModelSessionProtocol 传递 |
| `pkg/config/cloud.go` | Kubernetes 参数、custom-prompt、限定 Workload | SessionProtocol schema、通用 Jiuwen Workload |
| `pkg/harness/jiuwenswarm/bootstrap.py` | prompt-context helper staging／启动 | model-branches extension 注册 |
| `pkg/harness/jiuwenswarm/embedded.go` | runtime／prompt context 绑定 | 分支参数、header 脱敏修复、观测收尾预算 |
| `pkg/harness/jiuwenswarm/external.go` | 外置运行 context staging | 分支 options／staging |
| `.agents/profiles.md` | CCE、Console、自定义任务、迁移合同 | 子 Agent／扩展 Workload 合同 |
| `docs/configuration.md` | 本地配置和自定义任务说明 | session protocol／提示上下文差异 |
| `docs/supported.md` | CCE／Console 支持及验收范围 | 上游 release 的支持和验收范围 |

这需要语义整合，不只是解决文本冲突。例如本地把 admission 抽取到了 `internal/app/cloud_replay.go`，若只保留上游旧位置的 session 检查，可能遗漏 Console 预检使用的共享校验。还有一些文件虽不冲突也会改变合同：`replay_policy.go` 扩大允许字段，`metrics.go` 改变证据格式，不能因为 Git 自动合并成功就跳过审阅。

## 6. 对迁移与后续开发的建议

此次交付先冻结源码／binary／镜像／Tape，不在打包途中无记录切到 main。内部 AI 按 [portable 恢复指南](../../deploy/cce/portable/README.md) 配置新 CCE／节点／内核／认证／AgentSphere／ARM 软件环境；遇到 kernel 或工具依赖不兼容应保存失败证据，不篡改录制。

后续独立整合版本可按以下顺序推进：

1. **先修观测正确性。**优先评估端口误脱敏，验证认证仍受保护、Trace ID／时间戳完整。E2B 下载协议修复在使用 E2B 时更新 Adapter 镜像并验证，华为不要套用不适用的验收结论。
2. **先决定回放合同，再合 matcher。**选择保留本地上下文重建，或采用上游限定上下文变化；若共存，需要显式版本／配置区分，Console、预检和报告同步说明。不能保留同样文案却偷偷扩大 `workload` 的含义。
3. **分支与 JSON 成组接入。**配置、共享 admission、Bundle、原生 extension、JSON 原字节、收尾、分析器和测试一起整合。需要子 Agent 的新任务生成完整新 Tape；旧 Tape 保留原协议。
4. **资源 writer／parser 一起发布。**保存 RPC／返回／唯一／重复数，保持旧报告不变，并记录采集开销的版本差异。
5. **先兼容验收，再做性能对照。**先核对旧 Tape 准入、严格负例、Workload 允许字段边界、实际原生请求，再测试分支缺失／未知分支、JSON、终帧关闭、真实工具和产物、清理。通过后在固定内部配置下反复测 ARM。

正式性能比较至少固定 Tape SHA、回放合同版本、zero／recorded、Harness 源码与镜像、sandbox 软件依赖／资源、观测及 parser 版本。只改变计划调优的变量。架构变化、缺包、匹配策略变化或采集器升级，不应被归因为某个内核参数的收益。

## 7. 关键证据索引

以下上游文件用 `git show bd43c05:路径` 查看；它们可能不存在于当前本地基线：

- `internal/modelreplay/{bundle.go,json_completion.go,tape.go,server.go,terminal_delivery_test.go}`：分支、格式、终帧。
- `internal/modelreplay/{replay_policy.go,replay_policy_jiuwen.go,replay_policy_jiuwen_test.go}`：允许变化字段、格式检查和负例。
- `pkg/harness/jiuwenswarm/{model_branches.py,model_branches_test.py}`：原生调用因果绑定。
- `pkg/harness/{credentials.go,credentials_test.go}`：公开端口与认证 header 分类。
- `adapters/e2b/{server.py,test_adapter.py}`：HTTP 版本和安全下载诊断。
- `internal/app/wiring/cloud/{metrics.go,metrics_test.go}`：schema 2 引用写入与短写处理。
- `pkg/performance/{snapshot_resources.go,snapshot_resources_test.go,snapshot_model_policy.go,snapshot.go}`：引用校验、差异证据和解析器版本。
- `docs/implementation/model-replay.md`、`docs/jiuwen-pptx-workload-performance-20261027.md`：上游的行为边界和实验说明。
- `docs/dashboard/jiuwen-pptx-huawei-a/{README.md,build.py,groups.py}`：六组静态报告来源和构建。

本地关键文件是 `internal/app/cloud_replay.go`、`internal/app/cloud_replay_context.go`、`pkg/config/cloud_custom_prompt.go`、`pkg/harness/jiuwenswarm/replay_prompt_context.py`、`deploy/cce/console/server.py` 和 `deploy/cce/portable/`。检出上游最新代码不会自动包含这些本地增量；后续开发需要明确保留或替换。
