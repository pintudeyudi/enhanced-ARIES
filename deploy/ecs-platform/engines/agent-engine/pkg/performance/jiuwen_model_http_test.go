package performance

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestJiuwenModelHTTPSSECloseRequiresProtocolAndNativeCompletion(t *testing.T) {
	for _, version := range []string{"http11", "http2"} {
		for _, name := range []string{"done", "historical", "missing_done", "model_error", "model_cancelled", "consumer_closed", "close_failed", "close_cancelled", "missing_close_callback", "wrong_pending_phase"} {
			t.Run(version+"/"+name, func(t *testing.T) {
				root, dir, index, o := modelObservationFixture(t, modelSDKExhausted)
				r := httpMeasuredFixture(t, strings.Repeat("a", 32), 20000)
				r.Outcome = "consumer_closed"
				*r.Body.Calls, *r.Body.Exhausted = 2, 0
				done, closeStart, closeEnd := *r.Start+280000, *r.Start+290000, *r.Start+295000
				r.SSE = &JiuwenModelHTTPSSE{Done: &done}
				r.Events = append(r.Events[:3], JiuwenModelHTTPEvent{version + ".response_closed.started", &closeStart}, JiuwenModelHTTPEvent{version + ".response_closed.complete", &closeEnd})
				for i := range r.Events {
					r.Events[i].Name = strings.ReplaceAll(r.Events[i].Name, "http11", version)
				}
				switch name {
				case "historical":
					r.SSE = nil
				case "missing_done":
					r.SSE.Done = nil
				case "model_error":
					o.Outcome = "error"
					*o.Pull.Exhausted, *o.Pull.Failed = 0, 1
				case "model_cancelled":
					o.Outcome = "cancelled"
					*o.Pull.Exhausted, *o.Pull.Cancelled = 0, 1
				case "consumer_closed":
					o.Outcome = "consumer_closed"
					*o.Pull.Exhausted, *o.Pull.Closed = 0, 1
				case "close_failed":
					*r.Close.Returned, *r.Close.Failed = 0, 1
				case "close_cancelled":
					*r.Close.Returned, *r.Close.Cancelled = 0, 1
				case "missing_close_callback":
					r.Events = r.Events[:3]
				case "wrong_pending_phase":
					r.Events[2].Name = version + ".send_request_body.started"
				}
				o.HTTP = &JiuwenModelHTTP{Schema: 1, Errors: []string{}, Requests: []JiuwenModelHTTPRequest{r}}
				if !o.Valid() {
					t.Fatal("truthful observation rejected")
				}
				writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
				s, err := BuildSnapshot(dir)
				if err != nil {
					t.Fatal(err)
				}
				for _, c := range s.Coverage {
					if c.Source != "jiuwen_model_http" {
						continue
					}
					missing := strings.Contains(strings.Join(c.Missing, ","), "transport_phase_terminal_missing")
					if missing != (name != "done") {
						t.Fatalf("terminal loss classification: %+v", c)
					}
				}
				for _, i := range s.Intervals {
					if i.Name == "jiuwen.model.http."+version+".receive_response_body" {
						t.Fatal("protocol DONE fabricated a body EOF interval")
					}
					if i.Name == "jiuwen.model.http.lifecycle" && i.Attributes["http_body_eof_observed"] != false {
						t.Fatal("false body EOF")
					}
				}
				trace, err := ProjectTraceDomain(s, o.Clock.Domain)
				if err != nil {
					t.Fatal(err)
				}
				otlp, err := ProjectOTLP(s)
				if err != nil {
					t.Fatal(err)
				}
				for _, value := range []any{trace, otlp} {
					encoded, err := json.Marshal(value)
					if err != nil {
						t.Fatal(err)
					}
					if strings.Contains(string(encoded), "receive_response_body.complete") {
						t.Fatal("export invented HTTP EOF")
					}
				}
			})
		}
	}
}

// The ECS native tests export payload-free SDK observations for parser/exports.
func TestJiuwenModelHTTPProducedSSEObservations(t *testing.T) {
	path := os.Getenv("ARIES_MODEL_HTTP_INTEGRATION_FIXTURES")
	if path == "" {
		t.Skip("requires the pinned ECS SDK fixture")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var bundle struct {
		Fixtures []struct {
			Name, Source string
			Observation  json.RawMessage
		}
	}
	if err := json.Unmarshal(raw, &bundle); err != nil {
		t.Fatal(err)
	}
	if len(bundle.Fixtures) == 0 {
		t.Fatal("no producer fixtures")
	}
	for _, f := range bundle.Fixtures {
		t.Run(f.Name, func(t *testing.T) {
			var o JiuwenModelObservation
			if err := json.Unmarshal(f.Observation, &o); err != nil || !o.Valid() {
				t.Fatalf("producer observation rejected: %v", err)
			}
			if f.Source == "live_attribute" {
				return
			}
			_, dir, _, measured := modelObservationFixture(t, string(f.Observation))
			s, err := BuildSnapshot(dir)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := ProjectTraceDomain(s, measured.Clock.Domain); err != nil {
				t.Fatal(err)
			}
			if _, err := ProjectOTLP(s); err != nil {
				t.Fatal(err)
			}
			for _, c := range s.Coverage {
				if c.Source != "jiuwen_model_http" {
					continue
				}
				for _, missing := range c.Missing {
					if f.Name == "sse_done_without_eof" && missing != "server_not_observed" {
						t.Fatal("real SDK DONE misclassified", c)
					}
				}
			}
		})
	}
}

func httpMeasuredFixture(t *testing.T, id string, start int64) JiuwenModelHTTPRequest {
	t.Helper()
	p := func(n int64) *int64 { return &n }
	done := true
	return JiuwenModelHTTPRequest{ID: id, Start: p(start), Headers: p(start + 10000), SendEnd: p(start + 11000), SendOutcome: "succeeded", HTTPStatus: p(200), End: p(start + 300000), Terminal: &done, Outcome: "exhausted",
		Events: []JiuwenModelHTTPEvent{{"http11.receive_response_headers.started", p(start + 1000)}, {"http11.receive_response_headers.complete", p(start + 9000)}, {"http11.receive_response_body.started", p(start + 12000)}, {"http11.receive_response_body.complete", p(start + 290000)}},
		Body:   &JiuwenModelHTTPBody{Calls: p(3), Yielded: p(2), Exhausted: p(1), Failed: p(0), Cancelled: p(0), Duration: p(20000), Bytes: p(5)},
		Close:  &JiuwenModelClose{Calls: p(1), Returned: p(1), Failed: p(0), Cancelled: p(0), Duration: p(100)}}
}

func TestJiuwenModelHTTPExactRetriesAndMeasuredBoundariesInBothExports(t *testing.T) {
	root, dir, index, o := modelObservationFixture(t, modelSDKExhausted)
	o.HTTP = &JiuwenModelHTTP{Schema: 1, Errors: []string{}, Requests: []JiuwenModelHTTPRequest{httpMeasuredFixture(t, strings.Repeat("a", 32), 20000), httpMeasuredFixture(t, strings.Repeat("b", 32), 400000)}}
	writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
	events, boundary := boundaryFixture(t, root)
	ids := map[string]string{}
	for _, e := range events {
		e["route"] = "chat_completions"
		key := e["model_request_instance_id"].(string)
		if ids[key] == "" {
			ids[key] = o.HTTP.Requests[len(ids)].ID
		}
		if e["event"] != "http_request_received" {
			e["native_llm_call_id"], e["native_llm_identity_status"] = o.Identity.Call, "exact"
			e["native_http_request_id"], e["native_http_identity_status"] = ids[key], "exact"
		}
	}
	writeBoundaryFixture(t, root, events, boundary)
	writeSummaryJSON(t, root, "run-result.json", map[string]any{"run_id": "run", "attempts": []traceAttempt{{AttemptID: "run/occ", OccurrenceID: "occ", AgentSessionID: "jiuwen-session", ModelSessionID: "model"}}})
	s, err := BuildSnapshot(dir)
	if err != nil {
		t.Fatal(err)
	}
	links := 0
	for _, e := range s.Edges {
		if e.Kind == "model_http_request_identity" {
			links++
			if !identityOnlyEdge(e.Kind) {
				t.Fatal("HTTP identity aligned clocks")
			}
		}
	}
	if links != 2 {
		t.Fatalf("HTTP retry identities merged or lost: %d", links)
	}
	measured := 0
	for _, i := range s.Intervals {
		if i.Category == jiuwenModelHTTPCategory {
			measured++
			if i.Name == "jiuwen.model.http.http11.receive_response_body" && (i.DurationNS != 278000 || i.Attributes["http_body_pull_duration_ns"] != int64(20000)) {
				t.Fatal("consumer pauses became body pull", i)
			}
			if strings.Contains(i.Name, "pull") {
				t.Fatal("body accumulator became a fake continuous span")
			}
		}
	}
	if measured != 8 {
		t.Fatal("missing real HTTP endpoints", measured)
	}
	found := false
	for _, c := range s.Coverage {
		if c.Source == "jiuwen_model_http" {
			found = true
			if c.Status != "complete" || c.Paired != 2 {
				t.Fatal(c)
			}
		}
	}
	if !found {
		t.Fatal("HTTP coverage absent")
	}
	trace, err := ProjectTraceDomain(s, o.Clock.Domain)
	if err != nil {
		t.Fatal(err)
	}
	count := 0
	for _, e := range trace.Events {
		if e.Category == jiuwenModelHTTPCategory && e.Phase == "X" {
			count++
		}
	}
	if count != 8 {
		t.Fatal("Perfetto lost measured HTTP windows", count)
	}
	otlp, err := ProjectOTLP(s)
	if err != nil {
		t.Fatal(err)
	}
	count = 0
	for _, r := range otlp.Request.ResourceSpans {
		for _, scope := range r.ScopeSpans {
			for _, span := range scope.Spans {
				if span.Name == "jiuwen.model.http.send" {
					count++
					if span.Kind != 3 {
						t.Fatal("HTTP client role lost")
					}
				}
			}
		}
	}
	if count != 2 {
		t.Fatal("OTLP lost per-attempt client windows", count)
	}
}

func TestJiuwenModelHTTPRejectsBrokenMeasurementsAndPreservesHistoricalUnknown(t *testing.T) {
	var baseline JiuwenModelObservation
	if err := json.Unmarshal([]byte(modelSDKExhausted), &baseline); err != nil {
		t.Fatal(err)
	}
	if baseline.HTTP != nil || !baseline.Valid() {
		t.Fatal("historical missing HTTP became zero or invalid")
	}
	for _, name := range []string{"private_event", "private_error", "missing_counter", "counter_sum", "outside_parent", "event_after_end", "false_terminal", "duplicate_request", "status_without_headers"} {
		t.Run(name, func(t *testing.T) {
			o := baseline
			r := httpMeasuredFixture(t, strings.Repeat("a", 32), 20000)
			o.HTTP = &JiuwenModelHTTP{Schema: 1, Errors: []string{}, Requests: []JiuwenModelHTTPRequest{r}}
			switch name {
			case "private_event":
				o.HTTP.Requests[0].Events[0].Name = "PRIVATE URL"
			case "private_error":
				o.HTTP.Errors = []string{"PRIVATE ERROR"}
			case "missing_counter":
				r.Body.Bytes = nil
			case "counter_sum":
				*r.Body.Calls = 4
			case "outside_parent":
				*r.End = *o.End + 1
			case "event_after_end":
				*r.Events[3].Offset = *r.End + 1
			case "false_terminal":
				o.HTTP.Requests[0].End = nil
			case "duplicate_request":
				o.HTTP.Requests = append(o.HTTP.Requests, r)
			case "status_without_headers":
				o.HTTP.Requests[0].Headers = nil
			}
			if o.Valid() {
				t.Fatal("invalid HTTP observation accepted")
			}
		})
	}
}

func TestJiuwenModelHTTPPartialAndAmbiguousTransportNeverInventTerminal(t *testing.T) {
	for _, name := range []string{"pending_body", "pending_close", "duplicate_start", "close_failure_after_eof"} {
		t.Run(name, func(t *testing.T) {
			root, dir, index, o := modelObservationFixture(t, modelSDKExhausted)
			r := httpMeasuredFixture(t, strings.Repeat("a", 32), 20000)
			if name == "duplicate_start" {
				e := r.Events[0]
				r.Events = append([]JiuwenModelHTTPEvent{e}, r.Events...)
			} else if name == "close_failure_after_eof" {
				*r.Close.Returned, *r.Close.Failed = 0, 1
			} else {
				*r.Terminal = false
				r.End, r.Outcome = nil, ""
				if name == "pending_body" {
					*r.Body.Calls++
				} else {
					*r.Close.Calls++
				}
			}
			o.HTTP = &JiuwenModelHTTP{Schema: 1, Requests: []JiuwenModelHTTPRequest{r}, Errors: []string{}}
			if !o.Valid() {
				t.Fatal("truthful unfinished observation rejected")
			}
			writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
			s, err := BuildSnapshot(dir)
			if err != nil {
				t.Fatal(err)
			}
			for _, i := range s.Intervals {
				if name == "duplicate_start" && i.Name == "jiuwen.model.http.http11.receive_response_headers" {
					t.Fatal("ambiguous transport phase fabricated a duration")
				}
				if (name == "pending_body" || name == "pending_close") && i.Name == "jiuwen.model.http.lifecycle" {
					t.Fatal("unfinished HTTP request got an invented end")
				}
				if name == "close_failure_after_eof" && i.Name == "jiuwen.model.http.lifecycle" && (i.Outcome != "failed" || i.Attributes["http_lifecycle_outcome"] != "exhausted" || i.Attributes["http_close_failed"] != int64(1)) {
					t.Fatal("close failure overwrote EOF or became transport success")
				}
			}
		})
	}
}
