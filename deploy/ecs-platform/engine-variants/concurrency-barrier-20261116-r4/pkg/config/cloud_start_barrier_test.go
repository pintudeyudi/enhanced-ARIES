package config

import (
	"encoding/json"
	"github.com/hyscale-lab/aries/pkg/startbarrier"
	"strings"
	"testing"
)

func TestCloudStartBarrierLimitedToSingleExternalPPTReplay(t *testing.T) {
	for _, kind := range []string{"valid", "omitted", "record", "embedded", "workload", "attempts", "concurrency", "unsafe-directory", "unsafe-token"} {
		t.Run(kind, func(t *testing.T) {
			var p map[string]any
			if err := json.Unmarshal([]byte(jiuwenCloudProfile), &p); err != nil {
				t.Fatal(err)
			}
			p["placement"] = "external"
			p["workload"] = "llm-development-pptx-v1"
			p["harness"].(map[string]any)["jiuwen_image"] = jiuwenExternalImage
			m := p["model"].(map[string]any)
			m["mode"] = "replay"
			m["timing"] = "zero"
			m["tape_file"] = "tape.json"
			barrier := startbarrier.Config{Directory: "/root/private/batch", BatchID: "batch", JobID: "job", Token: strings.Repeat("a", 64), Timeout: "10m"}
			execution := map[string]any{"attempts": 1, "concurrency": 1, "start_barrier": barrier}
			p["execution"] = execution
			switch kind {
			case "omitted":
				delete(execution, "start_barrier")
			case "record":
				m["mode"] = "record"
				delete(m, "tape_file")
			case "embedded":
				p["placement"] = "embedded"
			case "workload":
				p["workload"] = "merge-ranges"
			case "attempts":
				execution["attempts"] = 2
			case "concurrency":
				execution["concurrency"] = 2
			case "unsafe-directory":
				barrier.Directory = "relative"
				execution["start_barrier"] = barrier
			case "unsafe-token":
				barrier.Token = "wrong"
				execution["start_barrier"] = barrier
			}
			raw, _ := json.Marshal(p)
			cfg, err := DecodeCloud(strings.NewReader(string(raw)))
			if kind == "valid" {
				if err != nil {
					t.Fatal(err)
				}
				if cfg.Execution.StartBarrier == nil || *cfg.Execution.StartBarrier != barrier {
					t.Fatal("barrier changed during decode")
				}
			} else if kind == "omitted" {
				if err != nil || cfg.Execution.StartBarrier != nil {
					t.Fatalf("old profile changed: %v", err)
				}
			} else if err == nil || !strings.Contains(err.Error(), "start_barrier") {
				t.Fatalf("invalid barrier scope admitted: %v", err)
			}
		})
	}
}
