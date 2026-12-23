package recon

import (
	"fmt"
	"time"
)

func parseOccurredAt(s string) (time.Time, error) {
	if s == "" {
		return time.Time{}, fmt.Errorf("empty occurred_at")
	}
	t, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return time.Time{}, fmt.Errorf("invalid occurred_at %q", s)
	}
	return t.UTC(), nil
}

func formatUTC(t time.Time) string {
	return t.UTC().Format("2006-01-02T15:04:05Z")
}

func monthOfUTC(t time.Time) string {
	return t.UTC().Format("2006-01")
}
