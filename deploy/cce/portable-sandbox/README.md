# ARM Sandbox 离线迁移：内部 AI 交接

本目录服务于 **x86 CCE / x86 Jiuwen Harness + ARM AgentSphere Sandbox**。
不要把 CCE、Harness 或 Go Controller 改成 ARM。迁移包中的 x86 OCI 镜像仍供 CCE 使用。
此处提供 ARM 沙箱原生 Python 运行时的离线重建材料；**没有 ARM 机器验收结果，也没有可直接导入的 ARM AgentSphere 模板**。

## 先理解这份 Tape 实际做了什么

本次原始 10 页 PPT 录制是 `console-20261029T040145Z-8085b4ca42`：30 次模型交互、35 次工具调用。
Tape 文件 SHA256 为 `65159636f88e74f5c1e665e142cd72ad9fd44cb0fd33b374e30429b9e285c17b`。
源沙箱是 **image7-process1**，而非装好 PPT 工具链的 image8-presentation1。
源 image7 的 index digest 为 `sha256:ba27c904098a8e41c3efe297e773d16b208c2e77edf38e206b70eb0ee335ce21`。
这些标识只用于追溯，不是内部 ARM 模板 ID；内部必须创建自己的模板并替换 profile 中的引用。

实际轨迹包括：读取原生 PPT skill、探查 node/PptxGenJS、复制 PPT builder/JSON schema、
一次 `python3 -m pip install python-pptx`、探查绘图/渲染工具、用 Python 标准库 ZIP/XML 生成 PPTX。
原录制里 pip 调用超时，多个库/命令缺失；最终成功产物不意味着这些安装或渲染步骤成功。
没有 npm install、npm ci、apt install；不能因任务叫“PPT”就把 Node/LibreOffice 的耗时算到原样本上。

另有 **4 次 web_flash**：它在 x86 Harness 中执行网页搜索/抓取，访问目标包含 openai.com、help.openai.com。
ARIES Remote Worker 注册的是 fs/shell，不把这四次网络请求搬到 ARM Sandbox。
XML 中的 schemas.openxmlformats.org 等是命名空间字符串，不表示这些域名发生了网络访问。

## 已准备与必须由内部提供

| 内容 | 本包提供 | 内部责任 |
|---|---|---|
| CCE / Harness / Adapter | 外层迁移包的 x86 OCI | 在新集群导入；配置新的认证、网络、持久卷 |
| 原 native 源码/skills/patches | `native-source-and-patches.tar.gz`，无 ELF，保留原字节 | 仅在新 ARM 镜像内解包，保持绝对路径/权限 |
| ARM Python 依赖 | 260 个原 uv.lock 的兼容 wheel；另含 jieba 原 sdist | CPython 3.12、glibc >= 2.36 原生 ARM 环境安装并测试 |
| 3 个 Git 来源 Python 包和 jieba | 原已安装纯 Python 源 + metadata；保留 AgentCore patch | 不重新从 GitCode 拉浮动分支；不要覆盖 patches |
| Jiuwen 自身 | 原源码 + editable metadata | 保持 `/opt/jiuwenswarm` 与 `.venv` 位置 |
| ARM 基础系统 / Python / envd | **未提供**：公网没有此内部平台的可验证 ARM 基础镜像 | 提供适配内部 AgentSphere 的 ARM guest base、envd/协议和启动方式 |
| ARM 模板和资源分配 | 配置说明、只读前置检查 | 新模板 ID/build ID、网关、配额和真实资源读回 |
| 内部认证 | 仅占位配置 | 新 AgentSphere 凭据、内部地址/CA、CCE kubeconfig；不复用外网凭据 |

265 个已安装 Python distribution 来自 **原沙箱所用 image7**。这是保守地保留原镜像结构，
不是声称 265 个库都在本次 fs/shell 的热路径；裁剪依赖必须另行验证，不能边移植边随意裁剪。
所有 wheel 来自原 `uv.lock`，精确版本和 SHA256 保留；选择目标是 CPython 3.12、glibc 2.36 的 aarch64。
260 个 wheel + 4 个原源码 distribution + jieba 原纯 Python 安装内容，覆盖这 265 项。
原 image7 实测系统为 Debian 12，系统 Python 与 native venv 都是 CPython **3.12.15**。
内部尽量保持同一 patch 版本；仅满足 3.12 ABI 而换 patch 版本时，必须记录为额外变量。
原 Linux x86 wheel、解释器、envd 均不能当 ARM 二进制用；QEMU 能运行也不等于 ARM 性能样本。

## 离线重建步骤

1. 先校验外层归档 SHA256，再校验 `download-receipt.json` 和 `native-source-and-patches.tar.manifest.json`。
   `download-receipt.json.complete` 必须为 true；缺包不允许自行升版本绕过。
2. 由内部平台提供 **已在本地可用** 的 ARM 基础镜像（按 digest 固定），包含 CPython 3.12、支持 `--python` 的 pip、
   glibc >= 2.36、bash、coreutils、findutils、passwd/groupadd/useradd、CA、tar，以及内部 AgentSphere ARM envd。
   此基础镜像和平台模板构建器不允许临时向公网 apt/SWR/PyPI 拉依赖。基础镜像缺失时停止，由内部平台提供。
3. 将本目录的 `Dockerfile.arm64`、`guest_preflight.py` 与归档中的以下文件放到独立构建目录：
   `arm-wheels-plan.json`、`wheel-requirements.lock`、`wheels/`、`native-source-and-patches.tar.gz`。
4. 使用内部已有 ARM builder，以 `--network=none` 构建；指定
   `ARM_BASE_IMAGE=<内部已导入的ARM基础镜像@sha256:...>` 和
   `EXPECTED_SOURCE_SHA256=<native-source-and-patches.tar.gz 实际摘要>`。
   Dockerfile 是离线 recipe；可由内部 BuildKit/containerd 工具构建，不要求给 CCE 装 Docker。
   不要在外网现有 x86 CCE 上把构建结果声称为 ARM 已验收。
5. 内部平台确认 ARM envd 的启动/健康/API 协议，发布新 ARM 模板；不直接复用旧 x86 template ID。
   recipe 继承内部基础镜像启动方式，不猜内部 `arch` API 字段值，也不覆盖平台注入的 envd。
6. 在新 ARM guest 中执行：

   ```sh
   /opt/jiuwenswarm/.venv/bin/python -B -I /opt/aries-offline/guest_preflight.py
   ```

   此检查只读，检查 ARM、Python、glibc、native pin、patch、UID/GID、fs/shell 导入和挂载。
   通过只代表基本条件具备。仍要运行仓库原 `guest_probe.py` 和 remote worker 定向测试，
   验证 UID 60000、cgroup 委派、后台子进程、取消、停止后 populated=0、撤权、Provider 删除后不存在。
   不允许为通过检查而关掉原生 lifecycle/ownership 校验。
7. 用外层迁移器绑定 **内部的新 ARM template/build**、新 AgentSphere 凭据和路径。
   保留 Harness 的 x86 pinned image/native revision/uv.lock，模型回放绑定原 Tape，选择显式 `Workload + Zero`。
   `aries cloud --validate-replay PROFILE` 只是离线模型边界预检，不创建/探测 ARM 沙箱。
8. 启动一次最小真实 guest/worker 验收，再由内部用户批准完整回放；不要自动跑收费任务。
   保存 provider 返回架构、guest `uname -m`、镜像 digest、CPU/Mem、内核、文件系统、网络、时间源、cleanup 证据。

不要直接运行旧 `prepare_huawei.py` 创建模板：旧 recipe 默认 x86，且原历史模板资源值必须保留。
内部新 baseline 可选 4 vCPU / 8192 MiB，但必须同时保留原 source allocation unknown/历史字段，不倒填。

## 离线网络对回放的真实影响

**Workload 只允许工具返回的 string content 改变，仍固定工具名、参数、调用顺序、ID 和其余完整模型请求。**
它不会重新规划，工具失败不会让模型换一条更合理的路线。

- 原网页工具会真实访问外网；内网不可访问就会失败/超时。Tape 保存的模型答案仍会被回放，不代表网页抓取成功。
  如果内部提供兼容网页服务或明确的本地网络模拟，这是不同网络条件，必须单独标记并确认工具返回结构兼容。
  不能偷偷用 Tape 的工具输出替代真实执行，或把历史网页缓存冒充真实网络测量。
- 原 `pip install python-pptx` 是一条真实命令；本包不额外安装 python-pptx，也不改变 pip 配置来制造成功。
  镜像预装 python-pptx、设置离线 wheelhouse、缩短 DNS/连接超时，都会改变该工具的行为和计时。
  可作为新的实验条件，但需要重新建立内部 baseline；不要跟外网原 300 秒失败时间直接算 CPU 提升率。
- 原轨迹已经选择标准库 ZIP/XML 分支。即使预装 LibreOffice/Node，后续 Tape 也不会自动改用这些工具。
  真要测渲染/压缩库性能，应另做明确用这些库的用例并获得新 Tape；不要改写此 Tape 的命令。
- 真正归因 ARM/内核/文件系统时，先在内部 ARM 上跑可完成的固定配置 baseline；每次只改一个因素，
  分别统计 fs/shell 子进程与工具时间、网络失败与等待、Harness 时间、冷启动、产物结构和清理结果。
  所有失败/超时都保留。ARM 无外网和 x86 有外网的端到端时间不能直接当作架构收益。

## 准备脚本与证据

- `collect_wheel_plan.py`：在只读 image7 中用原 Python/packaging 检查 installed metadata 和 uv.lock，产生 ARM wheel 清单。
- `download_wheels.py`：仅下载 `files.pythonhosted.org` 的清单项并校验原 hash/大小；不安装、不执行包。
- `archive_native_source.py`：导出原 native 源/纯 Python Git 包/patches；拒绝 ELF、动态库和越界 RECORD。
- `guest_preflight.py`：内部实际 ARM guest 使用的只读检查；错误不会伪装成“未测=通过”。

外网只做了锁/哈希/归档结构验证，并在临时 x86 容器验证 preflight 正确拒绝 x86。
没有 ARM 指令执行、ARM envd 验收或 ARM benchmark 结果。内部平台 base/template 就绪后才能完成这些项目。
