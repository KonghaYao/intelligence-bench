package nightflow

import "time"

// Record is one business record returned by an upstream page.
type Record struct {
	Key             string                 `json:"key"`
	SourceUpdatedAt string                 `json:"source_updated_at,omitempty"`
	Payload         map[string]interface{} `json:"payload,omitempty"`
}

// OutputRecord is the schema written to records.jsonl and batch files.
type OutputRecord struct {
	Key             string                 `json:"key"`
	WindowID        string                 `json:"window_id"`
	Page            int                    `json:"page"`
	SourceUpdatedAt string                 `json:"source_updated_at,omitempty"`
	Payload         map[string]interface{} `json:"payload,omitempty"`
}

// Response is one recorded upstream response.
type Response struct {
	Status       int      `json:"status"`
	Error        string   `json:"error,omitempty"`
	LatencyMs    int      `json:"latency_ms"`
	RetryAfterMs int      `json:"retry_after_ms,omitempty"`
	Records      []Record `json:"records,omitempty"`
}

// Page is one recorded paginated request with its ordered response attempts.
type Page struct {
	Page      int        `json:"page"`
	Responses []Response `json:"responses"`
}

// Upstream describes the recorded upstream throttling envelope.
type Upstream struct {
	MaxConcurrency       int `json:"max_concurrency"`
	ThrottleLatencyMs    int `json:"throttle_latency_ms"`
	ThrottleRetryAfterMs int `json:"throttle_retry_after_ms"`
}

// Recording is one offline-reproducible nightly window.
type Recording struct {
	WindowID      string   `json:"window_id"`
	Night         string   `json:"night,omitempty"`
	BudgetSeconds float64  `json:"budget_seconds"`
	Upstream      Upstream `json:"upstream"`
	Pages         []Page   `json:"pages"`
}

// Config is the nightflow runtime configuration.
type Config struct {
	Version            string `json:"version"`
	MaxConcurrency     int    `json:"max_concurrency"`
	InitialConcurrency int    `json:"initial_concurrency,omitempty"`
	BatchPages         int    `json:"batch_pages"`
	MaxAttempts        int    `json:"max_attempts"`
	BackoffMs          int    `json:"backoff_ms"`
	MaxBackoffMs       int    `json:"max_backoff_ms,omitempty"`
	HonorRetryAfter    bool   `json:"honor_retry_after"`
	RetryAllErrors     bool   `json:"retry_all_errors"`
	BackoffStrategy    string `json:"backoff_strategy,omitempty"`
}

// WindowResult is the deterministic replay result for one window.
type WindowResult struct {
	WindowID              string  `json:"window_id"`
	BudgetSeconds         float64 `json:"budget_seconds"`
	ElapsedSeconds        float64 `json:"elapsed_seconds"`
	Completed             bool    `json:"completed"`
	OnTime                bool    `json:"on_time"`
	RecordsExpected       int     `json:"records_expected"`
	RecordsWritten        int     `json:"records_written"`
	MissingRecords        int     `json:"missing_records"`
	DuplicateRecords      int     `json:"duplicate_records"`
	DeadlineBacklogRecords int    `json:"deadline_backlog_records"`
	PermanentRetrySeconds float64 `json:"permanent_retry_seconds"`
	InvalidRetrySeconds   float64 `json:"invalid_retry_seconds"`
	TotalRetrySeconds     float64 `json:"total_retry_seconds"`
	RetryCount            int     `json:"retry_count"`
	TotalAttempts         int     `json:"total_attempts"`
	Upstream429           int     `json:"upstream_429_count"`
	Upstream5xx           int     `json:"upstream_5xx_count"`
	PermanentFailures     int     `json:"permanent_failures"`
}

// ReplayReport is the JSON document produced by the replay command.
type ReplayReport struct {
	Suite   string         `json:"suite"`
	Windows []WindowResult `json:"windows"`
	Summary ReplaySummary  `json:"summary"`
}

// ReplaySummary aggregates window results for a suite.
type ReplaySummary struct {
	TotalWindows           int     `json:"total_windows"`
	CompletedWindows       int     `json:"completed_windows"`
	OnTimeWindows          int     `json:"on_time_windows"`
	OnTimeRate             float64 `json:"on_time_rate"`
	DeadlineBacklogRecords int     `json:"deadline_backlog_records"`
	InvalidRetrySeconds    float64 `json:"invalid_retry_seconds"`
	PermanentRetrySeconds  float64 `json:"permanent_retry_seconds"`
	TotalRetrySeconds      float64 `json:"total_retry_seconds"`
	MissingRecords         int     `json:"missing_records"`
	DuplicateRecords       int     `json:"duplicate_records"`
}

// Checkpoint is the on-disk resume state. version 1 is the legacy format.
type Checkpoint struct {
	WindowID             string `json:"window_id"`
	CompletedThroughPage int    `json:"completed_through_page"`
	BatchIndex           int    `json:"batch_index"`
	RecordCount          int    `json:"record_count"`
	UpdatedAt            string `json:"updated_at"`
	Version              int    `json:"version"`
	CompletedPages       []int  `json:"completed_pages,omitempty"`
}

// Options controls a sync run.
type Options struct {
	Resume         bool
	StopAfterPages int
}

// SyncSummary describes the result of the sync command.
type SyncSummary struct {
	WindowID             string `json:"window_id"`
	RecordsWritten       int    `json:"records_written"`
	TotalRecords         int    `json:"total_records"`
	CompletedThroughPage int    `json:"completed_through_page"`
	BatchIndex           int    `json:"batch_index"`
	RecordCount          int    `json:"record_count"`
	Resumed              bool   `json:"resumed"`
}

func logicalUpdatedAt(night string) string {
	if night == "" {
		return "1970-01-01T06:00:00Z"
	}
	t, err := time.Parse("2006-01-02", night)
	if err != nil {
		return night
	}
	return t.Format("2006-01-02") + "T06:00:00Z"
}
