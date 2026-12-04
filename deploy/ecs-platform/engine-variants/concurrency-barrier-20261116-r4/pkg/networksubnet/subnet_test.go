package networksubnet

import (
	"fmt"
	"testing"
)

func TestHundredCanonicalSlotRangesAndLegacy(t *testing.T) {
	if err := Validate(""); err != nil {
		t.Fatal(err)
	}
	seen := map[string]bool{}
	for slot := 1; slot <= 100; slot++ {
		offset := (slot - 1) * 16
		subnet := fmt.Sprintf("10.253.%d.%d/28", offset/256, offset%256)
		if err := Validate(subnet); err != nil || seen[subnet] {
			t.Fatalf("slot %d %s: %v", slot, subnet, err)
		}
		seen[subnet] = true
	}
}

func TestRejectsUnsafeAndAmbiguousRanges(t *testing.T) {
	for _, value := range []string{"10.253.0.1/28", "10.253.0.0/16", "10.253.0.0/29", "0.0.0.0/28", "127.0.0.0/28", "8.8.8.0/28", "169.254.0.0/28", "100.64.0.0/28", "::1/128", "fd00::/28", "::ffff:10.253.0.0/124", "10.253.0.0/28 ", "invalid"} {
		if err := Validate(value); err == nil {
			t.Fatalf("accepted %q", value)
		}
	}
}
