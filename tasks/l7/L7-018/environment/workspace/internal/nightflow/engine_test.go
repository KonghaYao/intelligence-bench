package nightflow

import "testing"

func testConfig() Config {
	return Config{
		Version:            "test",
		MaxConcurrency:     2,
		BatchPages:         2,
		MaxAttempts:        3,
		BackoffMs:          50,
		HonorRetryAfter:    false,
		RetryAllErrors:     true,
		BackoffStrategy:    "fixed",
	}
}

func TestEvaluateWindowCleanPages(t *testing.T) {
	rec := sampleRecording("w10", 3)
	res, err := EvaluateWindow(rec, testConfig())
	if err != nil {
		t.Fatalf("EvaluateWindow: %v", err)
	}
	if !res.Completed || !res.OnTime {
		t.Fatalf("expected completed on-time window, got %+v", res)
	}
	if res.RecordsExpected != 6 || res.RecordsWritten != 6 {
		t.Fatalf("expected 6 records, got expected=%d written=%d", res.RecordsExpected, res.RecordsWritten)
	}
	if res.MissingRecords != 0 || res.DuplicateRecords != 0 {
		t.Fatalf("unexpected integrity errors: %+v", res)
	}
}

func TestEvaluateWindowRetriesTransientError(t *testing.T) {
	rec := sampleRecording("w11", 1)
	rec.Pages[0].Responses = []Response{
		{Status: 503, LatencyMs: 30},
		{Status: 200, LatencyMs: 100, Records: rec.Pages[0].Responses[0].Records},
	}
	res, err := EvaluateWindow(rec, testConfig())
	if err != nil {
		t.Fatalf("EvaluateWindow: %v", err)
	}
	if !res.Completed || res.RecordsWritten != 2 {
		t.Fatalf("expected transient retry to succeed, got %+v", res)
	}
	if res.RetryCount == 0 {
		t.Fatalf("expected at least one retry, got %+v", res)
	}
}

func TestEvaluateWindowUsesDeterministicElapsed(t *testing.T) {
	rec := sampleRecording("w12", 2)
	cfg := testConfig()
	first, err := EvaluateWindow(rec, cfg)
	if err != nil {
		t.Fatal(err)
	}
	second, err := EvaluateWindow(rec, cfg)
	if err != nil {
		t.Fatal(err)
	}
	if first.ElapsedSeconds != second.ElapsedSeconds || first.RecordsWritten != second.RecordsWritten {
		t.Fatalf("replay is not deterministic: %+v vs %+v", first, second)
	}
}
