package modelreplay

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync/atomic"
	"testing"
)

var auxiliaryRequest = []byte(`{"model":"test-model","stream":false,"messages":[{"role":"system","content":"judge"},{"role":"user","content":"actual excerpt"}]}`)

func auxiliaryPost(b *Bundle, raw []byte, nativeID, origin, trigger string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(raw))
	r.Header.Set("Authorization", "Bearer "+testToken)
	r.Header.Set(BranchHeader, "main")
	r.Header.Set(nativeLLMCallIDHeader, nativeID)
	r.Header.Set(auxiliaryParentHeader, origin)
	r.Header.Set(auxiliaryTriggerHeader, trigger)
	if origin != "" {
		r.Header.Set(auxiliaryRoleHeader, "detection")
		r.Header.Set(auxiliarySkillHeader, "plan-execution")
	}
	w := httptest.NewRecorder()
	b.ServeHTTP(w, r)
	return w
}

func TestAuxiliaryConcurrentRecordAndReplayCausalIdentity(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	var paid atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paid.Add(1)
		if r.Header.Get(auxiliaryParentHeader) != "" || r.Header.Get(BranchHeader) != "" {
			t.Error("private routing headers leaked upstream")
		}
		raw, _ := io.ReadAll(r.Body)
		if bytes.Equal(raw, auxiliaryRequest) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(jsonCompletionAt(t, 2))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		if bytes.Equal(raw, branchRootRequest(0)) {
			close(entered)
			<-release
			_, _ = w.Write(branchRootResponse(0))
		} else {
			_, _ = w.Write(branchRootResponse(1))
		}
	}))
	defer up.Close()
	id := testIdentity("auxiliary")
	id.HarnessVersion = jiuwenFixedTailHarnessVersion
	o := Options{Mode: "record", Identity: id, HistoryDialect: JiuwenHistoryDialect,
		SessionProtocol: AuxiliaryBranchProtocol, Model: "test-model", AccessToken: []byte(testToken),
		UpstreamURL: up.URL, UpstreamKey: []byte(testUpstreamKey), OutputDir: filepath.Join(t.TempDir(), "record")}
	b, err := NewBundle(o)
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() { done <- auxiliaryPost(b, branchRootRequest(0), "parent-record", "", "") }()
	<-entered
	trigger := "llm_thinking_loop.llm_reasoning.30001"
	child := auxiliaryPost(b, auxiliaryRequest, "detector-record", "parent-record", trigger)
	close(release)
	if root := <-done; root.Code != 200 || child.Code != 200 {
		t.Fatalf("parallel model calls: main=%d auxiliary=%d", root.Code, child.Code)
	}
	if w := auxiliaryPost(b, branchRootRequest(1), "final-record", "", ""); w.Code != 200 {
		t.Fatal(w.Code)
	}
	if err := b.Close(); err != nil {
		t.Fatal(err)
	}
	tape, err := Load(filepath.Join(o.OutputDir, "tape.json"))
	if err != nil {
		t.Fatal(err)
	}
	if tape.Version != auxiliaryBundleVersion || len(tape.Auxiliary) != 1 || paid.Load() != 3 {
		t.Fatal("missing auxiliary recording")
	}
	for _, timing := range []string{"zero", "recorded"} {
		for _, variant := range []string{"complete", "missing", "wrong-parent", "unrecorded", "changed-result"} {
			t.Run(timing+"/"+variant, func(t *testing.T) {
				op := o
				op.Mode, op.Tape, op.OutputDir, op.Timing = "replay", tape, filepath.Join(t.TempDir(), "replay"), Timing{Mode: timing}
				op.UpstreamURL, op.UpstreamKey = "", nil
				r, err := NewBundle(op)
				if err != nil {
					t.Fatal(err)
				}
				for _, nativeID := range []string{"parent-replay", "parent-retry"} {
					if w := auxiliaryPost(r, branchRootRequest(0), nativeID, "", ""); w.Code != 200 {
						t.Fatal(w.Code)
					}
				}
				if variant != "missing" {
					origin, key, raw := "parent-retry", trigger, auxiliaryRequest
					if variant == "wrong-parent" {
						origin = "unknown-call"
					}
					if variant == "unrecorded" {
						key = "llm_thinking_loop.llm_reasoning.60002"
					}
					if variant == "changed-result" {
						raw = bytes.ReplaceAll(raw, []byte("actual excerpt"), []byte("changed excerpt"))
					}
					response := auxiliaryPost(r, raw, "detector-replay", origin, key)
					if (response.Code == 200) != (variant == "complete") {
						t.Fatalf("auxiliary response=%d", response.Code)
					}
				}
				if w := auxiliaryPost(r, branchRootRequest(1), "final-replay", "", ""); w.Code != 200 {
					t.Fatal("auxiliary failure poisoned main history")
				}
				if err := r.Close(); (err == nil) != (variant == "complete") {
					t.Fatalf("close=%v", err)
				}
			})
		}
	}
	if paid.Load() != 3 {
		t.Fatal("replay reached upstream")
	}
}
