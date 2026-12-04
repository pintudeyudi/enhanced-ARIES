package jiuwenswarm

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"net/url"
	"os"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/hyscale-lab/aries/pkg/harness"
	"github.com/hyscale-lab/aries/pkg/performance"
)

// Use real HTTP/TLS without starting a cloud sandbox or replacing native tools.
func remoteTransportFixture(t *testing.T, handler http.HandlerFunc) (*RemoteBridge, *httptest.Server) {
	t.Helper()
	guest := httptest.NewTLSServer(handler)
	t.Cleanup(guest.Close)
	recorder, err := performance.Open(t.TempDir(), "run")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = recorder.Close() })
	credentials := harness.NewCredentials("remote transport fixture")
	credentials.Set("client", []byte("private-client-token"))
	credentials.Set("worker", []byte("private-worker-token"))
	b := &RemoteBridge{
		options: RemoteBridgeOptions{RunID: "run", TaskID: "task", ObservationLevel: performance.ObservationL1},
		ready:   true, bindingID: "binding", sandboxID: "sandbox", guestURL: guest.URL,
		client: guest.Client(), credentials: credentials, guestHeaders: make(http.Header),
		seen: map[string]bool{}, events: &evidenceBuffer{max: 1 << 20},
		clock: performance.ClockFromContext(performance.WithRecorder(context.Background(), recorder)),
	}
	return b, guest
}

func remoteTransportRequest(b *RemoteBridge, id string) *http.Request {
	config := RemoteClientConfig{BindingID: b.bindingID}
	r := httptest.NewRequest(http.MethodPost, "/call", bytes.NewReader(remotePayload(config, id)))
	r.Header.Set("Authorization", "Bearer private-client-token")
	return r
}

type remoteTransportRecordedRow struct {
	Start    int64                       `json:"controller_start_offset_ns"`
	End      int64                       `json:"controller_end_offset_ns"`
	Duration int64                       `json:"controller_duration_ns"`
	Complete bool                        `json:"transport_complete"`
	Bytes    int64                       `json:"response_bytes"`
	Observed *remoteTransportObservation `json:"transport_observation"`
}

func remoteTransportRows(t *testing.T, b *RemoteBridge) []remoteTransportRecordedRow {
	t.Helper()
	var rows []remoteTransportRecordedRow
	for _, line := range bytes.Split(bytes.TrimSpace(b.events.Bytes()), []byte("\n")) {
		var row remoteTransportRecordedRow
		if err := json.Unmarshal(line, &row); err != nil {
			t.Fatal(err)
		}
		rows = append(rows, row)
	}
	return rows
}

func remotePhase(observation *remoteTransportObservation, name string) []remoteTransportPhase {
	var found []remoteTransportPhase
	for _, phase := range observation.Phases {
		if phase.Name == name {
			found = append(found, phase)
		}
	}
	return found
}

func remoteTerminalCheckpoint(t *testing.T, row remoteTransportRecordedRow, name string) remoteTransportTerminalCheckpoint {
	t.Helper()
	if row.Observed == nil || row.Observed.TerminalDiagnostics == nil {
		t.Fatal("missing terminal diagnostics")
	}
	diagnostics := row.Observed.TerminalDiagnostics
	if diagnostics.SchemaVersion != 1 || diagnostics.RequestContextSource != "inbound_http_request" || diagnostics.ContextSampling != "synchronous_checkpoints_not_cancellation_instant" {
		t.Fatal("terminal context scope changed")
	}
	var found []remoteTransportTerminalCheckpoint
	for i, point := range diagnostics.Checkpoints {
		if point.Sequence != uint64(i+1) || point.OffsetNS < row.Start || point.OffsetNS > row.Observed.FinalizedOffsetNS {
			t.Fatal("terminal checkpoint sequence or clock bounds changed")
		}
		if point.Name == name {
			found = append(found, point)
		}
	}
	if len(found) != 1 {
		t.Fatalf("expected one terminal checkpoint %s, got %d", name, len(found))
	}
	return found[0]
}

type delayedRemoteWriter struct {
	*httptest.ResponseRecorder
	flushes int
}

type failedRemoteWriter struct{ *httptest.ResponseRecorder }

func (w failedRemoteWriter) Write([]byte) (int, error) {
	return 0, errors.New("private-downstream-error")
}

func (w *delayedRemoteWriter) Write(p []byte) (int, error) {
	time.Sleep(2 * time.Millisecond)
	return w.ResponseRecorder.Write(p)
}

func (w *delayedRemoteWriter) Flush() {
	time.Sleep(time.Millisecond)
	w.flushes++
	w.ResponseRecorder.Flush()
}

func TestRemoteTransportObservesTLSReuseChunkedBodyAndOriginalFlush(t *testing.T) {
	const output = "private-tool-output-first\nprivate-tool-output-last\n"
	b, guest := remoteTransportFixture(t, func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/x-ndjson")
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		time.Sleep(5 * time.Millisecond)
		_, _ = io.WriteString(w, "private-tool-output-first\n")
		w.(http.Flusher).Flush()
		time.Sleep(5 * time.Millisecond)
		_, _ = io.WriteString(w, "private-tool-output-last\n")
	})
	for _, id := range []string{"first", "reused"} {
		w := &delayedRemoteWriter{ResponseRecorder: httptest.NewRecorder()}
		b.serve(w, remoteTransportRequest(b, id))
		if w.Code != http.StatusOK || w.Body.String() != output {
			t.Fatal("observing transport changed response status or bytes")
		}
		rows := remoteTransportRows(t, b)
		row := rows[len(rows)-1]
		o := row.Observed
		if o == nil || o.ClockDomain != b.clock.ClockDomain || !row.Complete || row.End-row.Start != row.Duration || !o.CopyFinished || o.CopyError {
			t.Fatal("completed response lost its original timing or observed outcome")
		}
		if o.BodyRead.Bytes != int64(len(output)) || o.DownstreamWrite.Bytes != row.Bytes || !o.BodyRead.EOFObserved || o.BodyRead.ErrorCount != 0 || o.DownstreamWrite.ErrorCount != 0 {
			t.Fatal("body byte counts or EOF/error receipts differ")
		}
		if point := remoteTerminalCheckpoint(t, row, "read_eof"); point.ErrorClass != "eof" || point.RequestContextError != "none" {
			t.Fatal("normal EOF was misclassified as request cancellation")
		}
		if point := remoteTerminalCheckpoint(t, row, "copy_returned"); point.ErrorClass != "none" || point.RequestContextError != "none" {
			t.Fatal("successful Copy has an unobserved error")
		}
		if o.DownstreamWrite.FlushCalls != uint64(w.flushes) || o.DownstreamWrite.FlushCalls != o.DownstreamWrite.Calls || o.DownstreamWrite.FlushDurationNS < int64(w.flushes)*int64(time.Millisecond) || o.DownstreamWrite.DurationNS < o.DownstreamWrite.FlushDurationNS+int64(w.flushes)*int64(2*time.Millisecond) {
			t.Fatal("existing Write/Flush calls or nested wait measurement changed")
		}
		for i, phase := range o.Phases {
			if phase.Sequence != uint64(i+1) || phase.OffsetNS < row.Start || phase.OffsetNS > o.FinalizedOffsetNS {
				t.Fatal("transport event sequence or Runner clock bound differs")
			}
		}
		for _, name := range []string{"request_started", "response_headers", "copy_started", "first_body_read", "copy_finished"} {
			if len(remotePhase(o, name)) != 1 {
				t.Fatalf("missing exact synchronous boundary %s", name)
			}
		}
		if remotePhase(o, "copy_finished")[0].OffsetNS != row.End {
			t.Fatal("original io.Copy completion boundary moved")
		}
		connections := remotePhase(o, "got_conn")
		if len(connections) != 1 || connections[0].Reused == nil || *connections[0].Reused != (id == "reused") {
			t.Fatal("actual connection reuse was not retained")
		}
		if id == "first" && len(remotePhase(o, "tls_handshake_done")) != 1 {
			t.Fatal("real TLS completion was not observed")
		}
	}
	for _, forbidden := range []string{guest.URL, "private-client-token", "private-worker-token", "private-tool-output", "printf"} {
		if bytes.Contains(b.events.Bytes(), []byte(forbidden)) {
			t.Fatal("private transport data entered observation")
		}
	}
	b.options.ObservationLevel = performance.ObservationL0
	b.serve(httptest.NewRecorder(), remoteTransportRequest(b, "l0"))
	if remoteTransportRows(t, b)[2].Observed != nil {
		t.Fatal("L0 acquired unrequested transport instrumentation")
	}
}

func TestRemoteTransportCancellationAndTruncatedBodyRemainFailures(t *testing.T) {
	t.Run("cancel before response headers", func(t *testing.T) {
		entered := make(chan struct{})
		b, _ := remoteTransportFixture(t, func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			close(entered)
			<-r.Context().Done()
		})
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		finished := make(chan struct{})
		w := httptest.NewRecorder()
		go func() {
			b.serve(w, remoteTransportRequest(b, "cancel").WithContext(ctx))
			close(finished)
		}()
		select {
		case <-entered:
		case <-time.After(3 * time.Second):
			t.Fatal("guest never received the request")
		}
		cancel()
		select {
		case <-finished:
		case <-time.After(3 * time.Second):
			t.Fatal("instrumentation did not preserve cancellation")
		}
		row := remoteTransportRows(t, b)[0]
		o := row.Observed
		failed := remotePhase(o, "request_failed")
		if w.Code != http.StatusBadGateway || row.Complete || o.CopyFinished || o.BodyRead.Calls != 0 || len(failed) != 1 || !failed[0].Failed || len(remotePhase(o, "response_headers")) != 0 {
			t.Fatal("canceled Do was presented as a completed body transfer")
		}
		if point := remoteTerminalCheckpoint(t, row, "request_returned"); point.ErrorClass != "context_canceled" || point.RequestContextError != "context_canceled" {
			t.Fatal("canceled request lost error class or context state")
		}
	})
	t.Run("truncated body", func(t *testing.T) {
		b, _ := remoteTransportFixture(t, func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			w.Header().Set("Content-Length", "100")
			_, _ = io.WriteString(w, "partial")
		})
		w := httptest.NewRecorder()
		b.serve(w, remoteTransportRequest(b, "truncated"))
		row := remoteTransportRows(t, b)[0]
		o := row.Observed
		if row.Complete || !o.CopyFinished || !o.CopyError || o.BodyRead.ErrorCount != 1 || o.BodyRead.EOFObserved || w.Body.String() != "partial" {
			t.Fatal("partial response was altered or claimed complete")
		}
		if point := remoteTerminalCheckpoint(t, row, "read_error"); point.ErrorClass != "unexpected_eof" || point.RequestContextError != "none" {
			t.Fatal("real upstream truncation was confused with client cancellation")
		}
	})
	t.Run("downstream write failure", func(t *testing.T) {
		b, _ := remoteTransportFixture(t, func(w http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			_, _ = io.WriteString(w, "partial")
		})
		w := failedRemoteWriter{httptest.NewRecorder()}
		b.serve(w, remoteTransportRequest(b, "write-failure"))
		row := remoteTransportRows(t, b)[0]
		o := row.Observed
		if row.Complete || !o.CopyError || o.DownstreamWrite.ErrorCount != 1 || o.DownstreamWrite.Bytes != 0 || !w.Flushed || o.DownstreamWrite.FlushCalls != 1 {
			t.Fatal("write failure changed the original Flush or was counted as success")
		}
		if point := remoteTerminalCheckpoint(t, row, "write_error"); point.ErrorClass != "other" || point.RequestContextError != "none" {
			t.Fatal("write error type or context state changed")
		}
		if bytes.Contains(b.events.Bytes(), []byte("private-downstream-error")) {
			t.Fatal("write error text escaped")
		}
	})
}

func TestRemoteTransportRepeatedConcurrentCallbacksAndCutoff(t *testing.T) {
	b, _ := remoteTransportFixture(t, func(http.ResponseWriter, *http.Request) {})
	o := newRemoteTransportObserver(b.clock, context.Background())
	trace := o.trace()
	var calls sync.WaitGroup
	for range 8 {
		calls.Add(1)
		go func() {
			defer calls.Done()
			trace.DNSStart(httptrace.DNSStartInfo{Host: "private-host"})
			trace.DNSDone(httptrace.DNSDoneInfo{Err: errors.New("private-error")})
			trace.ConnectStart("tcp", "private-address")
			trace.ConnectDone("tcp", "private-address", errors.New("private-error"))
			trace.WroteRequest(httptrace.WroteRequestInfo{Err: errors.New("private-error")})
		}()
	}
	calls.Wait()
	result := o.finalize(false)
	if len(result.Phases) != 40 || !strings.Contains(result.Completion, "later_callbacks_unknown") {
		t.Fatal("repeated callbacks were collapsed or the cutoff was hidden")
	}
	trace.WroteRequest(httptrace.WroteRequestInfo{})
	if len(result.Phases) != 40 || len(o.data.Phases) != 40 {
		t.Fatal("late callback mutated finalized evidence")
	}
	for i, phase := range result.Phases {
		if phase.Sequence != uint64(i+1) || phase.OffsetNS > result.FinalizedOffsetNS {
			t.Fatal("concurrent callback sequence or cutoff is invalid")
		}
	}
	raw, _ := json.Marshal(result)
	if bytes.Contains(raw, []byte("private-")) {
		t.Fatal("callback host/address/error text escaped")
	}
}

// The client consumes the same protocol bytes with L0 and L1. Closing after an
// end frame deliberately does not wait for the upstream HTTP response to end.
// This distinguishes application completion from a successful transport drain.
func TestRemoteTransportTerminalCloseAndUpstreamFailurePreserveBehavior(t *testing.T) {
	const resultLine = "{\"event\":\"result\",\"invocation_id\":\"terminal\",\"data\":\"private-body\"}\n"
	const endLine = "{\"event\":\"end\",\"invocation_id\":\"terminal\"}\n"
	for _, mode := range []string{"normal_eof", "client_cancel", "protocol_end_close", "upstream_truncated"} {
		for _, level := range []performance.ObservationLevel{performance.ObservationL0, performance.ObservationL1} {
			t.Run(mode+"/"+string(level), func(t *testing.T) {
				releaseGuest := make(chan struct{})
				defer close(releaseGuest)
				expected := resultLine
				if mode == "normal_eof" || mode == "protocol_end_close" {
					expected += endLine
				}
				b, _ := remoteTransportFixture(t, func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					w.Header().Set("Content-Type", "application/x-ndjson")
					if mode == "upstream_truncated" {
						w.Header().Set("Content-Length", "4096")
					}
					_, _ = io.WriteString(w, expected)
					w.(http.Flusher).Flush()
					if mode == "client_cancel" || mode == "protocol_end_close" {
						select {
						case <-r.Context().Done():
						case <-releaseGuest:
						}
					}
				})
				b.options.ObservationLevel = level
				finished := make(chan struct{})
				front := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					b.serve(w, r)
					close(finished)
				}))
				t.Cleanup(front.Close)
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				r, err := http.NewRequestWithContext(ctx, http.MethodPost, front.URL+"/call",
					bytes.NewReader(remotePayload(RemoteClientConfig{BindingID: b.bindingID}, "terminal")))
				if err != nil {
					t.Fatal(err)
				}
				r.Header.Set("Authorization", "Bearer private-client-token")
				response, err := front.Client().Do(r)
				if err != nil {
					t.Fatal(err)
				}
				defer response.Body.Close()
				var received string
				if mode == "client_cancel" || mode == "protocol_end_close" {
					reader := bufio.NewReader(response.Body)
					received, err = reader.ReadString('\n')
					if mode == "protocol_end_close" && err == nil {
						var ending string
						ending, err = reader.ReadString('\n')
						received += ending
					}
					if mode == "client_cancel" {
						cancel()
					}
					_ = response.Body.Close()
				} else {
					var body []byte
					body, err = io.ReadAll(response.Body)
					received = string(body)
				}
				if err != nil || response.StatusCode != http.StatusOK || received != expected {
					t.Fatal("terminal observation changed delivered protocol bytes or status")
				}
				select {
				case <-finished:
				case <-time.After(3 * time.Second):
					t.Fatal("bridge did not preserve termination after client completion")
				}
				row := remoteTransportRows(t, b)[0]
				if row.Complete != (mode == "normal_eof") || row.Bytes != int64(len(expected)) {
					t.Fatal("L0/L1 changed original transport outcome or delivered byte count")
				}
				if level == performance.ObservationL0 {
					if row.Observed != nil {
						t.Fatal("L0 acquired terminal observation")
					}
					return
				}
				o := row.Observed
				if o.TerminalDiagnostics.BridgeRevokedAtFinalize || o.DownstreamWrite.ErrorCount != 0 || !o.CopyFinished {
					t.Fatal("request completion was incorrectly attributed to Bridge Stop or write failure")
				}
				point := remoteTerminalCheckpoint(t, row, "copy_returned")
				switch mode {
				case "normal_eof":
					if point.ErrorClass != "none" || point.RequestContextError != "none" || !o.BodyRead.EOFObserved || o.CopyError {
						t.Fatal("normal EOF did not remain successful")
					}
				case "upstream_truncated":
					if point.ErrorClass != "unexpected_eof" || point.RequestContextError != "none" || !o.CopyError || o.BodyRead.EOFObserved {
						t.Fatal("upstream truncation was hidden or attributed to client cancellation")
					}
				default:
					if point.ErrorClass != "context_canceled" || point.RequestContextError != "context_canceled" || !o.CopyError || o.BodyRead.ErrorCount != 1 || o.BodyRead.EOFObserved {
						t.Fatal("client close/cancel did not retain read cancellation and incomplete HTTP drain")
					}
				}
				if bytes.Contains(b.events.Bytes(), []byte("private-")) {
					t.Fatal("private data entered terminal diagnostics")
				}
			})
		}
	}
}

func TestRemoteTransportErrorClassificationAndRevocationAreBounded(t *testing.T) {
	cases := []struct {
		err  error
		want string
	}{
		{nil, "none"}, {io.EOF, "eof"}, {io.ErrUnexpectedEOF, "unexpected_eof"},
		{context.Canceled, "context_canceled"}, {context.DeadlineExceeded, "context_deadline_exceeded"},
		{syscall.ECONNRESET, "connection_reset"}, {syscall.EPIPE, "broken_pipe"},
		{os.ErrDeadlineExceeded, "timeout"}, {errors.New("private-error"), "other"},
		{&url.Error{Op: "private-op", URL: "https://private-host/private-path", Err: context.Canceled}, "context_canceled"},
	}
	for _, test := range cases {
		if remoteTransportErrorClass(test.err) != test.want {
			t.Fatalf("error classification differs: expected %s", test.want)
		}
	}
	b, _ := remoteTransportFixture(t, func(http.ResponseWriter, *http.Request) {})
	ctx, cancel := context.WithCancel(context.Background())
	o := newRemoteTransportObserver(b.clock, ctx)
	o.checkpoint("request_started", nil)
	cancel()
	o.checkpoint("request_returned", context.Canceled)
	result := o.finalize(true)
	if !result.TerminalDiagnostics.BridgeRevokedAtFinalize || result.TerminalDiagnostics.Checkpoints[0].RequestContextError != "none" || result.TerminalDiagnostics.Checkpoints[1].RequestContextError != "context_canceled" {
		t.Fatal("synchronous cancellation bounds or explicit revocation were lost")
	}
	o.checkpoint("request_returned", errors.New("private-late-error"))
	if len(result.TerminalDiagnostics.Checkpoints) != 3 || len(o.data.TerminalDiagnostics.Checkpoints) != 3 {
		t.Fatal("late checkpoint changed finalized terminal evidence")
	}
}
