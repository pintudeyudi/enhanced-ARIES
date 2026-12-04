package jiuwenswarm

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"testing"

	"github.com/hyscale-lab/aries/pkg/core"
)

// Model the existing transport's default output budget, then actually write
// the bytes into the Harness collector. All data is on stdout, so Docker's
// per-stream and the cloud adapter's combined accounting have the same limit.
func writeServiceFixtureOutput(command core.Command, count int, output io.Writer) error {
	limit := command.OutputLimitBytes
	if limit == 0 {
		limit = 16 << 20
	}
	chunk := append(bytes.Repeat([]byte("x"), 8191), '\n')
	for offset := 0; offset < count; {
		size := min(len(chunk), count-offset)
		if offset+size > limit {
			return errors.New("fixture service transport output_limit_exceeded")
		}
		written, err := output.Write(chunk[:size])
		if err != nil {
			return err
		}
		if written != size {
			return io.ErrShortWrite
		}
		offset += written
	}
	return nil
}

func TestNativeServicesRetainOutputBeyondLegacyTransportLimit(t *testing.T) {
	const size = 17 << 20
	check := func(t *testing.T, logs *evidenceBuffer) {
		t.Helper()
		if logs.Truncated() || len(logs.Bytes()) < size {
			t.Fatal("service output was interrupted or truncated below the retained-log budget")
		}
	}
	t.Run("embedded_agent", func(t *testing.T) {
		s := &testSandbox{serviceOutputBytes: size}
		e := testEmbedded(t, s, &testNative{})
		if err := startEmbedded(t, e, s); err != nil {
			t.Fatal(err)
		}
		if err := e.Stop(context.Background()); err != nil {
			t.Fatal(err)
		}
		check(t, e.logs)
	})
	t.Run("external_agent", func(t *testing.T) {
		d := &externalTestDeployment{serviceOutputBytes: size}
		e, _, request := externalFixture(t, d, &testNative{})
		if err := e.Start(context.Background(), request); err != nil {
			t.Fatal(err)
		}
		if err := e.Stop(context.Background()); err != nil {
			t.Fatal(err)
		}
		check(t, e.logs)
	})
	t.Run("remote_worker", func(t *testing.T) {
		s := &remoteTestSandbox{serviceOutputBytes: size}
		b := newRemoteTestBridge(t, s, func(w http.ResponseWriter, _ *http.Request) {
			http.Error(w, "unexpected tool call", http.StatusInternalServerError)
		})
		startRemoteTest(t, b, s)
		if err := b.Stop(context.Background()); err != nil {
			t.Fatal(err)
		}
		check(t, b.logs)
	})
}
