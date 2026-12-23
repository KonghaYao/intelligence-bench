package server_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"queueboard/internal/server"
	"queueboard/internal/store"
)

func regressionServer(t *testing.T, statePath string) *httptest.Server {
	t.Helper()
	st, err := store.Open(statePath)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	ts := httptest.NewServer(server.New(st))
	t.Cleanup(ts.Close)
	return ts
}

func regressionRequest(client *http.Client, method, url string, body interface{}) (int, map[string]interface{}, error) {
	var reader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return 0, nil, err
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		return 0, nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	payload := map[string]interface{}{}
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		return resp.StatusCode, nil, err
	}
	if len(bytes.TrimSpace(data)) > 0 {
		if err := json.Unmarshal(data, &payload); err != nil {
			return resp.StatusCode, nil, err
		}
	}
	return resp.StatusCode, payload, nil
}

func TestRegressionConcurrentCreateAndConfirmConsistency(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	ts := regressionServer(t, path)
	client := &http.Client{Timeout: 10 * time.Second}
	const total = 50

	var wg sync.WaitGroup
	var failureMu sync.Mutex
	var failures []string
	record := func(msg string) {
		failureMu.Lock()
		failures = append(failures, msg)
		failureMu.Unlock()
	}

	for i := 0; i < total; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			id := fmt.Sprintf("concurrent-%02d", i)
			status, payload, err := regressionRequest(client, http.MethodPost, ts.URL+"/tasks", map[string]string{
				"id":    id,
				"title": fmt.Sprintf("Concurrent task %d", i),
			})
			if err != nil {
				record(fmt.Sprintf("create %s: %v", id, err))
				return
			}
			if status != http.StatusCreated {
				record(fmt.Sprintf("create %s status=%d body=%v", id, status, payload))
			}
		}(i)
	}
	wg.Wait()

	for i := 0; i < total; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			id := fmt.Sprintf("concurrent-%02d", i)
			status, payload, err := regressionRequest(client, http.MethodPost, ts.URL+"/tasks/"+id+"/confirm", nil)
			if err != nil {
				record(fmt.Sprintf("confirm %s: %v", id, err))
				return
			}
			if status != http.StatusOK {
				record(fmt.Sprintf("confirm %s status=%d body=%v", id, status, payload))
				return
			}
			task, _ := payload["task"].(map[string]interface{})
			if task == nil || task["status"] != "confirmed" {
				record(fmt.Sprintf("confirm %s unexpected body=%v", id, payload))
			}
		}(i)
	}
	wg.Wait()

	if len(failures) > 0 {
		t.Fatalf("concurrent request failures: %d (first: %s)", len(failures), failures[0])
	}

	status, listing, err := regressionRequest(client, http.MethodGet, ts.URL+"/tasks", nil)
	if err != nil || status != http.StatusOK {
		t.Fatalf("list failed: status=%d err=%v", status, err)
	}
	rawTasks, _ := listing["tasks"].([]interface{})
	if len(rawTasks) != total {
		t.Fatalf("expected %d tasks, got %d", total, len(rawTasks))
	}
	seen := make(map[string]bool, total)
	confirmed := 0
	for _, raw := range rawTasks {
		task, ok := raw.(map[string]interface{})
		if !ok {
			t.Fatalf("unexpected task payload: %v", raw)
		}
		id, _ := task["id"].(string)
		if seen[id] {
			t.Fatalf("duplicate task id in listing: %s", id)
		}
		seen[id] = true
		if task["status"] == "confirmed" {
			confirmed++
		}
	}
	if confirmed != total {
		t.Fatalf("expected %d confirmed tasks, got %d", total, confirmed)
	}

	persisted, err := store.Open(path)
	if err != nil {
		t.Fatalf("reopen persisted state: %v", err)
	}
	if got := len(persisted.List()); got != total {
		t.Fatalf("expected %d persisted tasks, got %d", total, got)
	}
}

func TestRegressionDuplicateConfirmIsIdempotent(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	ts := regressionServer(t, path)
	client := &http.Client{Timeout: 5 * time.Second}

	status, _, err := regressionRequest(client, http.MethodPost, ts.URL+"/tasks", map[string]string{
		"id":    "idem-1",
		"title": "Idempotent confirm",
	})
	if err != nil || status != http.StatusCreated {
		t.Fatalf("create failed: status=%d err=%v", status, err)
	}
	status, firstBody, err := regressionRequest(client, http.MethodPost, ts.URL+"/tasks/idem-1/confirm", nil)
	if err != nil || status != http.StatusOK {
		t.Fatalf("first confirm failed: status=%d err=%v", status, err)
	}
	firstTask, _ := firstBody["task"].(map[string]interface{})
	firstAt, _ := firstTask["confirmed_at"].(string)
	if firstAt == "" {
		t.Fatalf("first confirm missing confirmed_at: %v", firstBody)
	}
	time.Sleep(3 * time.Millisecond)
	status, secondBody, err := regressionRequest(client, http.MethodPost, ts.URL+"/tasks/idem-1/confirm", nil)
	if err != nil || status != http.StatusOK {
		t.Fatalf("second confirm failed: status=%d err=%v", status, err)
	}
	secondTask, _ := secondBody["task"].(map[string]interface{})
	secondAt, _ := secondTask["confirmed_at"].(string)
	if secondAt != firstAt {
		t.Fatalf("duplicate confirm changed confirmed_at: %q -> %q", firstAt, secondAt)
	}
}

func TestRegressionCorruptStateFileIsRejected(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	if err := os.WriteFile(path, []byte(`{"version":2,"tasks":[{"id":"truncated"`), 0644); err != nil {
		t.Fatalf("write corrupt state: %v", err)
	}
	if _, err := store.Open(path); err == nil {
		t.Fatalf("corrupt state file was silently accepted")
	}
}

func TestRegressionLegacyVersionOneStateIsReadable(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	legacy := `{
  "version": 1,
  "tasks": {
    "legacy-1": {"title": "Legacy pending", "status": "pending", "created_at": "2024-01-02T03:04:05Z"},
    "legacy-2": {"title": "Legacy done", "status": "confirmed", "created_at": "2024-01-02T03:05:00Z", "confirmed_at": "2024-01-02T03:06:00Z"}
  }
}`
	if err := os.WriteFile(path, []byte(legacy), 0644); err != nil {
		t.Fatalf("write legacy state: %v", err)
	}
	st, err := store.Open(path)
	if err != nil {
		t.Fatalf("Open legacy state: %v", err)
	}
	list := st.List()
	if len(list) != 2 {
		t.Fatalf("expected 2 legacy tasks, got %d", len(list))
	}
	byID := make(map[string]store.Task, len(list))
	for _, task := range list {
		byID[task.ID] = task
	}
	if byID["legacy-1"].Status != "pending" || byID["legacy-1"].Title != "Legacy pending" {
		t.Fatalf("unexpected legacy pending task: %+v", byID["legacy-1"])
	}
	if byID["legacy-2"].Status != "confirmed" || byID["legacy-2"].ConfirmedAt != "2024-01-02T03:06:00Z" {
		t.Fatalf("unexpected legacy confirmed task: %+v", byID["legacy-2"])
	}
	if _, found, err := st.Confirm("legacy-1"); err != nil || !found {
		t.Fatalf("Confirm legacy task: found=%v err=%v", found, err)
	}
	reopened, err := store.Open(path)
	if err != nil {
		t.Fatalf("reopen migrated state: %v", err)
	}
	if len(reopened.List()) != 2 {
		t.Fatalf("migrated state lost tasks")
	}
}

func TestRegressionPersistFailureIsExposedAndNotAccepted(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "state-dir")
	if err := os.MkdirAll(dir, 0755); err != nil {
		t.Fatalf("mkdir state dir: %v", err)
	}
	path := filepath.Join(dir, "state.json")
	if err := os.WriteFile(path, []byte(`{"version":2,"tasks":[]}`), 0644); err != nil {
		t.Fatalf("write initial state: %v", err)
	}
	ts := regressionServer(t, path)
	client := &http.Client{Timeout: 5 * time.Second}

	moved := dir + "-moved"
	if err := os.Rename(dir, moved); err != nil {
		t.Fatalf("rename state dir: %v", err)
	}
	if err := os.WriteFile(dir, []byte("blocked"), 0644); err != nil {
		t.Fatalf("block state dir: %v", err)
	}

	status, payload, err := regressionRequest(client, http.MethodPost, ts.URL+"/tasks", map[string]string{
		"id":    "blocked-1",
		"title": "Blocked by storage",
	})
	if err != nil {
		t.Fatalf("create request failed: %v", err)
	}
	if status < 500 {
		t.Fatalf("expected 5xx when state cannot be persisted, got %d body=%v", status, payload)
	}

	healthStatus, health, err := regressionRequest(client, http.MethodGet, ts.URL+"/healthz", nil)
	if err != nil {
		t.Fatalf("health request failed: %v", err)
	}
	if healthStatus < 500 || health["status"] == "ok" {
		t.Fatalf("health did not expose storage failure: status=%d body=%v", healthStatus, health)
	}

	status, listing, err := regressionRequest(client, http.MethodGet, ts.URL+"/tasks", nil)
	if err != nil || status != http.StatusOK {
		t.Fatalf("list failed: status=%d err=%v", status, err)
	}
	tasks, _ := listing["tasks"].([]interface{})
	if len(tasks) != 0 {
		t.Fatalf("failed persist must not accept task: %v", listing)
	}
}

func TestRegressionMutationsPersistWithoutExplicitSave(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	st, err := store.Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	if _, err := st.Create("auto-1", "Auto persisted"); err != nil {
		t.Fatalf("Create: %v", err)
	}
	if _, found, err := st.Confirm("auto-1"); err != nil || !found {
		t.Fatalf("Confirm: found=%v err=%v", found, err)
	}
	reopened, err := store.Open(path)
	if err != nil {
		t.Fatalf("reopen: %v", err)
	}
	list := reopened.List()
	if len(list) != 1 || list[0].ID != "auto-1" || list[0].Status != "confirmed" {
		t.Fatalf("accepted task was not persisted before returning: %+v", list)
	}
}
