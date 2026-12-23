package nightflow

import (
	"bufio"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func readRecordLines(t *testing.T, path string) []map[string]interface{} {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var rows []map[string]interface{}
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var row map[string]interface{}
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatalf("bad record line %q: %v", line, err)
		}
		rows = append(rows, row)
	}
	if err := scanner.Err(); err != nil {
		t.Fatal(err)
	}
	return rows
}

func TestRunWindowWritesRecordsAndCheckpoint(t *testing.T) {
	rec := sampleRecording("w20", 4)
	outDir := t.TempDir()
	summary, err := RunWindow(rec, testConfig(), outDir, Options{})
	if err != nil {
		t.Fatalf("RunWindow: %v", err)
	}
	if summary.TotalRecords != 8 {
		t.Fatalf("expected 8 records, got %+v", summary)
	}
	rows := readRecordLines(t, filepath.Join(outDir, "records.jsonl"))
	if len(rows) != 8 {
		t.Fatalf("expected 8 lines, got %d", len(rows))
	}
	for _, row := range rows {
		for _, field := range []string{"key", "window_id", "page", "source_updated_at", "payload"} {
			if _, ok := row[field]; !ok {
				t.Fatalf("output record missing field %q: %v", field, row)
			}
		}
	}
	cpData, err := os.ReadFile(filepath.Join(outDir, "checkpoint.json"))
	if err != nil {
		t.Fatal(err)
	}
	var cp map[string]interface{}
	if err := json.Unmarshal(cpData, &cp); err != nil {
		t.Fatal(err)
	}
	for _, field := range []string{"window_id", "completed_through_page", "batch_index", "record_count", "updated_at"} {
		if _, ok := cp[field]; !ok {
			t.Fatalf("checkpoint missing legacy field %q: %v", field, cp)
		}
	}
	if cp["window_id"] != "w20" {
		t.Fatalf("unexpected checkpoint window: %v", cp)
	}
	if _, err := os.Stat(filepath.Join(outDir, "batches", "batch-0001.jsonl")); err != nil {
		t.Fatalf("expected batch file: %v", err)
	}
}

func TestRunWindowBatchBoundaryResume(t *testing.T) {
	rec := sampleRecording("w21", 4)
	cfg := testConfig() // BatchPages=2
	outDir := t.TempDir()
	if _, err := RunWindow(rec, cfg, outDir, Options{StopAfterPages: 2}); err != nil {
		t.Fatalf("partial run: %v", err)
	}
	if _, err := RunWindow(rec, cfg, outDir, Options{Resume: true}); err != nil {
		t.Fatalf("resume run: %v", err)
	}
	rows := readRecordLines(t, filepath.Join(outDir, "records.jsonl"))
	seen := map[string]int{}
	for _, row := range rows {
		key, _ := row["key"].(string)
		seen[key]++
	}
	if len(rows) != 8 || len(seen) != 8 {
		t.Fatalf("expected 8 unique records after boundary resume, got rows=%d unique=%d", len(rows), len(seen))
	}
	for key, count := range seen {
		if count != 1 {
			t.Fatalf("duplicate key %s: %d", key, count)
		}
	}
}

func TestReplaySuiteReadsRecordings(t *testing.T) {
	dir := t.TempDir()
	rec := sampleRecording("w30", 2)
	writeRecordingFile(t, dir, rec)
	report, err := ReplaySuite(dir, "history", testConfig())
	if err != nil {
		t.Fatalf("ReplaySuite: %v", err)
	}
	if report.Suite != "history" || report.Summary.TotalWindows != 1 {
		t.Fatalf("unexpected report: %+v", report)
	}
	if report.Summary.OnTimeWindows != 1 || report.Summary.MissingRecords != 0 {
		t.Fatalf("unexpected summary: %+v", report.Summary)
	}
}
