package nightflow

import (
	"fmt"
	"math"
)

func round4(v float64) float64 {
	return math.Round(v*10000) / 10000
}

// ReplaySuite evaluates every recording in a suite with the given config.
func ReplaySuite(baseDir, suite string, cfg Config) (*ReplayReport, error) {
	recordings, err := LoadSuite(baseDir, suite)
	if err != nil {
		return nil, err
	}
	report := &ReplayReport{Suite: suite, Windows: make([]WindowResult, 0, len(recordings))}
	var invalidRetry, permanentRetry, totalRetry float64
	for _, rec := range recordings {
		res, err := EvaluateWindow(rec, cfg)
		if err != nil {
			return nil, fmt.Errorf("window %s: %w", rec.WindowID, err)
		}
		report.Windows = append(report.Windows, *res)
		report.Summary.TotalWindows++
		if res.Completed {
			report.Summary.CompletedWindows++
		}
		if res.OnTime {
			report.Summary.OnTimeWindows++
		}
		report.Summary.DeadlineBacklogRecords += res.DeadlineBacklogRecords
		report.Summary.MissingRecords += res.MissingRecords
		report.Summary.DuplicateRecords += res.DuplicateRecords
		invalidRetry += res.InvalidRetrySeconds
		permanentRetry += res.PermanentRetrySeconds
		totalRetry += res.TotalRetrySeconds
	}
	if report.Summary.TotalWindows > 0 {
		report.Summary.OnTimeRate = round4(float64(report.Summary.OnTimeWindows) / float64(report.Summary.TotalWindows))
	}
	report.Summary.InvalidRetrySeconds = round3(invalidRetry)
	report.Summary.PermanentRetrySeconds = round3(permanentRetry)
	report.Summary.TotalRetrySeconds = round3(totalRetry)
	return report, nil
}
