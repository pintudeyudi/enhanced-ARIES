package jiuwenswarm

import (
	"context"
	"slices"
	"testing"
)

func TestExternalProfilingRequestsOnlySelectedCapabilities(t *testing.T) {
	off := false
	for _, tc := range []struct {
		name  string
		tools []CommandProfileTool
		want  []string
	}{
		{"legacy", nil, []string{"PERFMON", "SYS_PTRACE"}},
		{"empty", []CommandProfileTool{}, nil},
		{"disabled", []CommandProfileTool{{Name: "perf", Enabled: &off}, {Name: "strace", Enabled: &off}}, nil},
		{"default-record", []CommandProfileTool{{Name: "perf"}}, []string{"PERFMON", "SYS_PTRACE"}},
		{"record", []CommandProfileTool{{Name: "perf", Mode: "record"}}, []string{"PERFMON", "SYS_PTRACE"}},
		{"stat", []CommandProfileTool{{Name: "perf", Mode: "stat", Scope: "guest"}}, []string{"PERFMON", "SYS_PTRACE"}},
		{"strace", []CommandProfileTool{{Name: "strace", Mode: "attach", Scope: "runtime"}}, []string{"SYS_PTRACE"}},
		{"strace-default", []CommandProfileTool{{Name: "strace"}}, []string{"SYS_PTRACE"}},
		{"unsupported-strace-guest", []CommandProfileTool{{Name: "strace", Scope: "guest"}}, nil},
		{"unsupported-perf-mode", []CommandProfileTool{{Name: "perf", Mode: "invalid"}}, nil},
		{"combined", []CommandProfileTool{{Name: "strace"}, {Name: "perf", Mode: "stat"}}, []string{"PERFMON", "SYS_PTRACE"}},
		{"numastat-runtime", []CommandProfileTool{{Name: "numastat", Scope: "runtime"}}, []string{"SYS_PTRACE"}},
		{"numastat-periodic", []CommandProfileTool{{Name: "numastat", Scope: "runtime", Mode: "periodic"}}, []string{"SYS_PTRACE"}},
		{"pidstat-runtime", []CommandProfileTool{{Name: "pidstat", Scope: "runtime"}}, []string{"SYS_PTRACE"}},
		{"pidstat-all", []CommandProfileTool{{Name: "pidstat"}}, []string{"SYS_PTRACE"}},
		{"system-tools", []CommandProfileTool{{Name: "vmstat"}, {Name: "iostat"}, {Name: "mpstat"}, {Name: "sar"}, {Name: "numastat"}}, nil},
	} {
		for _, enabled := range []bool{false, true} {
			for _, external := range []bool{false, true} {
				t.Run(tc.name+map[bool]string{false: "/off", true: "/on"}[enabled]+map[bool]string{false: "/guest-only", true: "/external"}[external], func(t *testing.T) {
					options := CommandProfilingOptions{Enabled: enabled, ExternalHarness: external, Tools: tc.tools}
					want := tc.want
					if !enabled || !external {
						want = nil
					}
					if got := options.externalCapabilities(); !slices.Equal(got, want) {
						t.Fatalf("capabilities = %v, want %v", got, want)
					}
					d := &externalTestDeployment{stageFails: true}
					e, _, request := externalFixture(t, d, &testNative{})
					e.options.CommandProfiling = options
					if e.Start(context.Background(), request) == nil {
						t.Fatal("fixture must stop after staging")
					}
					if !slices.Equal(d.request.AddCapabilities, want) || !d.request.NoNewPrivileges || !d.request.Init || len(d.request.Env) != 0 {
						t.Fatalf("external request changed isolation or selected capabilities: %+v", d.request)
					}
				})
			}
		}
	}
}
