package performance

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// Observations from the actual pinned image8 SDK, with two concurrent JSON
// calls and HTTP 500 retries, plus unchanged return/error/cancellation cases.
func modelInvokeFixtures(t *testing.T) []json.RawMessage {
	t.Helper()
	b, err := os.ReadFile("testdata/jiuwen-model-invoke-sdk.json")
	if err != nil {
		t.Fatal(err)
	}
	var rows []struct {
		Observation json.RawMessage `json:"observation"`
	}
	if err := json.Unmarshal(b, &rows); err != nil {
		t.Fatal(err)
	}
	var out []json.RawMessage
	for _, row := range rows {
		out = append(out, row.Observation)
	}
	return out
}

func invokeCoverage(t *testing.T, snapshot AnalysisSnapshot) SourceCoverage {
	t.Helper()
	for _, c := range snapshot.Coverage {
		if c.Source == "jiuwen_model_invoke_observation" {
			return c
		}
	}
	t.Fatal("missing invoke coverage")
	return SourceCoverage{}
}

func TestJiuwenModelInvokeSDKFixturesAndTraceExports(t *testing.T) {
	for n, raw := range modelInvokeFixtures(t) {
		_, dir, _, o := modelObservationFixture(t, string(raw))
		s, err := BuildSnapshot(dir)
		if err != nil || s.IntegrityStatus != "complete" {
			t.Fatalf("fixture %d: %v %v", n, err, s.Diagnostics)
		}
		c := invokeCoverage(t, s)
		if c.Status != "complete" || c.ExpectedOperations == nil || *c.ExpectedOperations != 1 || c.Paired != 1 {
			t.Fatal("invoke missing from exact denominator", c)
		}
		if stream := modelObservationCoverage(t, s); stream.ExpectedOperations == nil || *stream.ExpectedOperations != 0 {
			t.Fatal("invoke entered stream denominator", stream)
		}
		var lifecycle *AnalysisInterval
		for i := range s.Intervals {
			if s.Intervals[i].Category == "jiuwen_model_invoke" {
				lifecycle = &s.Intervals[i]
			}
		}
		if lifecycle == nil || lifecycle.Scope != jiuwenModelInvokeScope || lifecycle.StartNS != *o.Start || lifecycle.EndNS != *o.End || lifecycle.Attributes["model_invoke_outcome"] != o.Outcome {
			t.Fatal("invoke lifecycle not preserved", lifecycle)
		}
		if lifecycle.Attributes["model_pull_duration_ns"] != nil {
			t.Fatal("invented iterator timing for invoke")
		}
		trace, err := ProjectTraceDomain(s, o.Clock.Domain)
		if err != nil {
			t.Fatal(err)
		}
		found := false
		for _, event := range trace.Events {
			if event.Name == "jiuwen.model.invoke.lifecycle" && event.Phase == "X" {
				found = true
			}
		}
		if !found {
			t.Fatal("invoke missing from Perfetto")
		}
		otlp, err := ProjectOTLP(s)
		if err != nil {
			t.Fatal(err)
		}
		found = false
		for _, resource := range otlp.Request.ResourceSpans {
			for _, scope := range resource.ScopeSpans {
				for _, span := range scope.Spans {
					if span.Name == "jiuwen.model.invoke.lifecycle" {
						for _, attr := range span.Attributes {
							if attr.Key == "aries.component" && attr.Value.StringValue != nil && *attr.Value.StringValue == "model_invoke" {
								found = true
							}
						}
					}
				}
			}
		}
		if !found {
			t.Fatal("invoke missing from OTLP component")
		}
	}
}

func TestJiuwenModelInvokeMissingObservationIsNotHistoricalCoverage(t *testing.T) {
	raw := modelInvokeFixtures(t)[0]
	for _, mode := range []string{"missing", "duplicate", "wrong_stream", "historical", "incomplete"} {
		t.Run(mode, func(t *testing.T) {
			root, dir, index, o := modelObservationFixture(t, string(raw))
			rows := index["spans"].([]map[string]any)
			switch mode {
			case "missing", "historical":
				rows = rows[:3]
			case "duplicate":
				duplicate := map[string]any{}
				for key, value := range rows[3] {
					duplicate[key] = value
				}
				duplicate["span_id"], duplicate["line"] = "5555555555555555", 5
				rows = append(rows, duplicate)
			case "wrong_stream":
				rows[2]["native_observation"].(map[string]any)["streaming"] = true
			case "incomplete":
				*o.Terminal, o.End, o.Outcome, o.Completeness = false, nil, "", "incomplete"
				o.HTTP = nil
			}
			if mode == "historical" {
				delete(index, "model_invoke_observation_expected")
			}
			index["spans"], index["records_seen"], index["matched_spans"] = rows, len(rows), len(rows)
			writeSummaryJSON(t, filepath.Join(root, "occ/harness"), "native-spans-index.json", index)
			s, err := BuildSnapshot(dir)
			if err != nil {
				t.Fatal(err)
			}
			if mode == "historical" {
				for _, c := range s.Coverage {
					if c.Source == "jiuwen_model_invoke_observation" {
						t.Fatal("historical index acquired an unsupported claim")
					}
				}
			} else if c := invokeCoverage(t, s); c.Status != "incomplete" {
				t.Fatal("missing invoke claimed complete", c)
			}
		})
	}
}

func TestJiuwenModelInvokeRejectsInventedIteratorFieldsAndOutcome(t *testing.T) {
	raw := modelInvokeFixtures(t)[0]
	for _, mode := range []string{"schema", "method", "pull", "outcome", "endpoint"} {
		var o JiuwenModelObservation
		if err := json.Unmarshal(raw, &o); err != nil {
			t.Fatal(err)
		}
		switch mode {
		case "schema":
			o.Schema = 1
		case "method":
			o.Method = "stream"
		case "pull":
			o.Pull = &JiuwenModelPull{}
		case "outcome":
			o.Outcome = "exhausted"
		case "endpoint":
			*o.End = *o.Start - 1
		}
		if o.Valid() {
			t.Fatal("invalid invoke accepted", mode)
		}
	}
}
