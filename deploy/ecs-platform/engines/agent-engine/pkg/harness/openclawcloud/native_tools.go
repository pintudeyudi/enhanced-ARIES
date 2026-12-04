package openclawcloud

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"math"
	"path/filepath"
	"sync"
	"time"

	"github.com/hyscale-lab/aries/pkg/harness"
	"github.com/hyscale-lab/aries/pkg/harness/internal/privatefiles"
	"github.com/hyscale-lab/aries/pkg/harness/openclaw/gateway"
)

// These are native event observations, not SDK command spans or proof that a
// background process exited. Native timestamps/durations use the guest wall clock.
type nativeToolEvent struct {
	RunID             string    `json:"run_id"`
	SessionKey        string    `json:"session_key"`
	Stream            string    `json:"stream"`
	Phase             string    `json:"phase"`
	ToolCallID        string    `json:"tool_call_id,omitempty"`
	Name              string    `json:"name,omitempty"`
	Sequence          int64     `json:"native_sequence"`
	NativeTimestampMS *float64  `json:"native_timestamp_ms"`
	ObservedAt        time.Time `json:"host_observed_at_utc"`
	ObservedOffsetNS  int64     `json:"host_observed_offset_ns"`
	Command           *string   `json:"command"`
	ExitCode          *float64  `json:"exit_code"`
	NativeDurationMS  *float64  `json:"native_duration_ms"`
	IsError           *bool     `json:"is_error"`
	ProcessCompletion string    `json:"process_completion"`
}

type nativeToolIndex struct {
	SchemaVersion    int       `json:"schema_version"`
	RunID            string    `json:"run_id,omitempty"`
	SessionKey       string    `json:"session_key"`
	Complete         bool      `json:"complete"`
	Coverage         string    `json:"coverage"`
	TerminalObserved bool      `json:"terminal_observed"`
	Events           int       `json:"events"`
	DiscardedForeign int       `json:"discarded_foreign"`
	Issues           []string  `json:"issues"`
	HostOriginAt     time.Time `json:"host_origin_at_utc"`
	HostClock        string    `json:"host_clock"`
	NativeClock      string    `json:"native_clock"`
}

type eventReceiver interface {
	RecvEvent(context.Context) (gateway.Frame, error)
}

type nativeToolCollector struct {
	mu                   sync.Mutex
	start                time.Time
	session              string
	credentials          *harness.Credentials
	cancel               context.CancelFunc
	done                 chan struct{}
	changed              chan struct{}
	records              []nativeToolEvent
	terminal             map[string]bool
	lastSequence         map[string]int64
	issues               []string
	foreign, count, size int
	maxEvents, maxBytes  int
}

func newNativeToolCollector(session string, credentials *harness.Credentials) *nativeToolCollector {
	return &nativeToolCollector{start: time.Now(), session: session, credentials: credentials,
		done: make(chan struct{}), changed: make(chan struct{}, 1), terminal: make(map[string]bool), lastSequence: make(map[string]int64), maxEvents: 4096, maxBytes: 4 << 20}
}

func (c *nativeToolCollector) startReading(parent context.Context, receiver eventReceiver) {
	ctx, cancel := context.WithCancel(context.WithoutCancel(parent))
	c.cancel = cancel
	go func() {
		defer close(c.done)
		for {
			frame, err := receiver.RecvEvent(ctx)
			if err != nil {
				if ctx.Err() == nil {
					c.mu.Lock()
					c.issue("event_stream_failed")
					c.mu.Unlock()
				}
				return
			}
			c.mu.Lock()
			ok := c.observe(frame)
			c.mu.Unlock()
			select {
			case c.changed <- struct{}{}:
			default:
			}
			if !ok {
				return
			}
		}
	}()
}

func (c *nativeToolCollector) issue(code string) {
	for _, previous := range c.issues {
		if previous == code {
			return
		}
	}
	c.issues = append(c.issues, code)
}

func (c *nativeToolCollector) observe(frame gateway.Frame) bool {
	if frame.String("event") != "agent" {
		return true
	}
	p := gateway.Frame(frame.Map("payload"))
	if p.String("sessionKey") != c.session {
		c.foreign++
		return true
	}
	runID := p.String("runId")
	seq := nativeNumber(p["seq"])
	if runID == "" || len(runID) > 512 || seq == nil || *seq < 1 || *seq > 9007199254740991 || math.Trunc(*seq) != *seq {
		c.issue("invalid_event_identity")
		return false
	}
	c.count++
	if c.count > c.maxEvents {
		c.issue("event_limit_exceeded")
		return false
	}
	if int64(*seq) <= c.lastSequence[runID] {
		c.issue("event_sequence_regressed")
	}
	c.lastSequence[runID] = int64(*seq)
	data := gateway.Frame(p.Map("data"))
	stream, phase := p.String("stream"), data.String("phase")
	if stream == "lifecycle" && (phase == "end" || phase == "error") {
		c.terminal[runID] = true
	}
	if stream == "error" {
		c.issue("native_error_event")
	}
	if stream != "tool" && stream != "command_output" {
		return true
	}
	if stream == "tool" && phase != "start" && phase != "result" {
		return true
	}
	if stream == "command_output" && phase != "end" {
		return true
	}
	toolID, name := data.String("toolCallId"), data.String("name")
	if toolID == "" || len(toolID) > 512 || len(name) > 128 {
		c.issue("invalid_tool_identity")
		return false
	}
	now := time.Now()
	r := nativeToolEvent{RunID: runID, SessionKey: c.session, Stream: stream, Phase: phase, ToolCallID: toolID, Name: name, Sequence: int64(*seq), NativeTimestampMS: nativeNumber(p["ts"]), ObservedAt: now.UTC(), ObservedOffsetNS: now.Sub(c.start).Nanoseconds(), ProcessCompletion: "unknown"}
	if stream == "tool" && phase == "start" {
		if command, ok := data.Map("args")["command"].(string); ok {
			if len(command) > 64<<10 {
				c.issue("command_limit_exceeded")
				return false
			}
			value := string(c.credentials.Redact([]byte(command)))
			r.Command = &value
		}
	}
	if value, ok := data["isError"].(bool); ok {
		r.IsError = &value
	}
	if stream == "command_output" {
		r.ExitCode = nativeNumber(data["exitCode"])
		r.NativeDurationMS = nativeNumber(data["durationMs"])
		// Even phase=end may describe a background launch. Preserve only actual
		// fields; a missing exit code is not zero or confirmed process completion.
	}
	content, _ := json.Marshal(r)
	c.size += len(content)
	if c.size > c.maxBytes {
		c.issue("event_byte_limit_exceeded")
		return false
	}
	c.records = append(c.records, r)
	return true
}

func nativeNumber(value any) *float64 {
	n, ok := value.(float64)
	if !ok || math.IsNaN(n) || math.IsInf(n, 0) {
		return nil
	}
	return &n
}

func (c *nativeToolCollector) finish(runID, directory string, drainTimeout time.Duration) ([]string, error) {
	if runID != "" {
		timer := time.NewTimer(drainTimeout)
		defer timer.Stop()
	drain:
		for {
			c.mu.Lock()
			terminal := c.terminal[runID]
			c.mu.Unlock()
			if terminal {
				break
			}
			select {
			case <-c.changed:
			case <-c.done:
				break drain
			case <-timer.C:
				break drain
			}
		}
	}
	c.cancel()
	<-c.done
	c.mu.Lock()
	defer c.mu.Unlock()
	index := nativeToolIndex{SchemaVersion: 1, RunID: runID, SessionKey: c.session, TerminalObserved: c.terminal[runID], DiscardedForeign: c.foreign, HostOriginAt: c.start.UTC(), HostClock: "controller_monotonic_receive_offset; UTC receipt timestamp", NativeClock: "guest_wall_clock; no cross-clock subtraction", Coverage: "no_tool_events_observed"}
	if runID == "" {
		c.issue("acknowledged_run_id_unavailable")
	}
	if !index.TerminalObserved {
		c.issue("native_terminal_not_observed")
	}
	var content bytes.Buffer
	encoder := json.NewEncoder(&content)
	starts, results := make(map[string]int), make(map[string]int)
	names := make(map[string]string)
	commandEnds := make(map[string]bool)
	for _, r := range c.records {
		if runID == "" || r.RunID != runID {
			index.DiscardedForeign++
			continue
		}
		if r.Stream == "tool" {
			if name, seen := names[r.ToolCallID]; seen && name != r.Name {
				c.issue("tool_name_changed")
			}
			names[r.ToolCallID] = r.Name
			if r.Phase == "start" {
				starts[r.ToolCallID]++
			} else {
				results[r.ToolCallID]++
			}
		}
		if r.Stream == "command_output" {
			commandEnds[r.ToolCallID] = true
		}
		if err := encoder.Encode(r); err != nil {
			return nil, err
		}
		index.Events++
	}
	for id, count := range starts {
		if count != 1 || results[id] != 1 {
			c.issue("incomplete_tool_pair")
		}
	}
	for id, count := range results {
		if count != 1 || starts[id] != 1 {
			c.issue("incomplete_tool_pair")
		}
	}
	for id := range commandEnds {
		if starts[id] != 1 || results[id] != 1 {
			c.issue("incomplete_tool_pair")
		}
	}
	if index.Events > 0 {
		index.Coverage = "native_events_observed"
	}
	index.Issues = append([]string{}, c.issues...)
	index.Complete = len(index.Issues) == 0
	metadata, err := json.MarshalIndent(index, "", "  ")
	if err != nil {
		return nil, err
	}
	var paths []string
	for _, artifact := range []struct {
		name string
		data []byte
	}{{"native-tool-events.jsonl", content.Bytes()}, {"native-tool-events.index.json", metadata}} {
		p := filepath.Join(directory, artifact.name)
		if err := privatefiles.WriteArtifact(p, c.credentials.Redact(artifact.data)); err != nil {
			return paths, err
		}
		paths = append(paths, p)
	}
	if !index.Complete {
		return paths, errors.New("native tool observation is incomplete; see private event index")
	}
	return paths, nil
}
