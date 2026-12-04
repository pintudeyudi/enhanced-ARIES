// Command aries-archive stores profiling bundles and serves read-only download links.
package main

import (
	"context"
	"flag"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/hyscale-lab/aries/pkg/performance"
)

func main() {
	directory := flag.String("dir", "/opt/aries-artifacts/profiling-archive", "archive directory")
	listen := flag.String("listen", "127.0.0.1:8090", "HTTP listen address")
	publicURL := flag.String("public-url", "", "public URL origin used in download receipts")
	tokenEnv := flag.String("upload-token-env", "", "environment variable containing the upload bearer token")
	maxBytes := flag.Int64("max-bytes", 16<<30, "maximum uploaded archive size")
	flag.Parse()

	var token string
	if *tokenEnv != "" {
		token = os.Getenv(*tokenEnv)
	}
	handler, err := performance.NewArchiveHandler(*directory, strings.TrimRight(*publicURL, "/"), token, *maxBytes)
	if err != nil {
		log.Fatal(err)
	}
	server := &http.Server{Addr: *listen, Handler: handler, ReadHeaderTimeout: 10 * time.Second, MaxHeaderBytes: 64 << 10}
	stop, stopSignal := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stopSignal()
	go func() {
		<-stop.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = server.Shutdown(shutdown)
	}()
	if err := server.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatal(err)
	}
}
