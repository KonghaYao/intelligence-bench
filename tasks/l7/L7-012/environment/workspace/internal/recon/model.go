package recon

type Options struct {
	Month           string
	SettlementFiles []string
	LedgerFiles     []string
	OutputPath      string
	StateDir        string
}

type Summary struct {
	SettlementRows         int  `json:"settlement_rows"`
	LedgerRows             int  `json:"ledger_rows"`
	OutOfMonthRows         int  `json:"out_of_month_rows"`
	SettlementTransactions int  `json:"settlement_transactions"`
	LedgerTransactions     int  `json:"ledger_transactions"`
	Matched                int  `json:"matched"`
	OnlyInSettlement       int  `json:"only_in_settlement"`
	OnlyInLedger           int  `json:"only_in_ledger"`
	AmountMismatch         int  `json:"amount_mismatch"`
	CurrencyMismatch       int  `json:"currency_mismatch"`
	TimeMismatch           int  `json:"time_mismatch"`
	DuplicateRowsIgnored   int  `json:"duplicate_rows_ignored"`
	DuplicateConflicts     int  `json:"duplicate_conflicts"`
	DifferencesTotal       int  `json:"differences_total"`
	Balanced               bool `json:"balanced"`
}

type Difference struct {
	Kind               string `json:"kind"`
	TransactionID      string `json:"transaction_id"`
	SettlementBatchID  string `json:"settlement_batch_id"`
	LedgerBatchID      string `json:"ledger_batch_id"`
	SettlementAmount   string `json:"settlement_amount"`
	LedgerAmount       string `json:"ledger_amount"`
	SettlementCurrency string `json:"settlement_currency"`
	LedgerCurrency     string `json:"ledger_currency"`
	OccurredAt         string `json:"occurred_at"`
	Source             string `json:"source"`
}

type Report struct {
	SchemaVersion int          `json:"schema_version"`
	Month         string       `json:"month"`
	Summary       Summary      `json:"summary"`
	Differences   []Difference `json:"differences"`
}
