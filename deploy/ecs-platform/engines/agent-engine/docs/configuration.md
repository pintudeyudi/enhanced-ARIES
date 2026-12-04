# Experiment configuration

Start with the [quick start](quick-start.md) for a first run. This reference owns
profile field meanings, defaults, compatibility rules, and advanced examples.
The original `aries PROFILE.json` schema and validation live in
[pkg/config](../pkg/config/config.go) and
[deployment normalization](../pkg/config/deployment.go). The separate
`aries cloud` command uses [CloudConfig](../pkg/config/cloud.go), documented in
[E2B cloud workload profiles](#e2b-cloud-workload-profiles); other sections below
describe the original profile path unless stated otherwise. Available
implementations are summarized in [supported implementations](supported.md).
Builds, tests, deployments, and experiments run only on the designated remote
Linux ECS; local work is limited to editing and static review.

## Profile structure

Start from a checked-in [original profile](../profiles). JSON examples below are fragments
unless explicitly identified as complete files. Keep the remaining required
fields from your chosen profile.

| Field | Purpose |
| --- | --- |
| `name` | Experiment name used in run identity. |
| `versions_file` | Pinned benchmark repositories and harness images. |
| `overrides_file` | Optional resource/deadline overrides; `""` disables loading. |
| `benchmark` | Benchmark type, checkout root, selected task occurrences, and supported evaluator options. |
| `harness` | Agent implementation, mode, placement, and optional tool/model settings. |
| `sandbox.deployment` | Task runtime placement. |
| `bridge` | Paired tool adapter, managed deployment, and optional raw evidence retention. |
| `runtime` | Model service backend and external/managed ownership. |
| `model` | Served model ID, endpoint, and credential environment-variable name. |
| `execution` | Concurrency, looping, arrival schedule, optional explicit Goodput deadline. |
| `output_dir` | Private run output root; defaults to `runs`. |

`versions_file`, nonempty `overrides_file`, and managed SGLang's `config.file`
resolve relative to the profile. Run from the repository root for checked-in
profiles: benchmark roots, output paths, and arrival trace paths use the working
directory. Profiles reject unknown fields and trailing JSON; there is no merge
or inheritance layer. Never put credential values in profile JSON.

## E2B cloud workload profiles

This is a bounded coding-workload path, not another backend value for the
original profile schema. It reuses Runner's four roles: a fixed Python
`merge-ranges` coding benchmark, OpenClaw, an E2B ToolSandbox, and the matching
external or embedded ToolBridge. The independent verifier tests a captured
candidate in a fresh E2B sandbox. **Both A and B have passed independent acceptance
for live recording and recorded-timing replay in new E2B instances. B's
zero-added-wait replay and the separate model-protocol checks have also passed.**
Each accepted workload passed all 12 verifier tests and confirmed isolation and
cleanup. Additional A C1×2, B C1×2 and B C2×3 replay batches and bounded lifecycle
fault probes have passed; see the [actual results](architecture-guide.md#84-重复并发和故障路径的实际结果).
These small samples do not establish capacity or global critical-path attribution.
Use the
[ECS deployment guide](../deploy/e2b/README.md) for prerequisites, build/check
commands, SDK smoke, the five-run matrix, and cleanup evidence.

```text
aries cloud [--env-file PATH] [--tape FILE] PROFILE.json
```

Flags precede the profile argument. `cloud` rejects non-Linux execution.
`--tape FILE` replaces a replay profile's placeholder `model.tape_file`; the CLI
path resolves from the working directory. It does not convert a record profile
to replay. Without that override, `versions_file`, `model.tape_file`, and
`harness.ssh_client_path` resolve relative to the profile; `output_dir` uses the
working directory. Unknown fields and trailing JSON are rejected. Legacy
`benchmark`, `runtime`, `bridge`, deployment, override, and arrival-trace blocks
do not belong in this schema; cloud currently schedules a finite attempt count.

| Profile under `profiles/cloud/` | Placement and model behavior |
| --- | --- |
| [openclaw-e2b-external-record.json](../profiles/cloud/openclaw-e2b-external-record.json) | A: Agent in an ECS Docker container; real model recording. |
| [openclaw-e2b-embedded-record.json](../profiles/cloud/openclaw-e2b-embedded-record.json) | B: Agent and tools inside E2B; real model recording. |
| [openclaw-e2b-external-replay.json](../profiles/cloud/openclaw-e2b-external-replay.json) | A: strict replay of A's own tape, with recorded frame timing. |
| [openclaw-e2b-embedded-replay.json](../profiles/cloud/openclaw-e2b-embedded-replay.json) | B: strict replay of B's own tape, with recorded frame timing. |
| [openclaw-e2b-embedded-replay-zero.json](../profiles/cloud/openclaw-e2b-embedded-replay-zero.json) | B: strict replay without added model wait; transport and controller overhead remain. |

Each profile requests concurrency `1` and one attempt, a `5m` task timeout, and
a `1m` verifier timeout. A and B do not share tapes: placement, model ID, Harness
version, and complete request histories are checked. Replay still runs real
tools. A complete tape is model-protocol evidence, not a successful task score.

| Cloud field | Meaning and default |
| --- | --- |
| `agent_type`, `placement`, `sandbox_backend` | Required independent dimensions: `openclaw`, `external` or `embedded`, and `e2b-cloud` or experimental `huawei-agentsphere`. Huawei has not passed independent-verifier acceptance; see its restriction below. |
| `sandbox.adapter_url`, `template`, `token_env` | SDK adapter origin, fixed provider template, and credential variable name. E2B defaults: `ARIES_E2B_ADAPTER_URL` (or `http://127.0.0.1:8787`), `E2B_TEMPLATE_ID`, `ARIES_E2B_ADAPTER_TOKEN`. Huawei defaults: `ARIES_HUAWEI_ADAPTER_URL` (or `http://127.0.0.1:8788`), `HUAWEI_SANDBOX_TEMPLATE_ID`, `ARIES_HUAWEI_ADAPTER_TOKEN`. Explicit profile values take precedence; one provider never falls back to the other's environment. |
| `sandbox.timeout_seconds` | Provider TTL, defaulting to the configured maximum; this is distinct from task/verifier deadlines and cleanup confirmation. |
| `harness.openclaw_path`, `openclaw_version` | Absolute native executable and explicit version. Checked-in profiles use `/usr/local/bin/openclaw` and `2026.7.1`; the catalog image must be `ghcr.io/openclaw/openclaw:<version>`, optionally followed by a complete lowercase `@sha256:<digest>`. The version tag must match. |
| `harness.ssh_client_path`, `bridge_host`, `docker_socket` | A's Linux SSH helper, private ECS address reachable from the Docker Agent, and local Docker socket. `bridge_host` falls back to `ARIES_ECS_PRIVATE_IP`; B does not create a Docker Agent runtime. |
| `model.mode`, `tape_file`, `timing` | `record` or `replay`; replay requires a complete tape and `recorded`, `zero`, or `synthetic` timing. Record rejects replay-only fields. |
| `model.tool_call_id_dialect` | Omitted: exact response/request IDs. The supplied profiles explicitly select `openclaw-2026.7.1`, requiring that harness version. Recording and tape loading verify its bounded native ID conversion; raw requests/SSE and full-request replay comparison stay unchanged. Replay profile and tape must agree before cloud effects. |
| `model.id`, `base_url`, `api_key_env` | Explicit model ID, record upstream API root, and key variable name. Defaults use `DEEPSEEK_MODEL`, `DEEPSEEK_BASE_URL` (or `https://api.deepseek.com`), and `DEEPSEEK_API_KEY`. No model name is guessed. |
| `model.proxy_public_url`, `proxy_listen` | Public HTTPS origin from `ARIES_MODEL_PROXY_PUBLIC_URL`; public IP or DNS name, with no path, query, credentials, or fragment. IP deployment also sets the Caddy-only `ARIES_MODEL_PROXY_TLS_NAME` to the same bare IP for clients without SNI behind ECS NAT; see [deployment](../deploy/e2b/README.md). Listener is fixed to `127.0.0.1:8082` for the supplied Caddy wiring. |
| `model.max_turns`, `reasoning_effort` | Maximum recorded turns (default `32`, range `1..1024`) and optional validated model reasoning setting. `max_tokens`, `context_length`, and `temperature` overrides are currently rejected. |
| `model.synthetic_initial_delay`, `synthetic_frame_interval` | Positive Go durations only with `synthetic`; omitted values add no corresponding delay. Initial delay is at most `1h`, frame interval at most `1m`. |
| `execution.concurrency`, `attempts` | Finite scheduler capacity and planned occurrence count, default `1` each, further limited by the environment guards below. |
| `execution.task_timeout`, `verifier_timeout`, `goodput_deadline` | Positive Go durations; defaults `5m`, `1m`, and no Goodput SLO. These do not automatically extend provider TTL. |

For an archived A/B experiment, point both profiles' `versions_file` and the
[E2B template builder's](../adapters/e2b/template/README.md) `--versions-file` at
the same catalog containing the actual digest resolved on ECS. The external
Docker harness and template builder preserve that full reference. Existing
tag-only catalogs remain valid, but a version tag alone is not an immutable lock.

The public model API is fixed at `/v1/models` and `/v1/chat/completions`.
Runner generates a high-entropy bearer token per attempt and uses it to select
that attempt's Handler and cursor. Session binding never relies on a prompt or
request arrival order. OpenClaw retains the DeepSeek Chat Completions dialect
while its transport points at the proxy. A model-catalog preflight is not proof
that the real native tool/reasoning protocol has passed. The full-history,
retry, cancellation, and SSE contract is in [strict replay](implementation/model-replay.md).

Cloud A/B wiring also supplies native `WorkloadInputs`: the same fixed session key
and UUID for record/replay, `agents.defaults.envelopeTimestamp="off"`, and
`agents.defaults.skipBootstrap=true`. The bootstrap switch prevents automatic
creation of default workspace files and a Git repository; existing bootstrap
files may still be read. The fixed coding benchmark sets only its three public
files and task/parent directory mtimes to `1704067200` (2024-01-01 UTC) during
preparation. It retains atime, ownership, and modes; ctime, subsequent Agent
writes, and time-dependent commands remain outside this stabilization.
Each attempt still receives its own Gateway, private state, model bearer token
and random idempotency key. External placement requests container hostname
`aries-workload`; B's real recording and new-instance replay both observed
`e2b.local`. The implementation does not change guest hostname; subsequent
instances must still satisfy strict request matching. Ordinary
profiles omit these inputs. These are workload inputs, not model-request
normalization; existing tapes need recording again and strict matching is
unchanged. See [native input limits](implementation/model-replay.md#原生输入稳定性与实测边界).

Workstation SSH access is separate from the model proxy. The task-local
`.cache/ecs-ssh.py` can use `ARIES_ECS_SSH_PROXY=socks5://127.0.0.1:7890`, an explicit
existing local SOCKS5 endpoint; only that loopback address and a valid port are
accepted. It retains host-key verification and password askpass, with no
automatic route fallback. The setting is not forwarded to ECS services or
Sandbox/Agent environments. See [SSH and SCP setup](../deploy/e2b/README.md#先准备这些条件).

`--env-file` accepts a private regular file, rejects symlinks and group/other
permissions, and parses literal `KEY=value` assignments with whole-line comments
and matching single/double quotes. It performs no shell evaluation, interpolation,
or process-environment mutation. File keys take precedence over process
environment keys, including explicitly empty values; duplicate keys fail.
Cloud does not discover the legacy `DEEPSEEK_API.key` file. Compose's own
`--env-file` has different interpolation rules; follow the deployment guide.
Never stage the whole private file into a harness: only the SDK adapter needs
`E2B_API_KEY`, only the record proxy needs the upstream key, and the Agent receives
its temporary model-proxy token. Replay constructs no upstream client.

The separate Huawei Adapter consumes `HUAWEI_AGENTSPHERE_API_KEY`,
`HUAWEI_AGENTSPHERE_API_URL`, `HUAWEI_AGENTSPHERE_GATEWAY_URL`, and
`HUAWEI_SANDBOX_TEMPLATE_ID`. `HUAWEI_AGENTSPHERE_GATEWAY_ID` is a template
preparation input, not a Runner credential.
`HUAWEI_VERIFIER_TEMPLATE_ID` is a separate `TemplateID:BuildID` preparation
input for an operator-created VPC template with restricted outbound rules. It is
reserved for network-isolation verification; the current CLI, Adapter and Compose
do not consume it or treat it as proof that no-egress is enforced.
Optional ECS-only cloud-network preparation uses the Huawei SDK credential names
`HUAWEICLOUD_SDK_AK`, `HUAWEICLOUD_SDK_SK`, `HUAWEICLOUD_SDK_SECURITY_TOKEN`,
and `HUAWEICLOUD_SDK_PROJECT_ID`. Temporary AK/SK and the security token must be
provided together for the `cn-southwest-2` project. For permanent AK/SK downloaded
from the console, leave `HUAWEICLOUD_SDK_SECURITY_TOKEN` empty. These are IAM credentials,
not the AgentSphere API Key, and are not passed to Agent or runtime containers.
The current CLI, Adapter and Compose do not consume these preparation fields.
See [VPC authentication](https://support.huaweicloud.com/api-vpc/vpc_api00_0010.html).
The account's confirmed control-plane URL is
`https://agentsandbox.cn-southwest-2.myhuaweicloud.com`; the Gateway URL must
match the gateway bound to its template. Keep this key separate from `E2B_API_KEY`;
the Runner only receives `ARIES_HUAWEI_ADAPTER_TOKEN` for its internal Adapter.
Huawei uses a separate SDK environment and state volume. It checks the Adapter's
provider before allocation and preserves the provider in creation evidence.

The experimental [Huawei profile](../profiles/cloud/openclaw-agentsphere-embedded-record.json)
uses the same coding case and verifier. Effective no-egress networking remains
unverified: Huawei rejects `allow_internet_access=false` before allocation with
`422 network_isolation_unsupported`, including independent-verifier requests.
This must remain a non-successful verification result, never a skipped evaluation
counted as validated throughput. Basic compatibility probes do not prove a full
OpenClaw workload. See [Huawei deployment](../deploy/agentsphere/README.md).
The API/runtime/image ENVD version discrepancy is a deferred issue and does not
itself block capability-based integration.

Image publication preparation also reserves `HUAWEI_SWR_REGISTRY` (registry
hostname only) and `HUAWEI_SWR_NAMESPACE` (an existing SWR organization).
Publication first uses existing ECS registry authentication and must verify
push permission for that organization. Alternatively, keep the console-generated
temporary login command in private `HUAWEI_SWR_LOGIN_COMMAND`; publication
preparation parses its login arguments and uses password stdin on ECS, without
executing the field through a shell or exposing the password in process arguments.
The command is a secret, not a registry hostname. An optional
`HUAWEI_SWR_EXPIRES_AT` records the temporary credential's expiry as an ISO 8601
timestamp with timezone. These are not consumed by the CLI, adapter, or Compose.
Keep these settings in the private workstation env file until an ECS publication
step needs them. Never forward registry credentials to Agent or Sandbox
processes. Registry authentication and the AgentSphere API key serve separate APIs. AgentSphere's
permission to pull a private image must be checked separately from ECS push
authentication.

| Environment guard | Default | Enforced by |
| --- | --- | --- |
| `ARIES_MAX_CONCURRENCY` | `1` | Cloud profile validation. |
| `ARIES_MAX_ATTEMPTS` | `2` per run | Cloud profile validation; not a requested attempt count. |
| `ARIES_SANDBOX_TIMEOUT_SECONDS` | `600` | Cloud TTL validation and the deployed SDK adapter's maximum. |
| `ARIES_MAX_SANDBOXES` | `4` live/uncertain | SDK adapter, supplied by Compose. |
| `ARIES_GOODPUT_DEADLINE_SECONDS` | Unset | Optional explicit SLO when the profile omits `execution.goodput_deadline`. |

A completed coding attempt normally uses a task sandbox and an independent
verification sandbox. All five conditions normally require ten creations, plus
the separate SDK smoke and template boot/verification sandboxes. The adapter
persists creation attempts, including failed/uncertain ones, for accounting;
there is no cumulative creation limit. Preserve the ownership ledger across
restarts and resolve uncertain allocations or cleanup before creating more.

Goodput requires an explicit deadline, a stable candidate capture timestamp,
positive isolation, and a final independent verifier PASS. Its deadline uses
scheduled arrival to stable artifact capture; verification may finish later.
The rate denominator includes admission and drain. Cleanup and model-session
outcomes remain separate evidence. Missing artifact evidence, failed/disabled
verification, and absent SLOs do not become successful Goodput samples. Failed,
canceled, timed-out, and unstarted planned attempts remain in the accounting.

Both placements require a dedicated `aries-agent` UID 60000, no preexisting
processes for that UID, root control, and writable root-owned cgroup v2 with
`cgroup.kill`. B also needs the pinned OpenClaw/Node installed outside Agent-writeable
paths; the coding task requires Python 3 and pytest. A generic E2B template is
not presumed to qualify. Missing isolation capabilities fail as unsupported;
transport cancellation or TTL expiry alone does not prove stop/revocation.
See [template and shutdown requirements](../pkg/harness/openclawcloud/README.md#template-and-shutdown-requirements).

## Resource and timeout overrides

The five-task profile additionally references
`configs/runtime-overrides.json` relative to the profile. Its sparse
`harness_resources` and `agent_sandbox_resources` blocks apply only to their
respective containers and may specify different CPU and memory limits. A fresh
evaluation sandbox, such as SWE-bench Pro's, uses the task's own resources.

- In `harness_resources`, an omitted or zero `cpu` or `memory_mb` is unlimited.
- In `agent_sandbox_resources`, an omitted `cpu` or `memory_mb` keeps the task's
  declared value, and a zero one is unlimited.

Neither block inherits from the other.

The independent `agent_timeout_seconds` field changes only the agent deadline.
The independent `verifier_timeout_floor_seconds` field raises a Terminal-Bench
task's evaluation budget to at least that many seconds and never lowers one.
It covers the entire verifier command, including dependency installation and
test execution, and leaves the agent deadline unchanged. Some task test scripts
exhaust a short declared budget while installing dependencies.

For example, an overrides file containing the following sets a 900-second
minimum verifier budget:

```json
{
  "verifier_timeout_floor_seconds": 900
}
```

Report the configured floor with benchmark results and use the same verifier
budget policy across compared runs.

Every checked-in original profile explicitly contains `overrides_file`; the one-task
profile uses `""`, which disables override loading without opening a file.
Profiles and nonempty referenced override files reject unknown fields and
trailing JSON; there is no profile merge or inheritance layer. SGLang is the
exception only for its separate native launch configuration, described below.

### Paper-reproduction profiles

`profiles/experiments/` holds the twenty-task OpenClaw and Hermes profiles for
Terminal-Bench 2, SWE-Bench Pro, and Deep Research Bench used to reproduce the
paper. They run at concurrency 1 and share
`profiles/experiments/no-limits-overrides.json`, which sets `cpu` and
`memory_mb` to `0` in both `harness_resources` and `agent_sandbox_resources`,
so neither container has a CPU or memory limit, and sets
`agent_timeout_seconds` to 3600, a one-hour agent deadline. Run them from the
repository root, as with the other profiles.

## Deployment configuration

Original profiles select harness identity and placement separately. The
`embedded` rejection below concerns legacy `bridge.mode`, not cloud's separate
top-level `placement: "embedded"`:

```json
{
  "harness": {
    "type": "hermes",
    "deployment": {
      "backend": "docker",
      "docker": { "socket": "/var/run/docker.sock" }
    }
  },
  "sandbox": {
    "deployment": {
      "backend": "docker",
      "docker": { "socket": "/var/run/docker.sock" }
    }
  },
  "bridge": {
    "type": "hermes-ssh",
    "mode": "managed",
    "deployment": { "backend": "docker" }
  }
}
```

This is a profile fragment; keep the benchmark, model, runtime, and other
settings from a complete checked-in profile. OpenClaw uses `harness.type:
"openclaw"` with `bridge.type: "openclaw-ssh"`. Pairing is checked independently
of placement.

The separate blocks express independent component placement, so the schema does
not require a future harness and sandbox to share a deployment implementation.
They do not establish support for mixed backends today. A heterogeneous setup
will also need compatible connectivity, identity, isolation, and cleanup semantics;
see the [deployment contract](design/deployment.md).

For Docker placement, both components must use the same local daemon. `socket`
accepts an absolute Unix socket path or `unix:///absolute/path`; normalization
cleans the path before comparing the two settings. Remote Docker endpoints are
rejected. Image preparation and resource monitoring use the selected socket.
The supported topology is native Linux Docker with one network and bridge service
per run. Every live sandbox has its own bridge session/listener and unique service
name, including repeated task IDs. Fresh evaluation sandboxes borrow the same
network. Effective network policy is `shared-egress`, recorded in run infrastructure;
benchmark `AllowNetwork` declarations remain metadata. Docker has no
network-per-task option. See the [bridge contract](design/bridge.md).

Compatibility normalization supplies Docker with `/var/run/docker.sock` for omitted
harness/sandbox deployment blocks. An omitted bridge mode becomes `managed`, and
an omitted bridge deployment becomes `docker`. Explicit `embedded` mode now
fails with a migration message; update it to `managed` and choose placement
explicitly. `external` remains unsupported. Legacy `sandbox.type: "docker"`
still maps to Docker deployment; conflicting explicit settings are rejected.

With Docker placement, `bridge.deployment.backend` is `docker`. Bridges run in a separate container
on the run network and use the same local daemon as the sandbox. Composition
supplies the required Docker socket mount explicitly; component labels do not
grant access. The harness and sandbox never receive that socket. The bridge has daemon authority
like Runner, even though each session's execution adapter validates one fixed target.

The bridge runtime runs `aries-bridge` from the same build as `aries-ssh-client`.
`make build` produces both alongside Runner. `make bridge-image` builds the Docker
image containing only `aries-bridge`, using `bridge.image` and `bridge.base_image`
from the version catalog. Runner stages the separate `aries-ssh-client` binary
directly into the OpenClaw harness; the bridge container does not need that client.
For the Kubernetes backend, `make k8s-images` builds the bridge on
`bridge.kubernetes_base_image` instead, which supplies `kubectl`; bump it with
the Kubernetes version the pinned Invitro installs.
Image preparation uses the selected daemon. Checked-in Docker bridge examples
include [Hermes](../profiles/hermes-tb2-fix-git-deepseek.json) and
[OpenClaw](../profiles/openclaw-tb2-fix-git-deepseek.json).

### Kubernetes deployment

`backend: "kubernetes"` places each runtime as a pod. ARIES reaches the cluster
through `kubectl` and the context it resolves. Harness, sandbox and bridge must
all select this backend and the same namespace; mixed compositions are rejected.

```json
{
  "harness": {
    "type": "hermes",
    "deployment": {
      "backend": "kubernetes",
      "kubernetes": { "namespace": "aries", "images": { "aries-local/hermes": "ghcr.io/hyscale-lab/aries-hermes" } }
    }
  },
  "sandbox": {
    "deployment": {
      "backend": "kubernetes",
      "kubernetes": { "namespace": "aries", "pod_cidr": "192.168.0.0/16", "service_cidr": "10.96.0.0/12" }
    }
  },
  "bridge": {
    "type": "hermes-ssh",
    "deployment": {
      "backend": "kubernetes",
      "kubernetes": { "namespace": "aries", "service_account": "aries-bridge", "images": { "aries-bridge": "ghcr.io/hyscale-lab/aries-bridge" } }
    }
  }
}
```

| Field | Applies to | Meaning |
| --- | --- | --- |
| `namespace` | all | Namespace for every pod and policy. Defaults to `aries`; must match across the three blocks. |
| `node_selector` | all | Labels a node must carry to host the pods, for example `{"loader-nodetype": "worker"}`. Unset leaves pods unpinned. |
| `pod_cidr`, `service_cidr` | sandbox | Cluster networks a network-allowed sandbox is kept off. Unset leaves that egress open. |
| `prometheus_url` | sandbox | Prometheus server that pod resource measurements are read from, reachable from where ARIES runs. Unset records measurements as unsupported. |
| `service_account` | bridge | Account the bridge pod uses to exec into sandbox pods. Defaults to `aries-bridge`. |
| `image_pull_secret` | all | Registry credential Secret in the namespace. |
| `images` | all | Maps an image ARIES builds locally to the reference the cluster pulls. A key without a tag maps the repository and keeps the requested tag. |

The cluster pulls images, so `aries setup` builds nothing for this backend: the
bridge image and the derived Hermes image must already be published;
`make k8s-images` builds and pushes both (see
[publishing the images](../k8s/README.md#3-publish-the-images-the-cluster-pulls)). Each
sandbox gets its own NetworkPolicy and the effective run policy is
`per-sandbox-policy`. Task images that need per-command UID/GID switching, such
as SWE-bench Pro, must start as root and provide `setpriv` from `util-linux`;
the upstream SWE-bench Pro images already do, so it needs no extra step.
Checked-in examples are
[Hermes](../profiles/kubernetes/hermes-tb2-fix-git-deepseek-k8s-pods.json) and
[OpenClaw](../profiles/kubernetes/openclaw-tb2-fix-git-deepseek-k8s-pods.json). See the
[Kubernetes implementation](implementation/kubernetes.md) for its constraints
and [`k8s/`](../k8s/README.md) for cluster setup.

Bridge addresses come from deployment resolution, not profile fields. Plaintext,
unauthenticated gRPC control and harness-facing SSH use separate endpoints.
Control has no TLS certificates or bearer tokens. SSH accepts unauthenticated
clients, retaining one in-memory service host key for the handshake. No SSH client
keys or known-hosts files are staged. The shared service creates a dynamic listener
per sandbox and deployment resolves its harness-reachable endpoint. Runner
explicitly releases each sandbox session; run cleanup removes the service.
There are no leases or renewal timers. Control health alone does not establish
session readiness.

## Preparation and task selection

Running a profile automatically loads `configs/versions.json`, creates or
verifies the pinned Terminal-Bench checkout at `.cache/terminal-bench-2-1`, reads
each selected task's explicit Docker image tag from its `task.toml`, and pulls
only the configured harness image plus those selected images through the
Docker Go SDK for Docker placement. For Hermes it then builds, once, the local image that adds the
`hermes-otel` plugin pinned by `hermes.otel_plugin`. Preparation
happens before the run directory is created, a managed runtime is started,
model weights load, an external endpoint is contacted, or task work is
admitted. The Terminal-Bench Git revision and explicitly tagged OpenClaw image
(with an optional full SHA256 digest) remain in the selected `versions_file`,
alongside the tag-pinned Hermes image and
the `hermes-otel` plugin's repository, release, and 40-character revision; task
image digests are not duplicated there.
Preparation is safe to repeat and refuses to replace a checkout at another
revision.

For an optional prewarm, `setup` performs only profile/backend validation and
the same benchmark/image preparation. It does not contact an external model
service, start managed SGLang, load model weights, create a run directory, or
admit tasks:

```sh
make setup
make setup PROFILE=profiles/openclaw-tb2-five-deepseek.json
make setup PROFILE=profiles/openclaw-tb2-fix-git-sglang.json
```

The normal Make workflow is direct run:

```sh
make run
make run PROFILE=profiles/openclaw-tb2-five-deepseek.json
```

To run another subset from the pinned revision, copy either profile and replace
`benchmark.tasks` with the desired task directory names. ARIES preserves the
listed order and repeated entries. Set positive `execution.concurrency` to
bound parallel occurrences. Add a positive Go duration such as `"30m"` as
`execution.loop_duration` to repeat the list until admissions close; admitted
work is always drained. ARIES loads each task's explicit tagged image directly from that
task's `task.toml`; no version-catalog or Go code change is required.

Set `execution.goodput_deadline` to an explicit positive Go duration (for example
`"30s"`) to calculate SLO Goodput. The deadline runs from scheduled arrival to
proven stable candidate capture, with independent verification required to count
success. It is not inferred from the agent timeout. Omit the field to omit
Goodput. See [attempt accounting](run-results.md#attempt-accounting-and-verified-throughput)
for the distinct throughput counts and evidence requirements.

## Replay task arrivals

An arrival trace schedules task occurrences at offsets from the start of task
scheduling, after benchmark/image preparation and model preflight. Scheduling
happens outside the harness, so it works with any benchmark, harness, and mode
listed in [supported implementations](supported.md). Keep the rest of an
existing profile unchanged.

For example, save this trace as `.cache/arrivals.json` (create `.cache` first):

```json
{
  "trace_id": "fix-git-replay",
  "base_rate_per_min": 1.0,
  "arrivals": [
    {"t": 0, "traj": "fix-git"},
    {"t": 60, "traj": "fix-git"},
    {"t": 180, "traj": "fix-git"}
  ]
}
```

`trace_id` is optional descriptive metadata. `base_rate_per_min` is the positive
reference rate. Each `t` is an offset in seconds, not a delay from the previous
entry; `traj` is the exact logical task ID from `benchmark.tasks`. Selected
offsets must be zero or positive and fit Go's `time.Duration` after scaling. The
trace must contain at least one arrival. Extra metadata fields are accepted in
the trace; the experiment profile still rejects unknown fields.

Copy the one-task profile, replace its `execution` block, and set
`benchmark.tasks` as follows (these are profile fragments):

```sh
cp profiles/openclaw-tb2-fix-git-deepseek.json .cache/arrival-demo.json
```

```json
{
  "execution": {
    "concurrency": 3,
    "arrivals_file": ".cache/arrivals.json",
    "arrival_rate_per_min": 2.0
  },
  "benchmark": {
    "tasks": ["fix-git", "fix-git", "fix-git"]
  }
}
```

Keep the other fields from the copied profile. From the repository root, after
configuring the model credential in [model backends](#model-backends), run:

```sh
./bin/aries .cache/arrival-demo.json
```

Relative `arrivals_file` paths resolve from the command's working directory,
not the profile directory. The copied profile's `../configs/versions.json`
continues to resolve relative to `.cache/arrival-demo.json`. Both
`arrivals_file` and a finite, positive `arrival_rate_per_min` must be set
together; omit `loop_duration` because a trace cannot be combined with looping.

The scheduler uses `offset = t * base_rate_per_min / arrival_rate_per_min`.
The example therefore schedules three independent `fix-git` occurrences at
0, 30, and 90 seconds. It replays the supplied offsets; it does not generate a
Poisson stream or guarantee a measured throughput of two tasks per minute.
For each task, its k-th occurrence in `benchmark.tasks` selects its k-th entry
in trace file order. Missing occurrences fail the run; unused trace entries
are ignored. Selected occurrences are then sorted by scaled offset, preserving
profile order for ties. This schedule order determines occurrence IDs and
result order, regardless of completion order.

`execution.concurrency` still caps active occurrences, including evaluation
and cleanup. A full pool delays admission and can make later arrivals overdue;
they run as capacity becomes available instead of being dropped. Choose enough
capacity for the intended overlap (three guarantees a free slot for each
arrival in this example). Cancellation stops further admissions and drains
admitted work through lifecycle cleanup.

Each task's `started_at` in `run-result.json` records when its Runner task
lifecycle began, after occurrence construction, observer startup, and task
loading, but before sandbox startup. It is neither the planned arrival time
nor the first model request time. Starts can be delayed by capacity or setup;
scheduling is not a hard realtime guarantee. Trace contents are loaded during
`run` after model preflight, so `setup` alone does not validate them.

## Model backends

`runtime.mode` states whether ARIES owns a model-server process: an `external`
endpoint is validated but never started, configured, or stopped, and a
`managed` process is owned for the run. `runtime.backend` names the kind of
service behind the endpoint, which selects the preflight and the provider each
harness renders; it is not a runtime ARIES prepares. The supported combinations
are:

| Backend | Mode | `runtime.config` | Process owner |
| --- | --- | --- | --- |
| `deepseek` | `external` | Must be omitted | DeepSeek |
| `sglang` | `external` | Optional `file` accepted but ignored | User |
| `sglang` | `managed` | `file`, `executable`, `startup_timeout`, `stop_timeout` | ARIES |
| `openai` | `external` | Must be omitted | User |

DeepSeek and `openai` are external only. SGLang supports both modes.

HTTP model endpoints are a trusted-local exception. The checked-in HTTP
examples use the non-secret `unused-local-token` placeholder and are suitable
only when the endpoint and network are under your control. Never send a real
API key over HTTP; use an HTTPS endpoint for a remote or credentialed service.
This is an operator requirement: current URL validation does not enforce
locality. See the [transport-policy gap](implementation/model-runtime.md#implementation-gap-http-transport-policy).

### Reasoning effort

Set `model.reasoning_effort` to control the harness model in either OpenClaw or
Hermes. For example, add `"reasoning_effort": "low"` to the existing `model` block.
Use `"off"` (or the OpenAI spelling `"none"`) to disable reasoning.

| Backend | Explicit values | Request mapping |
| --- | --- | --- |
| `openai`, `sglang` | `off`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | Chat Completions `reasoning_effort`; `off` becomes `none` |
| `deepseek` | `off`, `none`, `low`, `high`, `max` | `thinking.type` disables/enables thinking; enabled requests include the exact effort |

Model support varies: accepting a profile does not prove that an endpoint supports
that effort. ARIES does not silently translate one enabled effort into another.
DeepSeek's noncanonical effort aliases are rejected. Explicit settings conflict
with `thinking`, `reasoning`, or `reasoning_effort` in `harness.hermes.extra_body`.

Omitting the field preserves existing harness behavior. OpenClaw asks its Gateway
for thinking off for the official DeepSeek Flash/V4 models; Hermes leaves reasoning
to its native/provider defaults. Set the field explicitly for comparable runs.
The generated private `openclaw.json` or Hermes `config.yaml` records the request
configuration; it does not prove the provider honored it.

This field controls the main agent model, including voice-transcribed tasks and
OpenClaw realtime agent consultations. `harness.realtime.reasoning_effort` remains
the separate Talk setting. Configure judge reasoning independently under
`benchmark.judge.reasoning_effort`; FACT settings remain unchanged.

Both harnesses currently use Chat Completions. GPT-6 Luna supports tool calls on
that API only with `none`; reasoning with tools requires Responses API support.
See the [OpenAI model documentation](https://developers.openai.com/api/docs/models/gpt-6-luna)
and [DeepSeek thinking guide](https://api-docs.deepseek.com/guides/thinking_mode/).

### External DeepSeek

The checked-in DeepSeek profile uses:

```json
{
  "runtime": {
    "backend": "deepseek",
    "mode": "external"
  },
  "model": {
    "base_url": "https://api.deepseek.com",
    "api_key_env": "DEEPSEEK_API_KEY",
    "id": "deepseek-flash",
    "reasoning_effort": "low"
  }
}
```

Do not add a `runtime.config` object for DeepSeek. ARIES performs model
preflight and configures OpenClaw, but it does not manage the remote service.

The preferred source for `./bin/aries` is the ignored repository-root file
`DEEPSEEK_API.key`:

```sh
umask 077
read -r -s -p "DeepSeek API key: " aries_key; printf '\n'
printf '%s\n' "$aries_key" > DEEPSEEK_API.key
unset aries_key
chmod 600 DEEPSEEK_API.key
```

The file must be a current-user-owned, regular, non-symlink file with owner
read access, no group or world permissions, and one nonempty line. Modes `0400`
and `0600` are both valid. ARIES never writes the value to JSON, logs, Docker
metadata, or results.

If that repository-local file is unavailable, including when the binary is
installed elsewhere, ARIES reads `DEEPSEEK_API_KEY` from the environment. If a
repository-local file exists but is invalid, ARIES fails closed rather than
falling back.

This file convenience is not limited to a DeepSeek-backed harness: it also
applies whenever a benchmark's `judge` block is genuinely official DeepSeek
(`provider: "deepseek"`, `base_url: "https://api.deepseek.com"`, and a
supported model), even if `runtime.backend` is `sglang` — e.g. SWE-Atlas QA's
`profiles/openclaw-sweatlasqa-smoke1-sglang.json`, which runs its agent
against a local SGLang server but grades with a DeepSeek judge. Any other
credential (SGLang's own `api_key_env`, for instance) is always read from the
environment regardless.

Use the model ID in the checked-in profile or one accepted by the selected
backend and returned by its catalog. Preflight requires an exact match; a model
alias is not inferred from a similar name. The [DeepSeek preflight](../internal/app/preflight.go)
defines ARIES's accepted IDs. Provider availability is checked at run time.

### External SGLang

External SGLang is started and configured by the user. The checked-in profile
references `configs/sglang/qwen3-8b-local.yaml`, which can be passed to SGLang's
native `--config` option. ARIES does not read that file in external mode; it
checks the configured endpoint and served model. Native YAML and GPU topology
validation apply only to [managed SGLang](#managed-sglang).

Copy the profile before changing its endpoint:

```sh
mkdir -p .cache
cp profiles/openclaw-tb2-fix-git-sglang.json \
  .cache/openclaw-tb2-fix-git-sglang.json
```

Replace `model.base_url` in the copy with an endpoint ending exactly in `/v1`.
The checked-in `sglang.local` hostname is a placeholder: the configured
hostname or address must resolve and be reachable from both the ARIES host and
OpenClaw containers. Use HTTP only for a trusted local endpoint with the
non-secret placeholder below; use HTTPS for a remote or credentialed service.

The checked-in profile uses the following external runtime and model settings:

```json
{
  "runtime": {
    "backend": "sglang",
    "mode": "external",
    "config": {
      "file": "../configs/sglang/qwen3-8b-local.yaml"
    }
  },
  "model": {
    "base_url": "http://sglang.local:30000/v1",
    "api_key_env": "SGLANG_API_KEY",
    "id": "Qwen/Qwen3-8B"
  }
}
```

External SGLang mode needs no `runtime.config`. An optional `config.file` is
accepted for existing profiles but is not read or validated; `executable`,
`startup_timeout`, and `stop_timeout` are rejected because ARIES does not own
that process. Start SGLang separately; for example, this exposes GPU0 to the
server:

```sh
CUDA_VISIBLE_DEVICES=0 /absolute/path/to/venv/bin/python \
  -m sglang.launch_server \
  --config configs/sglang/qwen3-8b-local.yaml
```

In the shell that runs ARIES, set the environment variable named by
`model.api_key_env`. An unauthenticated endpoint still needs a nonempty
placeholder because OpenClaw and model preflight require the configured
credential:

```sh
export SGLANG_API_KEY=unused-local-token
./bin/aries .cache/openclaw-tb2-fix-git-sglang.json
```

### External OpenAI-compatible server

`runtime.backend: "openai"` accepts any server that speaks the OpenAI chat
completions API and lists its models at `/v1/models`: vLLM, `llama.cpp`, a
gateway, or a hosted endpoint. ARIES never starts, configures, or stops the
server. Before the run it makes one bounded `/v1/models` request and confirms
that `model.id` is served. `runtime.config` must be omitted.

The checked-in profile targets a vLLM server:

```json
{
  "runtime": {
    "backend": "openai",
    "mode": "external"
  },
  "model": {
    "base_url": "http://vllm.local:8000/v1",
    "api_key_env": "VLLM_API_KEY",
    "id": "Qwen/Qwen3.6-35B-A3B-FP8"
  }
}
```

Create a local copy:

```sh
mkdir -p .cache
cp profiles/hermes-tb2-fix-git-vllm.json .cache/hermes-tb2-fix-git-vllm.json
```

In the copy, set `model.base_url` to an endpoint that ends exactly in
`/v1` and `model.id` to the name the server reports. The checked-in
`http://vllm.local:8000/v1` value is a trusted-local placeholder; the address
must resolve from the ARIES host and from the harness containers. Use HTTPS for
a remote or credentialed server. Start the server yourself, for example:

```sh
vllm serve Qwen/Qwen3.6-35B-A3B-FP8 --port 8000 \
  --served-model-name Qwen/Qwen3.6-35B-A3B-FP8
```

For this trusted-local HTTP example, use the non-secret placeholder credential:

```sh
export VLLM_API_KEY=unused-local-token
./bin/aries .cache/hermes-tb2-fix-git-vllm.json
```

Hermes has no `sglang` or plain `openai` provider, so for both backends ARIES
renders Hermes's generic `custom` provider, which routes to `model.base_url`.
OpenClaw receives the server as a `models.providers` entry named `aries`.

### Scripted mock model

`bin/aries-mock-model` serves fixed tool calls and a final response through
`GET /v1/models` and `POST /v1/chat/completions` (JSON or SSE). Use the existing
`openai` backend in `external` mode; omit `runtime.config`. This exercises the
real harness, bridge, sandbox, and benchmark verifier without model inference.
It is a development workload, not a model-capability benchmark.

The [Hermes example profile](../profiles/hermes-tb2-fix-git-mock.json) uses the
[sandbox probe fixture](../configs/mock/hermes-sandbox-probe.json), disables
compaction and subagents, and writes to `runs-mock/`. Its two steps inspect the
environment and exercise file I/O. They do not solve `fix-git` or guarantee reward `1`;
the task's real verifier still runs. Benchmark data, images, and Docker remain
required as in the [quick start](quick-start.md#prerequisites).

Build and inspect the fixture's served model ID:

```sh
make build
./bin/aries-mock-model --fixture configs/mock/hermes-sandbox-probe.json --print-model
```

The default listener is `127.0.0.1:8000`, suitable for host-only requests. For
harness containers, explicitly bind an address they can reach. On the trusted
local host used for the Docker run, start the server in a separate terminal:

```sh
./bin/aries-mock-model \
  --fixture configs/mock/hermes-sandbox-probe.json \
  --listen 0.0.0.0:8000
```

The server does not authenticate requests. Keep it on a trusted private network;
use an HTTPS frontend for access across machines. The placeholder credential
below satisfies ARIES's non-empty credential requirement and provides no access
control. ARIES neither starts nor stops this external process; stop it with
Ctrl-C after the run.

Copy the example profile:

```sh
mkdir -p .cache
cp profiles/hermes-tb2-fix-git-mock.json .cache/hermes-tb2-fix-git-mock.json
```

In the copy, set `model.base_url` to `http://PRIVATE_HOST_IP:8000/v1`, using an
address reachable from both the ARIES host and the harness containers.
`127.0.0.1` inside a container identifies that container, not the mock server.
Set `model.id` to the exact `--print-model` output, then run:

```sh
export ARIES_MOCK_API_KEY=aries-mock
./bin/aries .cache/hermes-tb2-fix-git-mock.json
```

Each fixture defines one workload: `name`, the offered `tool`, a case-sensitive
`prompt_contains` substring, `response_delay_ms`, ordered `steps`, and
`final_response`. Each step supplies the exact tool `arguments` (for the Hermes
terminal tool, an object containing `command`) and an `output_contains` check.
Use 1–48 lowercase letters, digits, or hyphens for `name`, starting with a letter
or digit. `response_delay_ms` is 0–60000 and delays each valid response before
JSON or SSE output; it does not simulate token-by-token generation.
Requests must contain one user task after any initial system/developer messages,
then complete alternating assistant/tool pairs. The endpoint emits one tool call
per step and validates tool names, arguments, call IDs, and expected output. It
derives progress from that history, with no shared session counter. Follow-up
user messages, background-command polling, and auxiliary requests without the
fixture tool are unsupported. Use short synchronous commands and one matching
workload per endpoint. Keep compaction and subagents disabled: fully discarded
history cannot be distinguished from a new request, so the server cannot detect
every history reset.

The model ID is `aries-mock-<name>-<hash>`, where `hash` is the first 12 hex
characters of the SHA-256 of the original fixture bytes. Startup logs include
the full hash. Editing commands, response delay, or even JSON whitespace changes
the ID; rerun `--print-model` and update the profile. Keep the exact fixture and
full hash with the run evidence. The server supplies no synthetic token usage.

For infrastructure comparisons, replace the probe with a fixed representative
workload and hold the fixture, harness version, region, resources, and concurrency
constant. Removing inference does not remove other experimental differences;
see [interpreting mock runs](run-results.md#scripted-mock-runs).
Prefer verifier-based tasks such as Terminal-Bench 2. An LLM judge must use an
explicit independent model, not inherit the mock endpoint; in particular,
Deep Research Bench otherwise defaults its judge identity to the main model.
This model endpoint does not add a cloud or E2B sandbox provider.

### Managed SGLang

To let ARIES own one SGLang process for the entire profile run, use the
following runtime and model settings in the copied profile:

```json
{
  "runtime": {
    "backend": "sglang",
    "mode": "managed",
    "config": {
      "file": "../configs/sglang/qwen3-8b-local.yaml",
      "executable": "/absolute/path/to/venv/bin/python",
      "startup_timeout": "15m",
      "stop_timeout": "1m",
      "gpu_indices": [0]
    }
  },
  "model": {
    "base_url": "http://sglang.local:30000/v1",
    "api_key_env": "SGLANG_API_KEY",
    "id": "Qwen/Qwen3-8B"
  }
}
```

`file`, `executable`, `startup_timeout`, and `stop_timeout` are required. `file` is resolved
relative to the profile, `executable` must identify the Python executable from
the SGLang environment, and both timeout values must be positive Go durations.
`model.base_url` must use the YAML port and end exactly in `/v1`;
`model.id` must equal the YAML `served-model-name`; and `model.api_key_env`
names the environment variable read by ARIES and rendered into OpenClaw.

ARIES passes the native YAML file to SGLang unchanged. It checks the endpoint
settings and GPU topology it consumes, while SGLang validates its other options.
Use full names for these checked fields: for example, `tensor-parallel-size`,
`pipeline-parallel-size`, `data-parallel-size`, and `expert-parallel-size`.
Aliases such as `tp-size` or `tp`, and abbreviations of checked fields, are
rejected before startup so native execution and GPU measurement cannot disagree
because they read different spellings of the same setting.
ARIES also rejects option keys containing `=`. Scalar values and list items
starting with `-` must be numeric, so they cannot introduce command-line options
that override the checked settings.
Negative numeric values such as `chunked-prefill-size: -1` pass through for
SGLang to validate; endpoint and GPU topology limits remain enforced by ARIES.
For example, `enable-metrics`, quantization, context length, memory settings, and
parser options use SGLang's own configuration and defaults.

`runtime.config.gpu_indices` is optional and valid only for managed SGLang.
For YAML `device: cuda`, ARIES derives the number of local workers from the
tensor, pipeline, and multi-node topology and selects physical devices
`[0, ..., N-1]` when the field is omitted.
Ordinary data parallelism replicates workers; DP attention, expert, MoE data,
and attention-context parallelism partition the TP workers instead. An
explicit list must contain exactly `N` unique, non-negative indices. ARIES uses
the resolved list for both the child's `CUDA_VISIBLE_DEVICES` and NVIDIA
sampling. An unsupported or inconsistent topology fails before runtime or
monitor side effects.

Do not start `sglang.launch_server` separately in this mode. ARIES passes the
referenced YAML using the exact arguments
`-m sglang.launch_server --config <file>`, waits up to `startup_timeout` for
`/health`, and then requires exact model discovery at `/v1/models`. It retains
the child output in mode-0600 `sglang/stdout.log` and `sglang/stderr.log`, stops
the process group after all admitted tasks drain, and uses `stop_timeout` as
the graceful TERM budget before forced cleanup.

The configured credential variable is available to ARIES and OpenClaw but is
removed from the managed SGLang child's environment:

```sh
export SGLANG_API_KEY=unused-local-token
./bin/aries .cache/openclaw-tb2-fix-git-sglang.json
```

ARIES does not install SGLang or models or configure the network path shared by
the host and containers.

## Harness settings

The Hermes profile is the same run with a different harness, so it needs the
[DeepSeek credential](#external-deepseek) and no extra setup:

```sh
./bin/aries profiles/hermes-tb2-fix-git-deepseek.json
```

Hermes supports text and [voice-transcribe](voice_mode.md). Preparation builds
a local image from the pinned upstream one with only the `hermes-otel` plugin
added, once per machine (the first build needs GitHub and PyPI access and takes
about 20 seconds), and Hermes runs it. It is paired
with `bridge.type: "hermes-ssh"`; the two values must match, and a crossed pair
is rejected before the run starts. Hermes issues every tool call as `bash -c`,
so the task image must provide `/bin/bash`. Its `~/.hermes` file sync is refused by
the bridge to keep the evaluated sandbox free of harness scaffold and
credentials; Hermes logs one `file_sync: sync failed` warning and continues.

Hermes reserves environment names beginning with `API_SERVER_` for its Gateway.
Do not use them as `model.api_key_env` or MCP `secret_env` source names. MCP
child environment names may still use that prefix with a different source.

Artifacts land under `<run>/<task>/harness/`: the redacted `config.yaml`, the
native Gateway's `gateway-output.txt`, `session-outcome.json`, `container.log`, and the
exported message-level trajectory at `telemetry/sessions.jsonl`, and
`telemetry/otel-spans.jsonl`: tool, model, and API spans with call IDs and wall-clock
start/end times. An image without the plugin leaves no spans file.

### Hermes context window, compaction, and request extra body

Three optional profile blocks reach the rendered Hermes `config.yaml`. Each is
Hermes-only and is rejected under another harness. A profile without them
renders the same file as before.

- `model.context_length`, `model.max_tokens`, and `model.temperature` set the
  window Hermes's compressor reasons about and the request sampling.
  Temperature (including `0.0`) requires the `sglang` or `openai` backend;
  ARIES places it in the custom provider's request `extra_body`, because the
  request body carries the configured temperature explicitly.
  Setting both `model.temperature` and `harness.hermes.extra_body.temperature`
  is rejected. Native DeepSeek temperature is unsupported by this path.
- `harness.compaction.threshold_tokens` is an absolute compaction trigger.
  Hermes applies it after its 64K minimum and its 75% floor for windows under
  512K, so it is the one knob that gives an exact trigger on a large window.
  `harness.compaction.enabled: false` turns compaction off.
- `harness.hermes.extra_body` is a non-empty JSON object. ARIES writes it as
  the `extra_body` of one `custom_providers` entry, and Hermes merges it into
  every chat request. Hermes performs that merge only for its `custom`
  provider, so the block requires the `sglang` or `openai` backend. It sits
  under `harness.hermes` because it is a Hermes escape hatch with no meaning
  for another harness, whereas compaction is a general harness setting.

Hermes expands `${NAME}` references in its configuration from the container
environment. ARIES exports `ARIES_RUN_ID` and `ARIES_TASK_ID` into the Hermes
container, and those two are the only references `harness.hermes.extra_body`
may carry. The object is also rejected when any field at any depth is named
like a credential, such as `api_key`, `authorization`, or `token`: it is
written into the retained `config.yaml` and sent with every request, and model
keys stay out of JSON profiles. Its checked-in HTTP endpoint is intended only
for trusted local use with the non-secret placeholder shown below; use HTTPS
for a remote or credentialed server. The checked-in profile compacts at 65,536
tokens and tags every request with the task through the OpenAI `user` field:

```json
{
  "harness": {
    "type": "hermes",
    "compaction": {
      "enabled": true,
      "threshold_tokens": 65536
    },
    "hermes": {
      "extra_body": {
        "chat_template_kwargs": {
          "preserve_thinking": true
        },
        "user": "${ARIES_RUN_ID}-${ARIES_TASK_ID}"
      }
    }
  },
  "model": {
    "base_url": "http://vllm.local:8000/v1",
    "api_key_env": "VLLM_API_KEY",
    "id": "Qwen/Qwen3.6-35B-A3B-FP8",
    "context_length": 262144,
    "max_tokens": 32768,
    "temperature": 1.0
  }
}
```

```sh
export VLLM_API_KEY=unused-local-token
./bin/aries profiles/hermes-tb2-fix-git-vllm-compaction.json
```

The supported Hermes image is pinned to `v2026.8.31`. Its native Gateway and
absolute compaction threshold are validated together; older image pins are not
covered by this execution path. The rendered `config.yaml` under
`<run>/<task>/harness/` shows the selected settings.
The Gateway reads `agent.max_turns`; `agent_timeout_seconds` in the overrides
file also bounds the wall-clock wait for the run.

### Realtime OpenClaw mode

OpenClaw uses text-agent mode when `harness.mode` is omitted. Set
`harness.mode: "realtime"` to deliver the same task instruction through a
realtime voice session. The checked-in realtime profile does this already.
Keep the configured DeepSeek key file from the text setup and provide the
separate TTS credential named by the realtime profile through a secret manager
or interactive shell, then verify it is nonempty:

```sh
export OPENAI_API_KEY
test -n "${OPENAI_API_KEY:-}"
./bin/aries profiles/openclaw-tb2-fix-git-realtime-deepseek.json
```

This run can incur charges from both the configured model provider and the TTS
provider. The realtime profile keeps model and TTS credentials separate;
neither belongs in profile JSON.

## Benchmark settings

`benchmark.type`, `root`, and `tasks` select the benchmark, checkout, and task
occurrences. Pins come from `versions_file`. Keep evaluator-specific settings in
these guides:

- Terminal-Bench 2 uses pinned task metadata for images and verifier budgets;
  see [overrides](#resource-and-timeout-overrides).
- [Deep Research Bench](benchmarks/deep-research-bench.md) requires an environment
  image with its research services. An omitted `judge` reuses the harness model identity;
  optional `fact` configures citation checking.
- [SWE-Atlas QA](benchmarks/swe-atlas-qa.md) requires a `judge` block, which can
  explicitly disable grading. It rejects `environment` and `fact`.
- [SWE-bench Pro](benchmarks/swe-bench-pro.md) derives environments from dataset
  rows and uses its pinned evaluator in a fresh sandbox from the task image, so
  `agent_sandbox_resources` overrides do not apply to evaluation. It rejects
  `environment`, `judge`, and `fact`.
- [Toolathlon](benchmarks/toolathlon.md) requires `environment.image` (Toolathlon's
  task image) and a harness with an MCP client, Hermes or OpenClaw. The adapter
  adds its gateway to the harness's MCP servers, so `harness.mcp_servers` may
  not name `toolathlon`.
  Tasks backed by Toolathlon's self-hosted applications or by a third-party
  account share state outside the sandbox, so they load only at
  `execution.concurrency` 1. The optional `toolathlon` block sets the gateway
  port, the application host, `max_steps`, which Toolathlon records in its task
  bundle but which does not bound the agent, and `credentials_env` and
  `credential_files_env`, which map the token fields and key files of the
  account-backed tasks to environment variables; the profile names variables,
  never values.

### Judge model settings

`benchmark.judge` embeds the same model settings as the main `model` block.
It additionally declares its own `provider` and optional `enabled` switch:

```json
"judge": {
  "provider": "deepseek",
  "base_url": "https://api.deepseek.com",
  "api_key_env": "DEEPSEEK_API_KEY",
  "id": "deepseek-flash",
  "reasoning_effort": "low"
}
```

**Migration:** rename `judge.model` to `judge.id` in existing profiles. The old
field is rejected. Checked-in profiles use explicit low judge reasoning effort;
other omitted generation settings retain benchmark defaults.

- `reasoning_effort` uses the same [values and provider mapping](#reasoning-effort)
  as the harness model and reaches the judge's Chat Completions request.
- `temperature` and `max_tokens` override benchmark request defaults. Endpoint
  support remains model-dependent. `context_length` is rejected because judges
  do not manage a conversation context window.
- With omitted settings, Deep Research Bench sends temperature zero, while
  SWE-Atlas QA retains its output-token limit of 2048. Explicit enabled reasoning
  suppresses Deep Research Bench's implicit temperature; an explicit temperature
  is forwarded as requested.
- An omitted Deep Research Bench judge block reuses only the main model's
  identity and credential reference, preserving benchmark generation defaults.
  Configure judge generation settings explicitly; SWE-Atlas QA still requires
  a judge block. `enabled: false` requires all other judge fields to be absent.

FACT retains its separate schema, including its `model` field and Jina settings.
Changing the main agent's generation settings does not change FACT requests.

## Other harness and evidence options

- `harness.web_search` and `harness.subagents`: see the
  [research benchmark guide](benchmarks/deep-research-bench.md#web-search-and-fetch).
- `harness.mcp_servers`: see [MCP configuration and boundaries](implementation/harnesses.md#model-context-protocol-mcp).
- `harness.voice_transcribe`: see the [voice guide](voice_mode.md).
- `bridge.retain_raw_log`: defaults to false. Enabling it retains sensitive,
  replayable SSH input; see [run artifacts](run-results.md#bridge-evidence).
