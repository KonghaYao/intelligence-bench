package store_test

import (
	"errors"
	"path/filepath"
	"testing"

	"queueboard/internal/store"
)

func TestStoreRoundTrip(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	st, err := store.Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	task, err := st.Create("t-1", "First task")
	if err != nil {
		t.Fatalf("Create: %v", err)
	}
	if task.ID != "t-1" || task.Title != "First task" || task.Status != "pending" {
		t.Fatalf("unexpected task: %+v", task)
	}
	if task.CreatedAt == "" {
		t.Fatalf("expected created_at to be set")
	}
	if err := st.Save(); err != nil {
		t.Fatalf("Save: %v", err)
	}

	reopened, err := store.Open(path)
	if err != nil {
		t.Fatalf("reopen: %v", err)
	}
	list := reopened.List()
	if len(list) != 1 || list[0].ID != "t-1" || list[0].Status != "pending" {
		t.Fatalf("unexpected list after reopen: %+v", list)
	}

	confirmed, found, err := reopened.Confirm("t-1")
	if err != nil || !found {
		t.Fatalf("Confirm: found=%v err=%v", found, err)
	}
	if confirmed.Status != "confirmed" || confirmed.ConfirmedAt == "" {
		t.Fatalf("unexpected confirmed task: %+v", confirmed)
	}
	if err := reopened.Save(); err != nil {
		t.Fatalf("Save after confirm: %v", err)
	}

	again, err := store.Open(path)
	if err != nil {
		t.Fatalf("reopen after confirm: %v", err)
	}
	final, ok := again.Get("t-1")
	if !ok || final.Status != "confirmed" || final.ConfirmedAt != confirmed.ConfirmedAt {
		t.Fatalf("unexpected persisted task: %+v", final)
	}
}

func TestStoreDuplicateAndMissing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	st, err := store.Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	if _, err := st.Create("dup", "One"); err != nil {
		t.Fatalf("Create: %v", err)
	}
	if _, err := st.Create("dup", "Two"); !errors.Is(err, store.ErrTaskExists) {
		t.Fatalf("expected ErrTaskExists, got %v", err)
	}
	if _, found, err := st.Confirm("missing"); err != nil || found {
		t.Fatalf("expected missing task, found=%v err=%v", found, err)
	}
	if _, ok := st.Get("missing"); ok {
		t.Fatalf("expected missing task lookup to fail")
	}
	if got := st.List(); len(got) != 1 || got[0].Title != "One" {
		t.Fatalf("unexpected list: %+v", got)
	}
}
