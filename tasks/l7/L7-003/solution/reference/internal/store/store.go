package store

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"
)

const (
	legacyVersion  = 1
	currentVersion = 2
)

var (
	ErrTaskExists   = errors.New("task already exists")
	ErrTaskNotFound = errors.New("task not found")
)

// Task is the JSON representation returned by the HTTP API and stored in state files.
type Task struct {
	ID          string `json:"id"`
	Title       string `json:"title"`
	Status      string `json:"status"`
	CreatedAt   string `json:"created_at"`
	ConfirmedAt string `json:"confirmed_at,omitempty"`
}

type stateDoc struct {
	Version int    `json:"version"`
	Tasks   []Task `json:"tasks"`
}

type legacyTask struct {
	Title       string `json:"title"`
	Status      string `json:"status"`
	CreatedAt   string `json:"created_at"`
	ConfirmedAt string `json:"confirmed_at,omitempty"`
}

type legacyDoc struct {
	Version int                   `json:"version"`
	Tasks   map[string]legacyTask `json:"tasks"`
}

// Store keeps tasks in memory and persists them to a JSON state file.
type Store struct {
	mu      sync.Mutex
	path    string
	tasks   map[string]Task
	order   []string
	lastErr error
}

// Open loads a state file when it exists and returns an empty store otherwise.
// Existing version 1 files are migrated in memory; corrupt or unsupported files
// return an explicit error instead of silently resetting state.
func Open(path string) (*Store, error) {
	st := &Store{
		path:  path,
		tasks: make(map[string]Task),
		order: make([]string, 0),
	}
	data, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return st, nil
		}
		return nil, fmt.Errorf("read state file %q: %w", path, err)
	}
	if len(bytes.TrimSpace(data)) == 0 {
		return nil, fmt.Errorf("state file %q is empty or truncated", path)
	}
	var header struct {
		Version int             `json:"version"`
		Tasks   json.RawMessage `json:"tasks"`
	}
	if err := json.Unmarshal(data, &header); err != nil {
		return nil, fmt.Errorf("parse state file %q: %w", path, err)
	}
	switch header.Version {
	case legacyVersion:
		var doc legacyDoc
		if err := json.Unmarshal(data, &doc); err != nil {
			return nil, fmt.Errorf("parse legacy state file %q: %w", path, err)
		}
		if doc.Tasks == nil {
			return nil, fmt.Errorf("legacy state file %q missing tasks object", path)
		}
		ids := make([]string, 0, len(doc.Tasks))
		for id := range doc.Tasks {
			ids = append(ids, id)
		}
		sort.Slice(ids, func(i, j int) bool {
			a, b := doc.Tasks[ids[i]], doc.Tasks[ids[j]]
			if a.CreatedAt != b.CreatedAt {
				return a.CreatedAt < b.CreatedAt
			}
			return ids[i] < ids[j]
		})
		for _, id := range ids {
			if id == "" {
				return nil, fmt.Errorf("legacy state file %q contains an empty task id", path)
			}
			lt := doc.Tasks[id]
			status := lt.Status
			if status == "" {
				if lt.ConfirmedAt != "" {
					status = "confirmed"
				} else {
					status = "pending"
				}
			}
			st.tasks[id] = Task{
				ID:          id,
				Title:       lt.Title,
				Status:      status,
				CreatedAt:   lt.CreatedAt,
				ConfirmedAt: lt.ConfirmedAt,
			}
			st.order = append(st.order, id)
		}
	case currentVersion:
		var doc stateDoc
		if err := json.Unmarshal(data, &doc); err != nil {
			return nil, fmt.Errorf("parse state file %q: %w", path, err)
		}
		if doc.Tasks == nil {
			return nil, fmt.Errorf("state file %q missing tasks list", path)
		}
		for _, task := range doc.Tasks {
			if task.ID == "" {
				return nil, fmt.Errorf("state file %q contains a task without id", path)
			}
			if _, exists := st.tasks[task.ID]; exists {
				return nil, fmt.Errorf("state file %q contains duplicate task %q", path, task.ID)
			}
			if task.Status == "" {
				task.Status = "pending"
			}
			st.tasks[task.ID] = task
			st.order = append(st.order, task.ID)
		}
	default:
		return nil, fmt.Errorf("unsupported state version %d in %q", header.Version, path)
	}
	return st, nil
}

func (s *Store) saveLocked() error {
	if s.path == "" {
		return errors.New("state path is empty")
	}
	tasks := make([]Task, 0, len(s.order))
	for _, id := range s.order {
		if task, ok := s.tasks[id]; ok {
			tasks = append(tasks, task)
		}
	}
	doc := stateDoc{Version: currentVersion, Tasks: tasks}
	data, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')

	dir := filepath.Dir(s.path)
	info, err := os.Stat(dir)
	if err != nil {
		return fmt.Errorf("state directory %q: %w", dir, err)
	}
	if !info.IsDir() {
		return fmt.Errorf("state directory %q is not a directory", dir)
	}
	tmp, err := os.CreateTemp(dir, ".queueboard-state-*.tmp")
	if err != nil {
		return fmt.Errorf("create temp state file in %q: %w", dir, err)
	}
	tmpName := tmp.Name()
	committed := false
	defer func() {
		if !committed {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("write temp state file: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("sync temp state file: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("close temp state file: %w", err)
	}
	if err := os.Chmod(tmpName, 0644); err != nil {
		return fmt.Errorf("chmod temp state file: %w", err)
	}
	if err := os.Rename(tmpName, s.path); err != nil {
		return fmt.Errorf("replace state file %q: %w", s.path, err)
	}
	committed = true
	if dirHandle, err := os.Open(dir); err == nil {
		_ = dirHandle.Sync()
		_ = dirHandle.Close()
	}
	return nil
}

// Create adds a new pending task and persists it before reporting success.
func (s *Store) Create(id, title string) (Task, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, exists := s.tasks[id]; exists {
		return Task{}, ErrTaskExists
	}
	task := Task{
		ID:        id,
		Title:     title,
		Status:    "pending",
		CreatedAt: time.Now().UTC().Format(time.RFC3339Nano),
	}
	s.tasks[id] = task
	s.order = append(s.order, id)
	if err := s.saveLocked(); err != nil {
		delete(s.tasks, id)
		s.order = s.order[:len(s.order)-1]
		s.lastErr = err
		return Task{}, fmt.Errorf("persist task: %w", err)
	}
	s.lastErr = nil
	return task, nil
}

// Confirm marks a task as confirmed. Repeated confirms are idempotent.
func (s *Store) Confirm(id string) (Task, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	task, ok := s.tasks[id]
	if !ok {
		return Task{}, false, nil
	}
	if task.Status == "confirmed" {
		return task, true, nil
	}
	previous := task
	task.Status = "confirmed"
	task.ConfirmedAt = time.Now().UTC().Format(time.RFC3339Nano)
	s.tasks[id] = task
	if err := s.saveLocked(); err != nil {
		s.tasks[id] = previous
		s.lastErr = err
		return Task{}, true, fmt.Errorf("persist task: %w", err)
	}
	s.lastErr = nil
	return task, true, nil
}

// Get returns a task by id.
func (s *Store) Get(id string) (Task, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	task, ok := s.tasks[id]
	return task, ok
}

// List returns all tasks in insertion order.
func (s *Store) List() []Task {
	s.mu.Lock()
	defer s.mu.Unlock()
	result := make([]Task, 0, len(s.order))
	for _, id := range s.order {
		if task, ok := s.tasks[id]; ok {
			result = append(result, task)
		}
	}
	return result
}

// Save writes the current state atomically to the configured state file.
func (s *Store) Save() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := s.saveLocked(); err != nil {
		s.lastErr = err
		return err
	}
	s.lastErr = nil
	return nil
}

// Health reports the last persistence error, if any.
func (s *Store) Health() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.lastErr
}

// Close is called during normal shutdown. Mutations are persisted synchronously.
func (s *Store) Close() error {
	return nil
}
