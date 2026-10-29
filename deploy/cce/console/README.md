# ARIES CCE Benchmark 控制台

本控制台提供固定 benchmark 和自定义提示词任务的启动、按原始任务回放、取消、实时进展、运行记录、工具性能报告、日志与产物下载。入口为现有 CCE HTTPS 服务的 `/console/`，使用 Caddy HTTP Basic 身份验证。

本文于 2026-10-29 更新，基于 ARIES `f6f23d6 + CCE integration` 并扩展原生 `custom-prompt-v1` 工作负载，命名空间为 `aries-cce`；实际二进制版本以部署记录为准。`install.py` 是针对当前集群的安装脚本，包含现有资源名称、节点路径、入口地址与指定 smoke 结果路径；迁移到其他集群前必须检查这些设置。

## 架构与执行边界

```text
浏览器 /console/
  → aries-gateway Deployment：Caddy，HTTPS + Basic Auth
      ├─ /console/ 页面 → aries-console Service
      │                  → aries-console Deployment：静态前端，普通 Pod
      ├─ /console/api/* → aries-controller Pod 的 executor 容器
      │                  → 原生 aries 进程：Runner / 模型代理 / benchmark 生命周期
      │                  → CCE 临时 Jiuwen Agent Pod（hostNetwork=false）
      │                  → 华为 AgentSphere 云 sandbox：真实工具执行
      │                      ├─ 固定 benchmark：另建评分 sandbox，独立评分
      │                      └─ 自定义任务：采集产物与执行证据，不独立评分
      └─ /v1/* 模型回调 → 本次原生 aries 进程
```

- `aries-console` 是独立的无状态工作负载，通过 API 展示状态和提交请求，`hostNetwork=false`。它不挂载模型或云平台 Secret、运行数据 PVC、原生 CLI，也不自动挂载 ServiceAccount token。更新、扩缩容或重启前端不会重建 Controller，也不会终止已经启动的原生任务。
- `aries-controller` 保留执行端：`executor` 是原 `console` 容器改名后的 Python API 与原生进程运行位置；同 Pod 的 `runner` 容器继续保持空闲。执行配置、互斥锁、运行状态、日志、结果与 Adapter 恢复仍由执行端管理。固定 benchmark 接受配置 ID 与运行确认；自定义录制配置额外接受任务提示词、可选名称和提示词模板 ID，没有接受任意控制端命令、配置文件或路径的接口。Agent 可以根据提示词在任务 sandbox 内生成并运行代码。
- `aries-gateway` 单独持有登录认证 Secret 和证书存储，通过 Service 访问前端。当前 Gateway 与 Controller 都固定在原节点使用 `hostNetwork=true`：执行 API 继续只监听 `127.0.0.1:8088`，原生模型代理继续使用 `127.0.0.1:8082`，Adapter 的既有本地通信保持不变。这个同节点约束仍然存在；拆分前端不等于执行端已经支持跨节点调度或高可用。
- 模型 **record** 会实际调用模型并录制 Tape；**strict replay** 从指定 Tape 取模型响应，工具与评分仍真实执行。严格匹配失败即停止，不自动切换到真实模型。
- 当前执行端同时只允许一个运行。进程锁、持久化状态、Runner 端口及 Adapter 所有权账本共同限制重复启动。只有清理及 Adapter 配置恢复均确认后，才能继续下一次。前端副本数与 benchmark 并发数无关；当前仍是在执行端启动原生子进程，每次 benchmark 并未改成独立 Kubernetes Job。
- 采集控制端资源时应观察 **`aries-controller` 的 `executor` 容器**。前端静态服务、Gateway、空闲 `runner`、Jiuwen Pod 与远端 sandbox 应分别计量，不能把前端容器或空闲 runner 的指标当成本次执行消耗。

## 当前配置目录

| 配置 | 可启动 | 验收状态 |
| --- | --- | --- |
| 华为 Jiuwen · portable 区间合并录制 | 是 | 已有一次真实端到端验收，12 项校验通过 |
| 华为 Jiuwen · 同任务严格回放 | 是 | 已准备上述真实 Tape；在 CCE 的首次回放待验证 |
| 华为 Jiuwen · 原始 merge-ranges 录制 | 是 | 当前组合尚未验收 |
| 华为 Jiuwen · PPT 制作 | 否 | 技能、模板依赖与评分链路待核验 |
| E2B · 区间合并 | 否 | 当前模板和 CCE 链路待核验 |
| 华为 OpenClaw · 区间合并 | 否 | 现有模板只读检查返回 404，需更新 |

“已就绪”表示配置允许提交，不等于该组合已经通过真实 benchmark 验收。上表三种可启动的固定 benchmark 均要求用户明确接受“评分网络隔离未验证”，并把该限制留在结果中。

自定义任务另使用 `huawei-jiuwen-custom-record`：华为 AgentSphere、Jiuwen、固定 2 vCPU／4 GiB 模板、真实录制；当前目录设定任务超时 15 分钟、模型最多 64 轮、sandbox TTL 1800 秒。不启用独立评分，因此无需接受评分出网假设。可启动状态以服务端 `ready` 为准，不把模板存在或配置可提交视为质量验收。

执行器 Deployment 显式设置 `ARIES_SANDBOX_TIMEOUT_SECONDS=1800`，覆盖共享 `runner-settings` Secret 中短任务使用的 600 秒上限；只作用于 `executor`，不改变空闲 `runner` 或各个 profile 的实际 TTL。当前两个 Adapter 的 `--max-timeout` 均为 3600 秒，因此满足 `profile TTL ≤ executor 上限 ≤ Adapter 上限`。任务执行预算 15 分钟与 sandbox 最长存活时间 30 分钟是两个独立限制。`deployment.py` 固定这一运维上限并拒绝超出上限的就绪配置，不会随目录请求自动放宽；调整时须同时核对 Adapter 限制与任务预算。

## 使用

1. 打开 `/console/` 并使用单独提供的控制台账号登录。
2. 选择配置，核对平台、工作负载、Harness、录制／回放、固定资源和任务超时。
3. 阅读模型与云资源消耗说明，勾选运行确认及当前配置要求的评分隔离确认。
4. 点击“启动 benchmark”。运行详情提供独立检查、后端阶段计时、增量日志和允许下载的证据文件。
5. 以模型、Harness、评分、任务隔离、资源清理的实际检查结果判断完成情况；退出码为零本身不代表全部成功。

页面加载、轮询、刷新或打开 Tape 列表均不会自动启动任务。提交超时后应先核对运行历史，避免再次点击提交。页面每 5 秒同步；阶段计时可能重叠，不应直接相加。

## 自定义任务与可编辑模板

打开“自定义任务”（`/console/#custom`），直接输入任务，例如“制作一份介绍大模型发展的 PPT”。任务名可不填；提示词上限为 **8192 个 UTF-8 字节**，不是 8192 个汉字。前端显示字节计数；可选任务名最多 120 个字符／480 字节。

目录提供 **19 个可编辑提示词模板**：原有 12 个模板涵盖 PPT、CPU、文件系统、数据库、数据分析、代码、网络与报告；“用户用例”另保留编号 1、2、4、5、6、7、9 的七条原始提示词，涵盖 PPT、Excel 和 Word。点击模板仅填入编辑器，可修改或撤销填入，不会自动运行。模板不是安装依赖或性能验收的证明。

运行前确认执行配置及真实模型、云资源费用，再点击“启动自定义任务”。此模式真实调用 DeepSeek，创建任务 sandbox；与固定 benchmark 共用串行锁。用户提示词按原始 UTF-8 内容传给 Harness，保留空白和换行，不暗中替换为区间合并任务、固定五页 PPT 或额外验收提示词。提示词 SHA-256 绑定本次任务及采集清单；界面显示前 240 字符摘要和哈希，完整原文保留在私有运行证据中，不经公开状态接口返回。

`template_id` 只是**提示词模板来源 ID**，不是云 sandbox 模板。修改模板文本后哈希随内容变化，执行环境的云模板仍由管理员配置锁定。自定义录制与旧 Tape 回放分开：当前不开放任意自定义回放覆盖；修改提示词需新录制，不能把改过的任务套用到旧 Tape。

自定义结果采用 `verification_type: observation_only`。原生 `evaluation.status: not_enabled`、`verifier_status: not_needed` 表示未启用独立评分；后端对外显示 `quality_status: not_scored`、`score: null`。只有模型、Harness、停止撤权、清理及产物采集契约均满足，才显示 **“执行完成”**；这不等于文件内容正确或质量通过验收。任务自行生成并运行的测试属于自检，不是独立 benchmark 评分。

该模式的 `TaskTiming.VerifierDuration` 是**产物采集耗时**，不是评分或工具执行耗时。原生网络策略 `cloud-provider-and-private-controller` 仍保留用于追溯，不能据此认为评分出网隔离已验证；界面明确显示“未启用独立评分，评分网络隔离不适用”。停止与撤权检查仍须成功。

## 自定义任务回放

已结束的自定义录制任务可从运行列表或详情点击 **“回放本次任务”**，Tape 页面也提供回放原始任务的入口。打开窗口只进行离线核验：检查来源运行、提示词、原生配置、完整 Tape 及兼容性；不会创建 sandbox 或调用模型。核验失败时窗口显示具体原因，不提供可执行按钮。运行或清理尚未结束时不能提交下一次回放。

核验通过后，窗口展示原始运行 ID、提示词与 Tape 的 SHA-256、模型轮次、工具次数、Harness 镜像、sandbox 模板与资源。浏览器不能修改原始提示词、Tape 路径、资源或任意 profile。确认真实工具操作与云资源消耗后，点击 **“开始回放”**；结果保存在新的运行记录中，详情可跳回来源录制，原始证据保持不变。再次使用“启动自定义任务”仍表示新录制，会调用真实模型。

默认 **Workload（固定工具轨迹）+ Zero**：模型代理返回 Tape 中记录的响应，不保留录制时的模型等待；sandbox 和工具真实执行。可显式选择 **Recorded** 保留模型响应的原始节奏。针对运行时优化，应先用同一 Tape 和固定输入建立 zero 回放基线，再比较后续优化；不得将真实录制总耗时与 zero 回放相减并直接视为运行时优化收益。两种回放仍消耗云资源。

自定义 Jiuwen 任务提供两种明确的策略，切换策略会重新离线核验并重置运行确认：

- **固定工具轨迹（Workload，性能测试默认）**：仅允许对应工具消息的字符串 `content` 不同，例如命令实际 stdout 中的时间戳或文件修改时间。工具调用、参数、身份、顺序及其他完整请求字段仍须一致。新的工具结果照常进入 Harness 并归档，模型返回录制的后续响应，不会用旧工具输出替换真实执行结果。
- **严格一致（Strict，结果复现）**：完整请求必须一致，包括工具输出。已有 PPT Tape 包含 `ls -la` 等输出文件修改时间的命令，新一轮实际时间变化会导致 Strict 中止。这类文本差异本身不代表 sandbox 性能退化。

策略失败时保留证据，不自动切换策略、改写 Tape、伪造工具输出或调用真实模型。Workload 不保证内容质量，只提供固定工具轨迹下的重复执行测量；不同策略的结果应分别统计。离线核验通过表示数据和配置可提交，不等于新的 Harness 实例已经完成真实回放验收；实现支持与真实云验收分别记录。自定义回放仍采用 observation-only，保留产物采集、停止撤权和清理契约，不据此宣称内容质量合格。

提交采用 `request_id` 去重。提交响应不明时先检查运行历史；同一窗口重试沿用原请求标识、策略和节奏，避免生成重复运行。页面会在当前浏览器会话保存未确认请求标识，确认获得运行 ID 后清除；不自动重试或启动任何任务。后端提交时重新校验全部来源证据，离线预检结果不能绕过启动前检查。原生 `aries cloud` 没有 dry-run，不能用运行命令代替离线核验。

## 实时进展与性能报告

“运行记录 → 查看详情”把实时观测与最终验收分开展示。执行期间每 5 秒更新当前阶段、已运行时长、最近观测事件、模型已完成／已发起轮次和请求状态。未验收显示“尚未验收”，不以百分比猜测任务剩余时间。暂未观测到事件不等于任务卡死；日志缺失、分段读取未追上时明确标记不完整。最近事件可能来自遥测轮询，不代表工具已完成。实时信息不修改原生任务状态、验收结果或清理判定。

任务完成后点击 **“性能报告 · 工具耗时”**，可从慢调用开始排序，查看模型请求、工具 span、沙箱 Worker 服务和命令进程明细，并下载同一份 JSON。直接链接格式为 `/console/#report=<console运行ID>`，详情为 `/console/#run=<console运行ID>`。报告按需读取，普通页面轮询不会重复解析所有证据；终态报告使用最多 4 项、30 秒缓存。报告计算使用独立锁，不占用生命周期锁；不会启动模型、创建 sandbox 或回放任务。

三层工具计时的含义不同：

| 计时 | 说明 |
| --- | --- |
| 原生工具 span | Harness 观察的一次工具调用，可能包含通信、等待和封装开销 |
| 沙箱 Worker 服务 | 沙箱服务接收到调用直到写出结果，包含服务处理及序列化等 |
| 命令进程墙钟 | 沙箱内直接子进程从启动回调到退出回调；包含 CPU、I/O 与等待，不等于 CPU 时间 |

各层可能重叠或互相包含，不相加，也不直接相减作为网络耗时。跨时钟域不做差。关联采用已有运行／任务／会话／请求／工具调用身份，缺失、失败和未匹配记录保留；“—”不是零。覆盖表区分已观测、完整、可计时和精确匹配，未知分母不视作全量覆盖。文件摘要和测量口径随报告提供，当前报告是有界的只读证据视图，不替代原生验收或 `aries-perf` 的完整审计。

报告不读取 Tape、请求正文或原始工具输出，不返回提示词、模型推理、命令正文。单凭这些计时不能判定内核调度、文件系统、磁盘或网络的根因；后续性能实验仍需在 sandbox 内补 CPU、I/O、网络等观测，并保持相同任务、Tape、资源及依赖版本。

## 自定义产物的范围

建议在提示词中要求把产物写入当前工作目录的 `output/`，方便归档。原生采集也覆盖任务工作目录的其他合格文件，因此 Agent 在当前目录直接生成的 PPT 可以被捕获；不导出任务目录外文件。根 README、隐藏项、`__pycache__`、`node_modules`、虚拟环境等依赖缓存目录被排除。可采集范围内若出现软链接、硬链接或特殊文件，会拒绝采集并记录失败。

每次采集最多 **128 个文件，单文件 64 MiB，总计 128 MiB**。采集清单记录文件路径、大小与 SHA-256；后端校验任务提示词哈希、清单身份和真实文件摘要后登记下载，再用运行绑定签名保护下载登记。超限、缺少证据或校验失败不能冒充采集成功。

PPTX、PDF、图片、CSV、JSON、源码、SQLite 等允许类型可从运行详情下载，具体允许列表见 `server.py` 的 `CUSTOM_OUTPUT_SUFFIXES`。产物以原始二进制字节作为附件返回，不按日志解码或脱敏，以免损坏 PPTX 等文件；普通运行日志／系统证据仍走脱敏规则。下载范围有限，不代表整个 sandbox 文件系统备份，也不代表文件内容经过质量审核。

运行列表提供“下载产物”入口，运行详情顶部展示 PPT／PDF／Excel／Word 文件卡片及大小，点击后直接下载；性能报告底部也可跳转到本次运行的产物。文件名为 `final.*` 或位于 `output/` 的文件优先展示，但保留中间文件且不据此判定质量通过。代码与系统证据在详情下方另列。所有链接复用后端已登记的同源下载 URL，沿用原有签名、路径与文件摘要验证。

## Kubernetes 资源与数据

| 资源 | 用途 |
| --- | --- |
| `aries-console` Deployment / Service | 独立静态前端，普通 Pod，通过 8080 端口的 ClusterIP Service 提供页面；`/healthz` 用于 readiness |
| `aries-controller` Deployment 的 `executor` 容器 | Python 执行 API 与原生 aries 子进程；只监听本机 8088 |
| `aries-gateway` Deployment | HTTPS、登录认证与页面／API／模型回调分流；当前使用节点网络 |
| `aries-console-code-<sha12>` ConfigMap | 不可变的 `server.py`、`adapter_control.py`、`progress.py`、`performance_report.py` 版本 |
| `aries-console-ui-code-<sha12>` ConfigMap | 不可变的 `web_server.py` 静态服务版本 |
| `aries-console-web-<sha12>` ConfigMap | 不可变的 HTML、CSS、JavaScript 版本 |
| `aries-console-catalog-<sha12>` ConfigMap | 不可变的 `catalog.json` 版本 |
| `aries-gateway-caddy-<sha12>` ConfigMap | 不可变的 Gateway 路由配置；保护 `/console` 与 `/console/*`，保留模型回调路由 |
| `aries-console-auth` Secret | Gateway 使用的登录用户名与 bcrypt 密码哈希；前端不挂载 |
| `aries-console-adapter-control` Role / RoleBinding | 新增权限仅为指定 `aries-huawei-adapter` Deployment 的 `get`、`patch`，不授予读取 Secret 的权限 |

Role 绑定到现有 `aries-controller` ServiceAccount；该账号原有的 Harness Pod 管理权限仍用于原生执行链路。前端与 Gateway 不使用该账号的 Kubernetes 管理权限。

原 `aries-controller` Service 的入口选择器同步指向 `aries-gateway`，保留旧入口引用；`aries-gateway` 自身也有 Service。旧 `aries-caddy` ConfigMap 与版本化 ConfigMap 保留供回滚，不再把界面更新写入 Controller 的 Pod 模板。

执行端持久化使用现有 `aries-runs` PVC 的 `console-workspace` 子目录；前端没有运行数据卷：

```text
节点：/var/lib/aries-cce/runs/console-workspace
容器：/app/runs                  # PVC subPath: console-workspace
      .console/jobs/<运行ID>/    # 状态、日志、生成配置与私有恢复凭据
      <运行ID>/results/          # 原生 benchmark 结果
      imports/                  # 指定 smoke 的 run-result.json
      inputs/                   # 指定 smoke 的真实 Tape

节点：/var/lib/aries-cce/runs/console-runtime/<binarySHA>/aries
      # root 所有、0555；与 console-workspace 是不同子目录
```

仅新建子目录及其导入文件设置为 UID/GID `10001`；不修改旧运行目录的权限，不批量导入历史。executor 以 UID/GID `10001` 运行，根文件系统只读、禁用权限提升、丢弃全部 Linux capabilities；两个 Adapter 账本 PVC 均只读挂载，需保持该 UID 可读取。私有 Adapter 恢复凭据不属于下载接口白名单。

上述 UID 设置针对 `console-workspace`。原生二进制另在同一 PVC 的 `console-runtime/<binarySHA>/aries` 保存，保持 root 所有和 `0555` 权限。Controller 的 init container 只读挂载该目录，验证 SHA-256 后复制至 emptyDir 的 `/console/bin/aries`，executor 再只读使用该目录；不能让运行中的 executor 修改原生程序。保留这些既有路径与卷名，避免拆分界面时迁移运行证据。

登录明文凭据、`auth-secret.private.json`、`access.private.json` 和运行恢复凭据均不得提交到代码仓库，也不要随公共交接包分发。

## 安装与更新

准备条件：现有控制台、CCE Deployment、PVC、镜像、Registry Secret、模型与 Adapter 环境配置可用；目标节点已缓存安装脚本引用的镜像；具备集群管理员的 `kubectl` 上下文。该版本安装脚本迁移和更新已存在的控制台，不负责空集群引导。

1. 在节点上放置本目录代码与 `runtime-build.json` 构建来源记录。现有 Controller 的 init container 必须已固定同一个 `console-runtime/<binary_sha256>/aries`；文件保持 root 所有、`0555`，与来源记录中的 SHA-256 一致。复用现有 `aries-console-auth` Secret 的用户名与 bcrypt 密码哈希，不在本次拆分中重建或读取明文密码。
2. 执行 `python3 install.py` 进行首次拆分或全量更新。安装程序先持有现有 `.console/runner.lock`，阻止新任务进入，再核对 Runner 端口、云资源账本和持久化状态。已有任务或清理仍待确认时不能继续迁移。安装过程保留原资源备份，并执行服务端 dry-run 与 Caddy 配置解析。
3. 安装生成不可变 ConfigMap、`console-resources.json` 和安装记录，分别部署前端、执行端与 Gateway。现有执行数据子目录、原生程序身份、运行记录、Tape、Adapter 配置及 RoleBinding 保留；不因前端拆分导入或重写历史运行。首次拆分需要受控重建 Controller，把原 `console` 更名为 `executor` 并把 Caddy 移至 Gateway；公网入口可能短暂不可用。
4. 检查三个 Deployment rollout、前端 Service endpoints、执行 API readiness、HTTPS 身份验证及只读状态接口。核对原生模型回调路径保留。此过程不启动 benchmark。

以后只修改 HTML、CSS、JavaScript 或前端静态服务时，执行 **`python3 install.py --frontend-only`**。此模式仅更新前端 ConfigMap、`aries-console` Deployment 和 Service，不要求 benchmark 空闲，也不重启 Controller 或 Gateway；可以在任务运行期间发布兼容的页面改动。需要改变执行 API、配置目录或入口路由时使用全量更新，并等待执行端空闲。原生二进制升级须先在远端完成构建验证，把新程序安装为不可变 SHA 路径并更新 `runtime-build.json`，再在空闲窗口执行全量 `python3 install.py --upgrade-native-from <旧二进制SHA256>`。安装程序在运行准入锁内核对旧只读挂载及校验命令，并验证新文件 SHA 后切换固定版本；旧二进制保留用于回滚。该选项不能与 `--frontend-only` 合用，省略时继续要求运行时与来源记录一致。认证 Secret 沿用已有管理流程。

前后端仍须保持 API 兼容：独立发布页面不允许随意改变运行请求字段或结果语义。全量更新应为代码、目录和原生二进制固定同一经过验证的组合；不要原地更新旧 Pod 的目录后再切换二进制。Python 执行进程不会自动重载全部状态，Pod 的内容哈希注解由安装脚本管理。全量记录写入 `installation.json`，前端独立更新记录写入 `frontend-installation.json`；旧 ConfigMap 保留供回滚。

拆分不修改 Huawei Adapter 的评分网络隔离假设或恢复记录。原来的按运行显式确认、临时修改与确认恢复机制仍由执行端负责。

## 新增或修改配置

配置只由管理员修改 `catalog.json`；浏览器不提交任意原生 profile。

1. 为新配置设定稳定唯一的 `id`，填写展示字段和实际原生 `profile`，初始使用 `ready:false` 与明确的 `blocked_reason`。
2. 固定工作负载、Harness 镜像、云模板、资源、超时、执行次数和模型模式。回放必须固定真实 Tape 路径／标识，核对工作负载与 Harness 兼容性。
3. 分别检查云模板和依赖、评分支持、清理链路、预算以及隔离要求。使用准确的 `tags`／说明区分“可启动”和“已验收”。
4. 在空闲窗口全量发布新版本 ConfigMap 并更新执行端；`--frontend-only` 不发布 `catalog.json`。经授权运行验收后再更新验收说明；不能用短任务验收结果代替 PPT 或其他 Harness 的验收。

当前服务端对 ID、模式、关键路径和请求字段执行检查；新增功能如果超出现有 allowlist，需要同时审查后端，而非仅把 `ready` 改成 `true`。

添加提示词模板时，在 `catalog.json` 的 `prompt_templates` 列表增加 `{id,name,category,description,prompt,task_name,profile_id,expected_artifacts,focus}`；`profile_id` 必须指向自定义录制配置。`expected_artifacts` 是提示词预期，不是已生成证据。前端自动读取模板目录，填入后允许编辑；无需新增一个固定工作负载或为每段提示词改原生代码。

## 取消、故障与恢复

用户点击取消后，后端向本次运行的进程组发送 `SIGINT`，给原生生命周期机会停止任务并清理。取消请求不是“资源已删除”的证明；以最终清理检查和 Adapter 恢复结果为准。

每次需要评分隔离假设时，helper 先保存私有恢复记录，再对指定 Adapter 临时修改。恢复使用比较并交换（CAS）检查 Deployment 身份与配置；遇到并发修改时不会覆盖他人的改动。

`needs_attention` 表示清理、恢复或运行归属无法确认。此时阻止新任务，不自动重跑，也不盲目终止未知进程。管理员应：

1. 先保留该运行的状态、日志、原始结果及私有恢复记录。
2. 核对原生进程、临时 Jiuwen Pod、两端 Adapter 账本和云 sandbox 是否仍存在；确认清理完成。
3. 核对当前 Huawei Adapter 与恢复记录，处理配置冲突，完成准确恢复。
4. 把核验与修复结果留档后，受控修正对应持久化状态并重启服务。不要直接删除状态文件或把状态改为成功来绕过锁。

若原生进程在 `ResolveEnvironment` 阶段因 `cloud profile exceeds ARIES_SANDBOX_TIMEOUT_SECONDS` 退出，它尚未分配 run ID、调用模型或创建 Harness/sandbox，因此不会有原生清理结果。控制台仍保守地阻止新运行。管理员须核对原始日志、prepare/restore 记录、无新增且全部 absent 的账本、无残留进程/临时 Pod/8082 监听，以及真实输出路径为空；备份原状态后，将该次准确归类为“启动前配置失败、未分配资源”，保留退出码和输入，清理记为 `not_needed`。不能把任意缺失结果的运行自动认定为未分配，也不能标为成功；修正部署后由用户决定是否发起新运行。

执行服务退出会停止接受新运行并等待清理，应用等待上限为 360 秒，Controller Pod `terminationGracePeriodSeconds` 为 420 秒。超过应用等待仍未知时保留需处理状态；上述时间不保证云端资源一定清理成功。仅重启前端不触发执行服务退出；前端恢复后可以重新读取已有运行状态。

`console-resources.json` 是**现有环境的控制台恢复清单**，需要已有 PVC、镜像、Secret，以及指定 SHA 的原生二进制；它不是新集群的全量恢复包。另行备份 `runtime-build.json`、`console-runtime/<binarySHA>/aries`、运行数据、私有恢复记录和所需旧 ConfigMap。仅保存 YAML 无法恢复丢失的原生程序与数据。

恢复前先核对清单中的旧环境参数。回滚可参考 `backups/` 中的原资源内容，恢复其引用的代码／页面／目录版本及匹配二进制；应由管理员比对当前资源后操作，避免旧快照覆盖后续合法改动。旧 ConfigMap 默认保留，不在安装期间自动清理。

## 接口摘要

执行接口外部统一前缀 `/console/api`，Gateway 的 Caddy 去掉 `/console` 后代理到 Controller 本机的 `/api`。页面由 `aries-console` Service 单独提供。`/console` 与全部后代路径均受 Basic Auth 保护；既有 `/v1` 模型回调继续使用原生每次运行的认证，不套用控制台账号。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /state` | 环境、配置目录、`prompt_templates`、运行历史、Tape 与活动运行 ID |
| `GET /runs/:id` | 独立检查、任务计时、评分／观测状态、清理、产物清单，以及自定义任务名称／摘要／哈希 |
| `GET /runs/:id/report` | 已结束运行的性能报告；`?download=1` 下载同内容 JSON；运行中返回 409，无原生证据返回 404 |
| `GET /runs/:id/log?offset=0` | 增量日志，返回 `text`、`next_offset`、`complete` |
| `GET /runs/:id/artifacts/:artifact_id` | 已登记证据；系统文本证据脱敏，自定义产物按验证后的原始字节返回 |
| `POST /runs` | `profile_id`、`acknowledge_cost:true`、`assume_network_isolation:boolean`；仅自定义录制另接受 `prompt`、可选 `task_name`／`template_id` |
| `GET /runs/:id/replay?policy=workload` | 对自定义录制执行原生离线预检，返回 `{replay:{ready,blocked_reason,source_run_id,...}}` 与固定输入摘要；不运行任务 |
| `POST /runs/:id/replay` | 仅接受 `policy:workload或strict`、`timing:zero或recorded`、`acknowledge_cost:true`、`request_id`；重新核验并创建独立回放，不接受提示词／profile 覆盖 |
| `POST /runs/:id/cancel` | 请求体 `{}`；只有后端允许取消的运行可使用 |

写请求使用 JSON、同源 Origin 和 `X-Aries-Console: 1`。凭据不进入 URL；Caddy 向 Python 转发时移除 Authorization。产物 URL 由后端返回，前端不自行拼接文件路径。

## 验证范围

此前自定义任务版本的控制台与 Adapter helper **51 项模拟测试已在远端 Linux 通过**，覆盖运行互斥、状态恢复、输入边界、脱敏、取消、Adapter 准备／恢复与自定义任务相关契约。原生扩展的编译与测试情况见 `runtime-build.json`。工作负载拆分另核对资源边界、路由、前端独立更新与后端保持运行的证据，结果以本次发布记录为准；既有通过记录不代替本次验收。

模拟测试和路由检查不替代真实云环境验收。页面编辑、文档核对和部署检查不启动付费模型或真实云任务；既有 smoke、控制台实际启动、自定义产物验收分别记录。

静态页面使用 [Caddy basic_auth](https://caddyserver.com/docs/caddyfile/directives/basic_auth) 保护，控制台接口额外校验同源请求。
