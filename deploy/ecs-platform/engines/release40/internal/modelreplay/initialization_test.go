package modelreplay

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"github.com/hyscale-lab/aries/pkg/performance"
)

func TestSessionInitializationUsesActualSessionClock(t *testing.T) {
	for _, shared := range []bool{false, true} {
		t.Run(map[bool]string{false: "local", true: "controller"}[shared], func(t *testing.T) {
			root := t.TempDir()
			var clock *performance.Clock
			if shared {
				recorder, err := performance.Open(root, "test-run")
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = recorder.Close() })
				clock = performance.ClockFromContext(performance.WithRecorder(context.Background(), recorder))
			}
			s, err := New(Options{Mode: "replay", Identity: testIdentity("initialization"), AccessToken: []byte(testToken),
				Tape: fixtureTape(t), Timing: Timing{Mode: "zero"}, OutputDir: filepath.Join(root, "model"), Clock: clock})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = s.Close() })
			returnedAt := time.Now()
			for turn := 0; turn < 3; turn++ {
				if post(s, requestAt(turn)).Code != 200 {
					t.Fatal("initialization observation changed replay")
				}
			}
			if err := s.Close(); err != nil {
				t.Fatal(err)
			}
			events, index := readBoundaries(t, s)
			end := index.InitializationFinishedOffsetNS
			if end == nil || *end < index.SessionStartedOffsetNS || *end > s.boundaries.offset(returnedAt) {
				t.Fatal("initialization did not finish between session start and constructor return")
			}
			for _, event := range events {
				if event.OffsetNS < *end {
					t.Fatal("request observed before initialization finished")
				}
			}
			for _, event := range readObservations(t, s) {
				if event.Event == "session_started" && event.OffsetNS > *end-index.SessionStartedOffsetNS {
					t.Fatal("initialization excluded the session-start observation")
				}
			}
		})
	}
}
