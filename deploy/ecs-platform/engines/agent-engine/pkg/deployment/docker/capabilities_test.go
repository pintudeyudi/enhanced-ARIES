package docker

import (
	"context"
	"slices"
	"testing"
)

func TestAddedCapabilitiesMatchRequest(t *testing.T) {
	for _, tc := range []struct {
		name              string
		requested, actual []string
		valid             bool
	}{
		{"default", nil, nil, true},
		{"normalized", []string{"PERFMON", "SYS_PTRACE"}, []string{"CAP_SYS_PTRACE", "CAP_PERFMON"}, true},
		{"duplicate-and-case", []string{"cap_perfmon", "PERFMON"}, []string{"CAP_PERFMON"}, true},
		{"missing", []string{"PERFMON", "SYS_PTRACE"}, []string{"CAP_PERFMON"}, false},
		{"unexpected", []string{"PERFMON"}, []string{"CAP_PERFMON", "CAP_SYS_ADMIN"}, false},
		{"off-added", nil, []string{"CAP_SYS_PTRACE"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake := newFakeDocker()
			manager := &Manager{client: fake}
			request := deploymentRequest()
			request.NoNewPrivileges, request.Init = true, true
			request.AddCapabilities = tc.requested
			id, err := manager.Create(context.Background(), request)
			if err != nil {
				t.Fatal(err)
			}
			host := fake.created.HostConfig
			if !slices.Equal(host.CapAdd, tc.requested) || host.Privileged || host.PidMode != "" || !noNewPrivilegesEnabled(host.SecurityOpt) {
				t.Fatalf("runtime authority differs from request: %+v", host)
			}
			fake.container.HostConfig.CapAdd = tc.actual
			if err := manager.Validate(context.Background(), id, request, nil); (err == nil) != tc.valid {
				t.Fatalf("Validate = %v, valid = %v", err, tc.valid)
			}
		})
	}
}
