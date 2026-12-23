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

func readExistingRecords(path string) (map[string]OutputRecord, error) {
	records := map[string]OutputRecord{}
	f, err := os.Open(path)
	if os.IsNotExist(err) {
		return records, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var rec OutputRecord
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			return nil, fmt.Errorf("parse existing record: %w", err)
		}
		if _, exists := records[rec.Key]; !exists {
			records[rec.Key] = rec
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return records, nil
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

// RunWindow syncs one recording into outDir using idempotent checkpointed
// output. Existing records are treated as the source of truth on resume, so a
// legacy mid-batch checkpoint with a lagging watermark cannot cause duplicates.
func RunWindow(rec *Recording, cfg Config, outDir string, opts Options) (*SyncSummary, error) {
	cfg = cfgReferenceDefaults(cfg)
	sim, err := simulateWindow(rec, cfg)
	if err != nil {
		return nil, err
	}
	outcomes := append([]PageOutcome(nil), sim.Pages...)
	sort.Slice(outcomes, func(i, j int) bool { return outcomes[i].Page < outcomes[j].Page })

	targetCount := len(outcomes)
	if opts.StopAfterPages > 0 && opts.StopAfterPages < targetCount {
		targetCount = opts.StopAfterPages
	}
	targets := outcomes[:targetCount]

	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return nil, err
	}
	recordsPath := filepath.Join(outDir, "records.jsonl")

	finalRecords := map[string]OutputRecord{}
	if opts.Resume {
		existing, err := readExistingRecords(recordsPath)
		if err != nil {
			return nil, err
		}
		for k, v := range existing {
			finalRecords[k] = v
		}
	} else {
		_ = os.RemoveAll(filepath.Join(outDir, "batches"))
		_ = os.Remove(recordsPath)
		_ = os.Remove(filepath.Join(outDir, "checkpoint.json"))
	}

	appended := 0
	for _, page := range targets {
		for _, recOut := range page.Records {
			if _, exists := finalRecords[recOut.Key]; exists {
				continue
			}
			finalRecords[recOut.Key] = recOut
			appended++
		}
	}

	ordered := make([]OutputRecord, 0, len(finalRecords))
	for _, recOut := range finalRecords {
		ordered = append(ordered, recOut)
	}
	sort.Slice(ordered, func(i, j int) bool {
		if ordered[i].Page != ordered[j].Page {
			return ordered[i].Page < ordered[j].Page
		}
		return ordered[i].Key < ordered[j].Key
	})
	lines := make([]string, 0, len(ordered))
	for _, recOut := range ordered {
		line, err := encodeRecordLine(recOut)
		if err != nil {
			return nil, err
		}
		lines = append(lines, line)
	}
	if err := writeJSONLines(recordsPath, lines); err != nil {
		return nil, err
	}

	// Determine completed pages from terminal page outcomes, then write batch
	// files atomically from the deduplicated record set.
	completedPages := make([]int, 0)
	completedSet := map[int]bool{}
	for _, page := range targets {
		if page.Status == "unfinished" || page.Status == "" {
			continue
		}
		completedSet[page.Page] = true
		completedPages = append(completedPages, page.Page)
	}
	sort.Ints(completedPages)

	watermark := 0
	for _, page := range outcomes {
		if completedSet[page.Page] {
			watermark = page.Page
		} else {
			break
		}
	}

	batchPages := cfg.BatchPages
	if batchPages <= 0 {
		batchPages = 1
	}
	batchesDir := filepath.Join(outDir, "batches")
	if err := os.RemoveAll(batchesDir); err != nil {
		return nil, err
	}
	if err := os.MkdirAll(batchesDir, 0o755); err != nil {
		return nil, err
	}
	pageSet := map[int][]string{}
	for _, recOut := range ordered {
		line, err := encodeRecordLine(recOut)
		if err != nil {
			return nil, err
		}
		pageSet[recOut.Page] = append(pageSet[recOut.Page], line)
	}
	allPages := make([]int, 0, len(pageSet))
	for page := range pageSet {
		allPages = append(allPages, page)
	}
	sort.Ints(allPages)
	batchIndex := 0
	for i := 0; i < len(allPages); i += batchPages {
		end := i + batchPages
		if end > len(allPages) {
			end = len(allPages)
		}
		var batchLines []string
		for _, page := range allPages[i:end] {
			batchLines = append(batchLines, pageSet[page]...)
		}
		batchIndex++
		name := fmt.Sprintf("batch-%04d.jsonl", batchIndex)
		if err := writeJSONLines(filepath.Join(batchesDir, name), batchLines); err != nil {
			return nil, err
		}
	}

	cp := &Checkpoint{
		WindowID:             rec.WindowID,
		CompletedThroughPage: watermark,
		BatchIndex:           batchIndex,
		RecordCount:          len(ordered),
		UpdatedAt:            logicalUpdatedAt(rec.Night),
		Version:              1,
		CompletedPages:       completedPages,
	}
	if err := writeCheckpoint(outDir, cp); err != nil {
		return nil, err
	}

	return &SyncSummary{
		WindowID:             rec.WindowID,
		RecordsWritten:       appended,
		TotalRecords:         len(ordered),
		CompletedThroughPage: watermark,
		BatchIndex:           batchIndex,
		RecordCount:          len(ordered),
		Resumed:              opts.Resume,
	}, nil
}
