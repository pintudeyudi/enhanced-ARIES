# Supported implementations

For the original `aries PROFILE.json` command, **Docker harnesses and sandboxes use the same local daemon**, with a separate
managed Docker bridge and shared network per run. Runner stays on the host. Remote Docker
servers and mixed deployment backends are unsupported. **Kubernetes** places the
same three components as pods in one namespace, for a narrower set of runs. See the
[deployment configuration](configuration.md#deployment-configuration).

This page summarizes capabilities and limitations. Use the
[quick start](quick-start.md) for a first run, the
[configuration reference](configuration.md) for profile fields, and
[run results](run-results.md) for artifacts and troubleshooting.

All builds, tests, deployments, and experiments for this workspace run on the
designated remote Linux ECS. The workstation is for editing and static review.

## Original profile support matrix

| Category | Supported implementation | Guide |
| --- | --- | --- |
| Agent harness | **OpenClaw** — text, realtime, and voice-transcribe modes; web tools and configurable subagent spawning | [Harness configuration](configuration.md), [realtime mode](configuration.md#realtime-openclaw-mode), [voice guide](voice_mode.md) |
| Agent harness | **Hermes** — text and voice-transcribe modes through its native Gateway; web tools, context compaction, and custom request bodies for compatible backends | [Hermes configuration](configuration.md#hermes-context-window-compaction-and-request-extra-body), [voice guide](voice_mode.md) |
| Benchmark | **Terminal-Bench 2** — verifier-based terminal tasks | [Quick start](quick-start.md) |
| Benchmark | **Deep Research Bench** — open-ended research reports with RACE grading and optional FACT citation checking; grading can be disabled | [Benchmark guide](benchmarks/deep-research-bench.md) |
| Benchmark | **SWE-Atlas QA** — codebase Q&A with host-side rubric grading; grading can be disabled; only the QA track is implemented | [Benchmark guide](benchmarks/swe-atlas-qa.md) |
| Benchmark | **SWE-bench Pro** — public issue-resolution split with pinned task scripts and parser | [Benchmark guide](benchmarks/swe-bench-pro.md) |
| Benchmark | **Toolathlon** — tool-use tasks over MCP servers that are local, public, or backed by Toolathlon's self-hosted applications (Canvas, poste.io, WooCommerce), and, given your account credentials, by third-party services; the `k8s` tasks are not supported | [Benchmark guide](benchmarks/toolathlon.md) |
| Tool sandbox and deployment | **Docker** — local containers managed through the Moby Go SDK | [Deployment configuration](configuration.md#deployment-configuration), [Docker implementation](implementation/docker.md) |
| Tool sandbox and deployment | **Kubernetes** — one pod per runtime, driven through `kubectl`; Terminal-Bench 2, SWE-bench Pro and Deep Research Bench with OpenClaw or Hermes in text mode | [Kubernetes deployment](configuration.md#kubernetes-deployment), [Kubernetes implementation](implementation/kubernetes.md), [cluster setup](../k8s/README.md) |
| Tool bridge | **OpenClaw SSH** and **Hermes SSH** — managed Docker container or Kubernetes pod; harness-specific SSH adapters | [SSH bridge implementation](implementation/ssh-bridges.md) |
| Model service | **DeepSeek** — external endpoint | [Model backends](configuration.md#model-backends) |
| Model service | **SGLang** — external endpoint or one ARIES-managed host process per run | [Model backends](configuration.md#model-backends) |
| Model service | **OpenAI-compatible server** — external only, including vLLM, llama.cpp, gateways, and hosted endpoints | [Model backends](configuration.md#model-backends) |

The external `openai` path also supports the bundled
[scripted mock model](configuration.md#scripted-mock-model) for infrastructure
checks. It serves model discovery and Chat Completions with JSON/SSE responses
for one fixed tool-call workload; it is not a general model or a complete API
emulator. Real benchmark verifiers remain in use, and its scores do not measure
LLM capability.

Runs also emit scheduler and Runner phase records. The bundled `aries-perf`
command checks recording completeness and computes single-run descriptive
statistics offline; see [performance records](run-results.md#performance-records-and-offline-summaries).
The separate E2B path below has real A/B acceptance, repeated/concurrent batches
and bounded fault checks. The earlier failed A run remains preserved. Model
first-output events are available, but command first-output attribution and
validated multi-cloud comparisons remain separate capabilities.

Both harnesses and [LLM judges](configuration.md#judge-model-settings) support explicit
[model reasoning effort](configuration.md#reasoning-effort).
Available efforts and tool support depend on the model and API.

Image and dataset revisions are pinned in [versions.json](../configs/versions.json).
Runnable combinations are provided in [profiles/](../profiles/); benchmark setup,
judge settings, and credential requirements are documented in the
[configuration reference](configuration.md#benchmark-settings) and benchmark
guides above.

## Experimental E2B cloud path

`aries cloud` uses a [separate configuration](configuration.md#e2b-cloud-workload-profiles)
and the same Benchmark, AgentHarness, ToolSandbox, and ToolBridge contracts.
Its current scope is one fixed Python coding case, OpenClaw `2026.7.1`, and sequential
tool use. E2B Cloud has accepted workload baselines; Huawei AgentSphere has an
experimental Adapter integration with a real-cloud protocol smoke. It does not
enable every benchmark or harness in the table above.

| Implementation | Boundary and status |
| --- | --- |
| E2B ToolSandbox + official Python SDK adapter | Real SDK smoke, v2 template startup/cgroup probes, five baselines, A C1×2 / B C1×2 / B C2×3 replay batches and bounded lifecycle fault probes **PASS**, with sandbox absence confirmed. Small batches do not prove capacity or tail accuracy. |
| A: external OpenClaw | Runner creates a Docker Agent container on ECS; its private SSH bridge targets the exact E2B sandbox. Real recording and recorded-timing replay **PASS**: seven model turns, six real tool calls and all 12 verifier tests, with positive isolation and cleanup. The earlier failed run remains preserved. |
| B: embedded OpenClaw | Gateway, Agent Loop, and local tools run inside E2B; the controller stays on ECS and does not create a Docker Agent runtime. Real recording and recorded/zero replay **PASS**: four model turns, three tools, all 12 verifier tests, positive isolation and cleanup. Native events retain tool metadata, not independent full result bodies or per-tool PID snapshots. |
| Record / strict replay | A/B each use their own real tape; real Agent, tools and new E2B instances participate in successful replay. Loopback checks cover full tape validation, zero/recorded SSE, old-history/tool-result/schema rejection, independent sessions and retries. The B C2 batch passed real concurrent cloud routing. Isolated Replay process cost is measured; incremental observer overhead remains unseparated. See [protocol and evidence](implementation/model-replay.md). |
| ECS Compose deployment | Services, trusted public-IP HTTPS and E2B-origin model access **PASS**. Runner `bridge-evidence-1` and source are archived and activated; restoration was checked on the same daemon, not a clean machine. Dynamic E2B sandboxes are not Compose services. |
| Huawei AgentSphere | Candidate-4 passed ECS unit, installed-SDK and isolated image HTTP checks. Its live-4 cloud protocol smoke passed all eight checks, including files, commands, managed-process removal, authenticated Gateway HTTP/WebSocket marker traffic, a metrics snapshot and confirmed sandbox deletion. Earlier direct probes also observed cgroup support. The first real OpenClaw run failed at Gateway startup before model requests. Native discovery diagnosis traced the failure to colliding numeric inode values; disabling source overlays preserves the stock set of 69 compiled plugin candidates. The shared launcher fix passed the full ECS release checks. A second formal task passed plugin startup but failed because the Gateway connection did not grant operator.write; no model turns were recorded, and all owned resources were cleaned up. OpenClaw/Verifier acceptance remains pending. No-egress requests are rejected before allocation; no validated Huawei throughput claim. See [deployment](../deploy/agentsphere/README.md). |

Both placements require root-controlled, writable cgroup v2 with `cgroup.kill`,
a dedicated `aries-agent` UID 60000, and no preexisting processes for that UID.
B additionally needs the pinned OpenClaw/Node installation in its template.
Missing containment is unsupported, not a successful no-op stop. Only confirmed
harness stop and bridge revocation allow private verification. The coding case
captures a stable candidate and runs hidden tests in a fresh E2B sandbox.

The [five E2B baseline profiles](../profiles/cloud/) record A/B separately, replay each with
its own tape and recorded timing, and replay B with zero added wait. The directory
also contains a Huawei recording profile whose full workload is not yet accepted. The E2B
baseline matrix normally needs ten task/verifier sandbox creations plus separate SDK
smoke and template boot/verification sandboxes (one each). The adapter keeps
the cumulative count for accounting, without a cumulative creation limit.
The failed and successful A runs recorded **4/4 under the former configuration**,
with all four sandboxes confirmed absent. Those records remain unchanged.
Preserve the ownership ledger, live-sandbox limits, TTL, and confirmed cleanup.
See [deployment and validation](../deploy/e2b/README.md),
[template isolation](../pkg/harness/openclawcloud/README.md), and
[replay limits](implementation/model-replay.md). Neither a successful model
response nor a complete tape proves the task passed its independent verifier.

## Current limitations

- In the original Docker/Kubernetes path, each SSH bridge supports its corresponding harness. Crossed pairs are rejected
  before execution. Hermes requires `/bin/bash` in the task image; its bridge
  rejects Hermes's private `~/.hermes` file synchronization. OpenClaw requires
  `bin/aries-ssh-client` beside `bin/aries`. Both bridges require the matched Docker bridge image built with
  `make bridge-image`.
- On the Kubernetes backend, a task that executes as a non-root user, as
  SWE-bench Pro does, needs `setpriv` from `util-linux` in its image and a root container
  user for per-command UID/GID switching. The upstream SWE-bench Pro images
  provide both, so running it needs no extra step.
  Images need `/bin/sh`, and the bridge and derived Hermes images must be
  published to a registry the cluster pulls from; `make k8s-images` does that. See the
  [Kubernetes implementation](implementation/kubernetes.md).
- Realtime mode is OpenClaw-only and needs a separate TTS credential. See the
  [realtime setup](configuration.md#realtime-openclaw-mode).
- External model servers are operated separately from ARIES. ARIES does not
  install SGLang or download model weights for managed runs. Endpoint checks
  verify access to the configured model; they do not establish support for every
  server-specific extension.
- SWE-bench Pro has additional image-architecture, isolation, and licensing
  requirements; consult its [benchmark guide](benchmarks/swe-bench-pro.md).
- Toolathlon's application-backed tasks need Toolathlon's own Canvas,
  poste.io and WooCommerce deployments running on the Docker host; consult its
  [benchmark guide](benchmarks/toolathlon.md).
- Measurement availability and deployment portability have known gaps described
  in the [design principles](design.md#measurement-meaning-and-current-gaps). These limits
  matter when comparing runs across implementations.

## Roadmap

Generic deployment providers beyond Docker and Kubernetes are unimplemented.
The E2B cloud slice is a direct ToolSandbox/paired-harness integration, not a
`pkg/deployment` provider or a general E2B-compatible API server. Other cloud
providers beyond the experimental Huawei integration remain future work;
compatibility and complete workload acceptance must be verified per backend.
Shared bridge lifecycle and
deployment contracts accept explicit runtime placement and access settings;
a new provider must implement their execution, connectivity, and cleanup semantics
and be selected in composition wiring.

The original [bridge service](design/bridge.md) hosts independent sessions with one sandbox
ID each and deployment-resolved endpoints. gRPC control and SSH clients are
unauthenticated; one service host key is retained for the SSH handshake.

The cloud SDK adapter's private control protocol is separate from the original
gRPC bridge control transport. External OpenClaw retains its native SSH tool
protocol; embedded OpenClaw executes tools locally in the E2B guest. Neither
path proves cross-vendor E2B wire compatibility. First-output latency, detailed
Agent/tool resource attribution, and reproducible multi-cloud comparisons need
additional instrumentation and real execution evidence.

See the [deployment contract](design/deployment.md),
[Docker implementation](implementation/docker.md),
[Kubernetes implementation](implementation/kubernetes.md),
[SSH bridge implementation](implementation/ssh-bridges.md) for current boundaries.
