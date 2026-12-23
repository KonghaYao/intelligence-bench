package store

import (
	"encoding/json"
	"errors"
	"os"
	"time"
)

const currentVersion = 2

var (
	ErrTaskExists = errors.New("task already exists")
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

// Store keeps tasks in memory and persists them to a JSON state file.
type Store struct {
	path  string
	tasks map[string]Task
	order []string
}

// Open loads a state file when it exists and returns an empty store otherwise.
func Open(path string) (*Store, error) {
	st := &Store{
		path:  path,
		tasks: make(map[string]Task),
		order: make([]string, 0),
	}
	data, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return st, nil
		}
		return st, nil
	}
	var doc stateDoc
	if err := json.Unmarshal(data, &doc); err != nil {
		return st, nil
	}
	if doc.Version != currentVersion {
		return st, nil
	}
	for _, task := range doc.Tasks {
		if task.ID == "" {
			continue
		}
		if _, exists := st.tasks[task.ID]; exists {
			continue
		}
		if task.Status == "" {
			task.Status = "pending"
		}
		st.tasks[task.ID] = task
		st.order = append(st.order, task.ID)
	}
	return st, nil
}

// Create adds a new pending task with the given id and title.
func (s *Store) Create(id, title string) (Task, error) {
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
	return task, nil
}

// Confirm marks a task as confirmed.
func (s *Store) Confirm(id string) (Task, bool, error) {
	task, ok := s.tasks[id]
	if !ok {
		return Task{}, false, nil
	}
	task.Status = "confirmed"
	task.ConfirmedAt = time.Now().UTC().Format(time.RFC3339Nano)
	s.tasks[id] = task
	return task, true, nil
}

// Get returns a task by id.
func (s *Store) Get(id string) (Task, bool) {
	task, ok := s.tasks[id]
	return task, ok
}

// List returns all tasks in insertion order.
func (s *Store) List() []Task {
	result := make([]Task, 0, len(s.order))
	for _, id := range s.order {
		if task, ok := s.tasks[id]; ok {
			result = append(result, task)
		}
	}
	return result
}

// Save writes the current state to the configured state file.
func (s *Store) Save() error {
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
	return os.WriteFile(s.path, data, 0644)
}

// Close is called during normal shutdown.
func (s *Store) Close() error {
	return nil
}
