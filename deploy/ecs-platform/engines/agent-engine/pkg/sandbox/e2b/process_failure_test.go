package e2b

import (
	"context"
	"strings"
	"testing"
	"time"
)

func TestProcessWaitPreservesOnlySafeFailureCategories(t *testing.T) {
	for _, test := range []struct {
		name       string
		code       string
		categories []string
		want       string
	}{
		{"transport", "process_transport_failed", []string{"sdk_unreachable", "connect_rpc", "rpc_unavailable", "transport_stream"},
			"process_transport_failed: sdk_unreachable -> connect_rpc -> rpc_unavailable -> transport_stream"},
		{"legacy", "guest_terminal_missing", nil, "guest_terminal_missing"},
		{"unsafe-code", "private_token", []string{"timeout"}, "process_stream_failed: timeout"},
		{"unsafe-category", "process_transport_failed", []string{"private_token", "https://private.example/?token=secret", "timeout"},
			"process_transport_failed: unknown -> unknown -> timeout"},
	} {
		t.Run(test.name, func(t *testing.T) {
			m := testManager(t, func(action string, _ map[string]any) (int, any) {
				if action != "events" {
					t.Errorf("unexpected operation %s", action)
					return 500, nil
				}
				return 200, map[string]any{"cursor": 1, "done": true, "events": []any{map[string]any{
					"error_code": test.code, "error_categories": test.categories, "termination_confirmed": false,
					"message": "private_token https://private.example/?token=secret command-body",
				}}}
			})
			sandbox := &Sandbox{manager: m, id: "sandbox"}
			process := &Process{ID: "process", sandbox: sandbox, started: time.Now()}
			result, err := process.Wait(context.Background(), nil, nil)
			if err == nil || result.ExitCode != -1 || !strings.Contains(err.Error(), test.want) ||
				!strings.Contains(err.Error(), "termination is not confirmed") {
				t.Fatalf("failure evidence lost or treated as completion: %+v %v", result, err)
			}
			for _, secret := range []string{"private_token", "private.example", "command-body"} {
				if strings.Contains(err.Error(), secret) {
					t.Fatalf("private failure content escaped: %q", err.Error())
				}
			}
		})
	}
}

func TestProcessWaitRejectsOversizedFailureCategoryChain(t *testing.T) {
	m := testManager(t, func(action string, _ map[string]any) (int, any) {
		if action != "events" {
			t.Errorf("unexpected operation %s", action)
			return 500, nil
		}
		return 200, map[string]any{"cursor": 1, "done": true, "events": []any{map[string]any{
			"error_code": "process_transport_failed", "error_categories": make([]string, 17),
		}}}
	})
	sandbox := &Sandbox{manager: m, id: "sandbox"}
	process := &Process{ID: "process", sandbox: sandbox, started: time.Now()}
	result, err := process.Wait(context.Background(), nil, nil)
	if err == nil || err.Error() != "invalid E2B process failure diagnostic" || result.ExitCode != -1 {
		t.Fatalf("oversized diagnostic accepted: %+v %v", result, err)
	}
}
