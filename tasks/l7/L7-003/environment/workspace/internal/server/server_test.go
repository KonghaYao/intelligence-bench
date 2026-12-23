package server_test

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"

	"queueboard/internal/server"
	"queueboard/internal/store"
)

func newTestServer(t *testing.T) (*httptest.Server, *store.Store) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "state.json")
	st, err := store.Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	ts := httptest.NewServer(server.New(st))
	t.Cleanup(ts.Close)
	return ts, st
}

func doJSON(t *testing.T, method, url string, body interface{}) (int, map[string]interface{}) {
	t.Helper()
	var reader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			t.Fatalf("marshal body: %v", err)
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("request failed: %v", err)
	}
	defer resp.Body.Close()
	payload := map[string]interface{}{}
	data, _ := io.ReadAll(resp.Body)
	if len(bytes.TrimSpace(data)) > 0 {
		if err := json.Unmarshal(data, &payload); err != nil {
			t.Fatalf("decode response %q: %v", string(data), err)
		}
	}
	return resp.StatusCode, payload
}

func TestHealthAndTaskLifecycle(t *testing.T) {
	ts, _ := newTestServer(t)

	status, health := doJSON(t, http.MethodGet, ts.URL+"/healthz", nil)
	if status != http.StatusOK || health["status"] != "ok" {
		t.Fatalf("unexpected health response: status=%d body=%v", status, health)
	}

	status, created := doJSON(t, http.MethodPost, ts.URL+"/tasks", map[string]string{
		"id":    "task-1",
		"title": "Inspect queue",
	})
	if status != http.StatusCreated {
		t.Fatalf("create status=%d body=%v", status, created)
	}
	task := created["task"].(map[string]interface{})
	if task["id"] != "task-1" || task["title"] != "Inspect queue" || task["status"] != "pending" {
		t.Fatalf("unexpected created task: %v", task)
	}

	status, _ = doJSON(t, http.MethodPost, ts.URL+"/tasks", map[string]string{
		"id":    "task-1",
		"title": "Duplicate",
	})
	if status != http.StatusConflict {
		t.Fatalf("expected duplicate create to return 409, got %d", status)
	}

	status, list := doJSON(t, http.MethodGet, ts.URL+"/tasks", nil)
	if status != http.StatusOK {
		t.Fatalf("list status=%d", status)
	}
	tasks := list["tasks"].([]interface{})
	if len(tasks) != 1 {
		t.Fatalf("expected 1 task, got %d", len(tasks))
	}

	status, fetched := doJSON(t, http.MethodGet, ts.URL+"/tasks/task-1", nil)
	if status != http.StatusOK || fetched["task"].(map[string]interface{})["id"] != "task-1" {
		t.Fatalf("unexpected get response: status=%d body=%v", status, fetched)
	}

	status, confirmed := doJSON(t, http.MethodPost, ts.URL+"/tasks/task-1/confirm", nil)
	if status != http.StatusOK {
		t.Fatalf("confirm status=%d body=%v", status, confirmed)
	}
	confirmedTask := confirmed["task"].(map[string]interface{})
	if confirmedTask["status"] != "confirmed" || confirmedTask["confirmed_at"] == nil {
		t.Fatalf("unexpected confirm response: %v", confirmedTask)
	}

	status, _ = doJSON(t, http.MethodGet, ts.URL+"/tasks/missing", nil)
	if status != http.StatusNotFound {
		t.Fatalf("expected 404 for missing task, got %d", status)
	}
	status, _ = doJSON(t, http.MethodPost, ts.URL+"/tasks", map[string]string{"id": ""})
	if status != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid body, got %d", status)
	}
}
