package config

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

func TestCloudConcurrentNetworkSubnetAndLoopbackPorts(t *testing.T) {
	for _, slot := range []int{1, 2, 3, 8, 99, 100} {
		t.Run(fmt.Sprint(slot), func(t *testing.T) {
			var profile map[string]any
			if err := json.Unmarshal([]byte(jiuwenCloudProfile), &profile); err != nil {
				t.Fatal(err)
			}
			profile["placement"] = "external"
			h := profile["harness"].(map[string]any)
			h["jiuwen_image"] = jiuwenExternalImage
			offset := (slot - 1) * 16
			subnet := fmt.Sprintf("10.253.%d.%d/28", offset/256, offset%256)
			h["docker_network_subnet"] = subnet
			port := 8082 + slot
			if slot >= 3 {
				port = 21100 + slot
			}
			profile["model"].(map[string]any)["proxy_listen"] = fmt.Sprintf("127.0.0.1:%d", port)
			data, _ := json.Marshal(profile)
			cfg, err := DecodeCloud(strings.NewReader(string(data)))
			if err != nil || cfg.Harness.DockerNetworkSubnet != subnet {
				t.Fatalf("%+v %v", cfg.Harness, err)
			}
		})
	}
}

func TestCloudNetworkSubnetRequiresExternalCanonicalPrivateRange(t *testing.T) {
	for _, test := range []struct{ placement, subnet string }{
		{"embedded", "10.253.0.0/28"}, {"external", "10.253.0.1/28"},
		{"external", "10.253.0.0/16"}, {"external", "127.0.0.0/28"}, {"external", "8.8.8.0/28"},
	} {
		cfg := CloudConfig{AgentType: "jiuwenswarm", Placement: test.placement,
			Harness: CloudHarnessConfig{DockerNetworkSubnet: test.subnet}}
		if err := cfg.ValidateAgent(); err == nil || !strings.Contains(err.Error(), "docker_network_subnet") {
			t.Fatalf("%+v: %v", test, err)
		}
	}
}
