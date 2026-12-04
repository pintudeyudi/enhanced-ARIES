package performance

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestArchiveProfilingUploadsRawCommandProfiles(t *testing.T) {
	store := t.TempDir()
	handler, err := NewArchiveHandler(store, "", "secret", 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(handler)
	defer server.Close()
	root := t.TempDir()
	profile := filepath.Join(root, "attempt-1", "command-profile", "perf.data")
	if err := os.MkdirAll(filepath.Dir(profile), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(profile, []byte("raw perf\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "run-result.json"), []byte("outside"), 0o600); err != nil {
		t.Fatal(err)
	}
	receipt, err := ArchiveProfiling(context.Background(), root, "run/one", ArchiveOptions{Endpoint: server.URL + "/v1/archives", PublicURL: server.URL, Token: "secret", Required: true})
	if err != nil {
		t.Fatal(err)
	}
	if receipt == nil || receipt.Status != "uploaded" || receipt.Files != 1 || receipt.URL == "" {
		t.Fatalf("unexpected receipt: %+v", receipt)
	}
	response, err := http.Get(receipt.URL)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		t.Fatalf("download status: %s", response.Status)
	}
	archive, err := gzip.NewReader(response.Body)
	if err != nil {
		t.Fatal(err)
	}
	defer archive.Close()
	seen := map[string]string{}
	reader := tar.NewReader(archive)
	for {
		header, err := reader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		data, err := io.ReadAll(reader)
		if err != nil {
			t.Fatal(err)
		}
		seen[header.Name] = string(data)
	}
	if seen["attempt-1/command-profile/perf.data"] != "raw perf\n" {
		t.Fatalf("raw profile missing: %#v", seen)
	}
	if !strings.Contains(seen["archive-manifest.json"], "perf.data") || seen["run-result.json"] != "" {
		t.Fatalf("unexpected archive contents: %#v", seen)
	}
	if err := WriteArchiveReceipt(root, receipt); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(root, "profiling-archive.json")); err != nil {
		t.Fatal(err)
	}
}

func TestArchiveHandlerRequiresUploadToken(t *testing.T) {
	handler, err := NewArchiveHandler(t.TempDir(), "", "secret", 1024)
	if err != nil {
		t.Fatal(err)
	}
	request := httptest.NewRequest(http.MethodPost, "/v1/archives", strings.NewReader("archive"))
	recorder := httptest.NewRecorder()
	handler.ServeHTTP(recorder, request)
	if recorder.Code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want %d", recorder.Code, http.StatusUnauthorized)
	}
}

func TestArchiveProfilingOptionalFailureIsRecorded(t *testing.T) {
	root := t.TempDir()
	profile := filepath.Join(root, "attempt", "command-profile", "perf.data")
	if err := os.MkdirAll(filepath.Dir(profile), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(profile, []byte("raw"), 0o600); err != nil {
		t.Fatal(err)
	}
	receipt, err := ArchiveProfiling(context.Background(), root, "run", ArchiveOptions{Endpoint: "http://127.0.0.1:1/v1/archives"})
	if err != nil {
		t.Fatal(err)
	}
	if receipt == nil || receipt.Status != "failed" || receipt.Error == "" {
		t.Fatalf("unexpected optional failure: %+v", receipt)
	}
}
