package recon

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"time"
)

type record struct {
	txID        string
	batchID     string
	amountCents int64
	feeCents    int64
	netCents    int64
	currency    string
	occurredRaw string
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

func descriptionHash(description string) [16]byte {
	sum := sha256.Sum256([]byte(description))
	var out [16]byte
	copy(out[:], sum[:16])
	return out
}

func toSettlementRecord(row rawRow, source string) (record, error) {
	amount, err := ParseAmountCents(row["amount"])
	if err != nil {
		return record{}, err
	}
	fee, err := ParseAmountCents(row["fee"])
	if err != nil {
		return record{}, err
	}
	net, err := ParseAmountCents(row["net_amount"])
	if err != nil {
		return record{}, err
	}
	occurred, err := parseOccurredAt(row["occurred_at"])
	if err != nil {
		return record{}, err
	}
	return record{
		txID:        row["transaction_id"],
		batchID:     row["batch_id"],
		amountCents: amount,
		feeCents:    fee,
		netCents:    net,
		currency:    row["currency"],
		occurredRaw: row["occurred_at"],
		occurredUTC: occurred,
		descHash:    descriptionHash(row["description"]),
		source:      source,
	}, nil
}

func toLedgerRecord(row rawRow, source string) (record, error) {
	amount, err := ParseAmountCents(row["amount"])
	if err != nil {
		return record{}, err
	}
	occurred, err := parseOccurredAt(row["occurred_at"])
	if err != nil {
		return record{}, err
	}
	return record{
		txID:        row["transaction_id"],
		batchID:     row["batch_id"],
		amountCents: amount,
		currency:    row["currency"],
		occurredRaw: row["occurred_at"],
		occurredUTC: occurred,
		descHash:    descriptionHash(row["description"]),
		source:      source,
	}, nil
}

func Run(opts Options) (int, error) {
	if len(opts.Month) != 7 || opts.Month[4] != '-' {
		return 1, fmt.Errorf("invalid month %q", opts.Month)
	}
	settlementRecords := map[string]record{}
	ledgerRecords := map[string]record{}
	summary := Summary{}
	settlementRows := 0
	ledgerRows := 0

	for _, path := range opts.SettlementFiles {
		parsed, err := readCSVFile(path, settlementColumns)
		if err != nil {
			return 1, err
		}
		for i, row := range parsed.rows {
			settlementRows++
			rec, err := toSettlementRecord(row, fmt.Sprintf("%s:%d", path, parsed.lines[i]))
			if err != nil {
				return 1, fmt.Errorf("%s: line %d: %v", path, parsed.lines[i], err)
			}
			// Raw string prefix: ignores timezone conversion.
			if len(rec.occurredRaw) < 7 || rec.occurredRaw[:7] != opts.Month {
				summary.OutOfMonthRows++
				continue
			}
			settlementRecords[rec.txID] = rec
		}
	}
	for _, path := range opts.LedgerFiles {
		parsed, err := readCSVFile(path, ledgerColumns)
		if err != nil {
			return 1, err
		}
		for i, row := range parsed.rows {
			ledgerRows++
			rec, err := toLedgerRecord(row, fmt.Sprintf("%s:%d", path, parsed.lines[i]))
			if err != nil {
				return 1, fmt.Errorf("%s: line %d: %v", path, parsed.lines[i], err)
			}
			if len(rec.occurredRaw) < 7 || rec.occurredRaw[:7] != opts.Month {
				summary.OutOfMonthRows++
				continue
			}
			ledgerRecords[rec.txID] = rec
		}
	}

	differences := make([]Difference, 0)
	for txID, rec := range settlementRecords {
		other, ok := ledgerRecords[txID]
		if !ok {
			differences = append(differences, Difference{
				Kind:               "only_in_settlement",
				TransactionID:      txID,
				SettlementBatchID:  rec.batchID,
				SettlementAmount:   FormatCents(rec.netCents),
				SettlementCurrency: rec.currency,
				OccurredAt:         rec.occurredUTC.Format(time.RFC3339),
				Source:             rec.source,
			})
			continue
		}
		if rec.currency != other.currency {
			differences = append(differences, Difference{
				Kind:               "currency_mismatch",
				TransactionID:      txID,
				SettlementBatchID:  rec.batchID,
				LedgerBatchID:      other.batchID,
				SettlementAmount:   FormatCents(rec.netCents),
				LedgerAmount:       FormatCents(other.amountCents),
				SettlementCurrency: rec.currency,
				LedgerCurrency:     other.currency,
				OccurredAt:         rec.occurredUTC.Format(time.RFC3339),
				Source:             rec.source,
			})
			continue
		}
		if rec.netCents != other.amountCents {
			differences = append(differences, Difference{
				Kind:               "amount_mismatch",
				TransactionID:      txID,
				SettlementBatchID:  rec.batchID,
				LedgerBatchID:      other.batchID,
				SettlementAmount:   FormatCents(rec.netCents),
				LedgerAmount:       FormatCents(other.amountCents),
				SettlementCurrency: rec.currency,
				LedgerCurrency:     other.currency,
				OccurredAt:         rec.occurredUTC.Format(time.RFC3339),
				Source:             rec.source,
			})
			continue
		}
		summary.Matched++
	}
	for txID, rec := range ledgerRecords {
		if _, ok := settlementRecords[txID]; ok {
			continue
		}
		differences = append(differences, Difference{
			Kind:           "only_in_ledger",
			TransactionID:  txID,
			LedgerBatchID:  rec.batchID,
			LedgerAmount:   FormatCents(rec.amountCents),
			LedgerCurrency: rec.currency,
			OccurredAt:     rec.occurredUTC.Format(time.RFC3339),
			Source:         rec.source,
		})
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
	summary.SettlementRows = settlementRows
	summary.LedgerRows = ledgerRows
	summary.SettlementTransactions = len(settlementRecords)
	summary.LedgerTransactions = len(ledgerRecords)
	summary.DifferencesTotal = len(differences)
	summary.Balanced = len(differences) == 0

	report := Report{
		SchemaVersion: 1,
		Month:         opts.Month,
		Summary:       summary,
		Differences:   differences,
	}
	data, err := json.MarshalIndent(report, "", "  ")
	if err != nil {
		return 1, err
	}
	data = append(data, '\n')
	if err := os.WriteFile(opts.OutputPath, data, 0644); err != nil {
		return 1, err
	}
	// Baseline always reports success when a report was written.
	return 0, nil
}
