package nightflow

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

func writeJSONLines(path string, lines []string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	w := bufio.NewWriter(f)
	for _, line := range lines {
		if _, err := w.WriteString(line + "\n"); err != nil {
			return err
		}
	}
	return w.Flush()
}

func encodeRecordLine(out OutputRecord) (string, error) {
	data, err := json.Marshal(out)
	if err != nil {
		return "", err
	}
	return string(data), nil
}

func readExistingKeys(path string) (map[string]bool, []string, error) {
	keys := map[string]bool{}
	f, err := os.Open(path)
	if os.IsNotExist(err) {
		return keys, nil, nil
	}
	if err != nil {
		return nil, nil, err
	}
	defer f.Close()
	var keep []string
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var rec OutputRecord
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			return nil, nil, fmt.Errorf("parse existing record: %w", err)
		}
		if !keys[rec.Key] {
			keys[rec.Key] = true
			keep = append(keep, line)
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, nil, err
	}
	return keys, keep, nil
}

func loadCheckpoint(outDir string) (*Checkpoint, error) {
	path := filepath.Join(outDir, "checkpoint.json")
	data, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var cp Checkpoint
	if err := json.Unmarshal(data, &cp); err != nil {
		return nil, fmt.Errorf("parse checkpoint: %w", err)
	}
	return &cp, nil
}

func writeCheckpoint(outDir string, cp *Checkpoint) error {
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return err
	}
	data, err := json.MarshalIndent(cp, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	tmp := filepath.Join(outDir, "checkpoint.json.tmp")
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, filepath.Join(outDir, "checkpoint.json"))
}

// RunWindow syncs one recording into outDir using the baseline checkpoint logic.
func RunWindow(rec *Recording, cfg Config, outDir string, opts Options) (*SyncSummary, error) {
	cfg = cfgBaselineDefaults(cfg)
	sim, err := simulateWindow(rec, cfg)
	if err != nil {
		return nil, err
	}
	outcomes := append([]PageOutcome(nil), sim.Pages...)
	sort.Slice(outcomes, func(i, j int) bool { return outcomes[i].Page < outcomes[j].Page })

	processed := len(outcomes)
	if opts.StopAfterPages > 0 && opts.StopAfterPages < processed {
		processed = opts.StopAfterPages
	}
	retained := outcomes[:processed]

	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return nil, err
	}
	recordsPath := filepath.Join(outDir, "records.jsonl")

	startAfter := 0
	var existingLines []string
	if opts.Resume {
		cp, err := loadCheckpoint(outDir)
		if err != nil {
			return nil, err
		}
		if cp != nil {
			startAfter = cp.CompletedThroughPage
		}
		// Baseline resume keeps whatever lines are already on disk and appends
		// from the checkpoint watermark without deduplicating by business key.
		if info, statErr := os.Stat(recordsPath); statErr == nil && info.Size() > 0 {
			data, readErr := os.ReadFile(recordsPath)
			if readErr != nil {
				return nil, readErr
			}
			existingLines = strings.Split(strings.TrimRight(string(data), "\n"), "\n")
			if len(existingLines) == 1 && existingLines[0] == "" {
				existingLines = nil
			}
		}
	} else {
		_ = os.RemoveAll(filepath.Join(outDir, "batches"))
		_ = os.Remove(recordsPath)
		_ = os.Remove(filepath.Join(outDir, "checkpoint.json"))
	}

	var appended []string
	for _, page := range outcomes[:processed] {
		if opts.Resume && page.Page <= startAfter {
			continue
		}
		for _, recOut := range page.Records {
			line, err := encodeRecordLine(recOut)
			if err != nil {
				return nil, err
			}
			appended = append(appended, line)
		}
	}
	allLines := append(existingLines, appended...)
	if err := writeJSONLines(recordsPath, allLines); err != nil {
		return nil, err
	}

	// Batch files are written for the pages processed in this invocation.
	batchPages := cfg.BatchPages
	batchesDir := filepath.Join(outDir, "batches")
	if err := os.RemoveAll(batchesDir); err != nil {
		return nil, err
	}
	if err := os.MkdirAll(batchesDir, 0o755); err != nil {
		return nil, err
	}
	batchIndex := 0
	recordCount := 0
	watermarkPage := 0
	fullRun := opts.StopAfterPages <= 0 || opts.StopAfterPages >= len(outcomes)
	limitPages := retained
	if opts.Resume && !fullRun {
		limitPages = retained
	}
	for i := 0; i < len(limitPages); i += batchPages {
		end := i + batchPages
		if end > len(limitPages) {
			end = len(limitPages)
		}
		var lines []string
		for _, page := range limitPages[i:end] {
			for _, recOut := range page.Records {
				line, err := encodeRecordLine(recOut)
				if err != nil {
					return nil, err
				}
				lines = append(lines, line)
			}
		}
		batchIndex++
		name := fmt.Sprintf("batch-%04d.jsonl", batchIndex)
		if err := writeJSONLines(filepath.Join(batchesDir, name), lines); err != nil {
			return nil, err
		}
		if fullRun || end-i == batchPages {
			watermarkPage = limitPages[end-1].Page
			recordCount += len(lines)
		}
	}

	if fullRun {
		watermarkPage = limitPages[len(limitPages)-1].Page
		recordCount = 0
		for _, page := range limitPages {
			recordCount += len(page.Records)
		}
		batchIndex = (len(limitPages) + batchPages - 1) / batchPages
	} else {
		// Mid-batch interruption: records are flushed, but the checkpoint only
		// advances to the last complete batch watermark.
		completedBatches := len(limitPages) / batchPages
		batchIndex = completedBatches
		recordCount = 0
		if completedBatches > 0 {
			watermarkPage = limitPages[completedBatches*batchPages-1].Page
			for _, page := range limitPages[:completedBatches*batchPages] {
				recordCount += len(page.Records)
			}
		} else {
			watermarkPage = 0
		}
	}

	cp := &Checkpoint{
		WindowID:             rec.WindowID,
		CompletedThroughPage: watermarkPage,
		BatchIndex:           batchIndex,
		RecordCount:          recordCount,
		UpdatedAt:            logicalUpdatedAt(rec.Night),
		Version:              1,
	}
	if err := writeCheckpoint(outDir, cp); err != nil {
		return nil, err
	}

	return &SyncSummary{
		WindowID:             rec.WindowID,
		RecordsWritten:       len(appended),
		TotalRecords:         len(allLines),
		CompletedThroughPage: watermarkPage,
		BatchIndex:           batchIndex,
		RecordCount:          recordCount,
		Resumed:              opts.Resume,
	}, nil
}
