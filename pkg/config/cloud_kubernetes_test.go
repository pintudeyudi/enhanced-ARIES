package config

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCloudKubernetesHarnessPlacementContract(t *testing.T) {
	for _, test := range []struct {
		name      string
		change    func(map[string]any, map[string]any)
		wantError string
	}{
		{"external OpenClaw", func(map[string]any, map[string]any) {}, ""},
		{"external Huawei", func(p, h map[string]any) { p["sandbox_backend"] = "huawei-agentsphere" }, ""},
		{"host network single occurrence", func(p, h map[string]any) { h["kubernetes"].(map[string]any)["host_network"] = true }, ""},
		{"host network sequential attempts", func(p, h map[string]any) {
			h["kubernetes"].(map[string]any)["host_network"] = true
			p["execution"] = map[string]any{"concurrency": 1, "attempts": 2}
		}, ""},
		{"host network concurrent agents", func(p, h map[string]any) {
			h["kubernetes"].(map[string]any)["host_network"] = true
			p["execution"] = map[string]any{"concurrency": 2}
		}, "requires execution.concurrency=1"},
		{"ordinary Pod concurrency unchanged", func(p, h map[string]any) {
			h["kubernetes"].(map[string]any)["host_network"] = false
			p["execution"] = map[string]any{"concurrency": 2}
		}, ""},
		{"embedded host network", func(p, h map[string]any) {
			p["placement"] = "embedded"
			h["kubernetes"].(map[string]any)["host_network"] = true
		}, "require external"},
		{"explicit options", func(p, h map[string]any) {
			h["kubernetes"] = map[string]any{"namespace": "aries-cce", "node_selector": map[string]string{"node-role": "experiment"}, "image_pull_secret": "aries-registry", "kubectl_path": "/usr/local/bin/kubectl", "prometheus_url": "http://prometheus:9090"}
		}, ""},
		{"missing options", func(p, h map[string]any) { delete(h, "kubernetes") }, "requires harness.kubernetes"},
		{"Docker socket", func(p, h map[string]any) { h["docker_socket"] = "/var/run/docker.sock" }, "does not apply"},
		{"implicit Docker with Kubernetes options", func(p, h map[string]any) { delete(h, "backend") }, "requires backend=kubernetes"},
		{"explicit Docker with Kubernetes options", func(p, h map[string]any) { h["backend"] = "docker" }, "requires backend=kubernetes"},
		{"unknown backend", func(p, h map[string]any) { h["backend"] = "containerd" }, "must be docker or kubernetes"},
		{"embedded backend", func(p, h map[string]any) { p["placement"] = "embedded" }, "require external"},
		{"embedded Docker backend", func(p, h map[string]any) {
			p["placement"] = "embedded"
			h["backend"] = "docker"
			delete(h, "kubernetes")
		}, "require external"},
		{"native identity host bind", func(p, h map[string]any) { h["native_observation_protocol"] = "aries-ssh-identity-v1" }, "native identity requires a host bind mount"},
		{"invalid namespace", func(p, h map[string]any) { h["kubernetes"].(map[string]any)["namespace"] = "../other" }, "DNS label"},
		{"uppercase namespace", func(p, h map[string]any) { h["kubernetes"].(map[string]any)["namespace"] = "Aries" }, "DNS label"},
		{"kubectl control character", func(p, h map[string]any) { h["kubernetes"].(map[string]any)["kubectl_path"] = "kubectl\x00" }, "executable"},
		{"authenticated metrics URL", func(p, h map[string]any) {
			h["kubernetes"].(map[string]any)["prometheus_url"] = "https://user:secret@prometheus"
		}, "without credentials"},
		{"unknown Kubernetes option", func(p, h map[string]any) { h["kubernetes"].(map[string]any)["pod_cidr"] = "10.0.0.0/16" }, "unknown field"},
	} {
		t.Run(test.name, func(t *testing.T) {
			var p map[string]any
			if err := json.Unmarshal([]byte(cloudProfile), &p); err != nil {
				t.Fatal(err)
			}
			h := p["harness"].(map[string]any)
			h["backend"], h["kubernetes"] = "kubernetes", map[string]any{}
			test.change(p, h)
			data, err := json.Marshal(p)
			if err != nil {
				t.Fatal(err)
			}
			cfg, err := DecodeCloud(strings.NewReader(string(data)))
			if test.wantError != "" {
				if err == nil || !strings.Contains(err.Error(), test.wantError) {
					t.Fatalf("want %q, got %v", test.wantError, err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if cfg.Harness.EffectiveBackend() != "kubernetes" || cfg.Harness.Kubernetes == nil || cfg.Harness.DockerSocket != "" {
				t.Fatal("Kubernetes selection was lost or gained Docker authority")
			}
			wantHostNetwork, _ := h["kubernetes"].(map[string]any)["host_network"].(bool)
			if cfg.Harness.Kubernetes.HostNetwork != wantHostNetwork {
				t.Fatal("host network omission or explicit selection changed")
			}
		})
	}
}

func TestCloudHarnessBackendCompatibilityAndProgrammaticValidation(t *testing.T) {
	legacy, err := DecodeCloud(strings.NewReader(cloudProfile))
	if err != nil {
		t.Fatal(err)
	}
	if legacy.Harness.EffectiveBackend() != "docker" || legacy.Harness.Backend != "" || legacy.Harness.Kubernetes != nil {
		t.Fatal("legacy cloud deployment default changed")
	}
	data, err := json.Marshal(legacy.Harness)
	if err != nil || strings.Contains(string(data), `"backend"`) || strings.Contains(string(data), `"kubernetes"`) {
		t.Fatalf("legacy serialized harness gained placement fields: %s, %v", data, err)
	}
	embedded := legacy
	embedded.Placement = "embedded"
	embedded.Harness.DockerSocket = "invalid://must-never-be-used"
	if err := embedded.ValidateAgent(); err != nil {
		t.Fatalf("legacy embedded OpenClaw must continue ignoring Docker transport: %v", err)
	}
	legacy.Harness.Backend = "kubernetes"
	legacy.Harness.Kubernetes = &CloudKubernetesHarnessConfig{}
	legacy.Harness.DockerSocket = "/var/run/docker.sock"
	if err := legacy.ValidateAgent(); err == nil || !strings.Contains(err.Error(), "does not apply") {
		t.Fatalf("programmatic wiring can bypass backend authority validation: %v", err)
	}
}

func TestJiuwenCloudKubernetesHarnessRetainsNativeConstraints(t *testing.T) {
	profile := strings.Replace(jiuwenCloudProfile, `"placement":"embedded"`, `"placement":"external"`, 1)
	profile = strings.Replace(profile, `"harness":{`, `"harness":{"backend":"kubernetes","kubernetes":{},"jiuwen_image":"`+jiuwenExternalImage+`",`, 1)
	cfg, err := DecodeCloud(strings.NewReader(profile))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Harness.EffectiveBackend() != "kubernetes" || cfg.Harness.JiuwenImage != jiuwenExternalImage {
		t.Fatal("Jiuwen native image identity changed")
	}
	cfg.Harness.Kubernetes.HostNetwork = true
	if err := cfg.ValidateAgent(); err != nil {
		t.Fatalf("single-agent Jiuwen host networking rejected: %v", err)
	}
	cfg.Execution.Concurrency = 2
	if err := cfg.ValidateAgent(); err == nil || !strings.Contains(err.Error(), "requires execution.concurrency=1") {
		t.Fatalf("programmatic Jiuwen wiring permits shared native port collisions: %v", err)
	}
	cfg.Execution.Concurrency = 1
	cfg.Harness.JiuwenImage = "registry.example/jiuwenswarm:latest"
	if err := cfg.ValidateAgent(); err == nil || !strings.Contains(err.Error(), "pinned") {
		t.Fatalf("Kubernetes bypassed the pinned native Agent image: %v", err)
	}
}
