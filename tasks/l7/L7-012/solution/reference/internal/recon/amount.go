package recon

import (
	"fmt"
	"strconv"
	"strings"
)

const maxInt64 = int64(^uint64(0) >> 1)

// ParseAmountCents converts a decimal amount string into exact minor units.
func ParseAmountCents(s string) (int64, error) {
	if s == "" {
		return 0, fmt.Errorf("empty amount")
	}
	orig := s
	negative := false
	if s[0] == '-' {
		negative = true
		s = s[1:]
	}
	if s == "" {
		return 0, fmt.Errorf("invalid amount %q", orig)
	}
	dot := strings.IndexByte(s, '.')
	if dot <= 0 || dot != len(s)-3 {
		return 0, fmt.Errorf("invalid amount %q", orig)
	}
	wholePart := s[:dot]
	fracPart := s[dot+1:]
	for i := 0; i < len(wholePart); i++ {
		if wholePart[i] < '0' || wholePart[i] > '9' {
			return 0, fmt.Errorf("invalid amount %q", orig)
		}
	}
	for i := 0; i < len(fracPart); i++ {
		if fracPart[i] < '0' || fracPart[i] > '9' {
			return 0, fmt.Errorf("invalid amount %q", orig)
		}
	}
	whole, err := strconv.ParseInt(wholePart, 10, 64)
	if err != nil {
		return 0, fmt.Errorf("invalid amount %q", orig)
	}
	frac, err := strconv.ParseInt(fracPart, 10, 64)
	if err != nil {
		return 0, fmt.Errorf("invalid amount %q", orig)
	}
	if whole > (maxInt64-frac)/100 {
		return 0, fmt.Errorf("amount out of range %q", orig)
	}
	cents := whole*100 + frac
	if negative {
		cents = -cents
	}
	return cents, nil
}

// FormatCents renders integer minor units as a decimal string with two digits.
func FormatCents(cents int64) string {
	sign := ""
	if cents < 0 {
		sign = "-"
		cents = -cents
	}
	return fmt.Sprintf("%s%d.%02d", sign, cents/100, cents%100)
}
