package recon

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func writeBytes(t *testing.T, dir, name string, data []byte) string {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, data, 0644); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
	return path
}

func readReport(t *testing.T, path string) Report {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read report: %v", err)
	}
	var report Report
	if err := json.Unmarshal(data, &report); err != nil {
		t.Fatalf("parse report: %v", err)
	}
	return report
}

func TestBOMCRLFQuotedCSV(t *testing.T) {
	dir := t.TempDir()
	settlementText := "batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\r\n" +
		"B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00+02:00,\"note, with comma and \"\"quotes\"\"\nsecond line\"\r\n" +
		"B1,TX-2,20.00,0.60,19.40,USD,2025-02-11T10:00:00Z,\r\n"
	ledgerText := "batch_id,transaction_id,amount,currency,occurred_at,description\r\n" +
		"B1,TX-1,9.70,USD,2025-02-10T08:00:00Z,\"note, with comma and \"\"quotes\"\"\nsecond line\"\r\n" +
		"B1,TX-2,19.40,USD,2025-02-11T10:00:00Z,\r\n"
	settlement := writeBytes(t, dir, "settlement.csv", append([]byte{0xEF, 0xBB, 0xBF}, []byte(settlementText)...))
	ledger := writeBytes(t, dir, "ledger.csv", append([]byte{0xEF, 0xBB, 0xBF}, []byte(ledgerText)...))
	out := filepath.Join(dir, "report.json")
	code, err := Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{settlement},
		LedgerFiles:     []string{ledger},
		OutputPath:      out,
	})
	if err != nil {
		t.Fatalf("Run error: %v", err)
	}
	if code != 0 {
		t.Fatalf("code = %d, want 0", code)
	}
	report := readReport(t, out)
	if report.Summary.Matched != 2 || report.Summary.DifferencesTotal != 0 || !report.Summary.Balanced {
		t.Fatalf("unexpected summary: %+v", report.Summary)
	}
	if report.Summary.SettlementRows != 2 || report.Summary.LedgerRows != 2 {
		t.Fatalf("unexpected row counts: %+v", report.Summary)
	}
}

func TestExactDecimalAmounts(t *testing.T) {
	for _, tc := range []struct {
		in   string
		want int64
	}{
		{"19.40", 1940},
		{"0.29", 29},
		{"1234567.89", 123456789},
		{"-0.50", -50},
	} {
		got, err := ParseAmountCents(tc.in)
		if err != nil {
			t.Fatalf("ParseAmountCents(%q): %v", tc.in, err)
		}
		if got != tc.want {
			t.Fatalf("ParseAmountCents(%q) = %d, want %d", tc.in, got, tc.want)
		}
	}
	for _, bad := range []string{"12.3", "12.345", "abc", "", "1,00"} {
		if _, err := ParseAmountCents(bad); err == nil {
			t.Fatalf("ParseAmountCents(%q) should fail", bad)
		}
	}

	dir := t.TempDir()
	settlement := writeBytes(t, dir, "settlement.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-1,20.00,0.60,19.40,USD,2025-02-10T10:00:00Z,mismatch\n"+
			"B1,TX-2,0.59,0.30,0.29,USD,2025-02-10T11:00:00Z,only settlement\n"))
	ledger := writeBytes(t, dir, "ledger.csv", []byte(
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
			"B1,TX-1,19.50,USD,2025-02-10T10:00:00Z,mismatch\n"))
	out := filepath.Join(dir, "report.json")
	code, err := Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{settlement},
		LedgerFiles:     []string{ledger},
		OutputPath:      out,
	})
	if err != nil {
		t.Fatalf("Run error: %v", err)
	}
	if code != 1 {
		t.Fatalf("code = %d, want 1", code)
	}
	report := readReport(t, out)
	amounts := map[string]string{}
	for _, diff := range report.Differences {
		amounts[diff.TransactionID+":"+diff.Kind] = diff.SettlementAmount
	}
	if amounts["TX-1:amount_mismatch"] != "19.40" {
		t.Fatalf("settlement amount formatting mismatch: %+v", amounts)
	}
	if amounts["TX-2:only_in_settlement"] != "0.29" {
		t.Fatalf("settlement amount formatting mismatch: %+v", amounts)
	}
}

func TestTimezoneMonthAttribution(t *testing.T) {
	dir := t.TempDir()
	settlement := writeBytes(t, dir, "settlement.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-TZ,10.00,0.30,9.70,USD,2025-01-31T23:30:00-05:00,cross month\n"))
	ledger := writeBytes(t, dir, "ledger.csv", []byte(
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
			"B1,TX-TZ,9.70,USD,2025-02-01T04:30:00Z,cross month\n"))

	febOut := filepath.Join(dir, "feb.json")
	code, err := Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{settlement},
		LedgerFiles:     []string{ledger},
		OutputPath:      febOut,
	})
	if err != nil {
		t.Fatalf("Run feb error: %v", err)
	}
	if code != 0 {
		t.Fatalf("feb code = %d, want 0", code)
	}
	report := readReport(t, febOut)
	if report.Summary.Matched != 1 || report.Summary.OutOfMonthRows != 0 || !report.Summary.Balanced {
		t.Fatalf("feb summary unexpected: %+v", report.Summary)
	}

	janOut := filepath.Join(dir, "jan.json")
	code, err = Run(Options{
		Month:           "2025-01",
		SettlementFiles: []string{settlement},
		LedgerFiles:     []string{ledger},
		OutputPath:      janOut,
	})
	if err != nil {
		t.Fatalf("Run jan error: %v", err)
	}
	if code != 0 {
		t.Fatalf("jan code = %d, want 0", code)
	}
	report = readReport(t, janOut)
	if report.Summary.OutOfMonthRows != 2 || report.Summary.DifferencesTotal != 0 || !report.Summary.Balanced {
		t.Fatalf("jan summary unexpected: %+v", report.Summary)
	}
}

func TestDuplicateRowsAndConflicts(t *testing.T) {
	dir := t.TempDir()
	settlement := writeBytes(t, dir, "settlement_a.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,payment\n"+
			"B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,payment\n"+
			"B1,TX-2,20.00,0.60,19.40,USD,2025-02-10T11:00:00Z,payment\n"))
	duplicateBatch := writeBytes(t, dir, "settlement_b.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,payment\n"))
	ledger := writeBytes(t, dir, "ledger.csv", []byte(
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
			"B1,TX-1,9.70,USD,2025-02-10T10:00:00Z,payment\n"+
			"B1,TX-2,19.40,USD,2025-02-10T11:00:00Z,payment\n"))
	out := filepath.Join(dir, "report.json")
	code, err := Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{settlement, duplicateBatch},
		LedgerFiles:     []string{ledger},
		OutputPath:      out,
	})
	if err != nil {
		t.Fatalf("Run error: %v", err)
	}
	if code != 0 {
		t.Fatalf("code = %d, want 0", code)
	}
	report := readReport(t, out)
	if report.Summary.Matched != 2 || report.Summary.SettlementRows != 4 {
		t.Fatalf("unexpected summary: %+v", report.Summary)
	}
	if report.Summary.DuplicateRowsIgnored != 2 {
		t.Fatalf("duplicate_rows_ignored = %d, want 2", report.Summary.DuplicateRowsIgnored)
	}

	conflict := writeBytes(t, dir, "settlement_c.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-2,20.00,0.60,19.41,USD,2025-02-10T11:00:00Z,payment\n"))
	out2 := filepath.Join(dir, "report_conflict.json")
	code, err = Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{settlement, duplicateBatch, conflict},
		LedgerFiles:     []string{ledger},
		OutputPath:      out2,
	})
	if err != nil {
		t.Fatalf("Run conflict error: %v", err)
	}
	if code != 1 {
		t.Fatalf("conflict code = %d, want 1", code)
	}
	report = readReport(t, out2)
	if report.Summary.DuplicateConflicts != 1 || report.Summary.DuplicateRowsIgnored != 2 {
		t.Fatalf("unexpected duplicate summary: %+v", report.Summary)
	}
	found := false
	for _, diff := range report.Differences {
		if diff.Kind == "duplicate_conflict" && diff.TransactionID == "TX-2" {
			found = true
			if diff.SettlementAmount != "19.40" {
				t.Fatalf("canonical amount not kept: %+v", diff)
			}
			if !strings.HasSuffix(diff.Source, "settlement_c.csv:2") {
				t.Fatalf("unexpected conflict source: %s", diff.Source)
			}
		}
	}
	if !found {
		t.Fatalf("missing duplicate_conflict difference: %+v", report.Differences)
	}
}

func TestInputValidationLineNumbersAndOutputPreserved(t *testing.T) {
	dir := t.TempDir()
	ledger := writeBytes(t, dir, "ledger.csv", []byte(
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
			"B1,TX-1,10.00,USD,2025-02-10T10:00:00Z,ok\n"))

	badAmount := writeBytes(t, dir, "bad_amount.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,first\n"+
			"B1,TX-2,12.345,0.30,12.00,USD,2025-02-10T11:00:00Z,bad amount\n"))
	sentinel := []byte("OLD-REPORT")
	out := writeBytes(t, dir, "report.json", sentinel)
	code, err := Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{badAmount},
		LedgerFiles:     []string{ledger},
		OutputPath:      out,
	})
	if code != 2 || err == nil {
		t.Fatalf("bad amount: code=%d err=%v, want code 2 with error", code, err)
	}
	if !strings.Contains(err.Error(), badAmount+":3:") || !strings.Contains(err.Error(), "amount") {
		t.Fatalf("bad amount error not locatable: %v", err)
	}
	after, readErr := os.ReadFile(out)
	if readErr != nil || !bytes.Equal(after, sentinel) {
		t.Fatalf("existing output was modified on input error")
	}

	badTimeLedger := writeBytes(t, dir, "bad_time_ledger.csv", []byte(
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
			"B1,TX-1,10.00,USD,2025-02-10T99:00:00Z,ok\n"))
	goodSettlement := writeBytes(t, dir, "good_settlement.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-1,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,ok\n"))
	out2 := filepath.Join(dir, "report2.json")
	code, err = Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{goodSettlement},
		LedgerFiles:     []string{badTimeLedger},
		OutputPath:      out2,
	})
	if code != 2 || err == nil {
		t.Fatalf("bad time: code=%d err=%v, want code 2 with error", code, err)
	}
	if !strings.Contains(err.Error(), badTimeLedger+":2:") || !strings.Contains(err.Error(), "occurred_at") {
		t.Fatalf("bad time error not locatable: %v", err)
	}
	if _, statErr := os.Stat(out2); !os.IsNotExist(statErr) {
		t.Fatalf("bad time input produced an output file")
	}

	missingColumn := writeBytes(t, dir, "missing_column.csv", []byte(
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
			"B1,TX-1,10.00,USD,2025-02-10T10:00:00Z,ok\n"))
	out3 := filepath.Join(dir, "report3.json")
	code, err = Run(Options{
		Month:           "2025-02",
		SettlementFiles: []string{missingColumn},
		LedgerFiles:     []string{ledger},
		OutputPath:      out3,
	})
	if code != 2 || err == nil {
		t.Fatalf("missing column: code=%d err=%v, want code 2 with error", code, err)
	}
	if !strings.Contains(err.Error(), missingColumn+":1:") || !strings.Contains(err.Error(), "missing required column") {
		t.Fatalf("missing column error not locatable: %v", err)
	}
}

func TestDeterministicOutputAndAtomicFile(t *testing.T) {
	dir := t.TempDir()
	settlement := writeBytes(t, dir, "settlement.csv", []byte(
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
			"B1,TX-Z,10.00,0.30,9.70,USD,2025-02-10T10:00:00Z,z\n"+
			"B1,TX-A,20.00,0.60,19.40,USD,2025-02-10T11:00:00Z,a\n"+
			"B1,TX-M,30.00,0.90,29.10,USD,2025-02-10T12:00:00Z,m\n"+
			"B1,TX-C,40.00,1.20,38.80,USD,2025-02-10T13:00:00Z,c\n"))
	ledger := writeBytes(t, dir, "ledger.csv", []byte(
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
			"B1,TX-A,19.50,USD,2025-02-10T11:00:00Z,a\n"+
			"B1,TX-M,29.10,EUR,2025-02-10T12:00:00Z,m\n"+
			"B1,TX-C,38.80,USD,2025-02-10T14:00:00Z,c\n"))
	out1 := filepath.Join(dir, "report1.json")
	out2 := filepath.Join(dir, "report2.json")
	for _, out := range []string{out1, out2} {
		code, err := Run(Options{
			Month:           "2025-02",
			SettlementFiles: []string{settlement},
			LedgerFiles:     []string{ledger},
			OutputPath:      out,
		})
		if err != nil {
			t.Fatalf("Run error: %v", err)
		}
		if code != 1 {
			t.Fatalf("code = %d, want 1", code)
		}
	}
	data1, _ := os.ReadFile(out1)
	data2, _ := os.ReadFile(out2)
	if !bytes.Equal(data1, data2) {
		t.Fatalf("two runs produced different output bytes")
	}
	report := readReport(t, out1)
	for i := 1; i < len(report.Differences); i++ {
		prev := report.Differences[i-1]
		cur := report.Differences[i]
		prevKey := prev.Kind + "\x00" + prev.TransactionID + "\x00" + prev.Source
		curKey := cur.Kind + "\x00" + cur.TransactionID + "\x00" + cur.Source
		if prevKey > curKey {
			t.Fatalf("differences not sorted: %q > %q", prevKey, curKey)
		}
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("read dir: %v", err)
	}
	for _, entry := range entries {
		if strings.HasPrefix(entry.Name(), ".ledgerloop-") {
			t.Fatalf("stale temp file left behind: %s", entry.Name())
		}
	}
}
