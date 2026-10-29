// CCE deployment validation only: no model call and no cloud Sandbox allocation.
package main

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
	"github.com/hyscale-lab/aries/pkg/deployment"
	kube "github.com/hyscale-lab/aries/pkg/deployment/kubernetes"
)

type evidence struct {
	Agent                 string `json:"agent"`
	Pod                   string `json:"pod"`
	UID                   string `json:"uid"`
	WorkerUID             string `json:"worker_uid,omitempty"`
	Version               string `json:"version"`
	GateReleased          bool   `json:"gate_released"`
	PrivateArchive        bool   `json:"private_archive"`
	ControllerToPod       bool   `json:"controller_to_pod"`
	PodToController       bool   `json:"pod_to_controller"`
	PublicEgress          bool   `json:"public_egress"`
	NoServiceAccountToken bool   `json:"no_service_account_token"`
	AbsenceConfirmed      bool   `json:"absence_confirmed"`
}

func probe(ctx context.Context, runID, agent, callback string) (out evidence, returnErr error) {
	out.Agent = agent
	options := kube.Options{Namespace: "aries-cce", ImagePullSecret: "aries-native-registry", HostNetwork: true, NodeSelector: map[string]string{"kubernetes.io/hostname": "192.168.0.119"}, ReadyTimeout: 3 * time.Minute}
	image := "swr.cn-southwest-2.myhuaweicloud.com/benchmark-zhoutao/aries-jiuwenswarm:0.2.3-e2c9d519-image7-process1@sha256:ba27c904098a8e41c3efe297e773d16b208c2e77edf38e206b70eb0ee335ce21"
	command := []string{"python3", "-c", `from http.server import BaseHTTPRequestHandler,HTTPServer
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  self.send_response(200);self.end_headers();self.wfile.write(b'aries-native-pod')
HTTPServer(('0.0.0.0',18080),Handler).serve_forever()`}
	stage := "/tmp/aries-cce-probe"
	if agent == "openclaw" {
		image = "ghcr.io/openclaw/openclaw:2026.7.1@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c"
		options.StagingDirs = []string{"/run/aries", "/opt/aries"}
		options.StagingOwner = "1000:1000"
		stage = "/run/aries/cce-probe"
		command = []string{"node", "-e", `require('http').createServer((q,s)=>s.end('aries-native-pod')).listen(18080,'0.0.0.0')`}
	}
	manager, err := kube.New(options)
	if err != nil {
		return out, err
	}
	defer manager.Close()
	environment := manager.NewRunEnvironment(runID + "-" + agent)
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), time.Minute)
		defer cancel()
		returnErr = errors.Join(returnErr, environment.Stop(cleanup))
	}()
	placement, err := environment.Start(ctx)
	if err != nil {
		return out, err
	}
	name := "aries-cce-smoke-" + agent + "-" + fmt.Sprint(time.Now().Unix())
	request := deployment.Request{Name: name, Image: image, Entrypoint: command, Placement: placement, ServicePort: 18080, NoNewPrivileges: true,
		Labels: map[string]string{"aries.managed": "true", "aries.run": runID, "aries.task": agent, "aries.component": "harness", "aries.kind": "cce-smoke"}}
	id, err := manager.Create(ctx, request)
	out.Pod = id
	if id != "" {
		defer func() {
			cleanup, cancel := context.WithTimeout(context.Background(), time.Minute)
			defer cancel()
			stopErr := manager.Stop(cleanup, id)
			out.AbsenceConfirmed = stopErr == nil
			returnErr = errors.Join(returnErr, stopErr)
		}()
	}
	if err != nil {
		return out, err
	}
	if err := manager.Validate(ctx, id, request, [][]byte{[]byte("cce-probe-secret-never-in-metadata")}); err != nil {
		return out, err
	}
	var buffer bytes.Buffer
	archive := tar.NewWriter(&buffer)
	payload := []byte("private-cce-archive")
	if err := archive.WriteHeader(&tar.Header{Name: strings.TrimPrefix(stage, "/"), Mode: 0600, Size: int64(len(payload)), Typeflag: tar.TypeReg}); err != nil {
		return out, err
	}
	if _, err := archive.Write(payload); err != nil {
		return out, err
	}
	if err := archive.Close(); err != nil {
		return out, err
	}
	if err := manager.UploadArchive(ctx, id, "/", &buffer); err != nil {
		return out, err
	}
	run := func(cmd core.Command) (core.CommandResult, error) {
		r, e := manager.Exec(ctx, id, cmd)
		if e != nil {
			return r, e
		}
		if r.ExitCode != 0 {
			return r, fmt.Errorf("probe command failed %s: exit %d: %s", cmd.Path, r.ExitCode, r.Stderr)
		}
		return r, nil
	}
	result, err := run(core.Command{Path: "cat", Args: []string{stage}})
	if err != nil {
		return out, err
	}
	out.PrivateArchive = result.Stdout == string(payload)
	result, err = run(core.Command{Path: "id", Args: []string{"-u"}})
	if err != nil {
		return out, err
	}
	out.UID = strings.TrimSpace(result.Stdout)
	if agent == "openclaw" {
		result, err = run(core.Command{Path: "openclaw", Args: []string{"--version"}, Timeout: 30 * time.Second})
	} else {
		result, err = run(core.Command{Path: "/bin/sh", Args: []string{"-c", "command -v setpriv && /opt/jiuwenswarm/.venv/bin/python --version"}})
	}
	if err != nil {
		return out, err
	}
	out.Version = strings.TrimSpace(result.Stdout)
	if agent == "jiuwenswarm" {
		result, err = run(core.Command{Path: "id", Args: []string{"-u"}, User: "60000:60000"})
		if err != nil {
			return out, err
		}
		out.WorkerUID = strings.TrimSpace(result.Stdout)
		if out.WorkerUID != "60000" {
			return out, errors.New("Jiuwen worker UID was not lowered")
		}
	}

	result, err = run(core.Command{Path: "/bin/sh", Args: []string{"-c", "test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token && echo absent"}})
	if err != nil {
		return out, err
	}
	out.NoServiceAccountToken = strings.TrimSpace(result.Stdout) == "absent"
	if err := manager.Start(ctx, id); err != nil {
		return out, err
	}
	out.GateReleased = true
	address, err := manager.Address(ctx, id, 18080)
	if err != nil {
		return out, err
	}
	client := &http.Client{Timeout: 3 * time.Second}
	for deadline := time.Now().Add(20 * time.Second); time.Now().Before(deadline); {
		response, e := client.Get("http://" + address)
		if e == nil {
			data, _ := io.ReadAll(io.LimitReader(response.Body, 256))
			response.Body.Close()
			out.ControllerToPod = response.StatusCode == 200 && string(data) == "aries-native-pod"
			if out.ControllerToPod {
				break
			}
		}
		select {
		case <-ctx.Done():
			return out, ctx.Err()
		case <-time.After(time.Second):
		}
	}
	if agent == "openclaw" {
		result, err = run(core.Command{Path: "node", Args: []string{"-e", `require('http').get(process.argv[1],r=>r.pipe(process.stdout)).on('error',()=>process.exit(1))`, callback}, Timeout: 10 * time.Second})
	} else {
		result, err = run(core.Command{Path: "python3", Args: []string{"-c", `import sys,urllib.request;print(urllib.request.urlopen(sys.argv[1],timeout=5).read().decode())`, callback}, Timeout: 10 * time.Second})
	}
	if err != nil {
		return out, err
	}
	out.PodToController = strings.TrimSpace(result.Stdout) == "aries-controller-bridge-probe"
	if agent == "openclaw" {
		result, err = run(core.Command{Path: "node", Args: []string{"-e", `require('https').get('https://acme-v02.api.letsencrypt.org/directory',r=>{console.log(r.statusCode);r.resume()}).on('error',()=>process.exit(1))`}, Timeout: 15 * time.Second})
	} else {
		result, err = run(core.Command{Path: "python3", Args: []string{"-c", `import urllib.request;print(urllib.request.urlopen('https://acme-v02.api.letsencrypt.org/directory',timeout=10).status)`}, Timeout: 15 * time.Second})
	}
	if err != nil {
		return out, err
	}
	out.PublicEgress = strings.TrimSpace(result.Stdout) == "200"
	if !out.PrivateArchive || !out.ControllerToPod || !out.PodToController || !out.NoServiceAccountToken || !out.PublicEgress {
		return out, errors.New("native Pod connectivity or private staging probe failed")
	}
	return out, nil
}

func main() {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	ip := os.Getenv("ARIES_ECS_PRIVATE_IP")
	listener, err := net.Listen("tcp", net.JoinHostPort(ip, "0"))
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, "aries-controller-bridge-probe") }), ReadHeaderTimeout: 5 * time.Second}
	go server.Serve(listener)
	defer server.Close()
	callback := "http://" + listener.Addr().String()
	runID := "cce-smoke-" + fmt.Sprint(time.Now().Unix())
	all := []evidence{}
	for _, agent := range []string{"openclaw", "jiuwenswarm"} {
		out, err := probe(ctx, runID, agent, callback)
		all = append(all, out)
		if err != nil {
			_ = json.NewEncoder(os.Stdout).Encode(map[string]any{"passed": false, "probes": all, "error": err.Error()})
			os.Exit(1)
		}
	}
	_ = json.NewEncoder(os.Stdout).Encode(map[string]any{"passed": true, "cloud_sandbox_creations": 0, "model_calls": 0, "probes": all})
}
