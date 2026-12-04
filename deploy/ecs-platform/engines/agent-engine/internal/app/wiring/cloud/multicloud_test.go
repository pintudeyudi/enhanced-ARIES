package cloud

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestNewCloudProvidersRequireExactAdapterBeforeAllocation(t *testing.T) {
	for _, provider := range []string{"tencent-ags", "aliyun-agentsandbox", "volcengine-vefaas"} {
		for _, returned := range []string{provider, "e2b-cloud", ""} {
			t.Run(provider+"/health="+returned, func(t *testing.T) {
				requests := 0
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					requests++
					if r.Method != http.MethodPost || r.URL.Path != "/v1/health" {
						t.Errorf("unexpected allocation or execution: %s %s", r.Method, r.URL.Path)
					}
					_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "provider": returned})
				}))
				defer server.Close()
				cfg := cloudConfig()
				cfg.SandboxBackend, cfg.Sandbox.AdapterURL = provider, server.URL
				run, err := Prepare(context.Background(), cfg, "run", t.TempDir(), func(string) ([]byte, bool) {
					return []byte(strings.Repeat("a", 32)), true
				}, nil)
				if returned == provider {
					if err != nil {
						t.Fatal(err)
					}
					if err := run.Close(context.Background()); err != nil {
						t.Fatal(err)
					}
				} else if err == nil || run.NewAttempt != nil {
					t.Fatal("mismatched provider admitted work")
				}
				if requests != 1 {
					t.Fatalf("got %d requests, want health only", requests)
				}
			})
		}
	}
}
