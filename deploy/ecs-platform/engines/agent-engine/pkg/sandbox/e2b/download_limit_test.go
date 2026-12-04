package e2b

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestDownloadBeyondLegacyFileAndResponseLimits(t *testing.T) {
	// The first size matches the rejected native trace file. The second also
	// exceeds the old 96 MiB response limit after base64 encoding.
	for _, size := range []int64{69299292, 75 << 20} {
		t.Run(fmt.Sprint(size), func(t *testing.T) {
			fixture, err := os.CreateTemp(t.TempDir(), "trace-")
			if err != nil {
				t.Fatal(err)
			}
			defer fixture.Close()
			want := sha256.New()
			chunk := bytes.Repeat([]byte{0, 255, 17, 42}, (1<<20)/4)
			for remaining := size; remaining > 0; {
				n := min(remaining, int64(len(chunk)))
				if _, err := io.MultiWriter(fixture, want).Write(chunk[:n]); err != nil {
					t.Fatal(err)
				}
				remaining -= n
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
					return
				}
				if r.URL.Path == "/v1/create" {
					_ = json.NewEncoder(w).Encode(createResponse(body))
					return
				}
				if r.URL.Path == "/v1/ready" {
					_ = json.NewEncoder(w).Encode(map[string]any{"ready": true, "probe": "command_nonce_v1"})
					return
				}
				if r.URL.Path == "/v1/kill" {
					_ = json.NewEncoder(w).Encode(map[string]any{"absence_confirmed": true})
					return
				}
				if r.URL.Path != "/v1/download" {
					t.Error("unexpected request")
					w.WriteHeader(500)
					return
				}
				if body["max_bytes"] != float64(512<<20) {
					t.Error("default download limit changed")
				}
				_, _ = io.WriteString(w, `{"data_base64":"`)
				encoder := base64.NewEncoder(base64.StdEncoding, w)
				_, err := io.Copy(encoder, io.NewSectionReader(fixture, 0, size))
				if err != nil {
					t.Error(err)
				}
				if err := encoder.Close(); err != nil {
					t.Error(err)
				}
				_, _ = fmt.Fprintf(w, `","bytes":%d}`, size)
			}))
			defer server.Close()
			m, err := New(Options{Endpoint: server.URL, Token: strings.Repeat("t", 32), Template: "pinned", OutputDir: t.TempDir()})
			if err != nil {
				t.Fatal(err)
			}
			defer m.FinishObservation()
			live, err := m.Start(context.Background(), request())
			if err != nil {
				t.Fatal(err)
			}
			destination := filepath.Join(m.options.OutputDir, "private", "trace.jsonl")
			if err := live.Download(context.Background(), "/trace.jsonl", destination); err != nil {
				t.Fatal(err)
			}
			actual, err := os.Open(destination)
			if err != nil {
				t.Fatal(err)
			}
			defer actual.Close()
			got := sha256.New()
			n, err := io.Copy(got, actual)
			if err != nil || n != size || !bytes.Equal(got.Sum(nil), want.Sum(nil)) {
				t.Fatal("download changed file bytes", err)
			}
			info, err := actual.Stat()
			if err != nil || info.Mode().Perm() != 0600 {
				t.Fatal("download is not private", err)
			}
			if err := m.Stop(context.Background(), live); err != nil {
				t.Fatal(err)
			}
			if _, err := m.FinishObservation(); err != nil {
				t.Fatal(err)
			}
			records, index := readOperationRecords(t, m)
			if len(index.Problems) != 0 {
				t.Fatalf("observation errors: %+v", index)
			}
			found := false
			for _, row := range records {
				if row.FileBytes != nil && *row.FileBytes == size {
					found = true
				}
			}
			if !found {
				t.Fatal("large download byte measurement missing")
			}
		})
	}
}

func TestDownloadLargerEnvelopeDoesNotExpandControlResponses(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		chunk := bytes.Repeat([]byte{' '}, 1<<20)
		for n := 0; n < 97; n++ {
			if _, err := w.Write(chunk); err != nil {
				return
			}
		}
	}))
	defer server.Close()
	m, err := New(Options{Endpoint: server.URL, Token: strings.Repeat("t", 32), Template: "pinned", OutputDir: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	defer m.FinishObservation()
	if err := m.call(context.Background(), "health", nil, nil); err == nil || !strings.Contains(err.Error(), "too large") {
		t.Fatalf("oversized control response accepted: %v", err)
	}
}

func TestDownloadBoundsRejectBeforeWrite(t *testing.T) {
	calls := 0
	m := testManager(t, func(action string, body map[string]any) (int, any) {
		if action == "create" {
			return 200, createResponse(body)
		}
		calls++
		return 200, map[string]string{"data_base64": "AP8="}
	})
	live, err := m.Start(context.Background(), request())
	if err != nil {
		t.Fatal(err)
	}
	destination := filepath.Join(m.options.OutputDir, "existing")
	if err := os.WriteFile(destination, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, limit := range []int64{-1, (512 << 20) + 1} {
		if err := live.(*Sandbox).DownloadLimit(context.Background(), "/x", destination, limit); err == nil {
			t.Fatalf("accepted limit %d", limit)
		}
	}
	if calls != 0 {
		t.Fatal("invalid limit sent to adapter")
	}
	for _, limit := range []int64{0, 1} {
		if err := live.(*Sandbox).DownloadLimit(context.Background(), "/x", destination, limit); err == nil {
			t.Fatalf("accepted payload beyond %d bytes", limit)
		}
	}
	actual, err := os.ReadFile(destination)
	if err != nil || string(actual) != "keep" {
		t.Fatal("rejected download modified destination", err)
	}
}
