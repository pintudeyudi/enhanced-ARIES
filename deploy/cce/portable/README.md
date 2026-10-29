# 给内部 AI：恢复 ARIES 回放到另一套 CCE / AgentSphere

这份交接的目标是 **CCE 控制端、Jiuwen Harness 保持 Linux amd64，只有被测 AgentSphere sandbox 换成 ARM64**。不需要把 Go 控制程序或 Jiuwen 镜像重编译成 ARM。内部的集群、身份、节点、DNS、TLS、AgentSphere API / Gateway / 模板均由内部管理员重新提供。

此目录提供一个可从空 namespace 恢复的 **CLI 核心环境**，不依赖旧 Controller / Console / EIP / 跳板机。`portable.py` 只生成文件或进行原生离线预检，**没有 apply、启动 benchmark、创建 sandbox 或上传结果的代码**。生成的 Deployment 默认 `replicas: 0`。内网运行结果留在内网 PVC，不配置任何外部 OTLP、遥测或结果上传。

这是实验环境，不是多租户服务。当前移植包不自动恢复 Console 历史数据库、Grafana、Prometheus 和 Jaeger。原 Console 安装器依赖已有 Controller，不能直接当作全新集群安装器使用；原历史任务的 profile 含旧环境配置，不能把旧 job 复制过去就点击跨环境回放。本流程先用明确改绑的 CLI profile 验收，之后才在内网另行接入 Console。原始工具 spans 和 run 证据仍由 native ARIES 写入本地 results。

## 1. 首先阅读并遵守

1. **Tape 原字节不变。** 不修改提示词、已记录模型响应、工具命令、参数、调用顺序或 ID。按交付清单验证 SHA256，不要根据本文件示例重新生成 Tape。
2. **原生身份保持。** 原 Jiuwen image digest、源码 revision、dependency lock 不改变；不要去掉原生版本检查。导入镜像包括完整用户态依赖，不在内网从 SWR / PyPI / npm 重新下载。
3. **环境变化显式留证。** `prepare` 复制原 profile 后只改新 namespace、节点、模板、服务地址、输入/输出路径和明确的回放设置；每项 before / after 写进 `provenance.json`。新 ARM 模板不是原 amd64 模板，不能回填修改历史基线。
4. **所有凭据重新提供。** 不从外部迁入 kubeconfig、旧 AK/SK/API key、私钥、Adapter token、Console 密码或旧 TLS key。敏感配置不进 GitHub，内部生成后不外传。
5. **Adapter 账本从零创建。** 新 namespace / 新 PVC，拒绝在缺少本环境 ownership marker 的情况下接管已有 `agentsphere.state.json`。不要导入旧 ledger，也不要删除新 ledger 来绕过未确认清理。
6. **预检通过不代表全链路通过。** 离线预检不创建 sandbox，无法证明内网路由、ARM 模板、真实工具或清理正常。第一次真实短回放必须等内部操作者明确要求。

## 2. 交付包和代码

从私有 OBS 下载交付包，在内部 Linux amd64 跳板机解包；从交付记录中的 GitHub 分支/固定 commit 取代码。以交付清单的真实对象名和 commit 为准，不猜分支。

约定文件结构：

```text
bundle/
  inputs/
    tape.json                  # 原 PPT Tape，可能包含提示词和工具结果；私有 OBS
    source-profile.json        # 原运行的解析 profile；含 exact prompt，无密钥
    versions.json              # 原样复制版本目录
    smoke/                     # 若交付清单包含：真实短任务，先验收链路
      tape.json
      source-profile.json
      versions.json
  bin/linux-amd64/aries        # 已验证的最新版 native CLI，不是旧 Runner 镜像里的 CLI
  images/aries-cce-images.oci.tar
  ...                         # SHA256 清单、镜像身份、ARM依赖资产等见交付总清单
```

`source-profile.json` 可以是 `model.mode=record`；生成器会明确转换为 replay。短任务支持 `merge-ranges-portable-v1`，其 Jiuwen 原生策略只能 Strict。PPT 是 `custom-prompt-v1`，允许显式 Strict 或 Workload。

在指定远端 Linux 上执行本目录测试：

```sh
python3 -m unittest discover -s deploy/cce/portable -p 'test_*.py' -v
```

本机工作站只用于源码编辑和审查。源码重新构建也是在内部 Linux amd64 跳板机完成；如果无需改代码，使用归档 CLI 和镜像即可，不触发依赖下载。原 Runner Dockerfile 的 kubectl 是 amd64，这与本次 CCE 架构相符。若以后迁移 CCE 本身到 ARM，应重新做全部多架构镜像和工具链审计，本流程不声明支持。

## 3. 让内部管理员给你的信息

先在内部跳板机建立权限0700的私有工作目录（示例 `/private`）。复制 `environment.example.json` 为内部私有 `environment.json`，字段schema见 `environment.schema.json`。所有字段都必填，`portable.py` 拒绝未知字段及未替换占位符；此文件不是 shell 脚本，不使用 `source`。

| 字段 / 依赖 | 必须确认的内容 |
| --- | --- |
| kubeconfig / kubectl context | 内部新 CCE；只保留在内部操作者机器，Pod 使用独立 SA |
| `namespace` | 新、独占 namespace；不能用 `default`、`kube-system` 或外部旧 `aries-cce` |
| `node` | 内部 **amd64** 节点真实 `kubernetes.io/hostname` label，不能猜 IP 就是节点名 |
| `storage_class` | 支持 RWO PVC、节点可用的 StorageClass；推荐保留数据的 reclaim policy |
| `runs_size` / `ledger_size` | 输入、输出、证据和 ledger 的独立 PVC 容量；默认 20Gi / 1Gi |
| `images` | 归档中 runner、Huawei adapter、Caddy 的准确 digest 引用；先核对本地 CRI 可识别 |
| 原 native Jiuwen image | 从 source profile 原样读取，必须在选定节点导入同一 digest；不能用近似 tag 代替 |
| `model_origin` | 内部可信 HTTPS origin；Harness、sandbox 必须能访问，无路径、账号、query |
| `tls_secret` | 新证书 Secret，证书 SAN 包含 model origin hostname，完整证书链受客户端信任 |
| `adapter_secret` | 下文四个字段的新内部 Secret，包含本环境新 Adapter token；API/Gateway必须满足当前Adapter的HTTPS:443接口约定 |
| `sandbox_template` | 内部 ARM 模板 **template:build**，Gateway 与它一致，实际 CPU / 内存 / 磁盘规格记录到新基线 |
| `sandbox_architecture` | 本次固定 `arm64`；只是要求，不是已经验证了真正的 CPU 架构 |
| `expected_sha256` | 使用交付清单中的 Tape、原 profile、versions、CLI 四个 SHA256；不是只对下载后文件自算再信任 |
| `replay_policy` / `timing` | PPT建议显式 workload + zero；短任务必须 strict；不得自动切换策略 |
| `assume_network_isolation` | 默认 false；内部确认禁止 verifier 出网能力或明确接受假设后才能设 true；true 不等于隔离验证通过 |

StorageClass reclaim policy 由内部集群决定，本脚本不创建 PV 或修改 StorageClass。不要删除 namespace / PVC 来重置实验；这可能丢失结果和清理账本。

## 4. 必须先检查网络和 ARM 真实依赖

```text
内部操作者 ─ kubectl ─ CCE API
                         │
   普通 Pod: replay-controller
     runner ─ 127.0.0.1:8788 ─ Huawei Adapter ─ 内部 AgentSphere API/Gateway ─ ARM sandbox
       │
       ├─ Kubernetes API ─ 新 Jiuwen amd64 Harness Pod
       ├─ Controller PodIP:动态端口 Bridge ◀─ Harness 的真实工具请求
       └─ 127.0.0.1:8082 模型回放 mux ◀─ 同 Pod Caddy:8443
                                             ▲
                        Service:443 / 内部 TLS 路由 / model_origin
                                             ▲
                                   Harness / sandbox 客户端
```

所有生成的 Pod 都不用 hostNetwork / hostPort / Docker socket / privileged。Controller 的 `ARIES_ECS_PRIVATE_IP` 历史变量名通过 Downward API 获取 **`status.podIP`**，不是宿主 IP；它用于动态 Bridge。新 CCE 的 Pod CIDR 必须是 native ARIES 接受的私网 IP，且 Harness 到 Controller PodIP 的动态 TCP 端口可达；不要仅开放 443 就以为工具 Bridge 可达。

`model_origin` 是内部入口，外部 sandbox 已被换成内部 sandbox 后通常不需要公网 EIP。生成的 `replay-model` Service 只有 ClusterIP；内部管理员自行提供能够到达它的 DNS/LB/入口。若使用 Ingress，它必须保留 HTTPS 或正确重加密到后端 8443，支持 SSE 长连接、完整 bearer header、大请求体且禁止自动重试模型 POST。部署不会自动购买或建立公网资源。

Caddy 使用新 TLS Secret，不申请 ACME，不关闭证书校验。内部 CA 若未受 native Harness / SDK / sandbox 信任，需要内部受控信任配置；**不要把 `verify=false`、curl `-k` 或改 native image/source 当作验收通过**。当前 renderer 未自动给 native Harness 注入私有 CA；优先使用这些归档客户端现有信任链覆盖的证书，否则这是待内部适配与验证的前置项。

内部只允许 OBS/GitHub 下载，**不会自动满足原 PPT 的真实工具依赖**。Workload 只允许工具输出文字变化，不会改写 `pip install` 或网络搜索命令，不会伪造结果。交付的 Tape 若包含 web、pip、npm、外部图像/字体/网页访问：

- 在 ARM 模板中预装对应 ARM64 Python wheels、node/二进制、PPT 工具、字体和输入资产；x86 `.so`、浏览器、renderer、Python虚拟环境不能复制成 ARM 能用。
- 工具明确联网的命令仍会实际执行。内网无法提供相同服务时可能超时/失败；预装依赖不保证被显式执行的安装或更新命令跳过联网。
- DNS / 内部 mirror 可解决下载来源时，必须单独记录镜像来源与内容 SHA，不隐式改 Tape 中的命令。无法满足时先做短任务验收，PPT标记阻塞；在内网重新录制一个离线任务时保留为**新工作负载/新 Tape**，不要冒充同一轨迹。
- 用内部管理工具在测试前核对 sandbox 的 `uname -m`、`lscpu`、`/proc/meminfo`、内核/文件系统/挂载参数、包版本、镜像/build、cgroup配额和CPU亲和性。不要在正式 Tape 中插入临时探针更改调用序列。内核、存储、网络调优和架构变化应分组实验。

旧 PPT 源模板的精确 vCPU / 内存若原证据未记录，不补造数字；新 ARM 模板的真实规格必须记录。比较时更改架构与更改内核等变量应分开，否则只能叫综合环境差异，不能归因给某一个优化。

## 5. 准备镜像、生成文件、只做离线预检

在**选定内部节点**将归档镜像导入其 CCE 使用的 containerd namespace；先检查节点 runtime/socket，不盲目选另一套 containerd：

```sh
ctr -n k8s.io images import --platform linux/amd64 /path/to/bundle/images/aries-cce-images.oci.tar
crictl images
crictl inspecti '准确的归档镜像@sha256:准确摘要'
```

配置中的runner/Huawei adapter/Caddy引用取 `bundle/images/images.lock.json` 的 `runner`、`huawei_adapter`、`caddy` 三个键，Jiuwen核对 `bundle/images/agent-images.lock.json` 与source profile。对 runner、Huawei adapter、Caddy 和 native Jiuwen 全部检查。必须核对 actual repoDigest / config architecture / 本地存在性，`ctr images ls` 有标签不等于 kubelet 的 CRI 能识别 digest。常驻服务使用 `imagePullPolicy: Never`，没有公网拉取后备。动态 native Harness 的 Kubernetes provider 使用原镜像引用、Kubernetes 默认 IfNotPresent；**开始前必须确认 CRI 通过原 digest 可找到它**，否则它会尝试访问被封锁 registry。不要把 native profile digest 改成未验证 tag 来掩盖缓存问题。

```sh
python3 deploy/cce/portable/portable.py prepare \
  --config /private/environment.json \
  --bundle /path/to/bundle \
  --output /private/prepared-ppt-v1
python3 deploy/cce/portable/portable.py preflight \
  --prepared /private/prepared-ppt-v1
```

`prepare` 只验证转移哈希、保留 prompt、写新文件；`preflight` 才调用归档二进制 `aries cloud --validate-replay` 校验完整 Tape、prompt identity、模型、native版本、历史方言、turn预算和prompt-context。它传入干净环境，不读取上游模型 key、不构造 Runner、不创建云资源。原始 Tape 的文件SHA和内部payload校验和是不同概念，都要保留。

短任务使用独立配置：把 `expected_sha256` 的前三项替换为 `inputs/smoke` 对应值，策略设 `strict`，保持 `timing=zero`。SHA来自 `bundle/FILES-SHA256.json` 的 `files[相对路径].sha256`（不是外层tar摘要），具体提取命令见 [迁移入口手册](../migration/README.md)。CLI也使用本次归档的SHA，占位符不能沿用旧版本值。

**真实短任务的独立评分有一个明确前置项：** 当前Huawei Adapter的 `validate_network(internet=False)` 在 `assume_network_isolation=false` 时直接返回 `network_isolation_unsupported`，它尚未实现可验证的verifier禁网接口。即使内部平台声称支持隔离，当前Adapter也不会自动识别。内部操作者可显式接受未验证隔离假设后设置true；或者先开发真正的内部隔离适配。离线preflight不检查此能力，通过不能当成后续评分能跑通。不要擅自把默认false改true来消除错误。

```text
smoke expected_sha256:
  tape           <- files["inputs/smoke/tape.json"].sha256
  source_profile <- files["inputs/smoke/source-profile.json"].sha256
  versions       <- files["inputs/smoke/versions.json"].sha256
  aries          <- files["bin/linux-amd64/aries"].sha256
PPT前三项使用 inputs/ 路径；aries仍为同一交付binary。
```

生成/离线预检命令：

```sh
python3 deploy/cce/portable/portable.py prepare \
  --config /private/environment-smoke.json \
  --bundle /path/to/bundle --inputs-dir inputs/smoke \
  --output /private/prepared-smoke-v1
python3 deploy/cce/portable/portable.py preflight \
  --prepared /private/prepared-smoke-v1
```

短任务与 PPT 是两套prepared revision。建议分别使用 `aries-internal-arm-smoke` 与 `aries-internal-arm-ppt` 两个新namespace；各自使用新Secret/PVC，origin须路由到对应Service。下文示例选择 **smoke**。smoke确认完成清理后可暂停其Controller保留PVC，再启动PPT新namespace；不要让同一个origin随机路由两个Controller。不要把其中一份不可变ConfigMap覆盖成另一份，本初始安装脚本不自动执行升级或复用现有namespace。

## 6. 人工部署全新核心环境（仍不启动 benchmark）

先阅读生成 `resources.json` 和 `provenance.json`。确认 `kubectl config current-context` 是内部新集群，目标 namespace 尚不存在。若已存在，停止并查明所有者；不要使用本流程覆盖已有运行环境。

```sh
NS=aries-internal-arm-smoke
PREPARED=/private/prepared-smoke-v1
kubectl config current-context
kubectl get node INTERNAL_NODE -o jsonpath='{.metadata.labels.kubernetes\.io/arch}'
kubectl get storageclass INTERNAL_STORAGECLASS
kubectl get namespace "$NS"       # 应为 NotFound；其他认证/网络错误不能当成不存在
kubectl create namespace "$NS"
```

本地填写 `credentials.env.example` 为 `/private/credentials.env`，权限0600，不在聊天打印内容。模板引用是新内部模板，SDK的 API / Gateway / API key 均由内部提供。生成独立随机 Adapter token，至少32字符。本包**不需要付费模型 key**。

当前归档Huawei Adapter仅接受API/Gateway的 **HTTPS origin且端口443（或省略端口）**，不能带路径前缀；它使用 `X-API-Key` 和固定AgentSphere SDK的sandbox/traffic token协议（包括 `/sandboxes` 创建/查询与Gateway envd转发）。若内部服务只有HTTP、8443、AK/SK签名、IAM/OAuth或不同API路径，单纯换环境变量不能工作：需内部提供兼容HTTPS:443入口或明确开发新适配并验收，不得把任意认证字符串填进API key字段试错。内部CA还须通过下文已有客户端信任边界验证。

```sh
chmod 600 /private/credentials.env
kubectl -n "$NS" create secret generic replay-agentsphere-settings \
  --from-env-file=/private/credentials.env
kubectl -n "$NS" create secret tls replay-model-tls \
  --cert=/private/fullchain.pem --key=/private/tls.key
kubectl apply --dry-run=server -f "$PREPARED/resources.json"
kubectl apply -f "$PREPARED/resources.json"
```

Deployment 仍为0副本；先用只挂载新 runs PVC 的临时导入 Pod 拷贝文件。它无SA token，不接触 ledger，不创建sandbox。PVC是WaitForFirstConsumer时由该Pod触发绑定。

```sh
kubectl apply -f "$PREPARED/import-pod.json"
kubectl -n "$NS" wait --for=condition=Ready pod/replay-import --timeout=180s
kubectl -n "$NS" exec replay-import -- mkdir -p /app/runs/import
kubectl -n "$NS" cp "$PREPARED/import/." replay-import:/app/runs/import -c import
kubectl -n "$NS" exec replay-import -- sha256sum /app/runs/import/aries /app/runs/import/tape.json
kubectl -n "$NS" delete pod replay-import --wait=true
kubectl -n "$NS" scale deployment replay-controller --replicas=1
kubectl -n "$NS" rollout status deployment/replay-controller --timeout=180s
```

init container再次校验原Tape/CLI SHA、profile/versions与不可变ConfigMap逐字节一致，复制最新版 `/runtime/aries` 到只读运行挂载，建立新 ledger 的 namespace ownership marker。镜像中旧 `/app/bin/aries` **不是本次应使用的执行程序**。

CLI只接收Adapter token；真实AgentSphere key只注入Adapter容器。TLS key只挂Caddy。投影SA只挂runner，动态Harness不获该身份。Pod Ready只证明本地Adapter健康和TLS监听，不证明Sandbox链路。

```sh
kubectl -n "$NS" exec deployment/replay-controller -c runner -- \
  /runtime/aries cloud --validate-replay /app/runs/import/replay-profile.json
kubectl -n "$NS" get pods,pvc,service
```

内部入口TLS握手/路由可对根路径检查，预期404；模型session服务器只有实际启动run时才监听8082，空闲时 `/v1/models` 出现502不能据此判定native replay失败。不使用任意公网探测器或外部模型API测试。

## 7. 等内部操作者下令后，运行一次短回放

以下命令**真实创建云sandbox并执行工具**，只供内部操作者明确要求时执行。一次只允许一个native cloud run，当前controller固定模型端口8082；普通Pod网络解决Harness固定端口冲突，并不自动让一个Runner多命令并发。先确认上次run与ledger无未确认资源。

```sh
# mkdir是跨会话的排他占位；存在时不要删除后重试，应先查是否有未结束任务。
kubectl -n "$NS" exec deployment/replay-controller -c runner -- mkdir /app/runs/manual-run-owner
kubectl -n "$NS" exec deployment/replay-controller -c runner -- \
  /runtime/aries cloud /app/runs/import/replay-profile.json
```

不注入任何模型key；响应来自完整原Tape。录制时模型ID是匹配字段，名称出现不代表调用真实模型。工具命令仍真实执行，ARM sandbox资源仍有成本。Strict匹配所有请求，工具输出时间戳/架构差异可能导致拒绝；PPT Workload仅允许工具消息字符串内容不同，保持模型/提示词/命令/参数/ID/顺序严格一致。失败时不自动回退、不补调模型。

执行返回后查 `/app/runs/results/<native-run-id>/` 的run-result、model-session、原始工具/worker/process记录、产物与错误；具体文件以实际运行结果为准。必须检查：

- Harness是否实际创建并执行，native stop与bridge revoke是否确认；
- 模型是否消费完整Tape，有无mismatch，策略和timing标签正确；
- 独立评分/结构验证是否适用且成功；custom-prompt是 observation-only，不应伪造任务质量分数；
- 创建过的任务/评分sandbox是否均确认删除；动态Harness Pod是否确认消失；
- Huawei隔离是验证通过还是显式假设；有假设的结果不能计为已验证隔离Goodput；
- tool span与worker/process/资源样本是否覆盖、哪些缺失；缺失不当成0。

只有这些状态清楚并完成清理，才删除 **空的** `manual-run-owner` 目录允许下一次run：

```sh
kubectl -n "$NS" exec deployment/replay-controller -c runner -- rmdir /app/runs/manual-run-owner
```

失败/SSH断线时占位保留。不要 `kill -9` / scale0 / 删除Pod 来当作sandbox清理。先查原生进程、run artifacts和Adapter ledger，处理取消/删除并确认absence；必要时内部管理员通过实际拥有的资源ID核对。不要为了让下一次跑而清空ledger。

## 8. 从短回放到 ARM 性能实验

先完成真实短任务，再解决PPT全部外部依赖和内网服务可达性，然后用原PPT Tape做一次验收。确认工具真正完成任务与产物可读，最后才批量重复。预装模板后第一次冷启动、文件页缓存、依赖缓存、warm run要分别标记；明确是否包括sandbox创建和cleanup。

主要比较 sandbox 内 tool / worker / process 实际运行时长；分开报告模型录制延时（Zero已移除）、Harness CPU/GC、Bridge网络和sandbox创建销毁。仅有工具跨度无法直接归因给内核调度、page cache或文件系统，应在ARM模板/底座另采只读系统指标，并对采样开销单独基线。工作负载结果变化时（例如原pip超时变成功）要解释工具耗时和语义差异，不把失败快当性能提高。

本CLI核心没有接入Prometheus，因此Harness资源采样可能显示不支持/缺失，不可当零开销。需要Jaeger/Grafana时在内部部署归档镜像并显式使用内部endpoint，再核对trace数量和原始证据；不能复用外部观测endpoint或自动往外发数据。原始本地results是事实来源，报告导出及备份均留在内网。初期验收与正式性能实验应分开保存。

建议每次实验在内网记录：代码commit+binarySHA、源Tape文件SHA及payload checksum、prompt hash、native镜像digest、ARM模板/build/OS/kernel/文件系统、CPU内存配额、网络拓扑、policy/timing、每项参数变化、冷/热状态、runID、清理状态。源数据与迁移provenance一起保存；先收集多次基线分布，再一次只改一个因素。

## 9. 本目录的验证边界

单测验证：环境字段和秘密拒绝、exact prompt/native镜像保持、显式policy、不修改输入、SHA失败即停、只写新revision、无hostNetwork/自动run、凭据/SA挂载隔离、fresh ledger guard和独立smoke输入。它们不证明某个内部StorageClass或AgentSphere平台运行正常。

内部尚未提供的认证、TLS、路由、ARM模板和依赖不能在外部替你完成验收。离线preflight成功后，把未满足项明确列成待办；不要通过禁用校验或改原Tape获得“通过”。

## 10. 不依赖 Console，在内部查看详细报告

本目录新增 `local_report.py`，复用当前控制台相同的只读证据解析器（`../console/performance_report.py`），直接生成**无外部脚本/字体、无网络请求的静态 HTML 和 JSON**。不需要部署原Console、不需要恢复历史job、不需要OBS上传结果，也不依赖pip/npm。它显示工具调用的Harness span、关联Worker时长、关联直接子进程时长、失败退出码、阶段、模型回放时长、清理和覆盖率；缺失项显示“未知 / 未采集”。

先从 Controller 的 PVC 读取实际 native run ID，在**内部跳板机**保存一份完整run目录（是内网内的复制，不是从内网向外传输）：

```sh
umask 077
mkdir -p /private/results /private/reports
kubectl -n "$NS" exec deployment/replay-controller -c runner -- ls /app/runs/results
NATIVE_RUN_ID=填刚完成的真实native-run-id
kubectl -n "$NS" cp \
  "replay-controller具体Pod名称:/app/runs/results/$NATIVE_RUN_ID" \
  "/private/results/$NATIVE_RUN_ID" -c runner
python3 deploy/cce/portable/local_report.py \
  --run-dir "/private/results/$NATIVE_RUN_ID" \
  --output "/private/reports/$NATIVE_RUN_ID"
```

`kubectl cp` 的远端参数使用实际Pod名称，不能用 Deployment 名字代替。用 `kubectl -n "$NS" get pods -l app=replay-controller` 获取。

在内部桌面浏览器直接打开 `index.html`。也可以只在内部跳板机loopback监听：

```sh
python3 -m http.server 18080 --bind 127.0.0.1 --directory /private/reports
```

从**内部管理终端**建立到**内部跳板机**的SSH隧道后打开 `http://127.0.0.1:18080/<native-run-id>/`；禁止把它反向隧道到外部，也不将原run/Tape/报告上传公网。本报告是允许字段的性能视图，不会展示提示词、模型推理、命令正文或原始工具输出；分析这些内容时在内部查看对应原始文件。

若交付包还包含独立 `aries-perf`，可在内部额外生成validated snapshot/Chrome trace（精确二进制路径以交付清单为准）：

```sh
/path/to/aries-perf --snapshot "/private/results/$NATIVE_RUN_ID" > /private/reports/snapshot.json
/path/to/aries-perf --trace --from-snapshot /private/reports/snapshot.json > /private/reports/trace.json
```

不使用 `--otlp-send` / `--metrics-send`，除非内部已部署并明确指定内网观测端点。多时钟trace不能用一个时间轴强行相减。本地HTML不是性能验收分析的替代品；记录JSON警告和覆盖率，不把“页面可打开”当“证据完整”。

### 执行会话、互斥和取消的边界

上文使用原子 `mkdir manual-run-owner`，**不依赖Runner镜像是否安装flock**。它是人工执行入口的串行占位，不会从操作系统层面阻止管理员绕过入口直接启动第二个CLI；所有内部AI和操作者必须共享这一入口。不要运行第二条 `aries cloud` 来探测当前是否忙碌。

把 `kubectl exec` 放在内部跳板机持久终端中执行，保留完整日志。关闭SSH、按Ctrl+C或kill本地kubectl进程，不保证远端native进程收到TERM，也不证明sandbox清理完成；发生断线后保留占位，先在新内部会话检查原Runner进程和run目录。若要取消，先确认属于这次run的**准确native PID**与命令行，再向该进程发送SIGTERM，等待原生stop/revoke/cleanup结束；不要用匹配所有aries进程的pkill或删除Controller Pod代替取消。原生进程已退出但ledger仍有未确认资源时，继续按run的资源身份完成核对，不能清空ledger。无条件超时kill、自动删锁重试都不属于本流程。
