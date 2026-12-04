package modelreplay

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
)

type nativeTruncationFixture struct {
	Cases []struct {
		Variant  string            `json:"variant"`
		Requests []json.RawMessage `json:"requests"`
		Frames   []string          `json:"frames"`
	} `json:"cases"`
}

func nativeTruncationCases(t *testing.T) nativeTruncationFixture {
	t.Helper()
	raw, err := os.ReadFile("testdata/jiuwen-truncation-native.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture nativeTruncationFixture
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	return fixture
}

func truncationRequest(t *testing.T, raw []byte) []byte {
	t.Helper()
	request, err := decode(raw)
	if err != nil {
		t.Fatal(err)
	}
	r := request.(map[string]any)
	r["messages"] = append(r["messages"].([]any), map[string]any{"role": "user", "content": jiuwenAttachmentPrefix + "runtime\">\nCurrent mode: agent\n</prompt-attachment>\n</system-reminder>"})
	result, _ := json.Marshal(r)
	return result
}

func TestNativeTruncationRecordAndStrictReplay(t *testing.T) {
	for _, fixture := range nativeTruncationCases(t).Cases {
		t.Run(fixture.Variant, func(t *testing.T) {
			requests := [][]byte{truncationRequest(t, fixture.Requests[0]), truncationRequest(t, fixture.Requests[1])}
			var paid atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				index := int(paid.Add(1)) - 1
				if index >= 2 || !bytes.Equal(body, requests[index]) {
					t.Error("native request changed")
					w.WriteHeader(400)
					return
				}
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, fixture.Frames[index])
			}))
			defer upstream.Close()
			id := testIdentity("native-truncation")
			id.HarnessVersion = jiuwenFixedTailHarnessVersion
			op := Options{Mode: "record", Identity: id, HistoryDialect: JiuwenHistoryDialect, SessionProtocol: AuxiliaryBranchProtocol, Model: "fixture-model", AccessToken: []byte(testToken), UpstreamURL: upstream.URL, UpstreamKey: []byte(testUpstreamKey), OutputDir: filepath.Join(t.TempDir(), "record")}
			b, err := NewBundle(op)
			if err != nil {
				t.Fatal(err)
			}
			for i, request := range requests {
				w := auxiliaryPost(b, request, "native-"+string(rune('a'+i)), "", "")
				if w.Code != 200 || w.Body.String() != fixture.Frames[i] {
					t.Fatalf("native turn %d was not faithfully delivered: %d", i, w.Code)
				}
				if i == 0 {
					if b.root.lastTurn.Finish != "length" || len(b.root.lastTurn.toolCalls()) != 0 {
						t.Fatal("truncated delta became executable decision")
					}
					if retry := auxiliaryPost(b, request, "retry-native", "", ""); retry.Body.String() != fixture.Frames[0] {
						t.Fatal("identical retry invented a continuation")
					}
				}
			}
			if err := b.Close(); err != nil {
				t.Fatal(err)
			}
			tape, err := Load(filepath.Join(op.OutputDir, "tape.json"))
			if err != nil {
				t.Fatal(err)
			}
			if paid.Load() != 2 || len(tape.Turns) != 2 {
				t.Fatal("cached retry or continuation changed the paid turn count")
			}
			for _, timing := range []string{"zero", "recorded"} {
				replay := op
				replay.Mode = "replay"
				replay.Tape = tape
				replay.Timing = Timing{Mode: timing}
				replay.OutputDir = filepath.Join(t.TempDir(), timing)
				replay.UpstreamURL = ""
				replay.UpstreamKey = nil
				r, err := NewBundle(replay)
				if err != nil {
					t.Fatal(err)
				}
				for i, request := range requests {
					if w := auxiliaryPost(r, request, "replay-native", "", ""); w.Code != 200 || w.Body.String() != fixture.Frames[i] {
						t.Fatal("strict native replay changed raw response")
					}
				}
				if err := r.Close(); err != nil {
					t.Fatal(err)
				}
			}
			old := *tape
			old.Version = bundleVersion
			old.SHA256 = tapeDigest(old)
			if validateTape(old) == nil {
				t.Fatal("old protocol acquired new truncated-completion semantics")
			}
			unfinished := *tape
			unfinished.Turns = unfinished.Turns[:1]
			unfinished.SHA256 = tapeDigest(unfinished)
			if validateTape(unfinished) == nil {
				t.Fatal("final length became completed task trajectory")
			}
		})
	}
}

func TestNativeTruncationContinuationRejectsRewrites(t *testing.T) {
	for _, fixture := range nativeTruncationCases(t).Cases {
		previous := Turn{Request: truncationRequest(t, fixture.Requests[0]), Finish: "length"}
		if err := readFrames(strings.NewReader(fixture.Frames[0]), func(data []byte) error {
			previous.Frames = append(previous.Frames, Frame{Data: bytes.Clone(data)})
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		for _, field := range []string{"old-history", "assistant", "reasoning", "notice", "extra", "tool-arguments", "placeholder"} {
			t.Run(fixture.Variant+"/"+field, func(t *testing.T) {
				req, _ := parseRequest(truncationRequest(t, fixture.Requests[1]), "fixture-model")
				ms := req["messages"].([]any)
				switch field {
				case "old-history":
					ms[0].(map[string]any)["content"] = "changed"
				case "assistant":
					ms[1].(map[string]any)["content"] = "changed"
				case "reasoning":
					ms[1].(map[string]any)["reasoning_content"] = "changed"
				case "notice":
					ms[len(ms)-2].(map[string]any)["content"] = "continue please"
				case "extra":
					req["messages"] = append(ms, map[string]any{"role": "user", "content": "extra"})
				case "tool-arguments":
					calls, ok := ms[1].(map[string]any)["tool_calls"].([]any)
					if !ok {
						t.Skip("no tool in this fixture")
					}
					calls[0].(map[string]any)["function"].(map[string]any)["arguments"] = `{"changed":true}`
				case "placeholder":
					if len(ms) < 5 {
						t.Skip("no tool in this fixture")
					}
					ms[2].(map[string]any)["content"] = "tool actually succeeded"
				}
				if nextRequestWithTruncation(req, &previous, "", JiuwenHistoryDialect, true) == nil {
					t.Fatal("rewritten native continuation was accepted")
				}
			})
		}
	}
}

func TestNativeTruncationActualArgumentsMatchPinnedRepair(t *testing.T) {
	path := os.Getenv("ARIES_NATIVE_TRUNCATION_ARGUMENTS")
	if path == "" {
		t.Skip("ECS-only private original argument fixture")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var rows []struct {
		Arguments string `json:"arguments"`
		Native    string `json:"native_repaired"`
	}
	if err := json.Unmarshal(raw, &rows); err != nil {
		t.Fatal(err)
	}
	if len(rows) == 0 {
		t.Fatal("no original partial call")
	}
	for i, row := range rows {
		if err := validateTruncatedArguments(row.Arguments, row.Native); err != nil {
			t.Fatalf("original call %d did not match pinned native recovery; err=%v", i, err)
		}
	}
}

func TestUnsupportedFinishReasonDiagnosticsAreFinite(t *testing.T) {
	for reason, want := range map[string]string{"length": "SSE_UNSUPPORTED_FINISH_LENGTH", "content_filter": "SSE_UNSUPPORTED_FINISH_CONTENT_FILTER", "insufficient_system_resource": "SSE_UNSUPPORTED_FINISH_INSUFFICIENT_SYSTEM_RESOURCE", "aborted": "SSE_UNSUPPORTED_FINISH_ABORTED", "private-provider-payload": "SSE_UNSUPPORTED_FINISH_OTHER"} {
		var response streamResult
		err := response.applyChoice(map[string]any{"finish_reason": reason, "delta": map[string]any{}})
		if err == nil || recordFailureReason(err) != want {
			t.Fatal("unsupported finish diagnostic was missing or unbounded")
		}
		if strings.Contains(err.Error(), "private-provider-payload") {
			t.Fatal("untrusted provider text leaked into diagnostic")
		}
	}
}

func TestNativeTruncationFallbackDoesNotEraseCompleteArguments(t *testing.T) {
	if validateTruncatedArguments(`{"path":"file","content":"complete"}`, `{}`) == nil {
		t.Fatal("complete arguments erased by fallback")
	}
	if err := validateTruncatedArguments(`{"path":"unfinished`, `{}`); err != nil {
		t.Fatal(err)
	}
	if validateTruncatedArguments(`{"path":"unfinished`, `{"path":"changed"}`) == nil {
		t.Fatal("partial arguments changed")
	}
}
