# 内部 AI 入口：从 OBS 恢复 ARM Sandbox 回放实验

先读取本文件，再读取 [CCE 核心恢复手册](../portable/README.md) 和 [ARM Sandbox 离线重建手册](../portable-sandbox/README.md)。目标固定为 **Linux amd64 CCE + amd64 Jiuwen Harness + 内部 ARM64 AgentSphere sandbox**。仅模型响应从真实 Tape 回放，工具仍真实执行。所有内部配置、运行结果、trace、报告留在内部，禁止向公网回传。

## 接收交付材料

外部操作者交付 `download.private.json`，它包含短期、只读、精确对象范围的 OBS 下载链接。它不是项目源码，不得提交 Git 或写入日志；不需要把外部 AK/SK 带到内网。链接过期请外部操作者重新签发同一批对象，不要把桶改成公开。

从交付记录给出的 GitHub fork 分支下载代码，或使用归档中的源码和 Git bundle。真实 commit 见包内 `source/SOURCE.json` 和交付清单；不要自动 checkout 上游最新 main。此迁移基于原先实际运行的 `f6f23d6` 加 CCE / 自定义任务 / 回放改动，新的上游行为必须另行比较和验收。

在内部 Linux amd64 跳板机运行（Python3 标准库即可）：

```sh
umask 077
python3 deploy/cce/migration/download.py \
  --manifest /private/download.private.json --directory /private/transfer
```

下载器逐文件验证字节数与 SHA256，不解包、不安装、不执行。已有正确文件可复用；失败文件不作为有效产物。网络中断后检查 `.partial` 文件是否由本次下载遗留，确认没有另一个下载进程后再清理；不要让两个下载进程共用目录。

交付按用途拆为四个大文件及无凭据索引：

| 文件 | 用途 |
| --- | --- |
| `aries-replay-runtime.tar.gz` | 两份原始 Tape / source profiles / versions，最新版 amd64 ARIES、kubectl、源码和 Git bundle、构建和安全检查证据、原 PPT 本地报告 |
| `aries-cce-images.oci.tar` | 9 个已归档 amd64 运行镜像；包括 Controller、Adapters、原 image7 Jiuwen、OpenClaw、观测服务；不是 ARM sandbox 镜像 |
| `aries-offline-go-toolchain.tar.gz` | 原 Go 1.26.5 amd64 工具链及 Go module cache；仅后续修改源码需要 |
| `arm-sandbox-rebuild-kit.tar.gz` | 260 个锁定 ARM/纯 Python wheels、1 个原 sdist、native source/skills/patches、离线构建 recipe 和 guest 检查 |
| `TRANSFER-MANIFEST.json` | 对象大小、SHA、代码身份、实际验证范围；不含临时签名或认证 |

以交付清单实际文件名/摘要为准。下载校验通过后：

```sh
mkdir -p /private/bundle/images /private/arm-rebuild
tar -xzf /private/transfer/aries-replay-runtime.tar.gz -C /private/bundle
cp /private/transfer/aries-cce-images.oci.tar /private/bundle/images/
tar -xzf /private/transfer/aries-offline-go-toolchain.tar.gz -C /private/bundle
tar -xzf /private/transfer/arm-sandbox-rebuild-kit.tar.gz -C /private/arm-rebuild
```

解包后应看到 `/private/bundle/FILES-SHA256.json`、`inputs/`、`inputs/smoke/`、`bin/linux-amd64/`、`source/`、`toolchain/`。以下只打印不含秘密的输入摘要，避免把外层压缩包SHA误填成TapeSHA：

```sh
python3 - <<'PYHASH'
import json
from pathlib import Path
root = Path('/private/bundle')
index = json.loads((root / 'FILES-SHA256.json').read_text())
assert index['schema'] == 1
files = index['files']
for selection in ('inputs/smoke', 'inputs'):
    mapping = {'tape': selection + '/tape.json',
               'source_profile': selection + '/source-profile.json',
               'versions': selection + '/versions.json',
               'aries': 'bin/linux-amd64/aries'}
    print(selection, json.dumps({key: files[path]['sha256'] for key, path in mapping.items()}, indent=2))
PYHASH
```

环境配置的 `images.runner`、`images.huawei_adapter`、`images.caddy` 分别取 `bundle/images/images.lock.json` 同名键；`bundle/images/agent-images.lock.json` 的 `jiuwenswarm` 与两份source profile内native镜像应一致，用于核对导入，不另选浮动tag。

分别将对应结果填入两份私有环境配置的 `expected_sha256`；全部 `REPLACE_TRANSFER_MANIFEST_SHA256` 都要替换，CLI也必须取本次交付值，不能沿用上一版回放发布的binary SHA。`FILES-SHA256.json` 的结构是 `schema=1`、`files` 为相对路径到 `{size, sha256}` 的映射；外层下载清单验证整个压缩包，`prepare` 再核对这四个真实输入。prompt-context等迁移修复更新CLI时，必须同时使用该commit源码和该次binary。

源码从包内精确commit恢复有两条路径，任选一条；两条都不下载依赖：

```sh
# 只需要读取/执行源码里的恢复脚本：git archive根目录直接是项目文件。
mkdir -p /private/aries-source
tar -xzf /private/bundle/source/enhanced-ARIES-source.tar.gz -C /private/aries-source
cd /private/aries-source
# 阅读 /private/bundle/source/SOURCE.json，核对归档对应的交付commit。
```

需要内部继续开发并保留Git历史时，先用 `git bundle list-heads /private/bundle/source/enhanced-ARIES.bundle` 查实际branch，在另一空目录执行 `git clone --branch <清单中的实际分支> /private/bundle/source/enhanced-ARIES.bundle /private/aries-git`，再核对 `git rev-parse HEAD` 与 `source/SOURCE.json`；不要猜main或从GitHub拉最新commit覆盖交付版本。后续文档中的 `deploy/...` 路径都相对于这份项目根目录。

先查看 ARM kit 的目录结构和它的 `instructions/README.md`，不要假定已经存在 ARM 基础系统。当前交付没有内部平台的 ARM envd/guest base、内部 kubeconfig、AgentSphere key、内部 TLS 证书、模板 ID 或资源配额；这些必须在内部配置和验收。

## 给内部 AI 的执行顺序

1. **盘点新环境。** 向内部管理员取得新 CCE context、amd64 节点、StorageClass、内部 AgentSphere API/Gateway/key、新 Adapter token、内部模型回调 HTTPS 域名和可信 TLS、ARM guest base/envd/模板构建方式。只记录凭据名称或私有文件位置，日志不打印值。
2. **先准备 ARM guest。** 按 `portable-sandbox/README.md` 用内部原生 ARM 基础镜像离线构建，固定 Python/native 源码/lock/patches；验证真实架构、fs/shell worker、cgroup、取消/停止、Provider 生命周期。不得以 QEMU 或 x86 OCI 代替 ARM 性能验收。
3. **导入 x86 镜像。** 按 `portable/README.md` 将 OCI 导入选定 CCE 节点的真实 CRI/containerd。核对所有运行镜像和 Jiuwen 的原始 digest 均可由 CRI 命中，禁止依赖公网 SWR 后备拉取。
4. **先做短任务。** 用 `bundle/inputs/smoke` 和新 namespace，设置 Strict + Zero；填写 `expected_sha256` 时使用包内 `FILES-SHA256.json` 对应路径。运行 `portable.py prepare` / `preflight`，审阅环境变更 provenance。离线成功不代表 ARM sandbox 已验收。
5. **明确授权后才启动。** 部署清单默认0副本，没有自动 benchmark。内部用户要求执行后，按手册启动服务、检查路由和原生新账本，再运行一次真实短回放。检查独立评分、隔离状态、停止撤权、Pod及云 sandbox清理。**当前归档Huawei Adapter未实现可验证的verifier禁网接口，默认 `assume_network_isolation=false` 会在短任务独立评分所需禁网sandbox处拒绝。** 内部操作者明确接受“隔离假设、未验证”后才能在配置中设true；脚本同步profile与Adapter并记录该状态。若要求真正隔离，先适配并验证内部平台接口，不能把开关true当作已验证隔离。
6. **再做 PPT。** 原 PPT 选 `bundle/inputs`，使用单独 namespace 与内部 ARM 模板；默认 Workload + Zero，输入保持原字节。先解决或明确标记 web/pip 真实网络行为差异，再建立内部 baseline。
7. **查看内部报告。** 用 `portable/local_report.py` 读取内部 native run，生成 HTML/JSON；无需外部网站或 Console。原录制参考报告在 `bundle/evidence/original-ppt-report`，有35个工具、67个Worker、16个进程记录，但覆盖状态为partial，不能称完整系统观测。
8. **开始调优。** 固定 Tape、控制端版本、模板、配额、冷/热状态和网络条件，一次只改一个变量。分别保存模型回放、Harness、工具、Worker、进程、创建/清理耗时与缺失项。所有比较、原始结果和图表都在内网完成。

原 PPT 的4次 `web_flash` 在 x86 Harness里执行；原 sandbox 内 pip 安装曾超时，最后用标准库ZIP/XML生成PPT。预装依赖或断网会改变真实工作路径，不能直接拿端到端耗时差计算 ARM/内核收益。详情和命令依赖审计在 ARM kit。

## 源码离线重建（只有改代码时需要）

优先使用验证过的 `bundle/bin/linux-amd64/aries`。如果内部需要修改代码，先按交付 commit 恢复工作树，然后在内部 Linux amd64 环境使用归档工具链：

```sh
cd /private/aries-source  # 或上面保留Git历史的 /private/aries-git
mkdir -p /private/go-toolchain /private/go-modules /private/go-build
tar -xzf /private/bundle/toolchain/go1.26.5.linux-amd64.tar.gz -C /private/go-toolchain
tar -xzf /private/bundle/toolchain/go-mod-cache.tar.gz -C /private/go-modules
export PATH=/private/go-toolchain/go/bin:$PATH
export GOMODCACHE=/private/go-modules/go-mod-cache
export GOCACHE=/private/go-build
export GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local
CGO_ENABLED=0 go build -trimpath -o /private/aries-new ./cmd/aries
```

已核对归档内部根目录：Go工具链是 `go/`，module cache是 `go-mod-cache/`，因此上述 PATH 和 GOMODCACHE 不需要再加 `toolchain/`。外层 `aries-offline-go-toolchain.tar.gz` 解到bundle后才产生 `toolchain/*.tar.gz`，这里是第二层解包。

`GOSUMDB=off`仅避免内网查询校验服务；归档源代码go.sum、模块ziphash与完整包SHA仍须核对。修改后的binary是新实验变量，保存源码commit/diff、工具链、二进制SHA、测试记录；不要替换原binary后沿用旧SHA。

## 不应做的恢复操作

- 不执行旧目录 `deploy/cce/console/install.py` 来引导空集群；它针对原环境已有 Controller。此交付提供明确的CLI核心恢复流程和本地性能报告，Console/观测组件源码镜像仅归档，重新接入需内部适配。
- 不 apply 原环境整份快照，不带入旧 EIP、节点选择器、PV、Secret、TLS私钥或Adapter账本。
- 不为了让回放继续而改Tape、改原工具结果、放宽非工具字符串字段、跳过native pin或自动调用真实模型。
- 不因进程退出码0、Pod Ready或一次离线preflight通过而宣布ARM性能验收通过。
- 不配置外网trace/metrics上传，不把内部结果发送到本OBS桶或GitHub。
