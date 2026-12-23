package recon

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestParseAmountCentsSafeValues(t *testing.T) {
	cases := []struct {
		in   string
		want int64
	}{
		{"10.00", 1000},
		{"0.50", 50},
		{"-5.00", -500},
		{"1234.00", 123400},
	}
	for _, tc := range cases {
		got, err := ParseAmountCents(tc.in)
		if err != nil {
			t.Fatalf("ParseAmountCents(%q) returned error: %v", tc.in, err)
		}
		if got != tc.want {
			t.Fatalf("ParseAmountCents(%q) = %d, want %d", tc.in, got, tc.want)
		}
	}
	if _, err := ParseAmountCents("abc"); err == nil {
		t.Fatalf("ParseAmountCents(\"abc\") should fail")
	}
}

func writeTempFile(t *testing.T, dir, name, contents string) string {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, []byte(contents), 0644); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
	return path
}

func TestRunBalancedFixture(t *testing.T) {
	dir := t.TempDir()
	settlement := writeTempFile(t, dir, "settlement.csv", ""+
		"batch_id,transaction_id,amount,fee,net_amount,currency,occurred_at,description\n"+
		"B001,TX-001,10.00,0.30,9.70,USD,2025-01-05T10:00:00Z,first payment\n"+
		"B001,TX-002,20.00,0.60,19.40,USD,2025-01-06T11:00:00Z,second payment\n")
	ledger := writeTempFile(t, dir, "ledger.csv", ""+
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
		"B001,TX-001,9.70,USD,2025-01-05T10:00:00Z,first payment\n"+
		"B001,TX-002,19.40,USD,2025-01-06T11:00:00Z,second payment\n")
	out := filepath.Join(dir, "report.json")
	code, err := Run(Options{
		Month:           "2025-01",
		SettlementFiles: []string{settlement},
		LedgerFiles:     []string{ledger},
		OutputPath:      out,
	})
	if err != nil {
		t.Fatalf("Run returned error: %v", err)
	}
	if code != 0 {
		t.Fatalf("Run balanced exit code = %d, want 0", code)
	}
	data, err := os.ReadFile(out)
	if err != nil {
		t.Fatalf("read output: %v", err)
	}
	var report Report
	if err := json.Unmarshal(data, &report); err != nil {
		t.Fatalf("parse output: %v", err)
	}
	if report.SchemaVersion != 1 || report.Month != "2025-01" {
		t.Fatalf("unexpected header: %+v", report)
	}
	if report.Summary.Matched != 2 || report.Summary.DifferencesTotal != 0 || !report.Summary.Balanced {
		t.Fatalf("unexpected summary: %+v", report.Summary)
	}
	if len(report.Differences) != 0 {
		t.Fatalf("expected no differences, got %+v", report.Differences)
	}
}

func TestRunSampleFixtureReportsDifferences(t *testing.T) {
	settlement := filepath.Join("..", "..", "testdata", "settlement_2025-01.csv")
	ledger := filepath.Join("..", "..", "testdata", "ledger_2025-01.csv")
	out := filepath.Join(t.TempDir(), "report.json")
	code, err := Run(Options{
		Month:           "2025-01",
		SettlementFiles: []string{settlement},
		LedgerFiles:     []string{ledger},
		OutputPath:      out,
	})
	if err != nil {
		t.Fatalf("Run returned error: %v", err)
	}
	if code != 0 && code != 1 {
		t.Fatalf("unexpected exit code %d", code)
	}
	data, err := os.ReadFile(out)
	if err != nil {
		t.Fatalf("read output: %v", err)
	}
	var report Report
	if err := json.Unmarshal(data, &report); err != nil {
		t.Fatalf("parse output: %v", err)
	}
	if report.Summary.Matched != 1 {
		t.Fatalf("matched = %d, want 1", report.Summary.Matched)
	}
	if report.Summary.AmountMismatch != 1 || report.Summary.OnlyInSettlement != 1 || report.Summary.OnlyInLedger != 1 {
		t.Fatalf("unexpected summary: %+v", report.Summary)
	}
	if len(report.Differences) != 3 {
		t.Fatalf("differences = %d, want 3", len(report.Differences))
	}
	kinds := map[string]string{}
	for _, diff := range report.Differences {
		if diff.Source == "" {
			t.Fatalf("difference %s is missing source", diff.TransactionID)
		}
		kinds[diff.TransactionID] = diff.Kind
	}
	if kinds["TX-002"] != "amount_mismatch" || kinds["TX-003"] != "only_in_settlement" || kinds["TX-004"] != "only_in_ledger" {
		t.Fatalf("unexpected difference kinds: %+v", kinds)
	}
}

func TestRunRejectsMissingColumnHeader(t *testing.T) {
	dir := t.TempDir()
	settlement := writeTempFile(t, dir, "settlement.csv", ""+
		"batch_id,transaction_id,amount,currency,occurred_at\n"+
		"B001,TX-001,10.00,USD,2025-01-05T10:00:00Z\n")
	ledger := writeTempFile(t, dir, "ledger.csv", ""+
		"batch_id,transaction_id,amount,currency,occurred_at,description\n"+
		"B001,TX-001,10.00,USD,2025-01-05T10:00:00Z,row\n")
	out := filepath.Join(dir, "report.json")
	_, err := Run(Options{
		Month:           "2025-01",
		SettlementFiles: []string{settlement},
		LedgerFiles:     []string{ledger},
		OutputPath:      out,
	})
	if err == nil {
		t.Fatalf("Run should fail when a required header column is missing")
	}
}
