# Run results and troubleshooting

Use this guide after the [quick start](quick-start.md) or a run configured with
the [configuration reference](configuration.md). Artifacts are private and may
contain task or model content.

## Inspect a run

For the one-task profile:

```sh
run_dir="$(ls -1dt runs/*-openclaw-tb2-fix-git-deepseek | head -1)"
cat "$run_dir/live-validation.json"
cat "$run_dir/run-result.json"
task_id="$(jq -er '.tasks[0].task_id' "$run_dir/run-result.json")"
task_dir="$run_dir/$task_id"
cat "$task_dir/evaluation/reward.txt"
cat "$task_dir/bridge/tool-calls.jsonl"
test ! -f "$task_dir/bridge/ssh_raw.log" || cat "$task_dir/bridge/ssh_raw.log"
cat "$task_dir/harness/openclaw.json"
cat "$run_dir/infrastructure/bridge/monitor/index.json"
cat "$run_dir/aries.log"
```

For the SGLang example, select its run and inspect the managed runtime logs
when applicable:

```sh
run_dir="$(ls -1dt runs/*-openclaw-tb2-fix-git-sglang | head -1)"
cat "$run_dir/live-validation.json"
cat "$run_dir/run-result.json"
task_id="$(jq -er '.tasks[0].task_id' "$run_dir/run-result.json")"
task_dir="$run_dir/$task_id"
cat "$run_dir/aries.log"
jq 'select(.component == "gpu")' "$task_dir/monitor/resources.jsonl"
cat "$task_dir/monitor/index.json"
test ! -d "$run_dir/sglang" || ls -l "$run_dir/sglang"
```

For a multi-task profile, `run-result.json` contains one result per task and
each task has its own readable directory:

```sh
run_dir="$(ls -1dt runs/*-openclaw-tb2-five-deepseek | head -1)"
find "$run_dir" -maxdepth 2 -type d | sort
find "$run_dir" -path '*/evaluation/reward.txt' -print -exec cat {} \;
```

A successful task has:

- successful model validation;
- successful harness, confirmed isolation, successful evaluation and cleanup
  outcomes in `run-result.json`; inspect the independent observer status too
  (a disabled observer reports `not_enabled`; an unavailable measurement capability
  reports `unsupported` with a reason and zero samples);
- reward `1`; and
- completed tool calls in `bridge/tool-calls.jsonl`.

When a task fails, its `error` field in `run-result.json` joins every failure in
that task, including a preparation failure that leaves the harness
`not_started`; the task's `task finished` line in `aries.log` carries the same
error. List failed tasks with:

```sh
jq -r '.tasks[] | select(.error) | "\(.task_id): \(.error)"' "$run_dir/run-result.json"
```

Also inspect the run's `infrastructure` object. It records shared bridge and
network identities, the effective network policy, the bridge observer outcome,
startup/cleanup durations, and confirmed shared cleanup. Shared failures remain
visible there even when individual tasks succeed or startup admits no tasks.
These results are finalized before `run-result.json` is written; shared
infrastructure does not appear as a fabricated task or alter task counts.

A benchmark that evaluates in a fresh sandbox, such as SWE-bench Pro, keeps that
sandbox's container logs in the task's `evaluation-sandbox/` directory and its
resource samples under the `evaluation-sandbox` component in
`monitor/resources.jsonl`.

## Scripted mock runs

The [mock example](configuration.md#scripted-mock-model) writes to `runs-mock/`.
Its model ID identifies a fixture rather than an LLM. Inspect the same harness,
tool-call, isolation, evaluation, and cleanup evidence as for other runs. The
example's environment/file-I/O probe does not solve `fix-git`, so a failed task
verifier is compatible with successful execution of the scripted probe. Check
these outcomes separately; do not force the verifier to pass.

A reward from a mock run measures whether the scripted actions satisfied the
real task verifier. It does not measure model capability. The endpoint reports
no synthetic token usage, and model-call timings include the fixture's configured
response delay rather than real inference. Do not present missing usage as zero
inference cost or compare these timings as LLM-serving performance.

Keep the original fixture and its full SHA-256 from the server startup log with
the results; ARIES does not collect that external server log. Record the harness
version, deployment region, effective resource limits, and concurrency alongside
the fixture's response delay. Infrastructure comparisons need the same
representative workload and controlled conditions: eliminating model randomness
alone does not make runs comparable. Keep mock results separate from model
benchmark results. Task-arrival replay changes when tasks start; it is separate
from the mock endpoint's scripted model responses.

## Attempt accounting and verified throughput

Profile scheduling adds optional `attempts` and `attempt_summary` fields. Existing
`tasks` and `summary` still count Runner task results. The attempt ledger instead
retains every planned occurrence, including construction failures with no task
result and arrivals canceled before admission. Repeated logical task IDs have
distinct occurrence/attempt IDs; an Agent session ID is recorded only when the
native harness provides it. A missing or ambiguous task result is `unknown`.

Terminal accounting (`succeeded`, `failed`, `timeout`, `canceled`, `blocked`,
`not_started`, `unknown`) is separate from execution, independent validation and
cleanup. These stage counts overlap. `succeeded` can describe an execution with
evaluation disabled; it never implies a verified result. Independent success
requires both verifier success and confirmed harness-stop/bridge-revocation.

All rates use the measured scheduling-start to final admitted-attempt completion
window, including drain. The load-offering end and drain duration are retained.
`attempts_per_second` counts started occurrence attempts, including build failures;
`executed_throughput` counts calls entering the harness's Run method;
`execution_throughput` counts those whose harness execution succeeded;
`validated_success_throughput` counts independent verified successes. Unstarted
work remains in `planned`/`not_started`; it is not a started attempt or a hidden
success. Blocking admission delays dispatch rather than dropping work.

`execution.goodput_deadline` explicitly sets a positive duration, such as `30s`.
Without it, Goodput fields are omitted. Goodput counts independently verified
PASS results whose stable candidate was captured by the local controller no later
than scheduled arrival plus that deadline. Verifier completion may occur later.
Cleanup failure is recorded separately and does not change a proven, verified
candidate's deadline. Missing artifact capture time, path or SHA-256 evidence
excludes the attempt from Goodput; ordinary artifact logs are not this proof.

`timing` contains locally observed stage boundaries and monotonic durations.
`harness_run_invoked_at` is distinct from native `agent_started_at`: the latter
and `runtime_execution_duration` remain absent when the harness cannot expose the
native call window. Native timing excludes artifact export but still includes
protocol transport and waiting. UTC timestamps are correlation anchors; remote
wall-clock differences and differences between percentiles are not execution
durations. A readiness timestamp is emitted only after the readiness operation
succeeds. Cleanup completion means the cleanup attempt ended, not that it
succeeded; inspect its status.

`verifier_duration` currently wraps the entire `Benchmark.Evaluate` call. For the
cloud coding case that includes candidate capture, fresh verifier-sandbox
preparation, pytest and report retrieval. `verifier_finished_at` is controller
confirmation of a terminal verifier report, not the guest process's exit clock.
Use the nested evaluation-sandbox and command evidence to inspect those costs;
do not present this outer duration as pure pytest execution time. Artifact
readiness has its own earlier, proven boundary within that call.

The new accounting and fault-matrix checks must be run on the remote ECS before
using these fields for benchmark claims. Unit fixtures do not constitute cloud
or real-model validation.

### Cloud evidence and comparison method

The new E2B path is wired in source and is **UNRUN on ECS**. The following is an
acceptance method, not a performance result. Use the [deployment procedure](../deploy/e2b/README.md)
and preserve every failed attempt alongside successful observations.

| Evidence | What it establishes | What it does not establish |
| --- | --- | --- |
| `cloud-profile.json`, template build/probe evidence, native version evidence | Requested placement, pinned inputs, actual versions/capabilities when probed | An image tag alone does not prove immutable binaries, hardware equivalence or a cold host |
| `attempts`, `attempt_summary`, task `timing` | Planning/admission/terminal denominator and controller-local phase boundaries | Missing timestamps are not zero durations; infrastructure/preflight sits outside the attempt window |
| `model_sessions`, per-attempt `model/events.jsonl` and recorded `model/tape.json` | Explicit model-session binding, real HTTP requests/SSE, strict replay status and timing condition | A successful verifier cannot turn an incomplete/diverged replay into a successful replay experiment |
| A bridge audit and SDK operation evidence | Controlled tool path, target identity, transport outcome and available command evidence | One SSH request is not necessarily one native Tool Call; an RPC duration is not pure guest execution |
| B native Gateway tool evidence, when collected | Native tool identity and observed event boundaries | A background tool return is not process termination; SDK controller calls do not enumerate B's local tools |
| `sandbox-metrics.jsonl`, `cloud-observation.json` | Raw provider measurements and distinct external Docker Agent observations | Repeated SDK timestamps are not new independent samples; unavailable disk/network/Agent-Tool attribution stays unsupported |
| Candidate SHA-256, JUnit, isolation and cleanup records | Stable candidate, independent hidden-test score, positive stop confirmation and deletion outcome | An Agent's final answer, failed health probe or issued kill request is not independent proof |

Use run/attempt/occurrence/session/sandbox-handle IDs to join evidence. Keep the
adapter's real provider-ID mapping in its private ownership ledger. Exact IDs
take precedence over command-text or timestamp proximity. If a span cannot be
associated unambiguously, retain it as unassociated and report coverage instead
of assigning a plausible parent. Never subtract UTC timestamps from different
hosts to derive a network duration. A guest-reported wall-clock duration must
also remain labelled as such, separately from a locally monotonic interval.

For each condition, first reconcile the planned terminal count and missing-data
counts; then report verified successes, timeouts, isolation failures, cleanup
failures and model-session failures. Only then report latency distributions with
their sample counts. Keep timeout/cancellation counts separate from completed
latency samples. Do not replace a timeout with a measured duration equal to its
deadline, average worker percentiles, or subtract P95s to estimate a stage cost.

The first matrix is A record, B record, A recorded replay, B recorded replay,
and B zero-wait replay. Use separate real tapes for A/B. A record versus A replay
tests the same placement under a different model timing source; B recorded versus
B zero changes artificial wait while the tool path remains real. A versus B
changes Agent location, resources and the tool channel, and may change prompts,
tool schemas/results and therefore decisions. Describe those differences before
attributing a latency gap to the sandbox. A strict mismatch is a failed control
condition, not a reason to relax matching.

Repeat after a single verified case, with the same published template, actual
Agent version, chosen resource request, controller placement and explicit SLO.
Record region, effective resources and cold/warm condition only when measured or
supplied by an authoritative provider field; otherwise retain `unknown`. Increase
concurrency in bounded steps only within the configured quotas. Randomize or
alternate condition order where possible; report per-sandbox/run samples rather
than treating every command from one sandbox as an independent machine sample.

Examine queue/admission delay, native Agent interval, model requests, tool
intervals, stop, verifier and cleanup separately. Model waiting and tools may
overlap or nest; summing their durations can double-count. The residual of
unmatched intervals is **unattributed time**, not measured Harness CPU overhead.
Use an explicit same-clock critical path only where the IDs and boundary coverage
justify one. Resource sampling can explain sustained pressure but can miss short
peaks; keep its interval and duplicated/absent-sample counts with the analysis.

Model proxy process CPU/RSS and goroutine measurements cover the whole process;
cloud embeds that proxy in Runner and concurrent sessions share it. They cannot
be divided into session-specific inference cost. Check ECS controller CPU, SDK
Adapter saturation and HTTPS buffering before calling a concurrency plateau a
sandbox bottleneck. The current cloud profile does not offer an observation-level
toggle: observation-on/off overhead comparisons remain a separate calibration
experiment, not a claimed implemented benchmark mode.

Model first-output events distinguish `first_sse`, `first_content`,
`first_reasoning`, and `first_tool_call_delta`. A role-only or heartbeat frame is
not a first content token. Record mode's `received_offset_ns` is when the proxy
received the complete SSE event; replay's `actual_offset_ns` is when its local
Write/Flush returned, alongside the configured `target_offset_ns`. Neither is
the time the Agent consumed the data or an observation of internal token
generation. Count `request_retry` separately from new recorded turns; cached
record retries are labelled `cached_retry_<mode>` (zero for the cloud path) and
perform no new upstream call.
Report the chosen first-output definition instead of an unqualified “TTFT”.

`aries-perf` currently checks scheduler/Runner records. It does not automatically
validate every cloud evidence join or produce the above cross-condition causal
analysis. Those checks and their limitations must accompany the experimental
report; a `complete` stage-record summary alone is insufficient.

## Performance records and offline summaries

After preparation and model preflight succeed, `aries` records scheduler and
Runner timing automatically. No profile field is required. The new artifacts
are private files under the run's `performance/` directory:

| File | Meaning |
| --- | --- |
| `manifest.json` | Schema version, run and emitter identity, monotonic clock domain, event filename, scope, Go/platform and available build metadata. |
| `runner-events.jsonl` | Arrival transitions and paired operation start/finish records. One process owns this stream. |
| `index.json` | Finalization status and attempted, written, dropped and failed-write counts; absent after an interrupted finalization. |

The manifest's scope is `scheduler_and_runner`. It is not yet a complete
experiment manifest: fixture/data hashes, effective cloud resources, template
provenance and controlled workload comparisons are subsequent work. Build
metadata is present only when the Go binary contains it; it is not a fingerprint
of every uncommitted file or external fixture.

`run-result.json.performance` records artifact finalization independently of
task, scoring, resource-monitor and cleanup outcomes. Recording starts before
shared infrastructure creation and closes after shared cleanup, before the run
result is persisted. Initialization failure prevents infrastructure admission;
later recording errors do not skip task or infrastructure cleanup. Buffer
overflow, write, sync or finalization errors fail this observation outcome and
the command. The bounded queue holds 4096 events; core events are not sampled.

To recompute a report after the run has stopped:

```sh
go build -o bin/aries-perf ./cmd/aries-perf
./bin/aries-perf "$run_dir" > "$run_dir/performance/summary.json"
```

The command also accepts the `performance/` directory itself. It does not modify
the input files. Shell redirection creates the derived report; choose another
filename to preserve an earlier report. Incomplete recordings still produce a
partial JSON report, with `status: "incomplete"` and `problems`, and exit nonzero.
A complete report means the recording reconciles, not that tasks passed or the
experiment qualifies for a cloud ranking.

Finite batches and arrival replay record every planned occurrence, including
items canceled before admission. The duration-limited loop records only the
candidates actually generated. Each occurrence has separate logical task,
execution and arrival identifiers. The scheduler emits `arrival_planned`,
`arrival_admitted`, `arrival_dispatched`, and either `arrival_finished` or
`arrival_not_started`. Admission duration measures planned arrival to capacity
acquisition; finish duration measures dispatch through occurrence return.
An item canceled before its scheduled time has no fabricated queue duration.
Admission still blocks when concurrency is full: this is arrival replay with a
capacity limit, not a strict open-loop generator.

Runner operations include `task.e2e`, `sandbox.start`, `sandbox.prepare`,
`bridge.register`, `harness.start`, `agent.run`, `harness.stop`, `bridge.revoke`,
`benchmark.evaluate`, and `sandbox.stop`. `occurrence.build` records construction
before the Runner starts; it does not include resource-observer startup.
Evaluation-sandbox starts and stops use `purpose: "evaluation"`, separately from
the task sandbox. Operation outcomes describe returned errors; a successful
evaluation call does not imply a passing reward. Inspect `run-result.json` and
verifier artifacts for scoring, isolation and cleanup results.

Durations and offsets are nanoseconds measured within one process using Go's
monotonic clock. UTC timestamps are for presentation. Parent intervals include
child intervals; do not add them or subtract independently computed p95 values.
The current spans do not propagate through the Bridge child process or provider
API. `sandbox.start` measures the existing interface call, not physical cold
boot or a new cloud TTI probe. Command first-output timing, file throughput and
provider retry/deletion details remain planned work.

`aries-perf` checks schema/identity, sequence and writer counts, operation pairs
and parent relationships, arrival transitions and terminal records. It groups
operations by logical task, operation and purpose within one run. It reports
success/failure/cancellation/timeout/incomplete counts and nearest-rank duration
quantiles for successful operations only. Failure waits remain in the raw data
and do not enter successful latency distributions. Arrival queue observations
include valid admitted occurrences that reached a terminal outcome, including
failed occurrences.

Missing statistics are null. p99 is shown only with at least 1000 successful
observations in that group; these are descriptive sample quantiles, not evidence
of independent samples or a precision guarantee. Confidence intervals,
correlation-aware resampling, multi-run comparisons and plots are not implemented
in this first batch. Instrumentation overhead has not yet been calibrated on
the remote target workload. See the [performance design](design/sandbox-performance.md)
for the next stages and the [architecture guide](architecture-guide.md) for how
the components fit together.

## Measurement availability

Read observer status and `monitor/index.json` before interpreting resource data.
An initial deployment capability gap is recorded as `unsupported` with a `reason`
and `sample_count: 0`; `resources.jsonl` contains no fabricated zero measurements.
This allows task execution and evaluation to continue. Discovery errors,
permission errors, and later sampling failures remain failures rather than being
reclassified as unsupported. A successful observation whose counters are zero is
still a real sample with status `succeeded`.

Each sample's `second`, and the index's `first_second` and `last_second`, are
whole seconds elapsed since monitoring started, not a count of samples
(`schema_version` 5). Docker is sampled every second. The Kubernetes source
reads Prometheus, whose figures the kubelet refreshes on its housekeeping
interval (10 seconds by default), and records a sample only when the scraped
observation advances. See
[Kubernetes resource measurements](implementation/kubernetes.md#resource-measurements).

Docker sampling can overlap runtime teardown. If a stats response lacks its
observation timestamp, ARIES checks the same runtime again and skips that sample
only when the runtime is confirmed stopped or removed. Invalid stats from a
running runtime, or failure to confirm its state, remain observer errors.

The shared bridge is measured once for the run, including idle periods between
tasks. Its samples and index are under
`infrastructure/bridge/monitor/`, with component `bridge`, `scope: "run"`, and
`run_id`; they contain no `task_id`. Per-task monitor files contain only that
task's harness, sandbox, evaluation sandbox, and configured GPU observations,
with `scope: "task"`, `run_id`, and `task_id`. The index `scope` field distinguishes
the two scopes. CPU percentages use differences between cumulative CPU usage
and observation times; the first sample for each runtime is a zero baseline.
Shared costs are not duplicated or apportioned across tasks. See the
[measurement schema limits](design.md#measurement-meaning-and-current-gaps) for
first CPU baselines and GPU-only fields.

## Hermes Gateway artifacts

Hermes text and voice-transcribe now submit tasks through the native Gateway.
Historical CLI artifacts map as follows:

| Historical CLI artifact | Gateway artifact and meaning |
| --- | --- |
| `hermes_stdout.log` | `gateway-output.txt`: native run `output`, rather than process standard output. |
| `hermes_stderr.log` | Removed; service diagnostics are retained in bounded, redacted `container.log`. |
| `session-outcome.json` with `exit_code` | Same filename, with `run_id`, `session_id`, native `end_reason`, and ARIES `status`; no CLI exit code. Timing covers submission through terminal observation, separately from voice preparation. |
| `telemetry/sessions.jsonl` | Retained native message-level session export. |
| `telemetry/otel-spans.jsonl` | Tool, model, and API timing from the pinned `hermes-otel` plugin; see [collection limits](implementation/harnesses.md#hermes). |
| `config.yaml`, voice artifacts | Retained private configuration, audio, transcript, and voice result. |

A completed native run is a harness outcome. Check isolation, evaluation, and
cleanup separately in `run-result.json`. Historical CLI runs used
`--ignore-rules`; the [compatibility note](implementation/harnesses.md#pinned-gateway-compatibility)
describes the Gateway differences relevant to comparisons.

## Bridge evidence

`bridge/ssh_raw.log` is an opt-in mode-0600 sensitive audit. It is written only
when a profile sets `bridge.retain_raw_log` to `true`; an omitted or `false`
value drops it, so the file is absent by default. When retained it contains
lossless, human-readable text records between full-line
`--- ARIES SSH CALL BEGIN ---` and `--- ARIES SSH CALL END ---` delimiters.
Fixed-order `key=value` lines include the decoded wire command when available,
exact payload and stdin byte counts, and escaped exact payload/stdin. Printable
UTF-8 appears literally; backslash, newline, carriage return, tab, other
controls, and invalid UTF-8 use explicit escapes. The file is neither JSON nor
base64. It may contain exact wire-supplied values; keep the run directory
private and do not publish this artifact without review.

`bridge/tool-calls.jsonl` remains valid line-delimited JSON. Printable Unicode
and HTML characters such as `&&`, `<`, and `>` appear literally, while quotes,
backslashes, and newlines retain required JSON escaping. Printable stdin stays
inline; binary or control-bearing stdin is replaced by a concise
`binary-omitted` marker and exact byte count, with lossless bytes retained only
in `ssh_raw.log`. Structured lifecycle logs and tool-call records continue to
omit environment values and stdout/stderr bodies.

Both bridge logs identify the `sandbox_id` and a sequence number local to that
sandbox's writer, with run/task and exact backend runtime metadata. One harness
tool call may produce several SSH requests. Each session has its own listener
and logs even though the service container is shared. Releasing one sandbox
closes its bridge access and finalizes its evidence without stopping the service
or other sessions. `bridge/runtime.json` records that sandbox's binding;
`infrastructure/bridge/runtime.json` records the shared service runtime.

Each OpenClaw task directory contains the exact placeholder-only rendered
`harness/openclaw.json`, OpenClaw logs and telemetry when available, replayable
SSH tool inputs, Docker sandbox logs, one-second CPU and memory samples,
verifier stdout/stderr, and CTRF output. `aries.log` is the structured Logrus
run log.

OpenClaw text mode writes `harness/agent-result.json`. Realtime mode instead writes the
private `harness/voice-instruction.txt`, `harness/voice-instruction.wav`, its
metadata, and `harness/realtime-result.json`. These mode-specific harness and
bridge artifacts may contain task or model content; review them before sharing.

## Troubleshooting

- **Docker permission or socket error:** run `docker info` against the configured
  daemon. ARIES requires a local Unix socket; the default is `/var/run/docker.sock`.
- **Missing `aries-ssh-client` error:** rebuild with `make build` and keep the helper
  beside the main binary.
- **Credential error:** check ownership, owner read access, absence of group or
  world permissions, and one-line formatting of `DEEPSEEK_API.key`.
- **Model error:** inspect `live-validation.json` for authentication, rate
  limit, connectivity, or missing-model categories.
- **Realtime TTS error:** confirm `OPENAI_API_KEY` is set and that the provider,
  model, and voice in `harness.realtime.tts` are available to that account.
- **OpenClaw Gateway or realtime session error:** inspect the task's
  `harness/gateway.log`, `harness/realtime-result.json`, and
  `harness/telemetry.index.json`, then correlate the harness status in the run's
  `run-result.json`. Keep these private artifacts out of issue reports unless
  their task and model content has been reviewed.
- **Hermes Gateway error:** inspect `harness/session-outcome.json`,
  `harness/container.log`, and `harness/gateway-output.txt`, then compare the
  independent harness, isolation, evaluation, and cleanup outcomes.
- **SGLang configuration error:** confirm that the YAML uses only the supported
  fields and that its served model and port match the profile in managed mode.
  External mode does not validate the native YAML file.
- **SGLang readiness error:** inspect `sglang/stderr.log`, confirm that
  `model.base_url` ends in `/v1`, and test `/health` and `/v1/models` from the
  host. A server reachable only through loopback is not reachable from
  OpenClaw's container.
- **Managed SGLang exits early:** confirm that `runtime.config.executable` is
  the Python executable from the SGLang environment and that the selected GPU
  has enough free memory.
- **GPU monitor error:** confirm `nvidia-smi` is available and every configured
  `runtime.config.gpu_indices` entry exists. GPU indices must be unique and
  non-negative.
- **Unknown task or invalid task image:** choose a task directory from the
  pinned checkout and ensure its `task.toml` declares a valid explicit image
  tag. Digest-bearing or implicit-`latest` task references are rejected.
- **Terminal-Bench revision mismatch:** move the stale checkout aside, then
  rerun the profile command (or the optional setup prewarm). ARIES never
  deletes it automatically.
- **SSH timeout:** confirm the harness and bridge containers share the run
  network and the harness can reach the bridge container's advertised SSH address
  and port. SSH traffic uses that container address; control uses host loopback.
- **Suspected leak:** inspect `docker ps -a --filter label=aries.managed=true`
  and `docker network ls --filter label=aries.managed=true`.

For architecture and security boundaries, see [the architecture guide](design.md).
For the exact implementation matrix and configuration pointers, see
[supported implementations](supported.md).
