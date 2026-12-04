package performance

import (
	"strings"
	"testing"
)

func jiuwenTerminalFixture(transport map[string]any, failure string) map[string]any {
	checkpoints := []map[string]any{}
	for i, entry := range []struct {
		name   string
		offset int
	}{
		{"request_started", 112}, {"request_returned", 502}, {"copy_started", 602},
		{"read_eof", 952}, {"copy_returned", 1002}, {"handler_finalize", 1190},
	} {
		errClass, ctx := "none", "none"
		if entry.name == "read_eof" {
			errClass = "eof"
		}
		if failure != "" && i >= 3 {
			if entry.name == "read_eof" {
				entry.name = "read_error"
			}
			if i < 5 {
				errClass = failure
			}
			if failure == "context_canceled" {
				ctx = "context_canceled"
			}
		}
		checkpoints = append(checkpoints, map[string]any{"sequence": i + 1, "name": entry.name, "offset_ns": entry.offset,
			"error_class": errClass, "request_context_error": ctx})
	}
	if failure != "" {
		transport["copy_error"] = true
		transport["body_read"].(map[string]any)["eof_observed"] = false
		transport["body_read"].(map[string]any)["error_count"] = 1
		phases := transport["phases"].([]map[string]any)
		phases[14]["failed"] = true
		phases = append(phases[:13], phases[14:]...)
		for i := range phases {
			phases[i]["sequence"] = i + 1
		}
		transport["phases"] = phases
	}
	return map[string]any{"schema_version": 1, "request_context_source": "inbound_http_request",
		"context_sampling": "synchronous_checkpoints_not_cancellation_instant", "bridge_revoked_at_finalize": false, "checkpoints": checkpoints}
}

func TestJiuwenTerminalDiagnosticsPreserveErrorsAndBothTraceExports(t *testing.T) {
	for _, failure := range []string{"", "context_canceled", "unexpected_eof", "eof"} {
		t.Run("copy_"+failure, func(t *testing.T) {
			root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
			transport := jiuwenTransportFixture()
			transport["terminal_diagnostics"] = jiuwenTerminalFixture(transport, failure)
			bridges[0]["transport_observation"] = transport
			bridges[0]["transport_complete"] = failure == ""
			writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
			s, err := BuildSnapshot(dir)
			if err != nil {
				t.Fatal(err, s.Diagnostics)
			}
			checkpoints := 0
			for _, e := range s.Events {
				if !strings.HasPrefix(e.Name, "jiuwen.bridge.transport.terminal.") {
					continue
				}
				checkpoints++
				if e.Name == "jiuwen.bridge.transport.terminal.copy_returned" {
					want := failure
					if want == "" {
						want = "none"
					}
					if e.Attributes["error_class"] != want || e.Attributes["context_sampling"] != "synchronous_checkpoints_not_cancellation_instant" {
						t.Fatal(e)
					}
				}
			}
			if checkpoints != 6 {
				t.Fatal("terminal checkpoints lost", checkpoints)
			}
			for _, interval := range s.Intervals {
				if interval.Name == "jiuwen.bridge.response_copy" && (interval.Outcome == "failed") != (failure != "") {
					t.Fatal("original copy outcome rewritten", interval)
				}
				if interval.Name == "jiuwen.bridge.transport_observation" && interval.Attributes["terminal_diagnostics_status"] != "observed" {
					t.Fatal("diagnostics status lost")
				}
			}
			trace, err := ProjectTrace(s)
			if err != nil {
				t.Fatal(err)
			}
			instantCount := 0
			for _, e := range trace.Events {
				if e.Phase == "i" && strings.HasPrefix(e.Name, "jiuwen.bridge.transport.terminal.") {
					instantCount++
				}
			}
			out, err := ProjectOTLP(s)
			if err != nil {
				t.Fatal(err)
			}
			spanEventCount := 0
			for _, span := range otlpSpans(out) {
				for _, e := range span.Events {
					if strings.HasPrefix(e.Name, "jiuwen.bridge.transport.terminal.") {
						spanEventCount++
					}
				}
			}
			if instantCount != 6 || spanEventCount != 6 {
				t.Fatal("Trace exports lost terminal evidence", instantCount, spanEventCount)
			}
		})
	}
}

func TestJiuwenTerminalDiagnosticsRejectInvalidOrContradictoryEvidence(t *testing.T) {
	for _, mode := range []string{"missing-revoked", "wrong-context-source", "unknown-error", "context-with-error-text", "duplicate-sequence", "reversed-time", "outside-cutoff", "copy-outcome-mismatch", "missing-final", "counter-mismatch"} {
		t.Run(mode, func(t *testing.T) {
			root, dir, bridge, worker, bridges, workers := jiuwenRemoteFixture(t)
			transport := jiuwenTransportFixture()
			d := jiuwenTerminalFixture(transport, "")
			c := d["checkpoints"].([]map[string]any)
			switch mode {
			case "missing-revoked":
				delete(d, "bridge_revoked_at_finalize")
			case "wrong-context-source":
				d["request_context_source"] = "guessed"
			case "unknown-error":
				c[3]["error_class"] = "raw error containing private endpoint"
			case "context-with-error-text":
				c[3]["request_context_error"] = "private error text"
			case "duplicate-sequence":
				c[3]["sequence"] = 1
			case "reversed-time":
				c[3]["offset_ns"] = 1
			case "outside-cutoff":
				c[5]["offset_ns"] = 1201
			case "copy-outcome-mismatch":
				c[4]["error_class"] = "unexpected_eof"
			case "missing-final":
				d["checkpoints"] = c[:5]
			case "counter-mismatch":
				c[3]["name"], c[3]["error_class"] = "read_error", "unexpected_eof"
			}
			transport["terminal_diagnostics"] = d
			bridges[0]["transport_observation"] = transport
			writeJiuwenRemoteFixture(t, root, bridge, worker, bridges, workers)
			s, err := BuildSnapshot(dir)
			if err == nil || s.IntegrityStatus != "incomplete" {
				t.Fatal("invalid diagnostics accepted", s.Diagnostics)
			}
		})
	}
}
