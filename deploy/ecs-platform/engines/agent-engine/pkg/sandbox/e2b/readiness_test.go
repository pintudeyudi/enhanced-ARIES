package e2b

import (
	"context"
	"errors"
	"net/http"
	"testing"
	"time"

	"github.com/hyscale-lab/aries/pkg/performance"
)

func TestCreateWaitsForRealReadinessAndKeepsExactTiming(t *testing.T) {
	creates, probes, kills := 0, 0, 0
	m := testManager(t, func(action string, body map[string]any) (int, any) {
		switch action {
		case "create":
			creates++
			return 200, createResponse(body)
		case "kill":
			kills++
			return 200, map[string]bool{"absence_confirmed": true}
		default:
			t.Errorf("unexpected lifecycle action %s", action)
			return 400, nil
		}
	}, func() (int, any) {
		probes++
		if probes < 3 {
			return 503, map[string]string{"error_code": "sandbox_not_ready"}
		}
		return 200, map[string]any{"ready": true, "probe": "command_nonce_v1"}
	})
	recorder, err := performance.Open(t.TempDir(), "run")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = recorder.Close() })
	m.options.Clock = performance.ClockFromContext(performance.WithRecorder(context.Background(), recorder))
	live, err := m.Start(context.Background(), request())
	if err != nil || live == nil || creates != 1 || probes != 3 {
		t.Fatalf("early return or allocation retry: %v creates=%d probes=%d", err, creates, probes)
	}
	if err := m.Stop(context.Background(), live); err != nil || kills != 1 {
		t.Fatal("cleanup failed", err)
	}
	if _, err := m.FinishObservation(); err != nil {
		t.Fatal(err)
	}
	rows, index := readOperationRecords(t, m)
	if index.Status != "complete" {
		t.Fatal(index)
	}
	ends := map[string]operationRecord{}
	probeEnds := 0
	for _, row := range rows {
		if row.Event == "end" {
			ends[row.Operation] = row
			if row.Operation == "adapter_rpc.ready" {
				probeEnds++
				want := "failed"
				if probeEnds == 3 {
					want = "succeeded"
				}
				if row.Status != want || row.ExecutionID != "" || row.NativeIdentity != nil {
					t.Fatal("readiness became a business ToolCall or lost failed attempt", row)
				}
			}
		}
	}
	total, create, wait := ends["sandbox.create_to_ready"], ends["sandbox.create_request"], ends["sandbox.wait_ready"]
	if total.ClientDurationNS == nil || create.ClientDurationNS == nil || wait.ClientDurationNS == nil ||
		*total.ClientDurationNS != *create.ClientDurationNS+*wait.ClientDurationNS ||
		*total.ObservedOffsetNS != *wait.ObservedOffsetNS || total.Status != "succeeded" || probeEnds != 3 {
		t.Fatal("create/request/wait boundaries do not reconcile exactly", total, create, wait)
	}
}

func TestReadinessFailureRetainsOwnershipAndNeverRecreates(t *testing.T) {
	for _, mode := range []string{"timeout", "invalid_receipt", "unsupported_endpoint", "cancelled"} {
		t.Run(mode, func(t *testing.T) {
			creates, probes, kills := 0, 0, 0
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			m := testManager(t, func(action string, body map[string]any) (int, any) {
				if action == "create" {
					creates++
					return 200, createResponse(body)
				}
				kills++
				return 200, map[string]bool{"absence_confirmed": true}
			}, func() (int, any) {
				probes++
				switch mode {
				case "cancelled":
					cancel()
				case "invalid_receipt":
					return 200, map[string]any{"ready": true, "probe": "active_status_only"}
				case "unsupported_endpoint":
					return http.StatusNotFound, map[string]string{"error_code": "unknown_operation"}
				}
				return 503, map[string]string{"error_code": "sandbox_not_ready"}
			})
			m.options.ReadinessTimeout = 50 * time.Millisecond
			live, err := m.Start(ctx, request())
			if err == nil || live == nil || creates != 1 || probes != 1 {
				t.Fatalf("failed readiness accepted or ownership lost: %v %d/%d", err, creates, probes)
			}
			if mode == "timeout" && !errors.Is(err, context.DeadlineExceeded) || mode == "cancelled" && !errors.Is(err, context.Canceled) {
				t.Fatal("deadline/cancellation lost", err)
			}
			if err := m.Close(); err != nil || kills != 1 {
				t.Fatal("failed start leaked owned sandbox", err)
			}
			if _, err := m.FinishObservation(); err != nil {
				t.Fatal(err)
			}
			rows, _ := readOperationRecords(t, m)
			for _, row := range rows {
				if row.Event == "end" && row.Operation == "sandbox.create_to_ready" && row.Status == "succeeded" {
					t.Fatal("failed readiness manufactured successful create-to-ready time")
				}
				if mode == "invalid_receipt" && row.Event == "end" && row.Operation == "adapter_rpc.ready" && row.Status == "succeeded" {
					t.Fatal("HTTP 200 with invalid receipt was labeled command readiness success")
				}
			}
		})
	}
}
