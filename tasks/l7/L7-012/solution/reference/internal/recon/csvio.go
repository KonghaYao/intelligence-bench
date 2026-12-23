package recon

import (
	"bufio"
	"encoding/csv"
	"errors"
	"fmt"
	"io"
	"os"
)

// readCSVStream parses a UTF-8 CSV file (optional BOM, LF/CRLF, RFC4180 quoting)
// one record at a time without loading the whole file into memory.
func readCSVStream(path string, required []string, onRow func(line int, values map[string]string) error) error {
	file, err := os.Open(path)
	if err != nil {
		return fmt.Errorf("%s: %v", path, err)
	}
	defer file.Close()

	reader := bufio.NewReaderSize(file, 256*1024)
	if peek, err := reader.Peek(3); err == nil && len(peek) == 3 &&
		peek[0] == 0xEF && peek[1] == 0xBB && peek[2] == 0xBF {
		if _, err := reader.Discard(3); err != nil {
			return fmt.Errorf("%s: %v", path, err)
		}
	}

	csvReader := csv.NewReader(reader)
	csvReader.FieldsPerRecord = -1
	csvReader.LazyQuotes = false

	header, err := csvReader.Read()
	if err != nil {
		if err == io.EOF {
			return fmt.Errorf("%s:1: empty file", path)
		}
		return csvError(path, err)
	}
	if len(header) == 0 {
		return fmt.Errorf("%s:1: empty header", path)
	}
	index := make(map[string]int, len(header))
	for i, name := range header {
		if _, exists := index[name]; exists {
			return fmt.Errorf("%s:1: duplicate column: %s", path, name)
		}
		index[name] = i
	}
	for _, column := range required {
		if _, ok := index[column]; !ok {
			return fmt.Errorf("%s:1: missing required column: %s", path, column)
		}
	}

	for {
		record, err := csvReader.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			return csvError(path, err)
		}
		line, _ := csvReader.FieldPos(0)
		if len(record) != len(header) {
			return fmt.Errorf("%s:%d: expected %d fields, got %d", path, line, len(header), len(record))
		}
		values := make(map[string]string, len(record))
		for i, name := range header {
			values[name] = record[i]
		}
		if err := onRow(line, values); err != nil {
			return err
		}
	}
	return nil
}

func csvError(path string, err error) error {
	var parseErr *csv.ParseError
	if errors.As(err, &parseErr) {
		return fmt.Errorf("%s:%d: %v", path, parseErr.Line, parseErr.Err)
	}
	return fmt.Errorf("%s: %v", path, err)
}
