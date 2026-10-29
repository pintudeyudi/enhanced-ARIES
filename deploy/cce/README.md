# ARIES 原生 CCE 控制端与观测部署

本目录把 ARIES 控制进程、模型录制/回放入口、云平台 Adapter 和观测后端放入
`aries-cce` namespace。**外置 Agent 是原生 Kubernetes Pod；任务 Sandbox 仍在
E2B 或 Huawei AgentSphere。** Controller、两个 Adapter 和动态 Agent 显式使用
`hostNetwork`，复用节点 EIP 出口；Prometheus、Jaeger、Grafana 保持普通 Pod 网络。
没有 DinD、Docker socket 或 privileged 工作负载，也不新购 NAT、EIP、ELB。

本文记录当前部署边界与操作方法；正式云任务的验收结果须另附对应 run、独立评分、
模型会话与清理证据。Deployment Ready、Pod smoke 或单测通过不能替代完整 benchmark。

## 组成与调用路径

```text
操作员 kubectl exec
        │
        ▼
aries-controller Pod
  runner: aries cloud PROFILE
    ├─ model session mux / Strict Tape ── 127.0.0.1:8082
    ├─ Kubernetes API ── 动态 OpenClaw / Jiuwen Agent Pod
    ├─ 节点私网IP:动态端口 Bridge ◀── Agent Pod 的真实工具请求
    └─ localhost:8787/8788 Adapter ── 云平台 SDK ── 云 Sandbox
  caddy: hostPort 80/443 ── localhost:8082
        ▲
        └─ Agent / 云 Sandbox 访问可信 HTTPS 模型入口

runs PVC ── aries-perf ── Jaeger OTLP / Prometheus OTLP
CCE kubelet cAdvisor ── Prometheus ── Grafana
```

| Deployment | 工作与访问入口 |
| --- | --- |
| `aries-controller` | Runner 与 Caddy 同 Pod；空闲时 Runner 执行 sleep，由操作员显式提交 cloud 命令 |
| `aries-e2b-adapter` | 独立 E2B SDK、token、所有权账本；宿主 loopback 8787 |
| `aries-huawei-adapter` | 独立 Huawei SDK、token、所有权账本；宿主 loopback 8788 |
| `aries-prometheus` | cAdvisor 采样与历史 OTLP 指标接收；ClusterIP 9090 |
| `aries-jaeger` | 单进程 Badger 持久存储、OTLP HTTP 4318、gRPC 4317、原生查询 UI 16686 |
| `aries-grafana` | Prometheus Pod 资源图表；ClusterIP 3000 |

Controller 的模型监听保留 `127.0.0.1:8082`，因此 Caddy 与 Runner 必须同 Pod。
`ARIES_ECS_PRIVATE_IP` 这个历史环境变量名在这里取 Downward API 的 Controller PodIP，
供 Agent 访问 Controller Bridge。hostNetwork 下它等于节点私网地址 `192.168.0.119`。
Adapter 显式监听127.0.0.1，Runner也通过localhost访问，不公开Adapter API。

Agent 控制地址由现有 Kubernetes provider 解析。Controller 在集群内时直接访问
Agent PodIP；不需要公开 Agent Gateway，也不需要节点 Docker API。

## 当前验收状态（2026-10-27）

主线已完成以下基础设施检查：

- 六个 Deployment 在初始普通 Pod 网络阶段均曾达到 Ready：Controller、两个 Adapter、
  Prometheus、Jaeger、Grafana；宿主网络切换后需要重新检查，主线补充最终结果。
- 真实原生 Pod smoke 已验证 OpenClaw `2026.7.1`、UID 1000、私有归档 staging、
  start gate、与 Controller 的双向网络，以及最终 Stop 删除并确认 Pod 不存在。
- Jiuwen image7 的真实 Pod smoke 已验证 root bootstrap 与 `setpriv` 降权运行路径。
- Agent Pod 未挂载 ServiceAccount token；Controller 使用独立 namespaced 身份。
- 本轮四个相关 Go package 的单测与 race 检查通过。

**完整云 benchmark 尚未验收。** 当前没有因本轮部署创建新云 Sandbox 或调用真实模型。
上述 Pod smoke 不执行完整 Agent 解题，不证明 Strict Tape、独立 Verifier 或云 Sandbox
端到端链路已经通过。

### 公网出口诊断与显式 hostNetwork 变更

CCE 使用云原生 ENI 网络。节点有 EIP `119.13.108.208`，但 Pod 的出口不等于节点出口。
现场三个公网地址的 Pod 请求均超时，节点相同方向请求返回 200；云 API 的 NAT、SNAT、
ELB 只读查询当时为空。该结果表明当前 Pod 公网通路未通，尚不能确定唯一底层根因。

用户随后明确选择 Controller、Adapters 与 Agents 使用hostNetwork，复用现有节点EIP，
不新增收费网络资源。这是对原普通Pod放置的显式变更，不是修复ENI公网出口；普通Pod问题
作为历史诊断保留。使用`dnsPolicy: ClusterFirstWithHostNet`保留集群Service DNS。

切换后仍需从实际Controller/Adapter/Agent容器逐一验证公网，不以节点curl成功替代验收。
Adapter需要访问云API，record还需要上游模型；Agent或云Sandbox必须访问模型HTTPS入口。
在这些通路通过前，不启动正式record/replay。

**hostNetwork不提供Pod网络隔离。** Agent可以访问节点网络，不能再以CNI/NetworkPolicy
宣称Agent网络隔离；它仍没有hostPID、hostIPC、hostPath、Docker socket、privileged或SA token。
Harness Stop、Bridge revoke、云Sandbox verifier隔离要求和确认删除契约继续保留。

OpenClaw的18789与Jiuwen的18866是固定Gateway端口，且模型代理固定8082。
同一节点严格全局单任务运行，profile的concurrency必须为1；不同Controller、不同profile也不能
并行占用这些固定端口。需要扩容时先设计端口与节点放置，不能直接扩Deployment副本。

## 文件与镜像

- `Runner.Dockerfile`：Go 构建四个 ARIES 二进制，运行镜像加入固定 Linux kubectl；
  不包含 kubeconfig、平台 key 或模型 key。
- `Runner.Dockerfile.dockerignore`：限制构建上下文，排除私有配置与运行数据。
- `render.py`：使用标准 Python 库生成 Kubernetes JSON List；本身不访问集群或云 API。
- `images.lock.json`：记录基础设施镜像来源与 digest。
- `prepare-cache.py`：在目标Linux节点对已导入tag、lock和CRI识别结果做只读核对。
- `profiles/`：八份原生 Agent CCE profile，涵盖 OpenClaw/Jiuwen、两个云 provider、record/replay。
- `smoke/`：基础设施检查入口，结果不能计为 benchmark 成功样本。

**镜像锁与现场Pod引用需要分别核对。** 部分导入镜像的canonical digest引用未被现场CCE CRI
正确识别。renderer默认保留普通registry digest方式；现场单节点离线模式使用`--offline-images`，
基础设施镜像改用已核对digest的缓存tag、`imagePullPolicy: Never`与Pod template中的
`aries.dev/locked-images`摘要标记；lock本身仍保留digest。Agent profile仍使用已发布digest。
不要据lock存在而声称所有现场manifest都使用不可变引用。离线tag方式依赖指定节点的缓存、
`crictl inspecti`及独立摘要检查，节点替换后必须重新准备与验证；摘要annotation不是Kubelet强制校验机制。

私有 Jiuwen Agent 镜像使用 `aries-native-registry` Secret；凭据只保留在远端私有配置和
Kubernetes Secret，不进入 Git、本地工作站、profile、日志或报告。

构建、格式化、测试、镜像准备和实验在指定远端 Linux 环境执行；工作站用于编辑、
SSH 与传送源码，不在本地运行项目构建或实验。

## 存储与权限

当前固定节点 `192.168.0.119`，4 CPU、约 6 GiB 可分配内存。Local PV 绑定该节点，
不是多节点高可用部署。七组 PV/PVC 标称合计 **22 GiB**，`Retain`，使用节点已有目录：

| 子目录（根目录 `/var/lib/aries-cce`） | 标称容量 | 用途 |
| --- | ---: | --- |
| `runs` | 8 GiB | Tape、原始观察、结果、性能快照与导出 |
| `caddy` | 1 GiB | ACME 账户与证书 |
| `e2b` | 1 GiB | 新 CCE 控制端的 E2B 所有权账本 |
| `agentsphere` | 1 GiB | 新 CCE 控制端的 Huawei 所有权账本 |
| `prometheus` | 6 GiB | TSDB |
| `jaeger` | 4 GiB | Badger |
| `grafana` | 1 GiB | Grafana 数据 |

Local PV 容量声明不是文件系统硬配额；这些目录通常共享节点底层磁盘，需要监控真实可用空间。
删除 Deployment 或 PVC 不代表可以删除账本、Tape 或 PV 数据；不要对该目录执行全局清理。

目录由远端 root 预先创建并按**实际镜像 UID**授权：Adapter 为 10001、Prometheus 为 65534、
Grafana 为 472；Jaeger 需核对现场镜像用户后设置。挂载 PVC 会覆盖镜像中目录原有 ownership。
两 Adapter 各自单副本、Recreate，状态文件使用 POSIX 文件锁与原子写入。

本轮账本是全新独立控制端账本，不复制或接管同事机器的历史状态，也不清理原环境云资源。
账本一旦出现未确认分配/删除，先处理该状态并确认 absence，再继续新实验。

Controller Role 仅允许本 namespace 的 Pod 生命周期、exec、logs 和 run NetworkPolicy；
Pod `watch` 权限用于 provider 的 `kubectl wait`。动态 Agent 不获得该身份。
Prometheus 的 ClusterRole 仅允许指定节点的 `nodes/proxy/get`，通过 Kubernetes API 的
TLS 与 ServiceAccount token 读取 cAdvisor。其他常驻服务不挂载 SA token。
本专用 namespace 面向受信研究人员；目前没有附加 NetworkPolicy，以保留动态 Bridge 可达性。

## 部署与 profile 使用

以下为操作说明，不表示所有命令均已完成端到端验收。先核对节点磁盘、目录、镜像缓存、
云出口和 80/443 是否被占用。

远端准备四个 Secret，按消费方分别注入，不直接 source 整份凭据文件：

- `runner-settings`：Runner 所需 Adapter token、模型设置及 record 所需模型 key。
- `e2b-settings`：E2B 平台 key、模板配置及 E2B Adapter token。
- `huawei-settings`：Huawei 平台 key、API/Gateway、模板及 Huawei Adapter token。
- `grafana-admin`：`admin-user` 与 `admin-password`。

`aries-native-registry` 是独立的 registry pull Secret，不进入 Agent 环境。

```sh
kubectl -n aries-cce create configmap cce-profiles \
  --from-file=deploy/cce/profiles --dry-run=client -o json | kubectl apply -f -
python3 deploy/cce/render.py \
  --node 192.168.0.119 --public-url https://119.13.108.208 \
  --image-lock deploy/cce/images.lock.json --output /tmp/aries-cce.json
kubectl apply --dry-run=server -f /tmp/aries-cce.json
kubectl apply -f /tmp/aries-cce.json
kubectl -n aries-cce get deployment,pod,pvc,service
```

首次执行时先由 manifest 建立 namespace，或显式创建 namespace 后再建立 ConfigMap/Secrets。
现场节点缓存方式在render命令中额外传`--offline-images`，并先运行节点缓存核对；它不尝试公网拉取。
不要将 Secret 的 `-o yaml/json` 输出写入共享目录或报告。节点替换、镜像更新或 registry
配置变化都应重新检查实际 `imageID`、lock 与部署引用，而不是仅检查标签字符串。

`profiles/` 中每份文件都设置 `harness.backend=kubernetes`，Agent的Kubernetes配置显式选择
hostNetwork。默认仍是external placement：Agent在CCE，Sandbox在所选云平台。
record示例（**仅在网络和配额准备完成后**执行）：

```sh
kubectl -n aries-cce exec deployment/aries-controller -c runner -- \
  aries cloud /app/profiles/cce/openclaw-e2b-external-record.json
```

同一个节点只同时执行一个任务或cloud命令；除8082外，Agent固定Gateway端口也会冲突。
保持concurrency=1、attempts=1，不能跨profile同时启动任务。

replay 必须预置来自真实、完整录制且与 Agent/placement/model/workload 匹配的 Tape，
挂到 profile 的 `/app/runs/inputs/.../tape.json` 路径。示例中的输入路径不保证已有文件。
Tape 回放仍会真实创建云 Sandbox、执行工具及评分，仍有 Sandbox 费用；它只避免真实模型调用。
禁止伪造 Tape、重写历史工具结果、自动降级 Strict，或把模型 session success 当作任务成功。

Huawei profile **不默认开启** `assume_network_isolation`。云平台禁止出网能力尚未独立验证时，
独立 verifier 可能被拒绝；该拒绝应如实记录。若将来操作员显式接受隔离假设，必须单独配置并在
结果标明“假设”，不能把假设写成实际网络隔离通过。

Kubernetes 迁移暂不支持依赖 Docker 单文件 readonly bind 的 OpenClaw native SSH identity
及其派生 `terminal-result-v1` 组合，配置会在副作用前拒绝。普通文件0444不是等效替代。
Kubernetes provider 不提供 Docker `Init`/tini语义；最终停止隔离以 Pod 删除确认作为权威依据。

## 观察与访问

Prometheus 通过 API proxy 每15秒读取指定节点 cAdvisor，只保留`aries-cce` namespace数据。
15秒是抓取间隔，不代表底层指标真实更新间隔或可以捕获短时峰值。Agent Pod、控制组件与云
Sandbox 的资源来自不同测量域，应分别解释；不要把K8s内存working set与云SDK字段直接等同。

ARIES 业务性能仍从原始运行证据构建 validated Snapshot，再由`aries-perf`显式投影和发送。
后端Ready并不表示已自动上传历史运行数据。OTLP发送HTTP200仅表示接受；需要查询核对才能声明导入成功。

### Jaeger 2.22 与 Grafana datasource 兼容性

Jaeger2.22原生UI与`/api/v3/services`可用，旧`/api/services`返回404是接口版本行为。
其[固定版本路由源码](https://github.com/jaegertracing/jaeger/blob/v2.22.0/cmd/jaeger/internal/extension/jaegerquery/internal/http_handler.go)
已不注册旧services/search路由；没有部署配置可以重新启用已删除的handler。

Grafana官方插件仓库的[已知问题#87](https://github.com/grafana/grafana-jaeger-datasource/issues/87)
记录了相同不兼容。`jaegerEnableGrpcEndpoint`只让health/pickers走v3，搜索仍用旧接口，
且v3 trace属性解析有已知限制，不能以健康检查变绿宣布插件全功能正常。
本部署只配置Grafana的Prometheus数据源，不配置已知不兼容的Jaeger数据源；
使用Jaeger原生UI查看trace。若需要Grafana完整搜索，
必须另做版本选择与真实查询验收，不能未经检查直接替换既有Badger数据目录。

观测服务仅ClusterIP。用户可在节点终端执行：

```sh
kubectl -n aries-cce port-forward svc/aries-grafana 3000:3000
```

然后在本地独立终端执行，保持两边命令运行：

```sh
ssh -p 2882 -N -L 3000:127.0.0.1:3000 root@119.13.108.208
```

浏览器打开`http://127.0.0.1:3000`，使用`grafana-admin`的私有账号登录。
访问Jaeger原生UI时，把节点port-forward改成`svc/aries-jaeger 16686:16686`，
本地隧道改成`-L 16686:127.0.0.1:16686`，打开`http://127.0.0.1:16686`。
不要猜测Service IP，也不需要把Grafana或Jaeger直接暴露公网。

## 停止、复核与未完成项

优先让正在执行的ARIES run按自身取消和清理路径退出，确认 Agent Pod 与云Sandbox分别不存在，
再停止Controller或Adapter。直接scale/delete不能代替云资源清理确认，TTL只提供兜底。
Adapter启动/健康检查不创建Sandbox；不要用反复创建付费Sandbox的方法探测公网。

后续验收顺序：Pod公网出口 → 两Adapter认证健康 → 云Sandbox单次协议/清理 → 一条真实匹配Tape
完整回放 → 独立Verifier及全部删除确认 → Snapshot与后端实际查询对账。主线会补充真实执行的
run ID、证据位置、接受条件与失败边界；当前不可声明完整云benchmark或跨云性能比较已通过。

## Benchmark 控制台（2026-10-29）

当前 VPC CCE 环境通过 HTTPS `/console/` 启动固定 benchmark 或自定义提示词任务，详见 [控制台部署与运维指南](console/README.md)。`aries-console` 是独立的无状态前端 Deployment，使用普通 Pod 网络，通过 API 调用 `aries-controller` 的 `executor` 容器；执行端负责原生 Runner、运行锁、数据与清理。独立 `aries-gateway` 提供 HTTPS 和身份验证，与 Controller 保留原有同节点 hostNetwork／回环通信。前端不挂载执行凭据、CLI、运行数据 PVC 或 ServiceAccount token；`install.py --frontend-only` 可独立更新页面，不重启执行端。外置 Jiuwen Harness 仍由 CCE 普通 Pod 承载，云 sandbox 位于 AgentSphere。执行端仍串行运行，前端扩容不会提高 benchmark 并发。前文旧部署快照不代表当前所有资源的状态，验收范围以本次发布记录为准。
