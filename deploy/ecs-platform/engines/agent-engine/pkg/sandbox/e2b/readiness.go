package e2b

import (
	"context"
	"errors"
	"time"
)

// Only this side-effect-free probe is retried. Allocation and task commands are not.
func (s *Sandbox) waitReady(ctx context.Context, createStarted time.Time) error {
	deadline := time.Now().Add(s.manager.options.ReadinessTimeout)
	if lifetime := createStarted.Add(time.Duration(s.manager.options.TimeoutSeconds) * time.Second); lifetime.Before(deadline) {
		deadline = lifetime
	}
	ctx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	var lastErr error
	for {
		if ctx.Err() != nil {
			return errors.Join(ctx.Err(), lastErr)
		}
		probeCtx, probeCancel := context.WithTimeout(ctx, 6*time.Second)
		err := s.manager.call(probeCtx, "ready", map[string]any{"sandbox": s.id}, nil)
		probeCancel()
		if err == nil {
			return nil
		}
		var apiError *APIError
		if errors.As(err, &apiError) && apiError.HTTPStatus < 500 {
			return err
		}
		lastErr = err
		timer := time.NewTimer(200 * time.Millisecond)
		select {
		case <-ctx.Done():
			timer.Stop()
			return errors.Join(ctx.Err(), lastErr)
		case <-timer.C:
		}
	}
}
