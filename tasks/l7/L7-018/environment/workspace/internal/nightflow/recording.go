package nightflow

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// LoadRecording reads one recording JSON file.
func LoadRecording(path string) (*Recording, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var rec Recording
	if err := json.Unmarshal(data, &rec); err != nil {
		return nil, fmt.Errorf("parse recording %s: %w", path, err)
	}
	if rec.WindowID == "" {
		return nil, fmt.Errorf("recording %s missing window_id", path)
	}
	sort.Slice(rec.Pages, func(i, j int) bool { return rec.Pages[i].Page < rec.Pages[j].Page })
	return &rec, nil
}

// LoadRecordingsDir loads every *.json recording in dir sorted by file name.
func LoadRecordingsDir(dir string) ([]*Recording, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	var paths []string
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		paths = append(paths, filepath.Join(dir, entry.Name()))
	}
	sort.Strings(paths)
	var recs []*Recording
	for _, path := range paths {
		rec, err := LoadRecording(path)
		if err != nil {
			return nil, err
		}
		recs = append(recs, rec)
	}
	return recs, nil
}

// LoadSuite loads the history, variants, or all recordings under baseDir.
// If baseDir itself contains recordings and no suite subdirectory exists, the
// files in baseDir are used directly (useful for ad-hoc recording sets).
func LoadSuite(baseDir, suite string) ([]*Recording, error) {
	if suite == "history" || suite == "variants" {
		sub := filepath.Join(baseDir, suite)
		if info, err := os.Stat(sub); err == nil && info.IsDir() {
			return LoadRecordingsDir(sub)
		}
		return LoadRecordingsDir(baseDir)
	}
	if suite == "all" {
		var recs []*Recording
		for _, name := range []string{"history", "variants"} {
			sub := filepath.Join(baseDir, name)
			if info, err := os.Stat(sub); err == nil && info.IsDir() {
				part, err := LoadRecordingsDir(sub)
				if err != nil {
					return nil, err
				}
				recs = append(recs, part...)
			}
		}
		if len(recs) > 0 {
			return recs, nil
		}
		return LoadRecordingsDir(baseDir)
	}
	return nil, fmt.Errorf("unknown suite %q (want history, variants, or all)", suite)
}

// FindRecording locates a recording by window id under baseDir.
func FindRecording(baseDir, windowID string) (*Recording, error) {
	candidates := []string{
		filepath.Join(baseDir, windowID+".json"),
		filepath.Join(baseDir, "history", windowID+".json"),
		filepath.Join(baseDir, "variants", windowID+".json"),
	}
	for _, path := range candidates {
		if _, err := os.Stat(path); err == nil {
			return LoadRecording(path)
		}
	}
	var found *Recording
	_ = filepath.Walk(baseDir, func(path string, info os.FileInfo, err error) error {
		if err != nil || info == nil || info.IsDir() || !strings.HasSuffix(path, ".json") {
			return nil
		}
		rec, loadErr := LoadRecording(path)
		if loadErr == nil && rec.WindowID == windowID {
			found = rec
			return filepath.SkipDir
		}
		return nil
	})
	if found == nil {
		return nil, fmt.Errorf("window %q not found under %s", windowID, baseDir)
	}
	return found, nil
}

// LoadConfig reads a nightflow config JSON file.
func LoadConfig(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, err
	}
	var cfg Config
	if err := json.Unmarshal(data, &cfg); err != nil {
		return Config{}, fmt.Errorf("parse config %s: %w", path, err)
	}
	return cfg, nil
}

// ExpectedRecords returns the business records that a correct run should sync.
// A page that has no 200 response in its recorded attempt sequence contains no
// retrievable records and is treated as a recorded permanent upstream failure.
func ExpectedRecords(rec *Recording) map[string]OutputRecord {
	expected := map[string]OutputRecord{}
	for _, page := range rec.Pages {
		var ok *Response
		for i := range page.Responses {
			if page.Responses[i].Status == 200 {
				ok = &page.Responses[i]
				break
			}
		}
		if ok == nil {
			continue
		}
		for _, r := range ok.Records {
			expected[r.Key] = OutputRecord{
				Key:             r.Key,
				WindowID:        rec.WindowID,
				Page:            page.Page,
				SourceUpdatedAt: r.SourceUpdatedAt,
				Payload:         r.Payload,
			}
		}
	}
	return expected
}

// ExpectedKeys returns the sorted business keys expected for a recording.
func ExpectedKeys(rec *Recording) []string {
	records := ExpectedRecords(rec)
	keys := make([]string, 0, len(records))
	for k := range records {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}
