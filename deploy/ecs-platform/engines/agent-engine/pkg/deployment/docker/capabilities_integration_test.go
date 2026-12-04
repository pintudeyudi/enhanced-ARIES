//go:build integration && linux

package docker

import (
	"context"
	"fmt"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/containerd/errdefs"
	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/deployment"
	"github.com/moby/moby/client"
)

func TestDockerAddedCapabilitiesPreserveRuntimeIsolation(t *testing.T) {
	image := os.Getenv("ARIES_DOCKER_CAPABILITIES_TEST_IMAGE")
	if image == "" {
		t.Skip("requires an explicit local Linux image and owned Docker test resources")
	}
	manager, err := New(Options{})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = manager.Close() })
	for _, enabled := range []bool{false, true} {
		t.Run(fmt.Sprintf("enabled=%t", enabled), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
			defer cancel()
			request := deployment.Request{
				Name:  fmt.Sprintf("aries-capabilities-%d", time.Now().UnixNano()),
				Image: image, Entrypoint: []string{"/bin/sleep"}, Args: []string{"infinity"},
				Init: true, NoNewPrivileges: true, Placement: core.RuntimePlacement{AttachmentID: "none"},
				Labels: map[string]string{"aries.managed": "true", "aries.kind": "capabilities-test"},
			}
			if enabled {
				request.AddCapabilities = []string{"PERFMON", "SYS_PTRACE"}
			}
			id, err := manager.Create(ctx, request)
			if id != "" {
				t.Cleanup(func() {
					cleanup, done := context.WithTimeout(context.Background(), time.Minute)
					defer done()
					if err := manager.Stop(cleanup, id); err != nil {
						t.Errorf("cleanup: %v", err)
					}
					if _, err := manager.client.ContainerInspect(cleanup, id, client.ContainerInspectOptions{}); !errdefs.IsNotFound(err) {
						t.Errorf("owned container absence unconfirmed: %v", err)
					} else {
						t.Logf("container=%s absence_confirmed=true", id)
					}
				})
			}
			if err != nil {
				t.Fatal(err)
			}
			if err := manager.Start(ctx, id); err != nil {
				t.Fatal(err)
			}
			if err := manager.Validate(ctx, id, request, nil); err != nil {
				t.Fatal(err)
			}
			inspection, err := manager.client.ContainerInspect(ctx, id, client.ContainerInspectOptions{})
			if err != nil {
				t.Fatal(err)
			}
			host := inspection.Container.HostConfig
			if host.Privileged || host.PidMode != "" || !slices.Equal(host.SecurityOpt, []string{"no-new-privileges=true"}) {
				t.Fatal("added capabilities changed the runtime isolation")
			}
			t.Logf("container=%s CapAdd=%v SecurityOpt=%v privileged=%v pidmode=%q", id, host.CapAdd, host.SecurityOpt, host.Privileged, host.PidMode)
			for _, user := range []string{"0:0", "60000:60000"} {
				result, err := manager.Exec(ctx, id, core.Command{Path: "/bin/cat", Args: []string{"/proc/self/status"}, User: user})
				if err != nil || result.ExitCode != 0 {
					t.Fatalf("status user=%s: %v %s", user, err, result.Stderr)
				}
				values := make(map[string]string)
				for _, line := range strings.Split(result.Stdout, "\n") {
					key, value, ok := strings.Cut(line, ":")
					if ok {
						values[key] = strings.TrimSpace(value)
					}
				}
				if values["NoNewPrivs"] != "1" || values["Seccomp"] != "2" {
					t.Fatal("runtime process isolation changed")
				}
				effective, err := strconv.ParseUint(values["CapEff"], 16, 64)
				if err != nil {
					t.Fatal(err)
				}
				const profilingCaps = uint64(1<<19 | 1<<38)
				if user == "60000:60000" {
					for _, key := range []string{"CapInh", "CapPrm", "CapEff", "CapAmb"} {
						if values[key] != "0000000000000000" {
							t.Fatalf("runtime UID gained %s=%s", key, values[key])
						}
					}
				} else if (effective&profilingCaps == profilingCaps) != enabled || effective&(1<<21) != 0 {
					t.Fatalf("unexpected root capabilities: %s", values["CapEff"])
				}
				t.Logf("user=%s CapEff=%s NoNewPrivs=%s Seccomp=%s", user, values["CapEff"], values["NoNewPrivs"], values["Seccomp"])
			}
		})
	}
}
