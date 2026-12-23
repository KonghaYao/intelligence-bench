package main

import (
	"flag"
	"fmt"
	"os"
	"strings"

	"ledgerloop/internal/recon"
)

type multiFlag []string

func (m *multiFlag) String() string {
	return strings.Join(*m, ",")
}

func (m *multiFlag) Set(value string) error {
	*m = append(*m, value)
	return nil
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: ledgerloop reconcile --month YYYY-MM --settlement FILE... --ledger FILE... --output REPORT.json [--state-dir DIR]")
}

func main() {
	args := os.Args[1:]
	if len(args) == 0 || args[0] != "reconcile" {
		usage()
		os.Exit(2)
	}
	fs := flag.NewFlagSet("reconcile", flag.ContinueOnError)
	fs.SetOutput(os.Stderr)
	var month, output, stateDir string
	var settlements, ledgers multiFlag
	fs.StringVar(&month, "month", "", "target month YYYY-MM")
	fs.Var(&settlements, "settlement", "settlement CSV file (repeatable)")
	fs.Var(&ledgers, "ledger", "ledger CSV file (repeatable)")
	fs.StringVar(&output, "output", "", "output report JSON path")
	fs.StringVar(&stateDir, "state-dir", "", "optional checkpoint directory")
	if err := fs.Parse(args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		os.Exit(2)
	}
	if fs.NArg() != 0 {
		fmt.Fprintf(os.Stderr, "error: unexpected arguments: %v\n", fs.Args())
		os.Exit(2)
	}
	if month == "" || output == "" || len(settlements) == 0 || len(ledgers) == 0 {
		usage()
		os.Exit(2)
	}
	opts := recon.Options{
		Month:           month,
		SettlementFiles: []string(settlements),
		LedgerFiles:     []string(ledgers),
		OutputPath:      output,
		StateDir:        stateDir,
	}
	code, err := recon.Run(opts)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		if code == 0 {
			code = 2
		}
		os.Exit(code)
	}
	os.Exit(code)
}
