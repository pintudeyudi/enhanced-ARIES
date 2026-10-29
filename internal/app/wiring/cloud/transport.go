package cloud

import (
	"context"
	"fmt"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/deployment"
	dockerdeployment "github.com/hyscale-lab/aries/pkg/deployment/docker"
	kubernetesdeployment "github.com/hyscale-lab/aries/pkg/deployment/kubernetes"
	"github.com/hyscale-lab/aries/pkg/monitor"
)

func (p *preparedRun) kubernetesOptions() kubernetesdeployment.Options {
	k := p.config.Harness.Kubernetes
	return kubernetesdeployment.Options{Namespace: k.Namespace, NodeSelector: k.NodeSelector, HostNetwork: k.HostNetwork,
		ImagePullSecret: k.ImagePullSecret, KubectlPath: k.KubectlPath, Logger: p.logger}
}

// The run attachment and occurrence transports use the same explicit backend.
// Kubernetes borrows its namespace; only this run's policy and Pods are owned.
func (p *preparedRun) newRunTransport() (deployment.Deployment, deployment.RunEnvironment, error) {
	if p.config.Harness.EffectiveBackend() == "kubernetes" {
		transport, err := kubernetesdeployment.New(p.kubernetesOptions())
		if err != nil {
			return nil, nil, err
		}
		return transport, transport.NewRunEnvironment(p.runID), nil
	}
	transport, err := dockerdeployment.New(dockerdeployment.Options{Socket: p.config.Harness.DockerSocket, Logger: p.logger})
	if err != nil {
		return nil, nil, err
	}
	return transport, transport.NewRunEnvironment(p.runID), nil
}

func (p *preparedRun) newHarnessTransport() (deployment.Deployment, error) {
	if p.config.Harness.EffectiveBackend() == "kubernetes" {
		options := p.kubernetesOptions()
		if p.config.AgentType == "openclaw" {
			// Published OpenClaw runs as UID 1000 and stages private files here.
			options.StagingDirs = []string{"/run/aries", "/opt/aries"}
			options.StagingOwner = "1000:1000"
		}
		return kubernetesdeployment.New(options)
	}
	return dockerdeployment.New(dockerdeployment.Options{Socket: p.config.Harness.DockerSocket, Logger: p.logger})
}

func (p *preparedRun) newHarnessResources(occurrenceID string) (monitor.ResourceSource, error) {
	if p.config.Harness.EffectiveBackend() == "kubernetes" {
		k := p.config.Harness.Kubernetes
		if k.PrometheusURL == "" {
			return absentKubernetesResources{}, nil
		}
		return kubernetesdeployment.NewResourceSource(kubernetesdeployment.ResourceOptions{
			RunID: p.runID, TaskIDs: []string{occurrenceID}, Namespace: k.Namespace,
			KubectlPath: k.KubectlPath, PrometheusURL: k.PrometheusURL})
	}
	return dockerdeployment.NewResourceSource(dockerdeployment.ResourceOptions{
		RunID: p.runID, TaskIDs: []string{occurrenceID}, DockerSocket: p.config.Harness.DockerSocket})
}

type absentKubernetesResources struct{}

func (absentKubernetesResources) Sample(context.Context) ([]core.ResourceReading, error) {
	return nil, fmt.Errorf("%w: harness.kubernetes.prometheus_url is not set", monitor.ErrUnsupported)
}
func (absentKubernetesResources) Close() error { return nil }
