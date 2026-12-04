package modelreplay

import (
	"errors"
	"strings"
)

const jiuwenTruncationNotice = "[TRUNCATION_NOTICE] Your previous response was truncated due to output length limits. Please continue from where you left off, or provide a more concise response."

func (s *Server) allowsTruncation() bool {
	return s.branch == "main" && s.options.SessionProtocol == AuxiliaryBranchProtocol && s.options.HistoryDialect == JiuwenHistoryDialect
}

func unsupportedFinishReason(reason string) error {
	// Provider text is never copied into diagnostic reasons.
	switch reason {
	case "length", "content_filter", "insufficient_system_resource", "aborted":
		return errors.New("UNSUPPORTED: finish reason " + reason)
	default:
		return errors.New("UNSUPPORTED: finish reason other")
	}
}

func nextRequestWithTruncation(req map[string]any, previous *Turn, dialect, historyDialect string, allow bool) error {
	if previous == nil || previous.Finish != "length" || !allow {
		return nextRequest(req, previous, dialect, historyDialect)
	}
	old, err := decode(previous.Request)
	if err != nil {
		return err
	}
	oldMessages := old.(map[string]any)["messages"].([]any)
	messages := req["messages"].([]any)
	if !jiuwenRequestTail(oldMessages) || !jiuwenRequestTail(messages) {
		return errors.New("UNSUPPORTED: native truncation attachment")
	}
	prefix := len(oldMessages) - 1
	if len(messages) < prefix+3 || digest(messages[:prefix]) != digest(oldMessages[:prefix]) {
		return errors.New("UNSUPPORTED: native truncation rewrote earlier history")
	}
	response := streamResult{allowLength: true}
	for _, frame := range previous.Frames {
		if err := response.feed(frame.Data); err != nil {
			return err
		}
	}
	if err := response.complete(); err != nil {
		return err
	}
	assistant, ok := messages[prefix].(map[string]any)
	if !ok {
		return errors.New("UNSUPPORTED: truncated assistant missing")
	}
	expectedAssistant := map[string]any{"role": "assistant", "content": response.text, "reasoning_content": response.reasoning}
	var expectedCalls []any
	var placeholders []any
	actualCalls, _ := assistant["tool_calls"].([]any)
	for i := 0; i < len(response.toolCalls); i++ {
		call := response.toolCalls[i]
		if strings.TrimSpace(call.ID) == "" || strings.TrimSpace(call.Name) == "" {
			return errors.New("UNSUPPORTED: truncated tool identity requires native filtering evidence")
		}
		if len(expectedCalls) >= len(actualCalls) {
			return errors.New("UNSUPPORTED: truncated tool call missing")
		}
		actual, ok := actualCalls[len(expectedCalls)].(map[string]any)
		if !ok {
			return errors.New("UNSUPPORTED: invalid truncated tool call")
		}
		function, ok := actual["function"].(map[string]any)
		if !ok {
			return errors.New("UNSUPPORTED: invalid truncated tool function")
		}
		arguments, ok := function["arguments"].(string)
		if !ok {
			return errors.New("UNSUPPORTED: invalid truncated tool arguments")
		}
		if err := validateTruncatedArguments(call.Arguments, arguments); err != nil {
			return err
		}
		expectedCalls = append(expectedCalls, map[string]any{"id": call.ID, "type": "function", "function": map[string]any{"name": call.Name, "arguments": arguments}})
		placeholders = append(placeholders, map[string]any{"role": "tool", "tool_call_id": call.ID})
	}
	if len(expectedCalls) > 0 {
		expectedAssistant["tool_calls"] = expectedCalls
	}
	if digest(assistant) != digest(expectedAssistant) || len(messages) != prefix+3+len(placeholders) {
		return errors.New("UNSUPPORTED: native truncated assistant or continuation shape differs")
	}
	for i, item := range placeholders {
		want := item.(map[string]any)
		actual, ok := messages[prefix+1+i].(map[string]any)
		if !ok {
			return errors.New("UNSUPPORTED: native truncation placeholder missing")
		}
		name := response.toolCalls[i].Name
		content := actual["content"]
		if content != "[Tool interrupted] Tool "+name+" was interrupted by the user and has no result." &&
			content != "[工具执行被中断] 工具 "+name+" 执行过程中被用户打断，没有执行结果。" {
			return errors.New("UNSUPPORTED: native truncation placeholder differs")
		}
		want["content"] = content
		if digest(actual) != digest(want) {
			return errors.New("UNSUPPORTED: native truncation placeholder identity differs")
		}
	}
	if digest(messages[len(messages)-2]) != digest(map[string]any{"role": "user", "content": jiuwenTruncationNotice}) {
		return errors.New("UNSUPPORTED: native truncation notice differs")
	}
	return nil
}

// Only close an unfinished JSON string and its existing containers. This is the
// pinned native repair verified by fixture; arbitrary JSON repair is unsupported.
func completeTruncatedJSONObject(raw string) (any, error) {
	if value, err := decode([]byte(raw)); err == nil {
		if _, ok := value.(map[string]any); ok {
			return value, nil
		}
		return nil, errors.New("UNSUPPORTED: truncated arguments are not an object")
	}
	var stack []byte
	quoted, escaped := false, false
	for i := 0; i < len(raw); i++ {
		ch := raw[i]
		if quoted {
			if escaped {
				escaped = false
				continue
			}
			if ch == '\\' {
				escaped = true
			} else if ch == '"' {
				quoted = false
			}
			continue
		}
		switch ch {
		case '"':
			quoted = true
		case '{':
			stack = append(stack, '}')
		case '[':
			stack = append(stack, ']')
		case '}', ']':
			if len(stack) == 0 || stack[len(stack)-1] != ch {
				return nil, errors.New("UNSUPPORTED: native argument repair exceeds verified truncation")
			}
			stack = stack[:len(stack)-1]
		}
	}
	if escaped {
		return nil, errors.New("UNSUPPORTED: native argument repair exceeds verified truncation")
	}
	completed := raw
	if quoted {
		completed += "\""
	}
	for i := len(stack) - 1; i >= 0; i-- {
		completed += string(stack[i])
	}
	if value, err := decode([]byte(completed)); err == nil {
		if _, ok := value.(map[string]any); ok {
			return value, nil
		}
	}
	return nil, errors.New("UNSUPPORTED: native argument repair exceeds verified truncation")
}

// The pinned rail may fall back to {} for an interrupted, malformed call. This
// validates the native recovery shape, not json_repair's internal choice; strict
// replay still compares the entire recorded next request without normalization.
func validateTruncatedArguments(raw, recovered string) error {
	actual, err := decode([]byte(recovered))
	if err != nil {
		return errors.New("UNSUPPORTED: invalid native recovered arguments")
	}
	if object, ok := actual.(map[string]any); ok && len(object) == 0 {
		original, err := decode([]byte(raw))
		_, validObject := original.(map[string]any)
		if err != nil || !validObject {
			return nil
		}
	}
	expected, err := completeTruncatedJSONObject(raw)
	if err != nil {
		return err
	}
	if digest(actual) != digest(expected) {
		return errors.New("UNSUPPORTED: native truncation arguments differ")
	}
	return nil
}
