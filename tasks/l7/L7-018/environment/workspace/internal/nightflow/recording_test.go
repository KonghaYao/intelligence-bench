package nightflow

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func writeRecordingFile(t *testing.T, dir string, rec *Recording) string {
	t.Helper()
	data, err := json.MarshalIndent(rec, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, rec.WindowID+".json")
	if err := os.WriteFile(path, data, 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func sampleRecording(windowID string, pages int) *Recording {
	rec := &Recording{
		WindowID:      windowID,
		Night:         "2026-01-05",
		BudgetSeconds: 30,
		Upstream:      Upstream{MaxConcurrency: 4, ThrottleLatencyMs: 20, ThrottleRetryAfterMs: 100},
	}
	for p := 1; p <= pages; p++ {
		records := []Record{}
		for i := 1; i <= 2; i++ {
			records = append(records, Record{
				Key:             windowID + "-p" + itoa(p) + "-r" + itoa(i),
				SourceUpdatedAt: "2026-01-04T22:00:00Z",
				Payload:         map[string]interface{}{"page": p, "seq": i},
			})
		}
		rec.Pages = append(rec.Pages, Page{
			Page:      p,
			Responses: []Response{{Status: 200, LatencyMs: 120, Records: records}},
		})
	}
	return rec
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var buf [16]byte
	i := len(buf)
	for n > 0 {
		i--
		buf[i] = byte('0' + n%10)
		n /= 10
	}
	return string(buf[i:])
}

func TestLoadRecordingAndExpectedKeys(t *testing.T) {
	dir := t.TempDir()
	rec := sampleRecording("w99", 2)
	path := writeRecordingFile(t, dir, rec)
	loaded, err := LoadRecording(path)
	if err != nil {
		t.Fatalf("LoadRecording: %v", err)
	}
	if loaded.WindowID != "w99" || len(loaded.Pages) != 2 {
		t.Fatalf("unexpected recording: %+v", loaded)
	}
	keys := ExpectedKeys(loaded)
	if len(keys) != 4 {
		t.Fatalf("expected 4 keys, got %d: %v", len(keys), keys)
	}
}

func TestLoadConfig(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "cfg.json")
	content := `{"version":"test","max_concurrency":3,"batch_pages":2,"max_attempts":2,"backoff_ms":50,"retry_all_errors":true}`
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg, err := LoadConfig(path)
	if err != nil {
		t.Fatalf("LoadConfig: %v", err)
	}
	if cfg.MaxConcurrency != 3 || cfg.BatchPages != 2 || !cfg.RetryAllErrors {
		t.Fatalf("unexpected config: %+v", cfg)
	}
}

func TestFindRecordingById(t *testing.T) {
	dir := t.TempDir()
	rec := sampleRecording("w98", 1)
	if err := os.MkdirAll(filepath.Join(dir, "history"), 0o755); err != nil {
		t.Fatal(err)
	}
	writeRecordingFile(t, filepath.Join(dir, "history"), rec)
	found, err := FindRecording(dir, "w98")
	if err != nil {
		t.Fatalf("FindRecording: %v", err)
	}
	if found.WindowID != "w98" {
		t.Fatalf("unexpected window: %s", found.WindowID)
	}
}
