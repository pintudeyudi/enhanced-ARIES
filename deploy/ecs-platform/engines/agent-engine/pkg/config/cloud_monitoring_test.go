package config

import (
	"encoding/json"
	"testing"
	"time"
)

func TestCloudMonitoringIsIndependentAndOptIn(t *testing.T) {
	for _, tc := range []struct {
		input          string
		enabled, guest bool
		interval       time.Duration
	}{
		{`{}`, true, false, 0},
		{`{"monitoring":{"enabled":false}}`, false, false, 0},
		{`{"monitoring":{"enabled":true}}`, true, true, 100 * time.Millisecond},
		{`{"monitoring":{"enabled":true,"interval_ms":1000}}`, true, true, time.Second},
	} {
		var cfg CloudConfig
		if err := json.Unmarshal([]byte(tc.input), &cfg); err != nil {
			t.Fatal(err)
		}
		if cfg.ValidateMonitoring() != nil || cfg.ResourcesEnabled(true) != tc.enabled || cfg.ResourcesEnabled(false) {
			t.Fatalf("wrong observation gate: %s", tc.input)
		}
		if tc.guest && cfg.Monitoring.GuestInterval() != tc.interval {
			t.Fatal("incorrect interval")
		}
	}
	for _, interval := range []int{-1, 60001} {
		cfg := CloudConfig{Monitoring: &CloudMonitoringConfig{Enabled: true, IntervalMS: interval}}
		if cfg.ValidateMonitoring() == nil {
			t.Fatal("invalid interval accepted")
		}
	}
}
