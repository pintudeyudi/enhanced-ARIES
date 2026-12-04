package config

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestCloudProxyListenerSlotsPreserveDefaultAndLoopback(t *testing.T) {
	defaultConfig, err := DecodeCloud(strings.NewReader(cloudProfile))
	if err != nil || defaultConfig.Model.ProxyListen != "127.0.0.1:8082" {
		t.Fatalf("default listener changed: %q, %v", defaultConfig.Model.ProxyListen, err)
	}
	for _, test := range []struct {
		listen string
		valid  bool
	}{
		{"127.0.0.1:1", true}, {"127.0.0.1:8082", true}, {"127.0.0.1:8083", true}, {"127.0.0.1:65535", true},
		{"127.0.0.1:0", false}, {"127.0.0.1:65536", false}, {"127.0.0.1:-1", false},
		{"127.0.0.1:+8083", false}, {"127.0.0.1:08083", false}, {"127.0.0.1:http", false},
		{"127.0.0.1:", false}, {"127.0.0.1", false}, {"127.0.0.1:8083:1", false},
		{"0.0.0.0:8083", false}, {":8083", false}, {"10.0.0.2:8083", false},
		{"localhost:8083", false}, {"[::1]:8083", false}, {"[::ffff:127.0.0.1]:8083", false},
	} {
		t.Run(test.listen, func(t *testing.T) {
			encoded, err := json.Marshal(test.listen)
			if err != nil {
				t.Fatal(err)
			}
			input := strings.Replace(cloudProfile, `"mode":"record"`, `"mode":"record","proxy_listen":`+string(encoded), 1)
			cfg, err := DecodeCloud(strings.NewReader(input))
			if (err == nil) != test.valid {
				t.Fatalf("listener %q: valid=%v, error=%v", test.listen, test.valid, err)
			}
			if test.valid && cfg.Model.ProxyListen != test.listen {
				t.Fatalf("explicit listener rewritten: %q", cfg.Model.ProxyListen)
			}
		})
	}
}

func TestCloudProxyPublicSlotPrefixes(t *testing.T) {
	for _, test := range []struct {
		endpoint string
		valid    bool
	}{
		{"https://proxy.example.test", true}, {"https://proxy.example.test/", true},
		{"https://proxy.example.test/model-slots/1", true}, {"https://proxy.example.test/model-slots/2/", true},
		{"https://proxy.example.test:8443/model-slots/4", true},
		{"https://proxy.example.test/model-slots//1", false}, {"https://proxy.example.test//model-slots/1", false},
		{"https://proxy.example.test/model-slots/./1", false}, {"https://proxy.example.test/model-slots/../1", false},
		{"https://proxy.example.test/model-slots/1//", false}, {"https://proxy.example.test/model-slots/1?", false},
		{"https://proxy.example.test/model-slots/1?other=2", false}, {"https://proxy.example.test/model-slots/1#", false},
		{"https://proxy.example.test/model-slots/1#other", false}, {"https://proxy.example.test/model-slots%2f1", false},
		{"https://proxy.example.test/model-slots/%2e%2e/1", false}, {"https://proxy.example.test/model-slots/one%20two", false},
		{"https://proxy.example.test/model-slots\\1", false}, {"https://user:password@proxy.example.test/model-slots/1", false},
		{"http://proxy.example.test/model-slots/1", false}, {"https://localhost/model-slots/1", false},
		{"https://127.0.0.1/model-slots/1", false}, {"https://[::1]/model-slots/1", false},
	} {
		t.Run(test.endpoint, func(t *testing.T) {
			cfg, err := DecodeCloud(strings.NewReader(cloudProfile))
			if err != nil {
				t.Fatal(err)
			}
			cfg.Model.ProxyPublicURL = test.endpoint
			err = cfg.ResolveEnvironment(cloudLookup)
			if (err == nil) != test.valid {
				t.Fatalf("public URL %q: valid=%v, error=%v", test.endpoint, test.valid, err)
			}
			if test.valid && cfg.Model.ProxyPublicURL != test.endpoint {
				t.Fatalf("explicit public prefix rewritten: %q", cfg.Model.ProxyPublicURL)
			}
		})
	}
}
