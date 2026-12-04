package performance

import "testing"

func TestModelBoundaryUnsupportedFinishDiagnosticPreserved(t *testing.T) {
	for _, reason := range []string{"SSE_UNSUPPORTED_FINISH_LENGTH", "SSE_UNSUPPORTED_FINISH_CONTENT_FILTER", "SSE_UNSUPPORTED_FINISH_INSUFFICIENT_SYSTEM_RESOURCE", "SSE_UNSUPPORTED_FINISH_ABORTED", "SSE_UNSUPPORTED_FINISH_OTHER"} {
		if modelBoundaryReason(reason) != reason {
			t.Fatalf("finish diagnostic lost: %s", reason)
		}
	}
	if modelBoundaryReason("provider-private-text") != "unrecognized_reason" {
		t.Fatal("unbounded diagnostic accepted")
	}
}
