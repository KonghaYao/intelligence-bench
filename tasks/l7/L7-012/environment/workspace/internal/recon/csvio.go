package recon

import (
	"fmt"
	"os"
	"strings"
)

type rawRow map[string]string

type parsedFile struct {
	header []string
	rows   []rawRow
	lines  []int
}

// readCSVFile is a straightforward line-oriented reader used by the original
// implementation. It splits fields on commas.
func readCSVFile(path string, required []string) (*parsedFile, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("%s: %v", path, err)
	}
	text := string(data)
	lines := strings.Split(text, "\n")
	if len(lines) == 0 || strings.TrimSpace(lines[0]) == "" {
		return nil, fmt.Errorf("%s: empty file", path)
	}
	header := strings.Split(lines[0], ",")
	index := map[string]int{}
	for i, name := range header {
		index[name] = i
	}
	for _, col := range required {
		if _, ok := index[col]; !ok {
			return nil, fmt.Errorf("%s: missing required column %s", path, col)
		}
	}
	out := &parsedFile{header: header}
	for i := 1; i < len(lines); i++ {
		line := lines[i]
		if strings.TrimSpace(line) == "" {
			continue
		}
		fields := strings.Split(line, ",")
		if len(fields) < len(header) {
			return nil, fmt.Errorf("%s: line %d: expected %d fields", path, i+1, len(header))
		}
		row := rawRow{}
		for name, idx := range index {
			if idx < len(fields) {
				row[name] = fields[idx]
			}
		}
		out.rows = append(out.rows, row)
		out.lines = append(out.lines, i+1)
	}
	return out, nil
}
