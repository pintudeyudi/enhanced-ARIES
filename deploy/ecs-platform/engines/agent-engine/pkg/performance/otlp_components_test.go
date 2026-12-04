package performance

import (
	"bytes"
	"encoding/json"
	"reflect"
	"strconv"
	"testing"
)

func TestProjectOTLPComponentsUseEvidenceRoleAndBoundedRPCKinds(t *testing.T) {
	for _, test := range []struct {
		name, category, scope, owner, service, component string
		kind                                             int
	}{
		{"jiuwen.chat", "runner", "controller_operation", "", "aries-controller", "harness_client", 1},
		{"jiuwen.start.health", "runner", "controller_operation", "", "aries-controller", "harness_client", 1},
		{"agent.run", "runner", "controller_operation", "", "aries-controller", "runner", 1},
		{"sandbox.exec", "sandbox_client", "client", "", "aries-controller", "sandbox_sdk", 1},
		{"model.http_request", "model", "model_proxy_handler", "", "aries-controller", "model_proxy", 2},
		{"model.http_request", "model", "unrecognized_window", "", "aries-controller", "model_proxy", 1},
		{"model.session_initialization", "model", "model_session_initialization", "", "aries-controller", "model_proxy", 1},
		{"jiuwen.bridge.forwarding", "jiuwen_remote_bridge", jiuwenBridgeScope, "", "aries-controller", "remote_bridge", 2},
		{"jiuwen.bridge.http_do", jiuwenTransportCategory, "controller_http_do_until_response_headers_or_error_including_worker_wait_not_network_latency", "", "aries-controller", "remote_bridge", 3},
		{"jiuwen.bridge.response_copy", jiuwenTransportCategory, "controller_response_body_read_and_downstream_write_including_flush_not_process_execution", "", "aries-controller", "remote_bridge", 1},
		{"jiuwen.provider.request", "jiuwen_remote_provider", jiuwenProviderScope, "", "jiuwenswarm-agent", "remote_provider", 1},
		{"jiuwen.provider.http_request", jiuwenProviderTransportCategory, "provider_aiohttp_request_start_until_response_headers_or_exception_not_body_completion", "", "jiuwenswarm-agent", "remote_provider", 3},
		{"jiuwen.provider.frame_consumption", jiuwenProviderTransportCategory, "provider_protocol_consumption_including_result_conversion_and_consumer_yields_not_pure_read", "", "jiuwenswarm-agent", "remote_provider", 1},
		{"jiuwen.model.stream.lifecycle", "jiuwen_model_stream", jiuwenModelScope, "", "jiuwenswarm-agent", "model_stream", 1},
		{"jiuwen.worker.native_operation_request", "jiuwen_remote_worker", jiuwenWorkerScope, "", "jiuwenswarm-worker", "remote_worker", 2},
		{"jiuwen.worker.native_handler", jiuwenWorkerPhaseCategory, "worker_native_handler", "", "jiuwenswarm-worker", "remote_worker", 1},
		{"jiuwen.process.command", "jiuwen_process", "process", "harness", "jiuwenswarm-agent", "native_process", 1},
		{"jiuwen.process.command", "jiuwen_process", "process", "bridge", "jiuwenswarm-worker", "native_process", 1},
		{"jiuwen.process.command", "jiuwen_process", "process", "", "aries-unknown", "native_process", 1},
		{"model.http_request", "unrecognized", "model_proxy_handler", "", "aries-unknown", "unknown", 1},
		{"jiuwen.worker.native_operation_request", "unrecognized", jiuwenWorkerScope, "", "aries-unknown", "unknown", 1},
	} {
		t.Run(test.name+"/"+test.category+"/"+test.scope+"/"+test.owner, func(t *testing.T) {
			snapshot := otlpFixture(t)
			interval := snapshot.Intervals[0]
			interval.Name, interval.Category, interval.Scope = test.name, test.category, test.scope
			interval.Attributes = map[string]any{"source_owner": test.owner}
			snapshot.Intervals, snapshot.Edges = []AnalysisInterval{interval}, nil
			out, err := ProjectOTLP(sealOTLPFixture(t, snapshot))
			if err != nil {
				t.Fatal(err)
			}
			if len(out.Request.ResourceSpans) != 1 || len(otlpSpans(out)) != 1 {
				t.Fatal("component classification added or lost spans")
			}
			service, _ := otlpAttribute(out.Request.ResourceSpans[0].Resource.Attributes, "service.name")
			span := otlpSpans(out)[0]
			component, _ := otlpAttribute(span.Attributes, "aries.component")
			if service.StringValue == nil || *service.StringValue != test.service || component.StringValue == nil || *component.StringValue != test.component || span.Kind != test.kind {
				t.Fatalf("wrong execution role or RPC semantics: service=%+v component=%+v kind=%d", service, component, span.Kind)
			}
			for _, attrs := range [][]OTLPKeyValue{span.Attributes, out.Request.ResourceSpans[0].Resource.Attributes} {
				for _, key := range []string{"cloud.provider", "aries.cloud.provider", "host.name", "service.instance.id"} {
					if _, exists := otlpAttribute(attrs, key); exists {
						t.Fatalf("invented deployment attribute %s", key)
					}
				}
			}
		})
	}
}

func TestProjectOTLPComponentsPreserveEventsParentsAndCrossClockLinks(t *testing.T) {
	snapshot := otlpLifecycleFixture(t)
	snapshot.Intervals[0].Category = "runner"
	snapshot.Intervals[1].Name, snapshot.Intervals[1].Category = "jiuwen.provider.request", "jiuwen_remote_provider"
	snapshot.Intervals[1].Scope = jiuwenProviderScope
	snapshot.Intervals[2].Name, snapshot.Intervals[2].Category = "jiuwen.worker.native_operation_request", "jiuwen_remote_worker"
	snapshot.Intervals[2].Scope = jiuwenWorkerScope
	clock := snapshot.Clocks[0]
	clock.ID = "worker"
	snapshot.Clocks = append(snapshot.Clocks, clock)
	snapshot.Intervals[2].ClockDomain = clock.ID
	// Even an exact parent assertion must remain a Link across clock domains.
	snapshot.Edges[1].Kind, snapshot.Edges[1].Correlation = "parent", "exact_id"
	snapshot = sealOTLPFixture(t, snapshot)
	before, _ := json.Marshal(snapshot)
	out, err := ProjectOTLP(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	if len(out.Request.ResourceSpans) != 3 || out.Manifest.SpanCount != 3 || out.Manifest.SpanEventCount != 5 || len(out.Manifest.ExcludedEdges) != 0 {
		t.Fatalf("resource partition changed projection accounting: %+v", out.Manifest)
	}
	spans := map[string]OTLPSpan{}
	for _, span := range otlpSpans(out) {
		id, _ := otlpAttribute(span.Attributes, "aries.operation_id")
		spans[*id.StringValue] = span
	}
	for i, interval := range snapshot.Intervals {
		span := spans[interval.ID]
		if span.SpanID != otlpID(8, "span", snapshot.SnapshotID, interval.ID) || span.TraceID != out.Manifest.TraceID ||
			span.StartTimeUnixNano != strconv.FormatInt(clock.OriginUTC.UnixNano()+interval.StartNS, 10) ||
			span.EndTimeUnixNano != strconv.FormatInt(clock.OriginUTC.UnixNano()+interval.EndNS, 10) ||
			out.Manifest.Operations[i].SpanID != span.SpanID {
			t.Fatalf("identity/time/manifest changed for %s", interval.ID)
		}
	}
	if spans["child"].ParentSpanID != spans["parent"].SpanID || spans["zero"].ParentSpanID != "" || len(spans["zero"].Links) != 1 || spans["zero"].Links[0].SpanID != spans["child"].SpanID || len(spans["parent"].Events) != 5 {
		t.Fatal("grouping changed exact parents, cross-clock links or lifecycle events")
	}
	after, _ := json.Marshal(snapshot)
	if !bytes.Equal(before, after) {
		t.Fatal("OTLP component projection modified the source snapshot")
	}
	var loaded AnalysisSnapshot
	decoder := json.NewDecoder(bytes.NewReader(before))
	decoder.UseNumber()
	if err := decoder.Decode(&loaded); err != nil {
		t.Fatal(err)
	}
	again, err := ProjectOTLP(loaded)
	if err != nil || !reflect.DeepEqual(out, again) {
		t.Fatal("resource grouping changed after snapshot reload", err)
	}
}

func TestProjectOTLPComponentsKeepNativeAgentWallClockSeparate(t *testing.T) {
	_, directory, _ := jiuwenSnapshotFixture(t)
	snapshot, err := BuildSnapshot(directory)
	if err != nil {
		t.Fatal(err)
	}
	count := int64(0)
	snapshot.NativeSpans[0].Observation = &JiuwenNativeObservation{Schema: 1, Role: "llm_call", RetainedEventCount: &count}
	snapshot.NativeSpans[1].Observation = &JiuwenNativeObservation{Schema: 1, Role: "provider", RetainedEventCount: &count}
	snapshot = sealOTLPFixture(t, snapshot)
	out, err := ProjectOTLP(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	nativeCount := 0
	for _, resource := range out.Request.ResourceSpans {
		for _, scope := range resource.ScopeSpans {
			if scope.Scope.Name != "aries.native_wall_spans" {
				continue
			}
			service, _ := otlpAttribute(resource.Resource.Attributes, "service.name")
			alignment, _ := otlpAttribute(resource.Resource.Attributes, "aries.alignment")
			if service.StringValue == nil || *service.StringValue != "jiuwenswarm-agent" || alignment.StringValue == nil || *alignment.StringValue != "unaligned_native_wall_clock" {
				t.Fatal("native Agent was assigned a host or aligned to the controller")
			}
			for i, span := range scope.Spans {
				nativeCount++
				original := snapshot.NativeSpans[i]
				component, _ := otlpAttribute(span.Attributes, "aries.component")
				want := "native_agent"
				if original.Observation.Role == "provider" {
					want = "remote_provider"
				}
				if span.Kind != 1 || span.TraceID != original.TraceID || span.SpanID != original.SpanID || span.ParentSpanID != original.ParentSpanID || span.StartTimeUnixNano != original.Start || span.EndTimeUnixNano != original.End || component.StringValue == nil || *component.StringValue != want {
					t.Fatal("native model/provider observation was relabeled as RPC or its identity/time changed")
				}
			}
		}
	}
	if nativeCount != 2 || len(otlpSpans(out)) != out.Manifest.SpanCount {
		t.Fatal("native spans lost in multi-resource projection")
	}
}
