package performance

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/hyscale-lab/aries/pkg/core"
)

// ArchiveOptions enables post-run profiling publication. An empty Endpoint
// preserves the existing local-only behavior.
type ArchiveOptions struct {
	Endpoint  string
	PublicURL string
	Token     string
	Required  bool
}

type archiveOptionsKey struct{}

func WithArchive(ctx context.Context, options ArchiveOptions) context.Context {
	return context.WithValue(ctx, archiveOptionsKey{}, options)
}

func ArchiveOptionsFromContext(ctx context.Context) ArchiveOptions {
	options, _ := ctx.Value(archiveOptionsKey{}).(ArchiveOptions)
	return options
}

type ProfilingArchive = core.ProfilingArchive

// ArchiveProfiling finds every command-profile directory below root, creates
// one deterministic gzip tarball, and publishes it to the configured archive.
// It returns (nil, nil) when profiling was disabled or produced no directory.
func ArchiveProfiling(ctx context.Context, root, runID string, options ArchiveOptions) (*ProfilingArchive, error) {
	if strings.TrimSpace(options.Endpoint) == "" {
		return nil, nil
	}
	files, err := profilingFiles(root)
	if err != nil {
		return archiveFailure(options, err)
	}
	if len(files) == 0 {
		return nil, nil
	}
	temporary, err := os.CreateTemp("", "aries-profiling-*.tar.gz")
	if err != nil {
		return archiveFailure(options, err)
	}
	name := temporary.Name()
	defer os.Remove(name)
	hash := sha256.New()
	count, err := writeProfilingArchive(temporary, files)
	if err == nil {
		err = temporary.Sync()
	}
	if closeErr := temporary.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return archiveFailure(options, err)
	}
	file, err := os.Open(name)
	if err != nil {
		return archiveFailure(options, err)
	}
	_, err = io.Copy(hash, file)
	closeErr := file.Close()
	if err == nil {
		err = closeErr
	}
	if err != nil {
		return archiveFailure(options, err)
	}
	info, err := os.Stat(name)
	if err != nil {
		return archiveFailure(options, err)
	}
	digest := hex.EncodeToString(hash.Sum(nil))
	archiveName := "profiling-" + safeRunID(runID) + ".tar.gz"
	result, err := uploadProfiling(ctx, name, archiveName, digest, info.Size(), count, options)
	if err != nil {
		return archiveFailure(options, err)
	}
	result.Name = archiveName
	result.SHA256 = digest
	result.Bytes = info.Size()
	result.Files = count
	result.Created = time.Now().UTC().Format(time.RFC3339Nano)
	return result, nil
}

func WriteArchiveReceipt(root string, receipt *ProfilingArchive) error {
	if receipt == nil {
		return nil
	}
	data, err := json.MarshalIndent(receipt, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(root, "profiling-archive.json"), append(data, '\n'), 0o600)
}

func archiveFailure(options ArchiveOptions, err error) (*ProfilingArchive, error) {
	result := &ProfilingArchive{Status: "failed", Error: err.Error(), Created: time.Now().UTC().Format(time.RFC3339Nano)}
	if options.Required {
		return result, err
	}
	return result, nil
}

type profilingFile struct {
	Source string
	Name   string
	Size   int64
	SHA256 string
}

func profilingFiles(root string) ([]profilingFile, error) {
	var result []profilingFile
	err := filepath.WalkDir(root, func(path string, entry os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.IsDir() {
			return nil
		}
		if !entry.Type().IsRegular() {
			return nil
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		parts := strings.Split(filepath.ToSlash(rel), "/")
		found := false
		for _, part := range parts[:len(parts)-1] {
			if part == "command-profile" {
				found = true
				break
			}
		}
		if !found {
			return nil
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		digest, err := fileSHA256(path)
		if err != nil {
			return err
		}
		result = append(result, profilingFile{Source: path, Name: filepath.ToSlash(rel), Size: info.Size(), SHA256: digest})
		return nil
	})
	sort.Slice(result, func(i, j int) bool { return result[i].Name < result[j].Name })
	return result, err
}

func writeProfilingArchive(dst io.Writer, files []profilingFile) (int, error) {
	gz := gzip.NewWriter(dst)
	gz.Header.ModTime = time.Unix(0, 0)
	tarWriter := tar.NewWriter(gz)
	manifest := make([]map[string]any, 0, len(files))
	for _, file := range files {
		info, err := os.Lstat(file.Source)
		if err != nil {
			return 0, err
		}
		if !info.Mode().IsRegular() {
			return 0, fmt.Errorf("profiling artifact changed from regular file: %s", file.Name)
		}
		input, err := os.Open(file.Source)
		if err != nil {
			return 0, err
		}
		current, err := input.Stat()
		if err != nil || current.Size() != file.Size {
			input.Close()
			if err == nil {
				err = fmt.Errorf("size changed from %d to %d", file.Size, current.Size())
			}
			return 0, fmt.Errorf("profiling artifact changed: %s: %w", file.Name, err)
		}
		contentHash := sha256.New()
		header := &tar.Header{Name: file.Name, Mode: 0o600, Size: file.Size, ModTime: time.Unix(0, 0), Format: tar.FormatPAX}
		if err := tarWriter.WriteHeader(header); err != nil {
			input.Close()
			return 0, err
		}
		if _, err := io.Copy(io.MultiWriter(tarWriter, contentHash), input); err != nil {
			input.Close()
			return 0, err
		}
		if err := input.Close(); err != nil {
			return 0, err
		}
		if digest := hex.EncodeToString(contentHash.Sum(nil)); digest != file.SHA256 {
			return 0, fmt.Errorf("profiling artifact content changed: %s", file.Name)
		}
		manifest = append(manifest, map[string]any{"path": file.Name, "bytes": file.Size, "sha256": file.SHA256})
	}
	manifestBytes, err := json.MarshalIndent(map[string]any{"schema_version": 1, "files": manifest}, "", "  ")
	if err != nil {
		return 0, err
	}
	manifestBytes = append(manifestBytes, '\n')
	if err := tarWriter.WriteHeader(&tar.Header{Name: "archive-manifest.json", Mode: 0o600, Size: int64(len(manifestBytes)), ModTime: time.Unix(0, 0), Format: tar.FormatPAX}); err != nil {
		return 0, err
	}
	if _, err := tarWriter.Write(manifestBytes); err != nil {
		return 0, err
	}
	if err := tarWriter.Close(); err != nil {
		return 0, err
	}
	if err := gz.Close(); err != nil {
		return 0, err
	}
	return len(files), nil
}

func uploadProfiling(ctx context.Context, archivePath, archiveName, digest string, size int64, files int, options ArchiveOptions) (*ProfilingArchive, error) {
	file, err := os.Open(archivePath)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(options.Endpoint, "/"), file)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/gzip")
	req.Header.Set("Content-Length", fmt.Sprint(size))
	req.ContentLength = size
	req.Header.Set("X-Archive-Name", archiveName)
	req.Header.Set("X-Archive-SHA256", digest)
	if options.Token != "" {
		req.Header.Set("Authorization", "Bearer "+options.Token)
	}
	response, err := (&http.Client{}).Do(req)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusCreated {
		body, _ := io.ReadAll(io.LimitReader(response.Body, 4096))
		return nil, fmt.Errorf("archive server returned %s: %s", response.Status, strings.TrimSpace(string(body)))
	}
	var result ProfilingArchive
	if err := json.NewDecoder(response.Body).Decode(&result); err != nil {
		return nil, err
	}
	if result.Status != "uploaded" || result.ID == "" || result.URL == "" {
		return nil, errors.New("archive server returned incomplete upload receipt")
	}
	_ = files
	if options.PublicURL != "" {
		result.URL = strings.TrimRight(options.PublicURL, "/") + "/v1/archives/" + result.ID + "/download"
	}
	return &result, nil
}

func fileSHA256(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func safeRunID(value string) string {
	var b strings.Builder
	for _, r := range value {
		if r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '-' || r == '_' || r == '.' {
			b.WriteRune(r)
		}
	}
	if b.Len() == 0 {
		var random [12]byte
		_, _ = rand.Read(random[:])
		return hex.EncodeToString(random[:])
	}
	return b.String()
}

// NewArchiveHandler returns the upload/download handler used by cmd/aries-archive.
// Uploads require the configured token; downloads use the opaque archive ID.
func NewArchiveHandler(directory, publicURL, uploadToken string, maxBytes int64) (http.Handler, error) {
	if directory == "" {
		return nil, errors.New("archive directory is required")
	}
	if maxBytes <= 0 {
		maxBytes = 16 << 30
	}
	if err := os.MkdirAll(directory, 0o700); err != nil {
		return nil, err
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		const prefix = "/v1/archives/"
		switch {
		case r.Method == http.MethodGet && (r.URL.Path == "/" || r.URL.Path == "/index.html"):
			handleArchiveIndex(w, directory)
		case r.Method == http.MethodPost && r.URL.Path == "/v1/archives":
			handleArchiveUpload(w, r, directory, publicURL, uploadToken, maxBytes)
		case r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, prefix) && strings.HasSuffix(r.URL.Path, "/download"):
			handleArchiveDownload(w, r, directory, strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, prefix), "/download"))
		default:
			http.NotFound(w, r)
		}
	}), nil
}

func handleArchiveIndex(w http.ResponseWriter, directory string) {
	type item struct {
		ID, Name, Created string
		Bytes             int64
	}
	var items []item
	entries, _ := os.ReadDir(directory)
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(directory, entry.Name()))
		if err != nil {
			continue
		}
		var receipt ProfilingArchive
		if json.Unmarshal(data, &receipt) != nil || receipt.ID == "" || receipt.Status != "uploaded" {
			continue
		}
		items = append(items, item{ID: receipt.ID, Name: receipt.Name, Created: receipt.Created, Bytes: receipt.Bytes})
	}
	sort.Slice(items, func(i, j int) bool { return items[i].Created > items[j].Created })
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	fmt.Fprintln(w, "<!doctype html><meta charset=utf-8><title>ARIES Profiling Archives</title><style>body{font:15px system-ui;margin:2rem;max-width:70rem}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:.55rem;text-align:left}code{font-size:.9em}</style><h1>ARIES Profiling Archives</h1><p>每次运行的原始 profiling 产物。点击“下载”获取对应压缩包。</p><table><tr><th>运行</th><th>时间</th><th>大小</th><th></th></tr>")
	for _, archive := range items {
		name := archive.Name
		if name == "" {
			name = archive.ID + ".tar.gz"
		}
		fmt.Fprintf(w, "<tr><td><code>%s</code></td><td>%s</td><td>%d bytes</td><td><a href=\"/v1/archives/%s/download\" download>下载</a></td></tr>\n", html.EscapeString(name), html.EscapeString(archive.Created), archive.Bytes, html.EscapeString(archive.ID))
	}
	fmt.Fprintln(w, "</table>")
}

func handleArchiveUpload(w http.ResponseWriter, r *http.Request, directory, publicURL, uploadToken string, maxBytes int64) {
	if uploadToken != "" && r.Header.Get("Authorization") != "Bearer "+uploadToken {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	if r.ContentLength > maxBytes {
		http.Error(w, "archive too large", http.StatusRequestEntityTooLarge)
		return
	}
	temporary, err := os.CreateTemp(directory, ".upload-*.tmp")
	if err != nil {
		http.Error(w, "cannot create archive", http.StatusInternalServerError)
		return
	}
	name := temporary.Name()
	defer os.Remove(name)
	hash := sha256.New()
	written, copyErr := io.Copy(io.MultiWriter(temporary, hash), io.LimitReader(r.Body, maxBytes+1))
	if copyErr != nil || written > maxBytes {
		http.Error(w, "archive upload failed", http.StatusBadRequest)
		return
	}
	if err := temporary.Sync(); err != nil {
		http.Error(w, "archive sync failed", http.StatusInternalServerError)
		return
	}
	if err := temporary.Close(); err != nil {
		http.Error(w, "archive close failed", http.StatusInternalServerError)
		return
	}
	digest := hex.EncodeToString(hash.Sum(nil))
	if expected := r.Header.Get("X-Archive-SHA256"); expected != "" && !strings.EqualFold(expected, digest) {
		http.Error(w, "archive hash mismatch", http.StatusBadRequest)
		return
	}
	idBytes := make([]byte, 16)
	if _, err := rand.Read(idBytes); err != nil {
		http.Error(w, "archive id failed", http.StatusInternalServerError)
		return
	}
	id := hex.EncodeToString(idBytes)
	final := filepath.Join(directory, id+".tar.gz")
	if err := os.Rename(name, final); err != nil {
		http.Error(w, "archive publish failed", http.StatusInternalServerError)
		return
	}
	base := strings.TrimRight(publicURL, "/")
	if base == "" {
		base = "http://" + r.Host
	}
	result := ProfilingArchive{Status: "uploaded", ID: id, URL: base + "/v1/archives/" + id + "/download", Name: r.Header.Get("X-Archive-Name"), SHA256: digest, Bytes: written, Created: time.Now().UTC().Format(time.RFC3339Nano)}
	metadata, _ := json.MarshalIndent(result, "", "  ")
	_ = os.WriteFile(filepath.Join(directory, id+".json"), append(metadata, '\n'), 0o600)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusCreated)
	_ = json.NewEncoder(w).Encode(result)
}

func handleArchiveDownload(w http.ResponseWriter, r *http.Request, directory, id string) {
	if id == "" || strings.ContainsAny(id, `/\\`) || id == "." || id == ".." {
		http.NotFound(w, r)
		return
	}
	path := filepath.Join(directory, id+".tar.gz")
	if _, err := os.Stat(path); err != nil {
		http.NotFound(w, r)
		return
	}
	http.ServeFile(w, r, path)
}
