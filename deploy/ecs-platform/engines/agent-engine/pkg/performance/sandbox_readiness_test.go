package performance

import (
	"reflect"
	"testing"
)

type readinessTestEvent struct {
	id                       int
	event, operation, status string
	offset, duration         int64
}

func readinessSnapshotFixture(t *testing.T, events []readinessTestEvent) (string, string, AnalysisSnapshot) {
	t.Helper()
	root, directory, rows, index := sdkSnapshotFixture(t)
	before, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	started := 2
	for _, event := range events {
		row := map[string]any{"schema_version": 1, "sequence": len(rows) + 1, "event": event.event,
			"operation_id": event.id, "operation": event.operation, "run_id": "run", "task_id": "occ",
			"purpose": "evaluation", "sandbox_handle": "verifier-handle", "observed_offset_ns": event.offset}
		if event.event == "start" {
			started++
		} else {
			row["status"], row["client_duration_ns"] = event.status, event.duration
			if event.operation == "adapter_rpc.ready" {
				status := "failed"
				if event.status == "succeeded" {
					status = "succeeded"
				}
				row["sdk_calls"] = []AnalysisSDKCall{{Operation: "readiness.command", DurationNS: 7, Status: status}}
			}
		}
		rows = append(rows, row)
	}
	index["records"], index["started"], index["ended"] = len(rows), started, started
	writeSDKSnapshot(t, root, rows, index)
	return root, directory, before
}

func TestSnapshotSandboxReadinessPreservesBoundariesProbeRetriesAndScope(t *testing.T) {
	_, directory, before := readinessSnapshotFixture(t, []readinessTestEvent{
		{3, "start", "sandbox.create_to_ready", "", 100, 0},
		{4, "start", "sandbox.create_request", "", 100, 0},
		{4, "end", "sandbox.create_request", "succeeded", 150, 50},
		{5, "start", "sandbox.wait_ready", "", 150, 0},
		{6, "start", "adapter_rpc.ready", "", 170, 0},
		{6, "end", "adapter_rpc.ready", "failed", 190, 20},
		{7, "start", "adapter_rpc.ready", "", 220, 0},
		{7, "end", "adapter_rpc.ready", "succeeded", 260, 40},
		{5, "end", "sandbox.wait_ready", "succeeded", 260, 110},
		{3, "end", "sandbox.create_to_ready", "succeeded", 260, 160},
	})
	snapshot, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	windows := map[string]AnalysisInterval{}
	var probes []AnalysisInterval
	for _, interval := range snapshot.Intervals {
		if interval.Attributes["operation_role"] != "infrastructure" {
			continue
		}
		if interval.Category != "sandbox_client" || interval.ClockDomain != "clock" || interval.AttemptID != "run/occ" || interval.OccurrenceID != "occ" || interval.Purpose != "evaluation" || interval.ToolCallID != "" {
			t.Fatalf("readiness lost its clock/identity or became a ToolCall: %+v", interval)
		}
		if interval.Attributes["sandbox_handle"] != "verifier-handle" || interval.Attributes["ready_contract"] != "command_nonce_v1" {
			t.Fatal("readiness contract or sandbox owner missing")
		}
		if _, present := interval.Attributes["guest_timing_scope"]; present {
			t.Fatal("adapter probe was labeled guest process duration")
		}
		if interval.Name == "adapter_rpc.ready" {
			probes = append(probes, interval)
		} else {
			windows[interval.Name] = interval
		}
	}
	create, wait, total := windows["sandbox.create_request"], windows["sandbox.wait_ready"], windows["sandbox.create_to_ready"]
	if len(windows) != 3 || len(probes) != 2 || total.StartNS != 100 || total.EndNS != 260 || create.EndNS != wait.StartNS || create.DurationNS != 50 || wait.DurationNS != 110 || total.DurationNS != create.DurationNS+wait.DurationNS {
		t.Fatalf("create/ready boundaries changed: %+v %+v", windows, probes)
	}
	if _, confirmed := create.Attributes["ready_confirmed"]; confirmed {
		t.Fatal("create response was used to claim readiness")
	}
	if total.Attributes["ready_confirmed"] != true || wait.Attributes["ready_confirmed"] != true || probes[0].Outcome != "failed" || probes[0].Attributes["ready_confirmed"] != false || probes[1].Attributes["ready_confirmed"] != true {
		t.Fatal("probe failure/retry or readiness outcome was lost")
	}
	for _, probe := range probes {
		calls := probe.Attributes["sdk_calls_duration_only"].([]AnalysisSDKCall)
		if len(calls) != 1 || calls[0].Operation != "readiness.command" || calls[0].DurationNS != 7 || probe.Scope != "controller_adapter_readiness_probe" {
			t.Fatal("SDK duration-only evidence was changed")
		}
	}
	if !reflect.DeepEqual(before.Attempts, snapshot.Attempts) || !reflect.DeepEqual(before.Summary, snapshot.Summary) || !reflect.DeepEqual(before.NativeToolIdentities, snapshot.NativeToolIdentities) {
		t.Fatal("infrastructure probes changed task stages or tool accounting")
	}
	// Both Trace formats consume the same intervals; SDK durations gain no origin.
	trace, err := ProjectTrace(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	traceCount := 0
	for _, event := range trace.Events {
		if event.Args["operation_role"] == "infrastructure" && event.Phase == "X" {
			traceCount++
		}
		if event.Name == "readiness.command" {
			t.Fatal("SDK duration was fabricated into a timeline")
		}
	}
	if traceCount != 5 {
		t.Fatalf("readiness intervals absent from Chrome Trace: %d", traceCount)
	}
	otlp, err := ProjectOTLP(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	spanCount := 0
	for _, span := range otlpSpans(otlp) {
		role, _ := otlpAttribute(span.Attributes, "aries.operation_role")
		if role.StringValue != nil && *role.StringValue == "infrastructure" {
			spanCount++
		}
		if span.Name == "readiness.command" {
			t.Fatal("SDK duration was fabricated into an OTLP span")
		}
	}
	if spanCount != 5 {
		t.Fatalf("readiness intervals absent from OTLP: %d", spanCount)
	}
}

func TestSnapshotSandboxReadinessFailureRetainsElapsedWithoutReadySuccess(t *testing.T) {
	for _, outcome := range []string{"failed", "timeout", "canceled"} {
		t.Run(outcome, func(t *testing.T) {
			_, directory, _ := readinessSnapshotFixture(t, []readinessTestEvent{
				{3, "start", "sandbox.create_to_ready", "", 100, 0},
				{4, "start", "sandbox.create_request", "", 100, 0},
				{4, "end", "sandbox.create_request", "succeeded", 150, 50},
				{5, "start", "sandbox.wait_ready", "", 150, 0},
				{6, "start", "adapter_rpc.ready", "", 170, 0},
				{6, "end", "adapter_rpc.ready", outcome, 190, 20},
				{5, "end", "sandbox.wait_ready", outcome, 200, 50},
				{3, "end", "sandbox.create_to_ready", outcome, 200, 100},
			})
			snapshot, err := BuildSnapshot(directory)
			if err != nil {
				t.Fatal(err)
			}
			found := 0
			for _, interval := range snapshot.Intervals {
				if interval.Name == "sandbox.create_to_ready" || interval.Name == "sandbox.wait_ready" || interval.Name == "adapter_rpc.ready" {
					found++
					if interval.Outcome != outcome || interval.DurationNS <= 0 || interval.Attributes["ready_confirmed"] != false {
						t.Fatalf("failure became ready or lost elapsed time: %+v", interval)
					}
				}
			}
			if found != 3 {
				t.Fatal("failure intervals were discarded")
			}
		})
	}
}

func TestSnapshotSandboxCreateFailureDoesNotInventReadyWait(t *testing.T) {
	_, directory, _ := readinessSnapshotFixture(t, []readinessTestEvent{
		{3, "start", "sandbox.create_to_ready", "", 100, 0},
		{4, "start", "sandbox.create_request", "", 100, 0},
		{4, "end", "sandbox.create_request", "failed", 150, 50},
		{3, "end", "sandbox.create_to_ready", "failed", 150, 50},
	})
	snapshot, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	for _, interval := range snapshot.Intervals {
		if interval.Name == "sandbox.wait_ready" || interval.Name == "adapter_rpc.ready" {
			t.Fatal("failed create gained an unobserved ready interval")
		}
		if interval.Name == "sandbox.create_to_ready" && (interval.DurationNS != 50 || interval.Attributes["ready_confirmed"] != false) {
			t.Fatal("failed create lost its elapsed time or became ready")
		}
	}
}

func TestSnapshotHistoricalOperationsDoNotGainReadiness(t *testing.T) {
	root, directory, rows, index := sdkSnapshotFixture(t)
	for _, row := range rows {
		if row["operation"] == "adapter_rpc.stdin" {
			row["operation"] = "adapter_rpc.create"
			delete(row, "sdk_calls")
			if row["event"] == "end" {
				row["status"] = "succeeded"
			}
		}
	}
	writeSDKSnapshot(t, root, rows, index)
	snapshot, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	for _, interval := range snapshot.Intervals {
		if interval.Name == "sandbox.create_to_ready" || interval.Name == "sandbox.create_request" || interval.Name == "sandbox.wait_ready" || interval.Name == "adapter_rpc.ready" || interval.Attributes["ready_confirmed"] != nil {
			t.Fatal("historical evidence gained inferred readiness or zero duration")
		}
	}
}
