package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"

	"nightflow/internal/nightflow"
)

func usage() {
	fmt.Fprintln(os.Stderr, "usage: nightflow <sync|replay> [flags]")
	fmt.Fprintln(os.Stderr, "  sync   --window ID [--recordings DIR] [--out DIR] [--config FILE] [--resume] [--stop-after-pages N] [--json]")
	fmt.Fprintln(os.Stderr, "  replay [--suite history|variants|all] [--recordings DIR] [--config FILE] [--json]")
}

func printJSON(v interface{}) error {
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	return enc.Encode(v)
}

func cmdSync(args []string) int {
	fs := flag.NewFlagSet("sync", flag.ContinueOnError)
	window := fs.String("window", "", "window id to sync")
	recordings := fs.String("recordings", "replay", "recordings directory")
	outDir := fs.String("out", "", "output directory (default out/<window>)")
	configPath := fs.String("config", "config/nightflow.json", "config file")
	resume := fs.Bool("resume", false, "resume from checkpoint")
	stopAfter := fs.Int("stop-after-pages", 0, "stop after N pages (simulate interruption)")
	asJSON := fs.Bool("json", false, "print JSON summary")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *window == "" {
		fmt.Fprintln(os.Stderr, "sync: --window is required")
		return 2
	}
	cfg, err := nightflow.LoadConfig(*configPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "sync: %v\n", err)
		return 1
	}
	rec, err := nightflow.FindRecording(*recordings, *window)
	if err != nil {
		fmt.Fprintf(os.Stderr, "sync: %v\n", err)
		return 1
	}
	target := *outDir
	if target == "" {
		target = filepath.Join("out", *window)
	}
	summary, err := nightflow.RunWindow(rec, cfg, target, nightflow.Options{
		Resume:         *resume,
		StopAfterPages: *stopAfter,
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "sync: %v\n", err)
		return 1
	}
	if *asJSON {
		if err := printJSON(summary); err != nil {
			fmt.Fprintf(os.Stderr, "sync: %v\n", err)
			return 1
		}
	} else {
		fmt.Printf("window=%s records=%d total=%d completed_through_page=%d batch_index=%d resumed=%v\n",
			summary.WindowID, summary.RecordsWritten, summary.TotalRecords,
			summary.CompletedThroughPage, summary.BatchIndex, summary.Resumed)
	}
	return 0
}

func cmdReplay(args []string) int {
	fs := flag.NewFlagSet("replay", flag.ContinueOnError)
	suite := fs.String("suite", "history", "history, variants, or all")
	recordings := fs.String("recordings", "replay", "recordings directory")
	configPath := fs.String("config", "config/nightflow.json", "config file")
	asJSON := fs.Bool("json", false, "print JSON report")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	cfg, err := nightflow.LoadConfig(*configPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "replay: %v\n", err)
		return 1
	}
	report, err := nightflow.ReplaySuite(*recordings, *suite, cfg)
	if err != nil {
		fmt.Fprintf(os.Stderr, "replay: %v\n", err)
		return 1
	}
	if *asJSON {
		if err := printJSON(report); err != nil {
			fmt.Fprintf(os.Stderr, "replay: %v\n", err)
			return 1
		}
		return 0
	}
	fmt.Printf("suite=%s windows=%d on_time=%d/%d on_time_rate=%.4f backlog=%d missing=%d per_retry_s=%.3f invalid_retry_s=%.3f\n",
		report.Suite, report.Summary.TotalWindows, report.Summary.OnTimeWindows,
		report.Summary.TotalWindows, report.Summary.OnTimeRate,
		report.Summary.DeadlineBacklogRecords, report.Summary.MissingRecords,
		report.Summary.PermanentRetrySeconds, report.Summary.InvalidRetrySeconds)
	for _, w := range report.Windows {
		fmt.Printf("  %s completed=%v on_time=%v elapsed=%.3fs budget=%.3fs records=%d/%d backlog=%d perm_retry=%.3fs invalid_retry=%.3fs retries=%d 429=%d 5xx=%d\n",
			w.WindowID, w.Completed, w.OnTime, w.ElapsedSeconds, w.BudgetSeconds,
			w.RecordsWritten, w.RecordsExpected, w.DeadlineBacklogRecords,
			w.PermanentRetrySeconds, w.InvalidRetrySeconds, w.RetryCount,
			w.Upstream429, w.Upstream5xx)
	}
	return 0
}

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	switch os.Args[1] {
	case "sync":
		os.Exit(cmdSync(os.Args[2:]))
	case "replay":
		os.Exit(cmdReplay(os.Args[2:]))
	case "help", "-h", "--help":
		usage()
	default:
		usage()
		os.Exit(2)
	}
}
