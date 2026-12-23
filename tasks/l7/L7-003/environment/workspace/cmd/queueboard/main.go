package main

import (
	"flag"
	"log"
	"net/http"
	"time"

	"queueboard/internal/server"
	"queueboard/internal/store"
)

func main() {
	addr := flag.String("addr", "127.0.0.1:8080", "HTTP listen address")
	statePath := flag.String("state", "state.json", "path to state file")
	flag.Parse()

	st, err := store.Open(*statePath)
	if err != nil {
		log.Fatalf("queueboard: open state: %v", err)
	}

	go func() {
		ticker := time.NewTicker(2 * time.Second)
		defer ticker.Stop()
		for range ticker.C {
			_ = st.Save()
		}
	}()

	httpServer := &http.Server{
		Addr:    *addr,
		Handler: server.New(st),
	}
	log.Printf("queueboard listening on %s", *addr)
	if err := httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatalf("queueboard: %v", err)
	}
}
