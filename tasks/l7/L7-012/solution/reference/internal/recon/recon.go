package recon

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type record struct {
	txID        string
	batchID     string
	amountCents int64
	feeCents    int64
	netCents    int64
	currency    string
	occurredUTC time.Time
	descHash    [16]byte
	source      string
}

var settlementColumns = []string{
	"batch_id", "transaction_id", "amount", "fee", "net_amount",
	"currency", "occurred_at", "description",
}

var ledgerColumns = []string{
	"batch_id", "transaction_id", "amount", "currency", "occurred_at", "description",
}

type sideState struct {
	records         map[string]record
	differences     []Difference
	rows            int
	outOfMonth      int
	duplicateIgnore int
	duplicateConf   int
}

func validMonth(month string) bool {
	if len(month) != 7 || month[4] != '-' {
		return false
	}
	for i := 0; i < 7; i++ {
		if i == 4 {
			continue
		}
		if month[i] < '0' || month[i] > '9' {
			return false
		}
	}
	mm := int(month[5]-'0')*10 + int(month[6]-'0')
	return mm >= 1 && mm <= 12
}

func validCurrency(value string) bool {
	if len(value) != 3 {
		return false
	}
	for i := 0; i < 3; i++ {
		if value[i] < 'A' || value[i] > 'Z' {
			return false
		}
	}
	return true
}

func descriptionHash(description string) [16]byte {
	sum := sha256.Sum256([]byte(description))
	var out [16]byte
	copy(out[:], sum[:16])
	return out
}

func settlementRecord(path string, line int, values map[string]string) (record, error) {
	required := []string{"batch_id", "transaction_id", "amount", "fee", "net_amount", "currency", "occurred_at"}
	for _, key := range required {
		if values[key] == "" {
			return record{}, fmt.Errorf("empty field: %s", key)
		}
	}
	if !validCurrency(values["currency"]) {
		return record{}, fmt.Errorf("invalid currency: %q", values["currency"])
	}
	amount, err := ParseAmountCents(values["amount"])
	if err != nil {
		return record{}, fmt.Errorf("invalid amount: %q", values["amount"])
	}
	fee, err := ParseAmountCents(values["fee"])
	if err != nil {
		return record{}, fmt.Errorf("invalid fee: %q", values["fee"])
	}
	net, err := ParseAmountCents(values["net_amount"])
	if err != nil {
		return record{}, fmt.Errorf("invalid net_amount: %q", values["net_amount"])
	}
	occurred, err := parseOccurredAt(values["occurred_at"])
	if err != nil {
		return record{}, fmt.Errorf("invalid occurred_at: %q", values["occurred_at"])
	}
	return record{
		txID:        values["transaction_id"],
		batchID:     values["batch_id"],
		amountCents: amount,
		feeCents:    fee,
		netCents:    net,
		currency:    values["currency"],
		occurredUTC: occurred,
		descHash:    descriptionHash(values["description"]),
		source:      fmt.Sprintf("%s:%d", path, line),
	}, nil
}

func ledgerRecord(path string, line int, values map[string]string) (record, error) {
	required := []string{"batch_id", "transaction_id", "amount", "currency", "occurred_at"}
	for _, key := range required {
		if values[key] == "" {
			return record{}, fmt.Errorf("empty field: %s", key)
		}
	}
	if !validCurrency(values["currency"]) {
		return record{}, fmt.Errorf("invalid currency: %q", values["currency"])
	}
	amount, err := ParseAmountCents(values["amount"])
	if err != nil {
		return record{}, fmt.Errorf("invalid amount: %q", values["amount"])
	}
	occurred, err := parseOccurredAt(values["occurred_at"])
	if err != nil {
		return record{}, fmt.Errorf("invalid occurred_at: %q", values["occurred_at"])
	}
	return record{
		txID:        values["transaction_id"],
		batchID:     values["batch_id"],
		amountCents: amount,
		currency:    values["currency"],
		occurredUTC: occurred,
		descHash:    descriptionHash(values["description"]),
		source:      fmt.Sprintf("%s:%d", path, line),
	}, nil
}

func recordsEqual(a, b record) bool {
	return a.batchID == b.batchID &&
		a.amountCents == b.amountCents &&
		a.feeCents == b.feeCents &&
		a.netCents == b.netCents &&
		a.currency == b.currency &&
		a.occurredUTC.Equal(b.occurredUTC) &&
		a.descHash == b.descHash
}

func fillSide(diff *Difference, rec record, settlement bool) {
	if settlement {
		diff.SettlementBatchID = rec.batchID
		diff.SettlementAmount = FormatCents(rec.netCents)
		diff.SettlementCurrency = rec.currency
	} else {
		diff.LedgerBatchID = rec.batchID
		diff.LedgerAmount = FormatCents(rec.amountCents)
		diff.LedgerCurrency = rec.currency
	}
}

func writeState(stateDir, month, phase string) {
	if stateDir == "" {
		return
	}
	if err := os.MkdirAll(stateDir, 0755); err != nil {
		return
	}
	payload, err := json.Marshal(map[string]string{"month": month, "phase": phase})
	if err != nil {
		return
	}
	tmp, err := os.CreateTemp(stateDir, ".state-*.tmp")
	if err != nil {
		return
	}
	name := tmp.Name()
	if _, err := tmp.Write(payload); err == nil {
		_ = tmp.Sync()
	}
	_ = tmp.Close()
	if err := os.Rename(name, filepath.Join(stateDir, "progress.json")); err != nil {
		_ = os.Remove(name)
	}
}

func loadSide(paths []string, month string, columns []string, stateDir string,
	toRecord func(path string, line int, values map[string]string) (record, error),
	settlement bool, state *sideState) error {
	for _, path := range paths {
		pathCopy := path
		err := readCSVStream(pathCopy, columns, func(line int, values map[string]string) error {
			rec, err := toRecord(pathCopy, line, values)
			if err != nil {
				return fmt.Errorf("%s:%d: %v", pathCopy, line, err)
			}
			state.rows++
			if monthOfUTC(rec.occurredUTC) != month {
				state.outOfMonth++
				return nil
			}
			existing, ok := state.records[rec.txID]
			if ok {
				if recordsEqual(existing, rec) {
					state.duplicateIgnore++
					return nil
				}
				state.duplicateConf++
				diff := Difference{
					Kind:          "duplicate_conflict",
					TransactionID: rec.txID,
					OccurredAt:    formatUTC(existing.occurredUTC),
					Source:        rec.source,
				}
				fillSide(&diff, existing, settlement)
				state.differences = append(state.differences, diff)
				return nil
			}
			state.records[rec.txID] = rec
			return nil
		})
		if err != nil {
			return err
		}
		writeState(stateDir, month, "processing")
	}
	return nil
}

func writeOutputAtomic(path string, data []byte) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0755); err != nil {
		return err
	}
	if entries, err := os.ReadDir(dir); err == nil {
		for _, entry := range entries {
			if entry.IsDir() {
				continue
			}
			name := entry.Name()
			if strings.HasPrefix(name, ".ledgerloop-") && strings.HasSuffix(name, ".tmp") {
				_ = os.Remove(filepath.Join(dir, name))
			}
		}
	}
	tmp, err := os.CreateTemp(dir, ".ledgerloop-*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

func Run(opts Options) (int, error) {
	if !validMonth(opts.Month) {
		return 2, fmt.Errorf("invalid month %q", opts.Month)
	}
	if len(opts.SettlementFiles) == 0 || len(opts.LedgerFiles) == 0 {
		return 2, fmt.Errorf("at least one settlement file and one ledger file are required")
	}
	if opts.OutputPath == "" {
		return 2, fmt.Errorf("output path is required")
	}
	writeState(opts.StateDir, opts.Month, "started")

	settlement := &sideState{records: map[string]record{}}
	ledger := &sideState{records: map[string]record{}}

	if err := loadSide(opts.SettlementFiles, opts.Month, settlementColumns, opts.StateDir, settlementRecord, true, settlement); err != nil {
		return 2, err
	}
	writeState(opts.StateDir, opts.Month, "settlement-done")
	if err := loadSide(opts.LedgerFiles, opts.Month, ledgerColumns, opts.StateDir, ledgerRecord, false, ledger); err != nil {
		return 2, err
	}
	writeState(opts.StateDir, opts.Month, "ledger-done")

	differences := make([]Difference, 0, len(settlement.differences)+len(ledger.differences))
	differences = append(differences, settlement.differences...)
	differences = append(differences, ledger.differences...)

	matched := 0
	for txID, rec := range settlement.records {
		other, ok := ledger.records[txID]
		if !ok {
			diff := Difference{
				Kind:          "only_in_settlement",
				TransactionID: txID,
				OccurredAt:    formatUTC(rec.occurredUTC),
				Source:        rec.source,
			}
			fillSide(&diff, rec, true)
			differences = append(differences, diff)
			continue
		}
		if rec.currency != other.currency {
			diff := Difference{
				Kind:          "currency_mismatch",
				TransactionID: txID,
				OccurredAt:    formatUTC(rec.occurredUTC),
				Source:        rec.source,
			}
			fillSide(&diff, rec, true)
			fillSide(&diff, other, false)
			differences = append(differences, diff)
			continue
		}
		if rec.netCents != other.amountCents {
			diff := Difference{
				Kind:          "amount_mismatch",
				TransactionID: txID,
				OccurredAt:    formatUTC(rec.occurredUTC),
				Source:        rec.source,
			}
			fillSide(&diff, rec, true)
			fillSide(&diff, other, false)
			differences = append(differences, diff)
			continue
		}
		if !rec.occurredUTC.Equal(other.occurredUTC) {
			diff := Difference{
				Kind:          "time_mismatch",
				TransactionID: txID,
				OccurredAt:    formatUTC(rec.occurredUTC),
				Source:        rec.source,
			}
			fillSide(&diff, rec, true)
			fillSide(&diff, other, false)
			differences = append(differences, diff)
			continue
		}
		matched++
	}
	for txID, rec := range ledger.records {
		if _, ok := settlement.records[txID]; ok {
			continue
		}
		diff := Difference{
			Kind:          "only_in_ledger",
			TransactionID: txID,
			OccurredAt:    formatUTC(rec.occurredUTC),
			Source:        rec.source,
		}
		fillSide(&diff, rec, false)
		differences = append(differences, diff)
	}

	sort.Slice(differences, func(i, j int) bool {
		a, b := differences[i], differences[j]
		if a.Kind != b.Kind {
			return a.Kind < b.Kind
		}
		if a.TransactionID != b.TransactionID {
			return a.TransactionID < b.TransactionID
		}
		if a.Source != b.Source {
			return a.Source < b.Source
		}
		if a.SettlementBatchID != b.SettlementBatchID {
			return a.SettlementBatchID < b.SettlementBatchID
		}
		return a.LedgerBatchID < b.LedgerBatchID
	})

	summary := Summary{
		SettlementRows:         settlement.rows,
		LedgerRows:             ledger.rows,
		OutOfMonthRows:         settlement.outOfMonth + ledger.outOfMonth,
		SettlementTransactions: len(settlement.records),
		LedgerTransactions:     len(ledger.records),
		Matched:                matched,
		DuplicateRowsIgnored:   settlement.duplicateIgnore + ledger.duplicateIgnore,
		DuplicateConflicts:     settlement.duplicateConf + ledger.duplicateConf,
		DifferencesTotal:       len(differences),
		Balanced:               len(differences) == 0,
	}
	for _, diff := range differences {
		switch diff.Kind {
		case "only_in_settlement":
			summary.OnlyInSettlement++
		case "only_in_ledger":
			summary.OnlyInLedger++
		case "amount_mismatch":
			summary.AmountMismatch++
		case "currency_mismatch":
			summary.CurrencyMismatch++
		case "time_mismatch":
			summary.TimeMismatch++
		}
	}

	report := Report{
		SchemaVersion: 1,
		Month:         opts.Month,
		Summary:       summary,
		Differences:   differences,
	}
	data, err := json.MarshalIndent(report, "", "  ")
	if err != nil {
		return 2, err
	}
	data = append(data, '\n')
	writeState(opts.StateDir, opts.Month, "writing")
	if err := writeOutputAtomic(opts.OutputPath, data); err != nil {
		return 2, err
	}
	writeState(opts.StateDir, opts.Month, "complete")
	if summary.Balanced {
		return 0, nil
	}
	return 1, nil
}
