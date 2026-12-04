package modelreplay

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type auxiliaryCancelTransport func(*http.Request) (*http.Response, error)

func (f auxiliaryCancelTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type auxiliaryPendingBody struct {
	reader *bytes.Reader
	ctx    context.Context
	ready  chan struct{}
	once   sync.Once
}

func (b *auxiliaryPendingBody) Read(p []byte) (int, error) {
	if b.reader.Len() > 0 {
		return b.reader.Read(p)
	}
	b.once.Do(func() { close(b.ready) })
	<-b.ctx.Done()
	return 0, b.ctx.Err()
}
func (*auxiliaryPendingBody) Close() error { return nil }

type auxiliaryEOFCancelBody struct {
	*bytes.Reader
	cancel context.CancelFunc
	ready  chan struct{}
	once   sync.Once
}

func (b *auxiliaryEOFCancelBody) Read(p []byte) (int, error) {
	n, err := b.Reader.Read(p)
	if err == io.EOF {
		b.once.Do(func() { b.cancel(); close(b.ready) })
	}
	return n, err
}
func (*auxiliaryEOFCancelBody) Close() error { return nil }

type auxiliaryWriteCounter struct {
	*httptest.ResponseRecorder
	writes int
}

func (w *auxiliaryWriteCounter) WriteHeader(code int) {
	w.writes++
	w.ResponseRecorder.WriteHeader(code)
}
func (w *auxiliaryWriteCounter) Write(p []byte) (int, error) {
	w.writes++
	return w.ResponseRecorder.Write(p)
}

func auxiliaryCancelRequest(ctx context.Context, raw []byte, parent string) *http.Request {
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(raw)).WithContext(ctx)
	r.Header.Set("Authorization", "Bearer "+testToken)
	r.Header.Set(BranchHeader, "main")
	r.Header.Set(nativeLLMCallIDHeader, "detector-native")
	r.Header.Set(auxiliaryParentHeader, parent)
	r.Header.Set(auxiliaryTriggerHeader, "llm_thinking_loop.llm_reasoning.40471")
	r.Header.Set(auxiliaryRoleHeader, "detection")
	r.Header.Set(auxiliarySkillHeader, "llm-loop-detection")
	return r
}

func recordAuxiliaryCancellation(t *testing.T, variant string) (*Tape, Options) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	sessionContext, sessionCancel := context.WithCancel(context.Background())
	defer sessionCancel()
	if variant == "foreign-cancellation-cause" {
		var cancelCause context.CancelCauseFunc
		ctx, cancelCause = context.WithCancelCause(context.Background())
		cancel = func() { cancelCause(errors.New("proxy lifecycle ended")) }
		defer cancel()
	}
	ready := make(chan struct{})
	var requests atomic.Int32
	transport := auxiliaryCancelTransport(func(r *http.Request) (*http.Response, error) {
		requests.Add(1)
		raw, _ := io.ReadAll(r.Body)
		for i := 0; i < 2; i++ {
			if bytes.Equal(raw, branchRootRequest(i)) {
				return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(bytes.NewReader(branchRootResponse(i)))}, nil
			}
		}
		if variant == "before-headers" {
			close(ready)
			<-r.Context().Done()
			return nil, r.Context().Err()
		}
		if variant == "transport-error-after-cancel" {
			cancel()
			close(ready)
			return nil, errors.New("independent transport failure")
		}
		if variant == "http500" || variant == "bad-content-type" {
			close(ready)
			code, contentType := 500, "application/json"
			if variant == "bad-content-type" {
				code, contentType = 200, "text/plain"
			}
			return &http.Response{StatusCode: code, Header: http.Header{"Content-Type": {contentType}}, Body: io.NopCloser(bytes.NewReader([]byte("bad response")))}, nil
		}
		if variant == "complete-before-cancel" || variant == "malformed-json-before-cancel" {
			body := jsonCompletionAt(t, 2)
			if variant == "malformed-json-before-cancel" {
				body = []byte(`{"bad"`)
			}
			return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"application/json"}},
				Body: &auxiliaryEOFCancelBody{Reader: bytes.NewReader(body), cancel: cancel, ready: ready}}, nil
		}
		prefix := []byte(`{"id":"partial-original","choices":[`)
		if variant == "credential" {
			prefix = []byte(testUpstreamKey)
		}
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"application/json; charset=utf-8"}},
			Body: &auxiliaryPendingBody{reader: bytes.NewReader(prefix), ctx: r.Context(), ready: ready}}, nil
	})
	id := testIdentity("auxiliary-cancel")
	id.HarnessVersion = jiuwenFixedTailHarnessVersion
	o := Options{Mode: "record", Identity: id, HistoryDialect: JiuwenHistoryDialect,
		SessionProtocol: AuxiliaryBranchProtocol, Model: "test-model", AccessToken: []byte(testToken),
		UpstreamURL: "http://127.0.0.1", UpstreamKey: []byte(testUpstreamKey), Client: &http.Client{Transport: transport},
		OutputDir: filepath.Join(t.TempDir(), "record"), Timeout: time.Second, SessionContext: sessionContext}
	if variant == "deadline" {
		o.Timeout = 30 * time.Millisecond
	}
	b, err := NewBundle(o)
	if err != nil {
		t.Fatal(err)
	}
	if w := auxiliaryPost(b, branchRootRequest(0), "parent-native", "", ""); w.Code != 200 {
		t.Fatal(w.Code)
	}
	w := &auxiliaryWriteCounter{ResponseRecorder: httptest.NewRecorder()}
	done := make(chan struct{})
	go func() { b.ServeHTTP(w, auxiliaryCancelRequest(ctx, auxiliaryRequest, "parent-native")); close(done) }()
	select {
	case <-ready:
	case <-time.After(3 * time.Second):
		t.Fatal("upstream did not enter expected read")
	}
	if variant == "session-shutdown" {
		sessionCancel()
	}
	if variant != "deadline" {
		cancel()
	}
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("canceled request did not settle")
	}
	if w := auxiliaryPost(b, branchRootRequest(1), "final-native", "", ""); w.Code != 200 {
		t.Fatal("auxiliary terminal corrupted main history")
	}
	passed := variant == "before-headers" || variant == "partial-json" || variant == "complete-before-cancel"
	if err := b.Close(); (err == nil) != passed {
		t.Fatalf("variant=%s close=%v", variant, err)
	}
	if requests.Load() != 3 {
		t.Fatalf("upstream calls=%d", requests.Load())
	}
	if !passed {
		return nil, o
	}
	if w.writes != 0 || w.Body.Len() != 0 {
		t.Fatal("cancellation emitted a fabricated response")
	}
	tape, err := Load(filepath.Join(o.OutputDir, "tape.json"))
	if err != nil {
		t.Fatal(err)
	}
	for _, child := range tape.Children {
		turn := child.Turns[0]
		actualRequest, _ := decode(turn.Request)
		originalRequest, _ := decode(auxiliaryRequest)
		if len(child.Turns) != 1 || digest(actualRequest) != digest(originalRequest) || turn.Cancellation == nil ||
			turn.Cancellation.Kind != auxiliaryCanceledBeforeDelivery || turn.Finish != "" || len(turn.Frames) != 0 || turn.ResponseJSON != nil {
			t.Fatal("cancel request/evidence was not captured exactly")
		}
		if variant == "partial-json" && (turn.StatusCode != 200 || turn.Cancellation.HeadersOffsetNS == nil ||
			turn.Cancellation.BodyComplete || !bytes.Equal(turn.Cancellation.BufferedJSON, []byte(`{"id":"partial-original","choices":[`))) {
			t.Fatal("received partial JSON was discarded or promoted to a completion")
		}
		if variant == "before-headers" && (turn.StatusCode != 0 || turn.Cancellation.HeadersOffsetNS != nil || turn.Cancellation.BufferedJSON != nil) {
			t.Fatal("invented upstream response metadata")
		}
		if variant == "complete-before-cancel" && (!turn.Cancellation.BodyComplete || !bytes.Equal(turn.Cancellation.BufferedJSON, jsonCompletionAt(t, 2))) {
			t.Fatal("complete but undelivered JSON evidence was lost")
		}
		if err := validateTape(child); err == nil {
			t.Fatal("standalone tape accepted an auxiliary-only terminal")
		}
	}
	return tape, o
}

func TestAuxiliaryCancellationRecordClassificationAndEvidence(t *testing.T) {
	for _, variant := range []string{"before-headers", "partial-json", "complete-before-cancel", "deadline", "http500", "bad-content-type", "malformed-json-before-cancel", "transport-error-after-cancel", "credential", "session-shutdown", "foreign-cancellation-cause"} {
		t.Run(variant, func(t *testing.T) { recordAuxiliaryCancellation(t, variant) })
	}
}

func TestAuxiliaryCancellationReplayRequiresActualClientCancellation(t *testing.T) {
	tape, recorded := recordAuxiliaryCancellation(t, "partial-json")
	for _, timing := range []string{"zero", "recorded"} {
		for _, variant := range []string{"cancel", "deadline", "missing", "changed-request", "extra"} {
			t.Run(timing+"/"+variant, func(t *testing.T) {
				o := recorded
				o.Mode, o.Tape, o.OutputDir, o.Timing = "replay", tape, filepath.Join(t.TempDir(), "replay"), Timing{Mode: timing}
				o.UpstreamURL, o.UpstreamKey, o.Client = "", nil, nil
				o.SessionContext = context.Background()
				o.Timeout = 80 * time.Millisecond
				b, err := NewBundle(o)
				if err != nil {
					t.Fatal(err)
				}
				if w := auxiliaryPost(b, branchRootRequest(0), "new-parent", "", ""); w.Code != 200 {
					t.Fatal(w.Code)
				}
				if variant != "missing" {
					ctx, cancel := context.WithCancel(context.Background())
					defer cancel()
					raw := auxiliaryRequest
					if variant == "changed-request" {
						raw = bytes.ReplaceAll(raw, []byte("actual excerpt"), []byte("different excerpt"))
					}
					w := &auxiliaryWriteCounter{ResponseRecorder: httptest.NewRecorder()}
					done := make(chan struct{})
					go func() { b.ServeHTTP(w, auxiliaryCancelRequest(ctx, raw, "new-parent")); close(done) }()
					if variant == "cancel" || variant == "extra" {
						// Wait for the request to be admitted, then prove it remains
						// pending until the actual caller cancels (even in zero mode).
						deadline := time.After(time.Second)
						for {
							b.mu.Lock()
							active := len(b.children) == 1
							b.mu.Unlock()
							if active {
								break
							}
							select {
							case <-deadline:
								t.Fatal("no auxiliary admission")
							case <-time.After(time.Millisecond):
							}
						}
						select {
						case <-done:
							t.Fatal("returned without real caller cancellation")
						case <-time.After(5 * time.Millisecond):
						}
						cancel()
					}
					select {
					case <-done:
					case <-time.After(time.Second):
						t.Fatal("request did not settle")
					}
					if (variant == "cancel" || variant == "extra") && w.writes != 0 {
						t.Fatal("replay invented a response")
					}
					if variant == "deadline" && w.Code != http.StatusGatewayTimeout {
						t.Fatal("actual deadline was hidden as a successful response")
					}
					if variant == "extra" {
						w := httptest.NewRecorder()
						b.ServeHTTP(w, auxiliaryCancelRequest(context.Background(), auxiliaryRequest, "new-parent"))
						if w.Code != 409 {
							t.Fatal("canceled request became cached retry")
						}
					}
				}
				if w := auxiliaryPost(b, branchRootRequest(1), "final-replay", "", ""); w.Code != 200 {
					t.Fatal(w.Code)
				}
				if err := b.Close(); (err == nil) != (variant == "cancel") {
					t.Fatalf("close=%v", err)
				}
			})
		}
	}
}

func TestAuxiliaryCancellationTapeCannotLoosenOrdinaryTrajectories(t *testing.T) {
	original, _ := recordAuxiliaryCancellation(t, "partial-json")
	for _, variant := range []string{"checksum", "ordinary-branch", "old-version", "extra-response", "http500", "terminal-order", "wrong-origin", "complete-invalid-json"} {
		t.Run(variant, func(t *testing.T) {
			data, _ := json.Marshal(original)
			var tape Tape
			_ = json.Unmarshal(data, &tape)
			var branch string
			for branch = range tape.Children {
				break
			}
			child := tape.Children[branch]
			switch variant {
			case "checksum":
				child.Turns[0].Cancellation.BufferedJSON = []byte("changed")
			case "ordinary-branch":
				delete(tape.Children, branch)
				delete(tape.Auxiliary, branch)
				branch = "main/call_0_0"
			case "old-version":
				tape.Version = bundleVersion
			case "extra-response":
				child.Turns[0].ResponseJSON = []byte(`{}`)
			case "http500":
				child.Turns[0].StatusCode = 500
			case "terminal-order":
				child.Turns = append(child.Turns, child.Turns[0])
			case "wrong-origin":
				origin := tape.Auxiliary[branch]
				origin.Turn++
				tape.Auxiliary[branch] = origin
			case "complete-invalid-json":
				child.Turns[0].Cancellation.BodyComplete = true
			}
			if variant != "checksum" {
				for i := range child.Turns {
					child.Turns[i].SHA256 = turnDigest(child.Turns[i])
				}
			}
			child.SHA256 = tapeDigest(child)
			tape.Children[branch] = child
			tape.SHA256 = tapeDigest(tape)
			if err := validateTape(tape); err == nil {
				t.Fatal("invalid cancellation contract accepted")
			}
		})
	}
}

func TestOrdinaryRootCancellationStillFails(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	ready := make(chan struct{})
	id := testIdentity("ordinary-cancel")
	id.HarnessVersion = jiuwenFixedTailHarnessVersion
	s, err := New(Options{Mode: "record", Identity: id, HistoryDialect: JiuwenSubagentHistoryDialect,
		Model: "test-model", AccessToken: []byte(testToken), UpstreamURL: "http://127.0.0.1", UpstreamKey: []byte(testUpstreamKey),
		OutputDir: filepath.Join(t.TempDir(), "record"), Client: &http.Client{Transport: auxiliaryCancelTransport(func(r *http.Request) (*http.Response, error) {
			close(ready)
			<-r.Context().Done()
			return nil, r.Context().Err()
		})}})
	if err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(auxiliaryRequest)).WithContext(ctx)
	r.Header.Set("Authorization", "Bearer "+testToken)
	done := make(chan struct{})
	go func() { s.ServeHTTP(httptest.NewRecorder(), r); close(done) }()
	<-ready
	cancel()
	<-done
	if err := s.Close(); err == nil || s.tape.Complete || s.tape.Turns[0].Cancellation != nil {
		t.Fatal("ordinary cancellation was treated as model completion")
	}
}
