package app

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/hyscale-lab/aries/internal/modelreplay"
	"github.com/hyscale-lab/aries/pkg/config"
	"github.com/hyscale-lab/aries/pkg/core"
)

// Exercise the real application wrapper: it combines the HTTP caller context
// with the model-session lifetime, which must not become a native cancellation.
func TestCloudAuxiliaryCancellationDistinguishesSessionLifetime(t *testing.T) {
	for _, source := range []string{"client", "session-close", "run-cancel"} {
		t.Run(source, func(t *testing.T) {
			ready := make(chan struct{})
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				// The pinned main protocol is streamed; the native detector is JSON.
				body, _ := io.ReadAll(r.Body)
				if strings.Contains(string(body), `"stream":true`) {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"done\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
					return
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprint(w, `{"choices":[`)
				w.(http.Flusher).Flush()
				close(ready)
				<-r.Context().Done()
			}))
			defer upstream.Close()
			cfg := config.CloudConfig{AgentType: "jiuwenswarm", Placement: "external",
				Model: config.CloudModelConfig{Mode: "record", ID: "test-model", BaseURL: upstream.URL,
					APIKeyEnv: "TEST_KEY", ProxyPublicURL: "https://proxy.example.test", MaxTurns: 2,
					SessionProtocol: modelreplay.AuxiliaryBranchProtocol},
				Execution: config.CloudExecutionConfig{TaskTimeout: 5 * time.Second}}
			mux := &cloudModelProxy{sessions: make(map[[32]byte]http.Handler)}
			frontend := httptest.NewServer(mux)
			defer frontend.Close()
			runCtx, runCancel := context.WithCancel(context.Background())
			defer runCancel()
			finished := make(chan struct{})
			var stopClient context.CancelFunc
			var sessionCloseHTTPStatus int
			var sessionCloseHTTPError error
			cloud := CloudRun{NewAttempt: func(_ context.Context, attempt CloudAttempt) (CloudExperiment, error) {
				return CloudExperiment{Run: func(context.Context) (core.RunResult, error) {
					attachment := "<system-reminder>\nThe following context is automatically attached for this model call only.\nIt may or may not be relevant to your tasks. Do not respond to it unless it highly relevant to your task.\n\n<prompt-attachment type=\"runtime\">\nCurrent mode: agent\n</prompt-attachment>\n</system-reminder>"
					body, _ := json.Marshal(map[string]any{"model": "test-model", "stream": true, "messages": []any{
						map[string]any{"role": "user", "content": "task"}, map[string]any{"role": "user", "content": attachment},
					}})
					request := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body))).WithContext(runCtx)
					request.Header.Set("Authorization", "Bearer "+string(attempt.AccessToken))
					request.Header.Set(modelreplay.BranchHeader, "main")
					request.Header.Set("X-Aries-Native-LLM-Call-ID", "main-native")
					w := httptest.NewRecorder()
					mux.ServeHTTP(w, request)
					if w.Code != 200 {
						t.Fatalf("main request failed: %d %s", w.Code, w.Body.String())
					}
					clientCtx, cancel := context.WithCancel(runCtx)
					stopClient = cancel
					aux := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"test-model","stream":false,"messages":[{"role":"user","content":"evaluate this actual excerpt"}]}`)).WithContext(clientCtx)
					aux.Header = request.Header.Clone()
					aux.Header.Set("X-Aries-Native-LLM-Call-ID", "detector-native")
					aux.Header.Set("X-Aries-Auxiliary-Parent-Call-ID", "main-native")
					aux.Header.Set("X-Aries-Auxiliary-Trigger", "llm_thinking_loop.llm_reasoning.30001")
					aux.Header.Set("X-Aries-Auxiliary-Role", "detection")
					aux.Header.Set("X-Aries-Auxiliary-Skill", "llm-loop-detection")
					go func() {
						defer close(finished)
						if source != "session-close" {
							mux.ServeHTTP(httptest.NewRecorder(), aux)
							return
						}
						// Keep the real downstream connection alive during proxy cleanup.
						request, _ := http.NewRequestWithContext(clientCtx, http.MethodPost, frontend.URL+aux.URL.Path, aux.Body)
						request.Header = aux.Header
						response, err := frontend.Client().Do(request)
						sessionCloseHTTPError = err
						if response != nil {
							sessionCloseHTTPStatus = response.StatusCode
							io.Copy(io.Discard, response.Body)
							response.Body.Close()
						}
					}()
					select {
					case <-ready:
					case <-time.After(2 * time.Second):
						t.Fatal("native auxiliary request did not reach upstream")
					}
					switch source {
					case "client":
						cancel()
						<-finished
					case "run-cancel":
						runCancel()
						<-finished
					}
					return core.RunResult{}, nil
				}}, nil
			}}
			result, _ := runCloudAttempt(runCtx, cfg, "run", t.TempDir(),
				taskOccurrence{logicalID: "case", executionID: "case-001"}, nil, mux, cloud,
				func(string) ([]byte, bool) { return []byte("fixture-upstream-key"), true })
			if stopClient != nil {
				defer stopClient()
			}
			select {
			case <-finished:
			case <-time.After(time.Second):
				t.Fatal("application left the auxiliary handler running")
			}
			if source == "session-close" && (sessionCloseHTTPError != nil ||
				(sessionCloseHTTPStatus != http.StatusBadGateway && sessionCloseHTTPStatus != http.StatusServiceUnavailable)) {
				t.Fatalf("proxy cleanup delivered unexpected HTTP result: status=%d error=%v", sessionCloseHTTPStatus, sessionCloseHTTPError)
			}
			if len(result.ModelSessions) != 1 ||
				(result.ModelSessions[0].Status == core.StatusSucceeded) != (source == "client") {
				t.Fatalf("%s cancellation produced wrong model session result: %+v", source, result.ModelSessions)
			}
		})
	}
}
