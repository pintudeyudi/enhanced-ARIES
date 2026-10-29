package config

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strings"
	"testing"
)

func TestCloudCustomPromptExplicitContract(t *testing.T) {
	const prompt = "  请做一份关于文件系统的7页PPT。\n"
	digest := sha256.Sum256([]byte(prompt))
	for _, test := range []struct {
		name   string
		change func(map[string]any)
		valid  bool
	}{
		{"exact prompt", func(map[string]any) {}, true},
		{"missing declaration", func(p map[string]any) { delete(p, "custom_prompt") }, false},
		{"wrong hash", func(p map[string]any) { p["custom_prompt"].(map[string]any)["sha256"] = strings.Repeat("a", 64) }, false},
		{"unscoped instruction", func(p map[string]any) { p["workload"] = "merge-ranges" }, false},
		{"unknown verifier", func(p map[string]any) { p["custom_prompt"].(map[string]any)["evaluation"] = "pptx" }, false},
		{"replay needs tape and timing", func(p map[string]any) { p["model"].(map[string]any)["mode"] = "replay" }, false},
		{"strict replay", func(p map[string]any) {
			p["model"] = map[string]any{"mode": "replay", "tape_file": "original.json", "timing": "zero", "replay_policy": "strict"}
		}, true},
		{"default strict recorded timing", func(p map[string]any) {
			p["model"] = map[string]any{"mode": "replay", "tape_file": "original.json", "timing": "recorded"}
		}, true},
		{"explicit workload policy", func(p map[string]any) {
			p["model"] = map[string]any{"mode": "replay", "tape_file": "original.json", "timing": "zero", "replay_policy": "workload"}
		}, true},
		{"unknown replay policy", func(p map[string]any) {
			p["model"] = map[string]any{"mode": "replay", "tape_file": "original.json", "timing": "zero", "replay_policy": "fallback"}
		}, false},
		{"empty", func(p map[string]any) { p["custom_prompt"].(map[string]any)["instruction"] = "\t " }, false},
		{"oversized", func(p map[string]any) {
			p["custom_prompt"].(map[string]any)["instruction"] = strings.Repeat("中", 2731)
		}, false},
		{"NUL", func(p map[string]any) { p["custom_prompt"].(map[string]any)["instruction"] = "x\x00y" }, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			var profile map[string]any
			if err := json.Unmarshal([]byte(cloudProfile), &profile); err != nil {
				t.Fatal(err)
			}
			profile["workload"] = "custom-prompt-v1"
			profile["custom_prompt"] = map[string]any{"instruction": prompt, "sha256": hex.EncodeToString(digest[:]), "evaluation": "observation-only"}
			test.change(profile)
			data, err := json.Marshal(profile)
			if err != nil {
				t.Fatal(err)
			}
			cfg, err := DecodeCloud(strings.NewReader(string(data)))
			if (err == nil) != test.valid {
				t.Fatalf("valid=%v err=%v", test.valid, err)
			}
			if test.valid && (cfg.CustomPrompt.Instruction != prompt || cfg.CustomPrompt.SHA256 != hex.EncodeToString(digest[:])) {
				t.Fatal("instruction bytes or identity changed")
			}
		})
	}
}

func TestJiuwenCustomPromptReplayPoliciesAreExplicitAndScoped(t *testing.T) {
	const instruction = "测试文件系统"
	digest := sha256.Sum256([]byte(instruction))
	for _, policy := range []string{"", "strict", "workload"} {
		var profile map[string]any
		if err := json.Unmarshal([]byte(jiuwenCloudProfile), &profile); err != nil {
			t.Fatal(err)
		}
		profile["workload"] = "custom-prompt-v1"
		profile["custom_prompt"] = map[string]any{"instruction": instruction, "sha256": hex.EncodeToString(digest[:]), "evaluation": "observation-only"}
		profile["model"] = map[string]any{"mode": "replay", "replay_policy": policy, "tape_file": "source.json", "timing": "zero"}
		data, _ := json.Marshal(profile)
		cfg, err := DecodeCloud(strings.NewReader(string(data)))
		if err != nil {
			t.Fatal(err)
		}
		want := policy
		if want == "" {
			want = "strict"
		}
		if cfg.Model.ReplayPolicy != want {
			t.Fatal("policy changed or implicit workload replay enabled")
		}
	}
}
