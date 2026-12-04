package performance

type jiuwenTerminalCheckpoint struct {
	Sequence     uint64 `json:"sequence"`
	Name         string `json:"name"`
	Offset       *int64 `json:"offset_ns"`
	ErrorClass   string `json:"error_class"`
	ContextError string `json:"request_context_error"`
}

type jiuwenTransportTerminal struct {
	Schema          int                        `json:"schema_version"`
	ContextSource   string                     `json:"request_context_source"`
	ContextSampling string                     `json:"context_sampling"`
	BridgeRevoked   *bool                      `json:"bridge_revoked_at_finalize"`
	Checkpoints     []jiuwenTerminalCheckpoint `json:"checkpoints"`
}

func jiuwenTerminalCheckpointName(name string) bool {
	switch name {
	case "request_started", "request_returned", "copy_started", "read_eof", "read_error", "write_error", "copy_returned", "handler_finalize":
		return true
	}
	return false
}

func jiuwenTransportErrorClass(name string) bool {
	switch name {
	case "none", "eof", "unexpected_eof", "context_canceled", "context_deadline_exceeded", "closed_connection", "connection_reset", "broken_pipe", "timeout", "other":
		return true
	}
	return false
}

func (d *jiuwenTransportTerminal) valid(row jiuwenBridgeRow, p *jiuwenBridgeTransport) bool {
	if d.Schema != 1 || d.ContextSource != "inbound_http_request" || d.ContextSampling != "synchronous_checkpoints_not_cancellation_instant" || d.BridgeRevoked == nil || len(d.Checkpoints) < 3 {
		return false
	}
	counts := map[string]uint64{}
	previous := *row.Start
	for i, c := range d.Checkpoints {
		if c.Sequence != uint64(i+1) || !jiuwenTerminalCheckpointName(c.Name) || !jiuwenTransportErrorClass(c.ErrorClass) || c.Offset == nil || *c.Offset < previous || *c.Offset > *p.Finalized {
			return false
		}
		if c.ContextError != "none" && c.ContextError != "context_canceled" && c.ContextError != "context_deadline_exceeded" {
			return false
		}
		previous = *c.Offset
		counts[c.Name]++
		switch c.Name {
		case "request_started", "copy_started", "handler_finalize":
			if c.ErrorClass != "none" {
				return false
			}
		case "read_eof":
			if c.ErrorClass != "eof" {
				return false
			}
		case "read_error", "write_error":
			// A wrapped EOF can classify as eof while the original I/O counted an error.
			if c.ErrorClass == "none" {
				return false
			}
		case "copy_returned":
			if (c.ErrorClass != "none") != *p.CopyError {
				return false
			}
		}
	}
	if d.Checkpoints[0].Name != "request_started" || d.Checkpoints[len(d.Checkpoints)-1].Name != "handler_finalize" || counts["request_started"] != 1 || counts["request_returned"] != 1 || counts["handler_finalize"] != 1 {
		return false
	}
	if (counts["read_eof"] > 0) != *p.BodyRead.EOF || counts["read_error"] != *p.BodyRead.Errors || counts["write_error"] != *p.DownstreamWrite.Errors {
		return false
	}
	expectedCopy := uint64(0)
	if *p.CopyFinished {
		expectedCopy = 1
	}
	return counts["copy_started"] == expectedCopy && counts["copy_returned"] == expectedCopy
}
