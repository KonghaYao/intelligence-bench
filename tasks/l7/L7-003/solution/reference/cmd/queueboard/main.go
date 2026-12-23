package main

import (
	"context"
	"errors"
	"flag"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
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

	httpServer := &http.Server{
		Addr:    *addr,
		Handler: server.New(st),
	}
	serverErr := make(chan error, 1)
	go func() {
		log.Printf("queueboard listening on %s", *addr)
		serverErr <- httpServer.ListenAndServe()
	}()

	signalCtx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()

	select {
	case err := <-serverErr:
		if err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Fatalf("queueboard: %v", err)
		}
	case <-signalCtx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := httpServer.Shutdown(shutdownCtx); err != nil {
			log.Printf("queueboard: shutdown: %v", err)
		}
		if err := st.Close(); err != nil {
			log.Printf("queueboard: close state: %v", err)
			os.Exit(1)
		}
	}
}
