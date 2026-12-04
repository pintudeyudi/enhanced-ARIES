package config

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCloudMaxTokensPreservesExplicitZeroAndNativeDefault(t *testing.T) {
	for _, agent := range []struct{ name, profile string }{{"jiuwen", jiuwenCloudProfile}, {"openclaw", cloudProfile}} {
		for _, value := range []string{"omitted", "null", "0", "1024", "-1"} {
			t.Run(agent.name+"/"+value, func(t *testing.T) {
				input := agent.profile
				if value != "omitted" {
					input = strings.Replace(input, `"mode":"record"`, `"mode":"record","max_tokens":`+value, 1)
				}
				cfg, err := DecodeCloud(strings.NewReader(input))
				if value == "-1" || agent.name == "openclaw" && value == "1024" {
					if err == nil {
						t.Fatal("unsupported token setting accepted")
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
				encoded, err := json.Marshal(cfg.Model)
				if err != nil {
					t.Fatal(err)
				}
				if value == "omitted" || value == "null" {
					if cfg.Model.MaxTokens != nil || strings.Contains(string(encoded), `"max_tokens"`) {
						t.Fatal("omission introduced a model limit")
					}
				} else if cfg.Model.MaxTokens == nil || !strings.Contains(string(encoded), `"max_tokens":`+value) {
					t.Fatal("explicit token selection was lost from profile evidence")
				}
			})
		}
	}
}
