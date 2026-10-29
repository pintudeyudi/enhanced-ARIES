package cloud

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/hyscale-lab/aries/internal/app"
	"github.com/hyscale-lab/aries/pkg/config"
	"github.com/hyscale-lab/aries/pkg/core"
)

func TestKubernetesCloudPreparesAndCleansOnlyItsRunPolicy(t *testing.T) {
	root := t.TempDir()
	calls := filepath.Join(root, "calls")
	manifest := filepath.Join(root, "policy.json")
	kubectl := filepath.Join(root, "kubectl")
	// A bounded fake API transport records observable ownership and cleanup.
	// Any accidental Docker construction would fail without a local daemon.
	script := "#!/bin/sh\nset -eu\nprintf '%s\\n' \"$*\" >> '" + calls + "'\ncase \"$1\" in\ncreate) cat > '" + manifest + "';;\ndelete|get) ;;\n*) exit 71;;\nesac\n"
	if err := os.WriteFile(kubectl, []byte(script), 0o555); err != nil {
		t.Fatal(err)
	}
	ssh := filepath.Join(root, "aries-ssh-client")
	if err := os.WriteFile(ssh, []byte("#!/bin/sh\nexit 0\n"), 0o555); err != nil {
		t.Fatal(err)
	}
	cfg := cloudConfig()
	cfg.Placement = "external"
	cfg.Versions.OpenClaw.Image = "ghcr.io/openclaw/openclaw:2026.7.1@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c"
	cfg.Harness = config.CloudHarnessConfig{Backend: "kubernetes", OpenClawVersion: "2026.7.1", SSHClientPath: ssh,
		BridgeHost: "192.168.0.84", Kubernetes: &config.CloudKubernetesHarnessConfig{Namespace: "aries-cce", KubectlPath: kubectl}}
	run, err := Prepare(context.Background(), cfg, "cce-unit-run", root, func(name string) ([]byte, bool) {
		if name != "ADAPTER_TOKEN" {
			t.Fatalf("unexpected credential lookup: %s", name)
		}
		return []byte(strings.Repeat("a", 32)), true
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	experiment, err := run.NewAttempt(context.Background(), app.CloudAttempt{RunID: "cce-unit-run", LogicalID: "merge-ranges", OccurrenceID: "merge-ranges-1", OutputDir: root,
		Model: core.ModelConfig{Provider: "openai", BaseURL: "https://proxy.example/v1", Model: "model"}, AccessToken: []byte("scoped-model-token")})
	if err != nil {
		t.Fatal(err)
	}
	if err := experiment.Close(); err != nil {
		t.Fatal(err)
	}
	if err := run.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	if err := run.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	operations, err := os.ReadFile(calls)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(operations)), "\n")
	if len(lines) != 3 || !strings.HasPrefix(lines[0], "create -n aries-cce -f -") ||
		!strings.HasPrefix(lines[1], "delete networkpolicy -n aries-cce aries-run-") ||
		!strings.HasPrefix(lines[2], "get networkpolicy -n aries-cce aries-run-") {
		t.Fatalf("unexpected allocation/cleanup operations: %s", operations)
	}
	policy, err := os.ReadFile(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(policy), `"kind":"NetworkPolicy"`) || !strings.Contains(string(policy), `"aries.run":"cce-unit-run"`) ||
		strings.Contains(string(policy), "scoped-model-token") || strings.Contains(string(policy), strings.Repeat("a", 32)) {
		t.Fatal("run attachment lost ownership or exposed a secret")
	}
}
