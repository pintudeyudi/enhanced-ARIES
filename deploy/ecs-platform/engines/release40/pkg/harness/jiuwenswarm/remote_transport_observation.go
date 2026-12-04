package jiuwenswarm

import (
	"context"
	"crypto/tls"
	"errors"
	"io"
	"net"
	"net/http/httptrace"
	"sync"
	"syscall"
	"time"

	"github.com/hyscale-lab/aries/pkg/performance"
)

// Callback order is the order observed under mu; concurrent callbacks may have
// non-monotonic offsets. Repeated connection attempts are never paired by name.
type remoteTransportPhase struct {
	Sequence       uint64 `json:"sequence"`
	Name           string `json:"name"`
	OffsetNS       int64  `json:"offset_ns"`
	Failed         bool   `json:"failed,omitempty"`
	Reused         *bool  `json:"reused,omitempty"`
	WasIdle        *bool  `json:"was_idle,omitempty"`
	IdleDurationNS *int64 `json:"idle_duration_ns,omitempty"`
}

type remoteTransportIO struct {
	Calls           uint64 `json:"calls"`
	Bytes           int64  `json:"bytes"`
	DurationNS      int64  `json:"duration_ns"`
	ErrorCount      uint64 `json:"error_count"`
	EOFObserved     bool   `json:"eof_observed"`
	FlushCalls      uint64 `json:"flush_calls"`
	FlushDurationNS int64  `json:"flush_duration_ns"`
}

type remoteTransportObservation struct {
	SchemaVersion       int                                 `json:"schema_version"`
	ClockDomain         string                              `json:"clock_domain"`
	FinalizedOffsetNS   int64                               `json:"finalized_offset_ns"`
	Completion          string                              `json:"httptrace_completion"`
	Phases              []remoteTransportPhase              `json:"phases"`
	BodyRead            remoteTransportIO                   `json:"body_read"`
	DownstreamWrite     remoteTransportIO                   `json:"downstream_write"`
	CopyFinished        bool                                `json:"copy_finished"`
	CopyError           bool                                `json:"copy_error"`
	TerminalDiagnostics *remoteTransportTerminalDiagnostics `json:"terminal_diagnostics,omitempty"`
}

// These checkpoints sample an existing request context synchronously. They
// bound when cancellation became visible, not the instant it occurred or why
// the client closed. No body, address or error text enters this evidence.
type remoteTransportTerminalCheckpoint struct {
	Sequence            uint64 `json:"sequence"`
	Name                string `json:"name"`
	OffsetNS            int64  `json:"offset_ns"`
	ErrorClass          string `json:"error_class"`
	RequestContextError string `json:"request_context_error"`
}

type remoteTransportTerminalDiagnostics struct {
	SchemaVersion           int                                 `json:"schema_version"`
	RequestContextSource    string                              `json:"request_context_source"`
	ContextSampling         string                              `json:"context_sampling"`
	BridgeRevokedAtFinalize bool                                `json:"bridge_revoked_at_finalize"`
	Checkpoints             []remoteTransportTerminalCheckpoint `json:"checkpoints"`
}

type remoteTransportObserver struct {
	mu             sync.Mutex
	clock          *performance.Clock
	data           remoteTransportObservation
	closed         bool
	firstBody      bool
	requestContext context.Context
}

func newRemoteTransportObserver(clock *performance.Clock, requestContext context.Context) *remoteTransportObserver {
	return &remoteTransportObserver{clock: clock, requestContext: requestContext, data: remoteTransportObservation{
		SchemaVersion: 1, ClockDomain: clock.ClockDomain,
		Completion: "callbacks_observed_until_handler_finalize_later_callbacks_unknown",
		TerminalDiagnostics: &remoteTransportTerminalDiagnostics{SchemaVersion: 1,
			RequestContextSource: "inbound_http_request",
			ContextSampling:      "synchronous_checkpoints_not_cancellation_instant"},
	}}
}

func remoteTransportErrorClass(err error) string {
	switch {
	case err == nil:
		return "none"
	case errors.Is(err, context.Canceled):
		return "context_canceled"
	case errors.Is(err, context.DeadlineExceeded):
		return "context_deadline_exceeded"
	case errors.Is(err, io.ErrUnexpectedEOF):
		return "unexpected_eof"
	case errors.Is(err, io.EOF):
		return "eof"
	case errors.Is(err, net.ErrClosed):
		return "closed_connection"
	case errors.Is(err, syscall.ECONNRESET):
		return "connection_reset"
	case errors.Is(err, syscall.EPIPE):
		return "broken_pipe"
	}
	var netError net.Error
	if errors.As(err, &netError) && netError.Timeout() {
		return "timeout"
	}
	return "other"
}

func (o *remoteTransportObserver) checkpointLocked(name string, err error) {
	contextError := remoteTransportErrorClass(o.requestContext.Err())
	checkpoint := remoteTransportTerminalCheckpoint{
		Sequence: uint64(len(o.data.TerminalDiagnostics.Checkpoints) + 1), Name: name,
		OffsetNS: o.clock.Offset(time.Now()), ErrorClass: remoteTransportErrorClass(err),
		RequestContextError: contextError,
	}
	o.data.TerminalDiagnostics.Checkpoints = append(o.data.TerminalDiagnostics.Checkpoints, checkpoint)
}

func (o *remoteTransportObserver) checkpoint(name string, err error) {
	o.mu.Lock()
	defer o.mu.Unlock()
	if !o.closed {
		o.checkpointLocked(name, err)
	}
}

func (o *remoteTransportObserver) appendLocked(phase remoteTransportPhase) {
	phase.Sequence = uint64(len(o.data.Phases) + 1)
	o.data.Phases = append(o.data.Phases, phase)
}

func (o *remoteTransportObserver) phase(name string, at time.Time, failed bool) {
	o.record(remoteTransportPhase{Name: name, OffsetNS: o.clock.Offset(at), Failed: failed})
}

func (o *remoteTransportObserver) record(phase remoteTransportPhase) {
	o.mu.Lock()
	defer o.mu.Unlock()
	if !o.closed {
		o.appendLocked(phase)
	}
}

func (o *remoteTransportObserver) trace() *httptrace.ClientTrace {
	return &httptrace.ClientTrace{
		GetConn: func(string) { o.phase("get_conn", time.Now(), false) },
		GotConn: func(info httptrace.GotConnInfo) {
			idle := info.IdleTime.Nanoseconds()
			o.record(remoteTransportPhase{Name: "got_conn", OffsetNS: o.clock.Offset(time.Now()),
				Reused: &info.Reused, WasIdle: &info.WasIdle, IdleDurationNS: &idle})
		},
		DNSStart:          func(httptrace.DNSStartInfo) { o.phase("dns_start", time.Now(), false) },
		DNSDone:           func(info httptrace.DNSDoneInfo) { o.phase("dns_done", time.Now(), info.Err != nil) },
		ConnectStart:      func(string, string) { o.phase("connect_start", time.Now(), false) },
		ConnectDone:       func(_, _ string, err error) { o.phase("connect_done", time.Now(), err != nil) },
		TLSHandshakeStart: func() { o.phase("tls_handshake_start", time.Now(), false) },
		TLSHandshakeDone: func(_ tls.ConnectionState, err error) {
			o.phase("tls_handshake_done", time.Now(), err != nil)
		},
		WroteHeaders: func() { o.phase("wrote_headers", time.Now(), false) },
		WroteRequest: func(info httptrace.WroteRequestInfo) {
			o.phase("wrote_request", time.Now(), info.Err != nil)
		},
		GotFirstResponseByte: func() { o.phase("first_response_byte", time.Now(), false) },
	}
}

func (o *remoteTransportObserver) read(n int, err error, started, ended time.Time) {
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.closed {
		return
	}
	row := &o.data.BodyRead
	row.Calls++
	row.Bytes += int64(n)
	row.DurationNS += ended.Sub(started).Nanoseconds()
	if n > 0 && !o.firstBody {
		o.firstBody = true
		o.appendLocked(remoteTransportPhase{Name: "first_body_read", OffsetNS: o.clock.Offset(ended)})
	}
	if err == io.EOF {
		row.EOFObserved = true
		o.appendLocked(remoteTransportPhase{Name: "body_eof", OffsetNS: o.clock.Offset(ended)})
		o.checkpointLocked("read_eof", err)
	} else if err != nil {
		row.ErrorCount++
		o.checkpointLocked("read_error", err)
	}
}

// Write duration includes its original Flush; flush_duration_ns is a nested
// subset, never an additional interval to add to Write or Copy.
func (o *remoteTransportObserver) write(n int, err error, duration, flushDuration time.Duration, flushed bool) {
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.closed {
		return
	}
	row := &o.data.DownstreamWrite
	row.Calls++
	row.Bytes += int64(n)
	row.DurationNS += duration.Nanoseconds()
	if err != nil {
		row.ErrorCount++
		o.checkpointLocked("write_error", err)
	}
	if flushed {
		row.FlushCalls++
		row.FlushDurationNS += flushDuration.Nanoseconds()
	}
}

func (o *remoteTransportObserver) copied(at time.Time, err error) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.data.CopyFinished, o.data.CopyError = true, err != nil
	o.appendLocked(remoteTransportPhase{Name: "copy_finished", OffsetNS: o.clock.Offset(at), Failed: err != nil})
	o.checkpointLocked("copy_returned", err)
}

func (o *remoteTransportObserver) finalize(bridgeRevoked bool) remoteTransportObservation {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.checkpointLocked("handler_finalize", nil)
	o.data.TerminalDiagnostics.BridgeRevokedAtFinalize = bridgeRevoked
	o.closed = true
	o.data.FinalizedOffsetNS = o.clock.Offset(time.Now())
	result := o.data
	result.Phases = append([]remoteTransportPhase(nil), o.data.Phases...)
	diagnostics := *o.data.TerminalDiagnostics
	diagnostics.Checkpoints = append([]remoteTransportTerminalCheckpoint(nil), diagnostics.Checkpoints...)
	result.TerminalDiagnostics = &diagnostics
	// httptrace may call back after RoundTrip fails. The row records its cutoff,
	// not a claim that those later callbacks were drained or did not occur.
	return result
}

type remoteObservedReader struct {
	reader      io.Reader
	observation *remoteTransportObserver
}

func (r remoteObservedReader) Read(p []byte) (int, error) {
	started := time.Now()
	n, err := r.reader.Read(p)
	r.observation.read(n, err, started, time.Now())
	return n, err
}
