# 华为 AgentSphere 基础接入

本路径复用 ARIES 的四角色 Runner 和 E2B Adapter 私有协议，使用独立的华为
SDK 进程、内部令牌及持久账本。构建、测试和运行只在远程 Linux ECS 进行。
它不是已经通过验收的多云性能基线：当前华为的禁止出网能力尚未验证有效，
适配器在创建资源前拒绝 `allow_internet_access=false`，返回
`422 network_isolation_unsupported`。独立 Verifier 保持原要求，不跳过评分，
也不把拒绝记为验证成功。

## 服务关系

```mermaid
flowchart LR
  R[同一个 ARIES Runner] -->|私有协议 8788| A[Huawei Adapter]
  A --> C[AgentSphere 控制面]
  A --> G[Agent Gateway]
  G --> S[动态 Sandbox：OpenClaw / Tool / Workspace]
  S -->|每任务模型令牌| M[ECS 既有 Caddy / 模型录制回放入口]
```

Compose 只部署 Adapter 和按需 Runner；Sandbox 由控制面动态分配。
模型 HTTPS 沿用 [E2B 部署](../e2b/README.md)中已经配置的 Caddy，华为 Compose
不再启动第二个 80/443 服务。两种后端共用模型代理 8082，不能同时启动两个
Runner；一个 Runner 内的并发仍由 scheduler 控制。

## 配置与构建

从私有配置选择性提供下列字段；不要把整个 `.env` 传给容器或通过 shell 执行。
Runner 不需要华为平台 API Key，Agent 只接收本次模型访问令牌。

| 字段 | 消费方 |
| --- | --- |
| `HUAWEI_AGENTSPHERE_API_URL`、`HUAWEI_AGENTSPHERE_API_KEY` | Adapter 控制面请求；本账户使用 `agentsandbox.cn-southwest-2.myhuaweicloud.com` |
| `HUAWEI_AGENTSPHERE_GATEWAY_URL` | Adapter 访问模板绑定的 Gateway；须为可信 HTTPS origin |
| `HUAWEI_SANDBOX_TEMPLATE_ID` | 固定的华为模板ID:构建ID，不使用 E2B 模板 |
| `ARIES_HUAWEI_ADAPTER_TOKEN` | Runner ↔ Adapter 的独立高熵令牌 |
| `ARIES_HUAWEI_ADAPTER_URL` | Runner 默认为 `http://127.0.0.1:8788`；Compose 保持回环绑定 |
| 模型、并发、TTL 设置 | 与现有 cloud 配置相同，见[配置参考](../../docs/configuration.md#e2b-cloud-workload-profiles) |

`HUAWEI_AGENTSPHERE_GATEWAY_ID` 用于模板准备，已发布模板运行时不需要再次注入。
`HUAWEI_VERIFIER_TEMPLATE_ID` 供填写控制台准备的受限出站 VPC 模板，格式为
`TemplateID:BuildID`；它当前仅是后续隔离核验的准备项，CLI/Adapter/Compose 尚不读取。
请使用同一已归档镜像及 2 vCPU / 4096 MiB 规格，保持入站网关可用；
核对所有关联安全组的出方向规则和路由，不保留默认全放通规则。暂时只建模板，
无需常驻沙箱。回读配置和真实网络检查通过后，再接入独立 Verifier。
SWR 登录凭据仅用于镜像发布，不进入 Adapter、Runner 或被测沙箱。

在 ECS 仓库根目录使用本目录的 `compose.yaml`；Adapter 构建说明与 SDK 固定版本
见 [Adapter README](../../adapters/agentsphere/README.md)。Runner 镜像必须包含本次
Huawei 配置和 provider 校验改动，不能直接用旧 E2B 发布标签声称支持：

```sh
python3 deploy/agentsphere/prepare-build-context.py --wheels-dir /PATH/TO/ARCHIVED/WHEELS
docker build -f deploy/e2b/Runner.Dockerfile -t aries-e2b-runner:agentsphere-candidate .
docker build -t aries-agentsphere-adapter:candidate .cache/agentsphere-adapter-context
```

`/PATH/TO/ARCHIVED/WHEELS` 应替换为 ECS 上存放两个已固定 wheel 的归档目录。
准备脚本只复制明确列出的源码和 wheel，校验摘要，拒绝覆盖已有构建目录。
它不会复制仓库 `.env`、运行数据或其他缓存。

2026-10-23 已完成一次 ECS 离线候选构建，归档于
`/opt/aries-artifacts/agentsphere-adapter-candidate-3/`：

- Adapter image ID：`sha256:b6e0764727b31199419ab188d3c83922a6db403d34682b53987575e9ed59e70d`。
- Runner image ID：`sha256:79a67978839d4d1b4cb37947723770a810ec5bae54b52aa718cc8e890a75c64c`。
- `adapter.tar`、`runner.tar`、`evidence.json`、依赖清单、构建上下文和日志均在该目录。
- Huawei 13 项与原 E2B 23 项单测/SDK 检查通过；镜像按非 root 用户启动的无网络 HTTP 检查通过，未认证返回 401，禁止出网请求返回 422 且无资源分配。
- Go 目标单测/race 证据在 `agentsphere-go-check-1/`；此候选另通过 `make build`、`make lint`。这不是新的完整发布或云端评分验收，生产 E2B 标签未替换。

此前 candidate-1 的测试导入路径问题、candidate-2 的测试容器挂载权限问题均已修正；原失败记录保留。三个候选作业均未调用云或真实模型。

后续 `agentsphere-adapter-candidate-4/` 修复了命令包装器依赖默认
`/home/user` 的问题；包装器从 `/` 启动，任务自身的工作目录保持原值。
ECS 先用新增回归复现旧代码失败，再验证修复后的 E2B 24 项、Huawei 13 项
及镜像 HTTP 检查通过。新 Adapter 为
`sha256:12777a1caff6fbb851d97f5987cd537def01e6ffad0845a54843784fa2a65cbc`，
`adapter.tar` SHA256 为
`2f610027b1779fc893b163fa371940106324b8b040b78c723ad88043cf4301e4`。
同一 Docker daemon 的 load 后镜像身份已核对；Runner 沿用 candidate-3
归档的 `79a67978…`，此次没有 Go 改动或 Runner 重建，也未替换生产 E2B 服务。

实际部署应将 Compose 的两个镜像固定到经 ECS 测试并归档的 image ID，保存
来源清单、镜像 tar、SHA256 及运行结果。候选构建成功不等于可以替换已验收部署。
状态卷固定为 `aries-agentsphere-adapter-state`，不得使用或清空
`aries-e2b-adapter-state`。停机后保留卷；恢复会核对自有资源并确认删除。

## 验收边界

candidate-4 镜像的真实云协议检查已通过，证据在
`/opt/aries-artifacts/agentsphere-adapter-live-4/evidence.json`，SHA256 为
`c548840be8e7158cb9f49891020fcafa4560940be6e09c948a751587ec4d9627`。
终态为 `PASS_ADAPTER_PROTOCOL_SMOKE`，八项检查均通过，仅创建一个沙箱。
检查覆盖 Adapter 鉴权和断网请求零分配、provider/生命周期、二进制文件、
命令 stdin/EOF 与退出结果、受管进程移除、Gateway HTTP/WebSocket、指标快照及删除。
沙箱由独立 GET 404 确认不存在，模板删除已确认，容器和临时凭据已清理。

Gateway 完整凭据请求返回 HTTP 200 且内容匹配；保留路由而移除认证返回 401，
仅缺 ENVD token 也返回 401；WebSocket 返回 101 并收到预期帧。无头请求的 400
属于缺少路由的诊断，不能作为鉴权证明。进程检查只证明受管 PID 消失，
不证明所有后代已隔离；指标仍为单次快照，采样周期未知。
live-1 的路由负例判断、live-2 的启动阶段协议错误和 live-3 的凭据路径错误
保留为原始失败记录；不能用 live-4 成功改写历史结果。

首次真实 OpenClaw 运行保存在 `agentsphere-embedded-record-1/`，终态 FAIL：
Gateway 因三个 core library 的插件 manifest 检查退出 78，未进入模型请求；
独立 Verifier 另被断网策略拒绝。一只沙箱、模板与容器均确认清理。
完整任务和独立 Verifier 仍需验收，详见下方架构指南中的实际诊断。
[内嵌录制 profile](../../profiles/cloud/openclaw-agentsphere-embedded-record.json)
用于该阶段，尚不是成功评分示例：Verifier 创建要求禁止出网，当前会被明确拒绝。
真实平台问题、拒绝原因、Agent outcome 和验证 outcome 分开留存。

该启动失败现已定位到 OpenClaw 原生插件发现：华为 guest 中 `/app` 与
`/app/extensions` 的 Node number inode 都变成 `9223372036854776000`，
但 bigint inode 不同。原生判断因此误认为源码目录是挂载点，把
`image-generation-core`、`media-understanding-core`、`video-generation-core`
三个普通库当成插件。这些目录在原始镜像中也没有插件 manifest，不能认定为
华为导入时丢失文件。

ECS 的 `agentsphere-overlay-probe-1/` 用相同镜像、无网络容器复现了三个条件：
普通目录启动成功；模拟源码目录挂载后退出 78；保留挂载并设置原生
`OPENCLAW_DISABLE_BUNDLED_SOURCE_OVERLAYS=1` 后启动成功。
`agentsphere-native-overlay-1/` 又在真实华为 guest 确认数值碰撞和非实际挂载点；
关闭源码覆盖发现后，正常的 69 个 compiled 插件候选与原始镜像的集合完全一致，
比对结果保存在 `review.json`。本次仅诊断发现机制，没有模型调用；一只沙箱和
模板均确认删除，容器与临时凭据已清理。

共享 Gateway launcher 已固定上述原生设置，使外置和内嵌路径一致；没有添加假
manifest 或删除库文件。`agentsphere-runner-candidate-5/` 已通过 ECS 的 `make build`、
`make test`、`make test-race`、`make lint`、`make integration`；Runner 镜像
`sha256:3b35484a7c1d97ff3c48e1d195dd3e5f0d3ca362358313688a7712972bb71c20`
已归档，`runner.tar` SHA256 为
`289ea9a803c19fc34134552502ec1f57d9199b137237cb88907b6489f220ff1f`。
同一 daemon 的保存/加载检查通过，生产 E2B 镜像未替换。

第二次正式任务 `agentsphere-embedded-record-2/` 越过插件启动失败，但仍为 FAIL：
Gateway 连接未获得 `operator.write`；日志提示不可信代理头，客户端当前仅携带
共享 token、没有原生设备身份。模型记录为零轮，独立 Verifier 仍被 422 拒绝。
原生授权路径需要单独验证，不删除 scope 检查或伪装本地连接。该次一个沙箱经
独立 GET 404 确认删除，模板、Adapter、Runner 和临时凭据均清理。
这不是完整 Agent、严格回放或独立 Verifier 验收。

后续 ECS `gateway-device-auth-probe-2/` 已通过同镜像无网络容器验证，
终态 `PASS_NATIVE_GATEWAY_DEVICE_AUTH`，证据 SHA256 为
`e051af2a78c69768003d3d2fe7d1830bd7ae1051718b2d04ba223dbd6c958ab4`。
代理头加 token 的连接被清空 scopes；原生 Ed25519 身份经精确请求 ID、公钥、
角色和 scopes 核对，再用原生 CLI 配对后，获得原生规范中的 read/write。
CLI URL 和 token 从环境传入，错误 nonce 和错误签名均被拒绝。容器已删除，
没有云或模型调用。probe-1 因断言误以为写设备令牌不含 read 而失败，原结果保留。
这项离线协议证明尚未集成进 Go 客户端，正式 Huawei 和 E2B Embedded 回归待执行。

API 报告 ENVD 0.6.1、监听进程实测 0.8.0、镜像文件 0.10.0 的差异已记遗留；
用户确认平台注入 ENVD。保留原始版本字段，按实际能力适配，不做版本相等检查。
完整问题与取证方法见[架构指南](../../docs/architecture-guide.md#84-重复并发和故障路径的实际结果)。

网关实例关闭公网访问控制的是外部请求入口，不能据此断言沙箱禁止主动出网。
华为指南将模板的入站网关与出站网络配置分列；独立评分应检查模板的出站网络、
VPC/安全组出方向及实际连接结果。任务沙箱仍需要访问模型入口，不能将所有
沙箱一并断网。参见[创建网关](https://support.huaweicloud.com/usermanual-agentsphere/agentsphere_03_0024.html)
和[创建模板](https://support.huaweicloud.com/usermanual-agentsphere/agentsphere_03_0006.html)。

2026-10-23 10:22 UTC 的只读清单 `agentsphere-network-inventory-1/` 完整返回
零个可见模板；没有创建资源或修改网关。用户示例的 VPC 字段是
`networkMode=private`、`targetProjectId`、`targetVpcId`、`targetSubnetId`，
原示例未提供安全组绑定字段；随后用户提供的控制台请求补齐
`networkConfiguration.targetSecurityGroupIds`，类型为安全组 ID 数组。下一步使用
独立创建的网络资源和该字段构建模板，
再回读配置、用联网正对照和受控目标验证出站阻断，同时确认控制及评分通路可用。
模板处于 VPC 模式或公网入口关闭，均不能单独作为禁止出网的验收证据。

也可由 ECS 自动准备专用 VPC、子网和安全组：现有 AgentSphere API Key 已可创建
模板，但 VPC API 需要项目级 IAM 认证。私有 `.env` 已预留
`HUAWEICLOUD_SDK_AK`、`HUAWEICLOUD_SDK_SK`、`HUAWEICLOUD_SDK_SECURITY_TOKEN`
和 `HUAWEICLOUD_SDK_PROJECT_ID`，项目为 cn-southwest-2。控制台下载的长期 AK/SK
无需 SecurityToken，该字段留空；临时凭据则必须同时填写 AK、SK 和 SecurityToken。
这些字段只用于网络准备，不进入 Agent、模型或产品运行容器；当前产品不消费。
该字段尚待既有 API Key 控制面路径实测，不能仅凭网络创建权限声称已能完成
端到端隔离；配置和运行验证通过后才接入 Verifier。

2026-10-23 10:45 UTC，ECS `huawei-network-readonly-1/` 已用新配置的长期 AK/SK
完成五类只读查询，均为 HTTP 200 且分页完整：当前授权项目可见 1 个 VPC、
1 个子网、1 个安全组、4 条安全组规则和 1 张路由表。官方 SDK 3.1.219 及 wheel
摘要归档于 `huawei-network-sdk-1/`，私有网络响应仅保存在 ECS，临时凭据输入已删除。
这证明读取认证有效，尚不证明创建权限或沙箱出站隔离；现有网络未修改。

随后重新核对官方[文档索引](https://support.huaweicloud.com/agentsphere/llms.txt)、
[文档下载](https://support.huaweicloud.com/download_agentsphere/index.html)和
[API Explorer 的 AgentSphere 列表](https://console.huaweicloud.com/apiexplorer/new/v3/apis?product_short=AgentSphere&limit=100&offset=0)：
公开索引未列 API 参考，Explorer 查询返回零项，同接口查询 AgentArts 返回 263 项。
用户指南确认控制台可选安全组，但未提供 Build 请求字段；这说明本次公开资料
未覆盖准确 schema，不说明平台不支持该能力。不得猜字段或把 VPC API 的安全组
创建参数当成 AgentSphere 的绑定参数。上述公开资料缺口后来由用户提供的
控制台 Build 请求补齐：`targetSecurityGroupIds` 位于 `networkConfiguration`
内，值为字符串数组。用户确认请求中的资源 ID 只是示例，应另建专用资源；
原请求保留在私有归档，不照搬控制台 Cookie/CSRF 头或示例资源 ID。

`huawei-verifier-network-1/` 已实际创建专用 VPC 和子网，首次回读时子网仍为
`UNKNOWN` 且缺少 `vpc_id`，归属校验失败，原 FAIL 保留。
`huawei-verifier-network-resume-1/` 依据原创建回执接管相同两个 ID，未重复创建；
11:01:45 UTC 子网已为 `ACTIVE`，详情和按 VPC 筛选的列表均确认关联。
续接作业另创建一个专用安全组，删除其两条出站规则，回读确认 IPv4/IPv6 均无
出站规则。三个资源保留用于后续模板实验，现有网络未修改，临时凭据已删除。
终态为 `PASS_NETWORK_RESOURCES_PREPARED_NOT_BOUND`，证据 SHA256 为
`86b5fe0ca353f3e39be0ded7fa9f5b3a4eaa075fae2c43cd8e8bff3b8667cbe9`。
模板绑定和真实 Sandbox 的禁止出网检查仍待完成，不能据此解除 Adapter 的 422。
