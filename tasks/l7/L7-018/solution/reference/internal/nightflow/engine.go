package nightflow

import (
	"fmt"
	"math"
	"sort"
)

// PageOutcome records the terminal state of one page for sync/batch output.
type PageOutcome struct {
	Page     int
	Status   string
	Attempts int
	Records  []OutputRecord
}

// WindowSimulation is the full deterministic result for a recording.
type WindowSimulation struct {
	Result  *WindowResult
	Pages   []PageOutcome
	Records []OutputRecord
}

type pageState struct {
	page              Page
	attemptIdx        int
	attempts          int
	readyAtMs         int64
	state             string
	blockedUntilMs    int64
	pendingWaitMs     int64
	prevWasPermanent  bool
	finishMs          int64
	outcomeStatus     string
	outcomeRecords    []OutputRecord
}

type inflightReq struct {
	job              *pageState
	startMs          int64
	doneMs           int64
	resp             Response
	overload         bool
	early            bool
	afterPermanent   bool
	waitMs           int64
	latencyMs        int64
	attemptNumber    int
}

func isPermanentStatus(status int) bool {
	switch status {
	case 400, 401, 403, 404, 410, 422:
		return true
	default:
		return false
	}
}

func round3(v float64) float64 {
	return math.Round(v*1000) / 1000
}

func cfgReferenceDefaults(cfg Config) Config {
	if cfg.MaxConcurrency <= 0 {
		cfg.MaxConcurrency = 6
	}
	if cfg.InitialConcurrency <= 0 {
		cfg.InitialConcurrency = 2
	}
	if cfg.InitialConcurrency > cfg.MaxConcurrency {
		cfg.InitialConcurrency = cfg.MaxConcurrency
	}
	if cfg.MaxAttempts <= 0 {
		cfg.MaxAttempts = 5
	}
	if cfg.BackoffMs <= 0 {
		cfg.BackoffMs = 200
	}
	if cfg.MaxBackoffMs <= 0 {
		cfg.MaxBackoffMs = 4000
	}
	if cfg.BatchPages <= 0 {
		cfg.BatchPages = 1
	}
	return cfg
}

// retryableStatus classifies upstream responses. Permanent client errors are
// never retried; 429, timeouts and 5xx responses are transient.
func retryableStatus(status int, errText string) bool {
	if isPermanentStatus(status) {
		return false
	}
	if status == 0 || status == 429 || status == 408 || status == 425 {
		return true
	}
	if status >= 500 && status < 600 {
		return true
	}
	if errText != "" {
		return true
	}
	return status >= 200 && status < 300
}

// retryWaitMs honors Retry-After when present and otherwise uses capped
// exponential backoff. Jitter is deterministic per page/attempt so replays are
// reproducible while avoiding synchronized retry bursts.
func retryWaitMs(resp Response, attempt int, cfg Config, page int) int64 {
	if resp.RetryAfterMs > 0 {
		jitter := int64((page*37 + attempt*17) % 41)
		return int64(resp.RetryAfterMs) + jitter
	}
	wait := int64(cfg.BackoffMs)
	shift := attempt - 1
	if shift > 5 {
		shift = 5
	}
	wait = wait << uint(shift)
	if wait > int64(cfg.MaxBackoffMs) {
		wait = int64(cfg.MaxBackoffMs)
	}
	jitter := int64((page*29 + attempt*11) % 51)
	return wait + jitter
}

// EvaluateWindow runs the deterministic replay simulation for a window.
func EvaluateWindow(rec *Recording, cfg Config) (*WindowResult, error) {
	sim, err := simulateWindow(rec, cfg)
	if err != nil {
		return nil, err
	}
	return sim.Result, nil
}

func simulateWindow(rec *Recording, cfg Config) (*WindowSimulation, error) {
	if rec == nil {
		return nil, fmt.Errorf("nil recording")
	}
	cfg = cfgReferenceDefaults(cfg)
	budgetMs := int64(rec.BudgetSeconds * 1000)
	if budgetMs <= 0 {
		budgetMs = 3600 * 1000
	}
	if rec.Upstream.MaxConcurrency <= 0 {
		rec.Upstream.MaxConcurrency = 4
	}
	if rec.Upstream.ThrottleLatencyMs <= 0 {
		rec.Upstream.ThrottleLatencyMs = 20
	}
	if rec.Upstream.ThrottleRetryAfterMs <= 0 {
		rec.Upstream.ThrottleRetryAfterMs = 500
	}

	expectedMap := ExpectedRecords(rec)
	expectedByPage := map[int]int{}
	for _, out := range expectedMap {
		expectedByPage[out.Page]++
	}

	sortedPages := append([]Page(nil), rec.Pages...)
	sort.Slice(sortedPages, func(i, j int) bool { return sortedPages[i].Page < sortedPages[j].Page })
	jobs := make([]*pageState, 0, len(sortedPages))
	for _, page := range sortedPages {
		if len(page.Responses) == 0 {
			page.Responses = []Response{{Status: 200, LatencyMs: 0}}
		}
		jobs = append(jobs, &pageState{page: page, state: "ready", readyAtMs: 0})
	}

	limit := cfg.InitialConcurrency
	if limit < 1 {
		limit = 1
	}
	if limit > cfg.MaxConcurrency {
		limit = cfg.MaxConcurrency
	}
	successStreak := 0
	nowMs := int64(0)
	inflight := make([]*inflightReq, 0)
	emittedKeys := map[string]bool{}
	emittedCount := 0
	recordsExpected := len(expectedMap)
	permanentFailures := 0
	retryCount := 0
	totalAttempts := 0
	upstream429 := 0
	upstream5xx := 0
	totalRetryMs := int64(0)
	permanentRetryMs := int64(0)
	invalidRetryMs := int64(0)
	lastEventMs := int64(0)

	remaining := func() int {
		n := 0
		for _, j := range jobs {
			if j.state == "ready" || j.state == "inflight" {
				n++
			}
		}
		return n
	}

	for {
		// Complete every request whose response is due at or before nowMs.
		sort.SliceStable(inflight, func(i, j int) bool {
			if inflight[i].doneMs != inflight[j].doneMs {
				return inflight[i].doneMs < inflight[j].doneMs
			}
			return inflight[i].job.page.Page < inflight[j].job.page.Page
		})
		completed := make([]*inflightReq, 0)
		rest := make([]*inflightReq, 0, len(inflight))
		for _, req := range inflight {
			if req.doneMs <= nowMs {
				completed = append(completed, req)
			} else {
				rest = append(rest, req)
			}
		}
		inflight = rest

		for _, req := range completed {
			job := req.job
			if req.doneMs > lastEventMs {
				lastEventMs = req.doneMs
			}
			status := req.resp.Status
			if req.overload || req.early || status == 429 {
				upstream429++
			} else if status == 0 || (status >= 500 && status < 600) {
				upstream5xx++
			}
			permanent := isPermanentStatus(status)

			if status == 200 && req.resp.Error == "" {
				successStreak++
				if successStreak >= 3 && limit < cfg.MaxConcurrency {
					limit++
					successStreak = 0
				}
				job.state = "done"
				job.finishMs = req.doneMs
				job.outcomeStatus = "ok"
				for _, recItem := range req.resp.Records {
					out := OutputRecord{
						Key:             recItem.Key,
						WindowID:        rec.WindowID,
						Page:            job.page.Page,
						SourceUpdatedAt: recItem.SourceUpdatedAt,
						Payload:         recItem.Payload,
					}
					job.outcomeRecords = append(job.outcomeRecords, out)
					emittedCount++
					if emittedKeys[out.Key] {
						continue
					}
					emittedKeys[out.Key] = true
				}
				continue
			}

			if req.overload {
				successStreak = 0
				if limit > 1 {
					limit--
				}
			} else if status == 429 {
				successStreak = 0
			}
			if retryableStatus(status, req.resp.Error) && job.attempts < cfg.MaxAttempts {
				waitMs := retryWaitMs(req.resp, job.attempts, cfg, job.page.Page)
				job.pendingWaitMs = waitMs
				job.prevWasPermanent = false
				job.readyAtMs = req.doneMs + waitMs
				job.state = "ready"
			} else {
				job.state = "failed"
				job.finishMs = req.doneMs
				if permanent {
					job.outcomeStatus = "permanent_failed"
					permanentFailures++
				} else {
					job.outcomeStatus = "failed"
				}
			}
		}

		if remaining() == 0 {
			break
		}
		if nowMs >= budgetMs {
			break
		}

		// Start as many attempts as the fixed concurrency limit allows.
		for len(inflight) < limit {
			var chosen *pageState
			for _, j := range jobs {
				if j.state == "ready" && j.readyAtMs <= nowMs {
					if chosen == nil || j.page.Page < chosen.page.Page {
						chosen = j
					}
				}
			}
			if chosen == nil {
				break
			}
			chosen.state = "inflight"
			chosen.attempts++
			totalAttempts++
			if chosen.attempts > 1 {
				retryCount++
			}
			overload := len(inflight)+1 > rec.Upstream.MaxConcurrency
			early := !overload && chosen.blockedUntilMs > 0 && nowMs < chosen.blockedUntilMs
			var resp Response
			if overload {
				resp = Response{
					Status:       429,
					LatencyMs:    rec.Upstream.ThrottleLatencyMs,
					RetryAfterMs: rec.Upstream.ThrottleRetryAfterMs,
				}
			} else if early {
				remainingMs := chosen.blockedUntilMs - nowMs
				if remainingMs < 1 {
					remainingMs = 1
				}
				resp = Response{
					Status:       429,
					LatencyMs:    rec.Upstream.ThrottleLatencyMs,
					RetryAfterMs: int(remainingMs),
				}
			} else {
				idx := chosen.attemptIdx
				if idx >= len(chosen.page.Responses) {
					idx = len(chosen.page.Responses) - 1
				}
				resp = chosen.page.Responses[idx]
				chosen.attemptIdx++
			}
			latencyMs := int64(resp.LatencyMs)
			if latencyMs < 1 {
				latencyMs = 1
			}
			if chosen.attempts > 1 {
				totalRetryMs += chosen.pendingWaitMs + latencyMs
				if chosen.prevWasPermanent || early {
					invalidRetryMs += chosen.pendingWaitMs + latencyMs
				}
				if chosen.prevWasPermanent {
					permanentRetryMs += chosen.pendingWaitMs + latencyMs
				}
			}
			chosen.pendingWaitMs = 0
			req := &inflightReq{
				job:            chosen,
				startMs:        nowMs,
				doneMs:         nowMs + latencyMs,
				resp:           resp,
				overload:       overload,
				early:          early,
				afterPermanent: chosen.prevWasPermanent,
				waitMs:         0,
				latencyMs:      latencyMs,
				attemptNumber:  chosen.attempts,
			}
			// Remember the upstream Retry-After cooldown for this page.
			if resp.Status == 429 && resp.RetryAfterMs > 0 && !early {
				until := req.doneMs + int64(resp.RetryAfterMs)
				if until > chosen.blockedUntilMs {
					chosen.blockedUntilMs = until
				}
			}
			inflight = append(inflight, req)
		}

		// Advance the virtual clock to the next completion, retry, or deadline.
		next := int64(-1)
		for _, req := range inflight {
			if req.doneMs > nowMs && (next == -1 || req.doneMs < next) {
				next = req.doneMs
			}
		}
		for _, j := range jobs {
			if j.state == "ready" && j.readyAtMs > nowMs {
				if next == -1 || j.readyAtMs < next {
					next = j.readyAtMs
				}
			}
		}
		if next == -1 || next > budgetMs {
			next = budgetMs
		}
		if next <= nowMs {
			break
		}
		nowMs = next
	}

	// Build per-page outcomes and compute backlog at the deadline.
	pagesOut := make([]PageOutcome, 0, len(jobs))
	allRecords := make([]OutputRecord, 0, emittedCount)
	backlogRecords := 0
	completedAt := int64(0)
	for _, j := range jobs {
		status := j.outcomeStatus
		if status == "" {
			status = "unfinished"
			backlogRecords += expectedByPage[j.page.Page]
		}
		pagesOut = append(pagesOut, PageOutcome{
			Page:     j.page.Page,
			Status:   status,
			Attempts: j.attempts,
			Records:  j.outcomeRecords,
		})
		allRecords = append(allRecords, j.outcomeRecords...)
		if j.finishMs > completedAt {
			completedAt = j.finishMs
		}
	}

	doneAll := remaining() == 0
	missing := recordsExpected - len(emittedKeys)
	if missing < 0 {
		missing = 0
	}
	completed := doneAll && missing == 0
	result := &WindowResult{
		WindowID:               rec.WindowID,
		BudgetSeconds:          rec.BudgetSeconds,
		ElapsedSeconds:         round3(float64(completedAt) / 1000.0),
		Completed:              completed,
		OnTime:                 completed && completedAt <= budgetMs,
		RecordsExpected:        recordsExpected,
		RecordsWritten:         len(emittedKeys),
		MissingRecords:         missing,
		DuplicateRecords:       emittedCount - len(emittedKeys),
		DeadlineBacklogRecords: backlogRecords,
		PermanentRetrySeconds:  round3(float64(permanentRetryMs) / 1000.0),
		InvalidRetrySeconds:    round3(float64(invalidRetryMs) / 1000.0),
		RetryCount:             retryCount,
		TotalAttempts:          totalAttempts,
		Upstream429:            upstream429,
		Upstream5xx:            upstream5xx,
		PermanentFailures:      permanentFailures,
	}
	if !doneAll {
		result.ElapsedSeconds = round3(float64(budgetMs) / 1000.0)
	}
	// total_retry_seconds is tracked under an extra JSON field for reporting.
	result.TotalRetrySeconds = round3(float64(totalRetryMs) / 1000.0)
	return &WindowSimulation{Result: result, Pages: pagesOut, Records: allRecords}, nil
}
