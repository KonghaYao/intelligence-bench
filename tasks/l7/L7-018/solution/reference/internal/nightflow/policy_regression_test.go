package nightflow

import (
	"bufio"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func regressionConfig() Config {
	return Config{
		Version:            "regression",
		MaxConcurrency:     6,
		InitialConcurrency: 2,
		BatchPages:         1,
		MaxAttempts:        5,
		BackoffMs:          100,
		MaxBackoffMs:       1000,
		HonorRetryAfter:    true,
		RetryAllErrors:     false,
		BackoffStrategy:    "exponential",
	}
}

func TestPermanentErrorsFailFastWithoutRetry(t *testing.T) {
	rec := &Recording{
		WindowID:      "reg-perm",
		Night:         "2026-01-05",
		BudgetSeconds: 10,
		Upstream:      Upstream{MaxConcurrency: 2, ThrottleLatencyMs: 10, ThrottleRetryAfterMs: 100},
		Pages: []Page{{
			Page:      1,
			Responses: []Response{{Status: 404, LatencyMs: 500, Error: "not_found"}},
		}},
	}
	res, err := EvaluateWindow(rec, regressionConfig())
	if err != nil {
		t.Fatal(err)
	}
	if res.TotalAttempts != 1 {
		t.Fatalf("permanent 404 must not be retried, got %d attempts", res.TotalAttempts)
	}
	if res.PermanentRetrySeconds != 0 || res.InvalidRetrySeconds != 0 {
		t.Fatalf("permanent retry time must be zero, got %+v", res)
	}
	if res.PermanentFailures != 1 {
		t.Fatalf("expected one permanent failure, got %+v", res)
	}
}

func TestRetryAfterIsHonoredWithoutEarlyRetries(t *testing.T) {
	rec := &Recording{
		WindowID:      "reg-retry-after",
		Night:         "2026-01-05",
		BudgetSeconds: 10,
		Upstream:      Upstream{MaxConcurrency: 2, ThrottleLatencyMs: 10, ThrottleRetryAfterMs: 300},
		Pages: []Page{{
			Page: 1,
			Responses: []Response{
				{Status: 429, LatencyMs: 20, RetryAfterMs: 600},
				{Status: 200, LatencyMs: 100, Records: []Record{{Key: "k-1"}}},
			},
		}},
	}
	res, err := EvaluateWindow(rec, regressionConfig())
	if err != nil {
		t.Fatal(err)
	}
	if !res.Completed || res.MissingRecords != 0 {
		t.Fatalf("expected retry-after retry to complete, got %+v", res)
	}
	if res.TotalAttempts != 2 || res.RetryCount != 1 {
		t.Fatalf("expected exactly one retry, got %+v", res)
	}
	if res.InvalidRetrySeconds != 0 {
		t.Fatalf("honoring Retry-After must not produce invalid retry time, got %+v", res)
	}
	if res.ElapsedSeconds < 0.6 {
		t.Fatalf("expected elapsed to include Retry-After wait, got %.3f", res.ElapsedSeconds)
	}
}

func TestAdaptiveConcurrencyAvoidsOverloadExhaustion(t *testing.T) {
	rec := &Recording{
		WindowID:      "reg-adaptive",
		Night:         "2026-01-05",
		BudgetSeconds: 15,
		Upstream:      Upstream{MaxConcurrency: 2, ThrottleLatencyMs: 10, ThrottleRetryAfterMs: 200},
	}
	for p := 1; p <= 12; p++ {
		rec.Pages = append(rec.Pages, Page{
			Page: p,
			Responses: []Response{{
				Status:    200,
				LatencyMs: 150,
				Records: []Record{{
					Key: "adaptive-" + itoa(p),
				}},
			}},
		})
	}
	res, err := EvaluateWindow(rec, regressionConfig())
	if err != nil {
		t.Fatal(err)
	}
	if !res.Completed || res.MissingRecords != 0 || res.DuplicateRecords != 0 {
		t.Fatalf("adaptive policy should complete window, got %+v", res)
	}
	if !res.OnTime {
		t.Fatalf("adaptive policy exceeded budget, got %+v", res)
	}
}

func TestIdempotentResumeAfterMidBatchInterruption(t *testing.T) {
	rec := sampleRecording("reg-resume", 6)
	cfg := regressionConfig()
	cfg.BatchPages = 4
	outDir := t.TempDir()
	if _, err := RunWindow(rec, cfg, outDir, Options{StopAfterPages: 3}); err != nil {
		t.Fatalf("partial run: %v", err)
	}
	first, err := os.ReadFile(filepath.Join(outDir, "checkpoint.json"))
	if err != nil {
		t.Fatal(err)
	}
	var cp map[string]interface{}
	if err := json.Unmarshal(first, &cp); err != nil {
		t.Fatal(err)
	}
	if got, _ := cp["completed_through_page"].(float64); int(got) != 3 {
		t.Fatalf("expected per-page watermark 3 after partial run, got %v", cp["completed_through_page"])
	}
	if _, err := RunWindow(rec, cfg, outDir, Options{Resume: true}); err != nil {
		t.Fatalf("resume run: %v", err)
	}
	f, err := os.Open(filepath.Join(outDir, "records.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	seen := map[string]int{}
	total := 0
	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		total++
		var row map[string]interface{}
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatal(err)
		}
		key, _ := row["key"].(string)
		seen[key]++
	}
	if total != 12 || len(seen) != 12 {
		t.Fatalf("expected 12 unique records after resume, got total=%d unique=%d", total, len(seen))
	}
	for key, count := range seen {
		if count != 1 {
			t.Fatalf("duplicate key %s after resume: %d", key, count)
		}
	}
	cpData, err := os.ReadFile(filepath.Join(outDir, "checkpoint.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(cpData, &cp); err != nil {
		t.Fatal(err)
	}
	if got, _ := cp["completed_through_page"].(float64); int(got) != 6 {
		t.Fatalf("expected watermark 6 after resume, got %v", cp["completed_through_page"])
	}
	for _, field := range []string{"window_id", "batch_index", "record_count", "updated_at"} {
		if _, ok := cp[field]; !ok {
			t.Fatalf("checkpoint missing legacy field %q: %v", field, cp)
		}
	}
}
