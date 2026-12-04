package performance

import "time"

const jiuwenSandboxOperationScope = "sandbox_local_method_lifecycle_including_await_and_stream_consumer_pause_not_process_cpu"

// A and B use the same native LOCAL method observation and monotonic contract.
type JiuwenSandboxOperation struct {
	Schema    int               `json:"schema_version"`
	Version   string            `json:"instrumentation_version"`
	Clock     jiuwenWorkerClock `json:"clock"`
	ID        string            `json:"operation_id"`
	Kind      string            `json:"kind"`
	Method    string            `json:"method"`
	Streaming bool              `json:"streaming"`
	Start     *int64            `json:"start_offset_ns"`
	End       *int64            `json:"end_offset_ns,omitempty"`
	Terminal  bool              `json:"terminal_observed"`
	Outcome   string            `json:"outcome,omitempty"`
	Identity  struct {
		Run        string `json:"run_id"`
		Task       string `json:"task_id"`
		Session    string `json:"session_id"`
		Request    string `json:"request_id"`
		Tool       string `json:"tool_call_id"`
		Invocation string `json:"invocation_id"`
		Trace      string `json:"native_trace_id"`
		Span       string `json:"native_span_id"`
	} `json:"identity"`
}

func (o *JiuwenSandboxOperation) Valid() bool {
	if o == nil || o.Schema != 1 || o.Version != "jiuwen-local-operation-v1" || !nativeSpanID(o.ID, 32) || o.Start == nil || *o.Start < 0 {
		return false
	}
	c := o.Clock
	if !nativeSpanID(c.Emitter, 32) || c.Domain != "jiuwen-operation/"+c.Emitter || c.Before <= 0 || c.After < c.Before || c.Origin != c.Before+(c.After-c.Before)/2 || c.Unix <= 0 {
		return false
	}
	stream := false
	switch o.Kind + "/" + o.Method {
	case "fs/read_file", "fs/write_file", "fs/upload_file", "fs/download_file", "fs/list_files", "fs/list_directories", "fs/search_files", "shell/execute_cmd", "shell/execute_cmd_background":
	case "fs/read_file_stream", "fs/upload_file_stream", "fs/download_file_stream", "shell/execute_cmd_stream":
		stream = true
	default:
		return false
	}
	if stream != o.Streaming {
		return false
	}
	for _, value := range []string{o.Identity.Run, o.Identity.Task, o.Identity.Session, o.Identity.Request, o.Identity.Tool, o.Identity.Invocation} {
		if value != "" && !validAnalysisIdentity(value) {
			return false
		}
	}
	if (o.Identity.Trace == "") != (o.Identity.Span == "") || o.Identity.Trace != "" && (!nativeSpanID(o.Identity.Trace, 32) || !nativeSpanID(o.Identity.Span, 16)) {
		return false
	}
	if !o.Terminal {
		return o.End == nil && o.Outcome == ""
	}
	if o.End == nil || *o.End < *o.Start {
		return false
	}
	switch o.Outcome {
	case "returned", "cancelled", "closed", "error":
		return true
	}
	return false
}

func (s *AnalysisSnapshot) sandboxOperation(o *JiuwenSandboxOperation, identity AnalysisIdentity, ref string, line uint64, parent, parentKind, placement string) bool {
	if !o.Valid() {
		s.problem("Jiuwen LOCAL operation metadata invalid")
		return false
	}
	origin := time.Unix(0, o.Clock.Unix).UTC()
	if !s.clock(AnalysisClock{ID: o.Clock.Domain, EmitterID: o.Clock.Emitter, OriginUTC: &origin, Alignment: "local_monotonic_anchor", EvidenceRef: ref}) {
		return false
	}
	attrs := map[string]any{"operation_kind": o.Kind, "operation_method": o.Method, "placement": placement,
		"parent_kind":             parentKind,
		"instrumentation_version": o.Version, "streaming": o.Streaming, "terminal_observed": o.Terminal,
		"aggregation":        "union_within_same_clock_and_scope_required_nested_operations_not_additive",
		"process_completion": "not_implied_by_method_return", "cross_host_alignment": "unverified",
		"anchor_uncertainty_ns": (o.Clock.After - o.Clock.Before + 1) / 2}
	if o.Method == "execute_cmd_background" {
		attrs["measurement_scope_detail"] = "background_launch_only"
	}
	id := stableAnalysisID("jiuwen-sandbox-operation", identity.AttemptID, o.ID)
	point := func(name string, offset int64) AnalysisEvent {
		p := analysisEvent(ref, line, name, "jiuwen_sandbox_operation", o.Clock.Domain, jiuwenSandboxOperationScope, offset, identity, attrs)
		p.ID = stableAnalysisID("jiuwen-sandbox-operation-event", id, name)
		return p
	}
	start := point("operation_started", *o.Start)
	s.Events = append(s.Events, start)
	if !o.Terminal {
		return false
	}
	end := point("operation_finished", *o.End)
	s.Events = append(s.Events, end)
	outcome := "failed"
	if o.Outcome == "returned" {
		outcome = "succeeded"
	} else if o.Outcome == "cancelled" || o.Outcome == "closed" {
		outcome = "canceled"
	}
	s.interval(id, "jiuwen.sandbox."+o.Kind+"."+o.Method, "jiuwen_sandbox_operation", jiuwenSandboxOperationScope, outcome, start, end, attrs)
	if parent != "" {
		s.Edges = append(s.Edges, AnalysisEdge{From: parent, To: id, Kind: "sandbox_operation_identity", Correlation: "exact_id", EvidenceRefs: []string{ref}})
	}
	return true
}

func (s *AnalysisSnapshot) jiuwenSandboxOperations(a traceAttempt, expected *bool) {
	coverage := SourceCoverage{Source: "jiuwen_sandbox_operation_embedded", AttemptID: a.AttemptID, Integrity: "complete", Status: "unknown", Missing: []string{"uninstrumented_operation_denominator_unknown", "stream_lifecycle_includes_consumer_pause", "cross_host_clock_alignment"}}
	seen := map[string]bool{}
	for _, span := range s.NativeSpans {
		if span.AttemptID != a.AttemptID || span.SandboxOperation == nil {
			continue
		}
		o := span.SandboxOperation
		coverage.Started++
		if seen[o.ID] {
			s.problem("duplicate Jiuwen LOCAL operation identity")
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
			continue
		}
		seen[o.ID] = true
		parent, parentKind := "", "unassociated"
		parentIdentityConflict := o.Identity.Trace != "" && (o.Identity.Trace != span.TraceID || o.Identity.Span != span.ParentSpanID)
		if parentIdentityConflict {
			coverage.Missing = append(coverage.Missing, "native_parent_identity_conflict")
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
		}
		for _, candidate := range s.NativeSpans {
			if parentIdentityConflict {
				break
			}
			if candidate.AttemptID != a.AttemptID || candidate.TraceID != span.TraceID || candidate.SpanID != span.ParentSpanID {
				continue
			}
			if o.Identity.Trace != "" && !candidate.AuthoritativeTool {
				coverage.Missing = append(coverage.Missing, "native_parent_identity_conflict")
				coverage.Integrity, coverage.Status = "incomplete", "incomplete"
				break
			}
			// A carried ToolCallID can belong to an earlier tool (for example todo).
			// It must not replace the operation's actual native Agent parent.
			if candidate.AuthoritativeTool {
				if o.Identity.Tool == "" || candidate.ToolCallID != o.Identity.Tool {
					coverage.Missing = append(coverage.Missing, "native_parent_tool_identity_conflict")
					coverage.Integrity, coverage.Status = "incomplete", "incomplete"
					break
				}
				parentKind = "native_tool"
			} else if candidate.Name == "native.invoke_agent" {
				parentKind = "native_agent"
			} else {
				parentKind = "native_operation"
			}
			parent = candidate.ID
			break
		}
		if parent == "" {
			coverage.Missing = append(coverage.Missing, "native_parent_identity_unassociated")
		}
		if s.sandboxOperation(o, span.AnalysisIdentity, span.EvidenceRef, uint64(span.SourceLine), parent, parentKind, "embedded") {
			coverage.Paired++
		} else {
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
		}
	}
	if expected == nil && coverage.Started == 0 {
		return
	}
	if expected != nil && !*expected {
		coverage.Status = "not_enabled"
		if coverage.Started > 0 {
			s.problem("disabled Jiuwen LOCAL operation observation has records")
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
		}
	} else if coverage.Started == 0 {
		coverage.Missing = append(coverage.Missing, "declared_instrumentation_has_no_observed_operation_cannot_prove_zero_calls")
	}
	s.Coverage = append(s.Coverage, coverage)
}

func (s *AnalysisSnapshot) jiuwenWorkerOperations(a traceAttempt, row jiuwenWorkerRow, point AnalysisEvent, parent string) bool {
	if row.SandboxOperationStatus == "" {
		return true
	} // Historical worker evidence has no declaration.
	coverage := SourceCoverage{Source: "jiuwen_sandbox_operation_worker", AttemptID: a.AttemptID, Integrity: "complete", Status: "complete", Missing: []string{"stream_lifecycle_includes_consumer_pause"}}
	defer func() { s.Coverage = append(s.Coverage, coverage) }()
	if row.SandboxOperationStatus != "enabled" || len(row.SandboxOperations) == 0 {
		coverage.Status = "incomplete"
		coverage.Missing = append(coverage.Missing, "declared_worker_operation_not_observed")
		return true
	}
	for _, o := range row.SandboxOperations {
		if !o.Valid() || o.Identity.Run != s.RunID || o.Identity.Task != a.OccurrenceID || o.Identity.Invocation != row.Invocation || o.Identity.Tool != row.Identity.Tool || o.Identity.Request != row.Identity.Request || o.Identity.Session != row.Identity.Session {
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
			return false
		}
		coverage.Started++
		if s.sandboxOperation(o, point.AnalysisIdentity, point.EvidenceRef, point.SourceLine, parent, "worker_invocation", "external") {
			coverage.Paired++
		} else {
			coverage.Integrity, coverage.Status = "incomplete", "incomplete"
		}
	}
	return true
}
