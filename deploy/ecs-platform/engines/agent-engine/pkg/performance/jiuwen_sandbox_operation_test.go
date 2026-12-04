package performance

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"
)

func sandboxOperationFixture(t *testing.T) *JiuwenSandboxOperation {
	t.Helper()
	var o JiuwenSandboxOperation
	if err := json.Unmarshal([]byte(`{"schema_version":1,"instrumentation_version":"jiuwen-local-operation-v1","operation_id":"0123456789abcdef0123456789abcdef","kind":"shell","method":"execute_cmd_stream","streaming":true,"start_offset_ns":10,"end_offset_ns":90,"terminal_observed":true,"outcome":"returned","clock":{"emitter_id":"0123456789abcdef0123456789abcdef","clock_domain":"jiuwen-operation/0123456789abcdef0123456789abcdef","origin_monotonic_ns":1001,"origin_unix_ns":1700000000000000000,"anchor_before_monotonic_ns":1000,"anchor_after_monotonic_ns":1002},"identity":{"run_id":"run","task_id":"task","session_id":"session","request_id":"request","tool_call_id":"tool","invocation_id":"invocation"}}`), &o); err != nil {
		t.Fatal(err)
	}
	return &o
}

func TestSandboxOperationMonotonicLifetimeAndIncompleteTerminal(t *testing.T) {
	o := sandboxOperationFixture(t)
	s := AnalysisSnapshot{RunID: "run"}
	id := AnalysisIdentity{AttemptID: "attempt"}
	if !s.sandboxOperation(o, id, "ref", 1, "parent", "worker_invocation", "external") || len(s.Intervals) != 1 || s.Intervals[0].DurationNS != 80 {
		t.Fatal("actual operation window missing", s.Diagnostics)
	}
	if s.Intervals[0].Scope != jiuwenSandboxOperationScope || s.Intervals[0].Attributes["aggregation"] != "union_within_same_clock_and_scope_required_nested_operations_not_additive" {
		t.Fatal("scope lost")
	}
	if !identityOnlyEdge(s.Edges[0].Kind) {
		t.Fatal("identity-only association must not become cross-clock timestamp flow")
	}
	o.Terminal = false
	o.End = nil
	o.Outcome = ""
	s = AnalysisSnapshot{RunID: "run"}
	if !o.Valid() || s.sandboxOperation(o, id, "ref", 1, "parent", "native_tool", "embedded") || len(s.Intervals) != 0 || len(s.Events) != 1 {
		t.Fatal("missing terminal became a complete duration")
	}
}

func TestSandboxOperationUsesExactNativeParentNotCarriedToolID(t *testing.T) {
	for _, tc := range []struct {
		name   string
		mutate func(*JiuwenSandboxOperation, *AnalysisNativeSpan, *AnalysisNativeSpan)
		kind   string
	}{
		{"agent_without_tool", func(o *JiuwenSandboxOperation, _, _ *AnalysisNativeSpan) { o.Identity.Tool = "" }, "native_agent"},
		{"agent_with_carried_todo_id", func(_ *JiuwenSandboxOperation, _, _ *AnalysisNativeSpan) {}, "native_agent"},
		{"exact_tool", func(o *JiuwenSandboxOperation, p, _ *AnalysisNativeSpan) {
			p.AuthoritativeTool, p.Name, p.ToolCallID = true, "native.tool.bash", o.Identity.Tool
			o.Identity.Trace, o.Identity.Span = p.TraceID, p.SpanID
		}, "native_tool"},
		{"other_native_parent", func(_ *JiuwenSandboxOperation, p, _ *AnalysisNativeSpan) { p.Name = "native.react_step" }, "native_operation"},
		{"parent_missing", func(_ *JiuwenSandboxOperation, _, span *AnalysisNativeSpan) {
			span.ParentSpanID = strings.Repeat("4", 16)
		}, "unassociated"},
		{"different_attempt", func(_ *JiuwenSandboxOperation, p, _ *AnalysisNativeSpan) { p.AttemptID = "another" }, "unassociated"},
		{"different_trace", func(_ *JiuwenSandboxOperation, p, _ *AnalysisNativeSpan) { p.TraceID = strings.Repeat("b", 32) }, "unassociated"},
		{"carried_tool_is_not_parent", func(o *JiuwenSandboxOperation, _, _ *AnalysisNativeSpan) {
			o.Identity.Trace, o.Identity.Span = strings.Repeat("a", 32), strings.Repeat("2", 16)
		}, "unassociated"},
		{"missing_parent_with_identity_conflict", func(o *JiuwenSandboxOperation, _, span *AnalysisNativeSpan) {
			o.Identity.Trace, o.Identity.Span = span.TraceID, span.ParentSpanID
			span.ParentSpanID = strings.Repeat("4", 16)
		}, "unassociated"},
		{"missing_parent_with_consistent_identity", func(o *JiuwenSandboxOperation, _, span *AnalysisNativeSpan) {
			span.ParentSpanID = strings.Repeat("4", 16)
			o.Identity.Trace, o.Identity.Span = span.TraceID, span.ParentSpanID
		}, "unassociated"},
		{"tool_id_conflict", func(_ *JiuwenSandboxOperation, p, _ *AnalysisNativeSpan) {
			p.AuthoritativeTool, p.Name, p.ToolCallID = true, "native.tool.bash", "different-tool"
		}, "unassociated"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			o := sandboxOperationFixture(t)
			identity := AnalysisIdentity{AttemptID: "attempt", ToolCallID: o.Identity.Tool}
			parent := AnalysisNativeSpan{AnalysisIdentity: identity, ID: "agent-parent", Name: "native.invoke_agent", TraceID: strings.Repeat("a", 32), SpanID: strings.Repeat("1", 16)}
			span := AnalysisNativeSpan{AnalysisIdentity: identity, ID: "operation-wall", TraceID: parent.TraceID, SpanID: strings.Repeat("3", 16), ParentSpanID: parent.SpanID, SandboxOperation: o, EvidenceRef: "ref", SourceLine: 1}
			carried := AnalysisNativeSpan{AnalysisIdentity: identity, ID: "prior-tool", Name: "native.tool.todo", AuthoritativeTool: true, TraceID: parent.TraceID, SpanID: strings.Repeat("2", 16)}
			tc.mutate(o, &parent, &span)
			s := AnalysisSnapshot{RunID: "run", NativeSpans: []AnalysisNativeSpan{carried, parent, span}}
			enabled := true
			s.jiuwenSandboxOperations(traceAttempt{AttemptID: "attempt"}, &enabled)
			if len(s.Intervals) != 1 || s.Intervals[0].DurationNS != 80 || s.Intervals[0].Attributes["parent_kind"] != tc.kind {
				t.Fatal("parent classification changed measured duration or is incorrect", s.Intervals)
			}
			if tc.kind == "unassociated" {
				if len(s.Edges) != 0 || !slices.Contains(s.Coverage[0].Missing, "native_parent_identity_unassociated") {
					t.Fatal("missing or contradictory parent became an exact association", s.Edges, s.Coverage)
				}
			} else if len(s.Edges) != 1 || s.Edges[0].From != parent.ID || !identityOnlyEdge(s.Edges[0].Kind) || slices.Contains(s.Coverage[0].Missing, "native_parent_identity_unassociated") {
				t.Fatal("actual native parent lost or replaced with a carried ToolCallID", s.Edges, s.Coverage)
			}
			wantStatus := "unknown"
			if tc.name == "carried_tool_is_not_parent" || tc.name == "tool_id_conflict" || tc.name == "missing_parent_with_identity_conflict" {
				wantStatus = "incomplete"
			}
			if s.Coverage[0].Paired != 1 || s.Coverage[0].Status != wantStatus || s.Coverage[0].ExpectedOperations != nil {
				t.Fatal("known parent must not imply complete instrumentation coverage", s.Coverage)
			}
		})
	}
}

func TestSandboxOperationRejectsContradictoryMetadata(t *testing.T) {
	for _, mutate := range []func(*JiuwenSandboxOperation){
		func(o *JiuwenSandboxOperation) { o.Clock.Origin++ },
		func(o *JiuwenSandboxOperation) { o.Kind = "remote" },
		func(o *JiuwenSandboxOperation) { o.Streaming = false },
		func(o *JiuwenSandboxOperation) { o.Outcome = "success" },
		func(o *JiuwenSandboxOperation) { o.Identity.Trace = "0123456789abcdef0123456789abcdef" },
		func(o *JiuwenSandboxOperation) { *o.End = 1 },
	} {
		o := sandboxOperationFixture(t)
		mutate(o)
		if o.Valid() {
			t.Fatal("contradictory evidence accepted")
		}
	}
}

func TestSandboxOperationWorkerRequiresExactInvocationIdentity(t *testing.T) {
	o := sandboxOperationFixture(t)
	s := AnalysisSnapshot{RunID: "run"}
	a := traceAttempt{AttemptID: "attempt", OccurrenceID: "task"}
	row := jiuwenWorkerRow{Invocation: "invocation", Identity: jiuwenRemoteIdentity{Run: "run", Task: "task", Tool: "tool", Session: "session", Request: "request"}, SandboxOperationStatus: "enabled", SandboxOperations: []*JiuwenSandboxOperation{o}}
	if !s.jiuwenWorkerOperations(a, row, AnalysisEvent{EvidenceRef: "ref"}, "parent") || len(s.Intervals) != 1 {
		t.Fatal("exact operation rejected")
	}
	o.Identity.Invocation = "different"
	if s.jiuwenWorkerOperations(a, row, AnalysisEvent{}, "parent") {
		t.Fatal("cross invocation operation accepted")
	}
}

func TestSandboxOperationMissingWholeSourceIsNotZero(t *testing.T) {
	s := AnalysisSnapshot{}
	enabled := true
	s.jiuwenSandboxOperations(traceAttempt{AttemptID: "attempt"}, &enabled)
	if len(s.Coverage) != 1 || s.Coverage[0].Status != "unknown" || s.Coverage[0].ExpectedOperations != nil || len(s.Intervals) != 0 {
		t.Fatal("missing observation became complete zero coverage")
	}
}
