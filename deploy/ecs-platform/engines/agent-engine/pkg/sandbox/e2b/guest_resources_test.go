package e2b

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestGuestSamplerUsesShortCommandsAndActualExitReceipt(t *testing.T) {
	for _, tc := range []struct {
		name     string
		exit     any
		mismatch bool
		timedOut bool
		wantExit int
		wantOK   bool
	}{
		{"completed", 0, false, false, 0, true},
		{"failed", 1, false, false, 1, false},
		{"killed", -9, false, false, -9, false},
		{"watchdog_exit_race", 0, false, true, 0, false},
		{"missing_exit", nil, false, false, -1, false},
		{"wrong_owner", 0, true, false, -1, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var starts, downloads atomic.Int32
			var commands sync.Map
			m := testManager(t, func(action string, body map[string]any) (int, any) {
				switch action {
				case "start":
					starts.Add(1)
					argv := body["argv"].([]any)
					var spec map[string]any
					if err := json.Unmarshal([]byte(argv[len(argv)-1].(string)), &spec); err != nil {
						t.Error(err)
					}
					if body["timeout_seconds"].(float64) > 25 || spec["max_duration_ns"] == nil {
						t.Error("sampler must have an independent lifetime and short control command")
					}
					commands.Store(body["process"], spec)
					return 200, map[string]any{"process": body["process"], "pid": 42}
				case "stdin":
					if body["data_base64"] != "" || body["close"] != true {
						t.Error("sampler control must not depend on SDK stdin")
					}
					return 200, map[string]bool{"accepted": true}
				case "events":
					value, _ := commands.Load(body["process"])
					spec := value.(map[string]any)
					events := []any{}
					if spec["action"] == "stop" {
						receipt := map[string]any{"collector_id": spec["collector_id"], "sandbox_handle": spec["sandbox_handle"], "exit_code": tc.exit, "timed_out": tc.timedOut}
						if tc.mismatch {
							receipt["collector_id"] = "another"
						}
						data, _ := json.Marshal(receipt)
						events = append(events, map[string]any{"stream": "stdout", "data_base64": base64.StdEncoding.EncodeToString(data)})
					}
					events = append(events, map[string]any{"exit_code": 0, "guest_duration_ns": 1})
					return 200, map[string]any{"cursor": len(events), "done": true, "events": events}
				case "download":
					downloads.Add(1)
					return 200, map[string]string{"data_base64": base64.StdEncoding.EncodeToString([]byte("raw sampler evidence\n"))}
				default:
					t.Errorf("unexpected %s", action)
					return 500, nil
				}
			})
			sb := &Sandbox{manager: m, id: "sandbox"}
			sampler, err := sb.StartGuestResources(context.Background(), GuestResourceOptions{RunID: "run", TaskID: "task", OccurrenceID: "occ", Purpose: "task", Interval: 100 * time.Millisecond})
			if err != nil {
				t.Fatal(err)
			}
			path := filepath.Join(m.options.OutputDir, "samples.jsonl")
			for i := 0; i < 2; i++ {
				result, err := sampler.Stop(context.Background(), path)
				if (err == nil) != tc.wantOK || (result.Status == "collected") != tc.wantOK || result.ExitCode != tc.wantExit || result.Bytes == 0 {
					t.Fatalf("sampler exit evidence changed: %+v %v", result, err)
				}
			}
			if starts.Load() != 2 || downloads.Load() != 1 {
				t.Fatal("start and stop must each execute once, retaining partial evidence on failure")
			}
		})
	}
}
