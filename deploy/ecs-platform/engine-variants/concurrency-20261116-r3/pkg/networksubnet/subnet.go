// Package networksubnet validates optional run-owned Docker address ranges.
package networksubnet

import (
	"errors"
	"net/netip"
)

// Validate accepts the legacy automatic allocation or a canonical private IPv4
// /28. Deployment admission must separately exclude host routes and other slots.
func Validate(value string) error {
	if value == "" {
		return nil
	}
	prefix, err := netip.ParsePrefix(value)
	if err != nil || !prefix.Addr().Is4() || !prefix.Addr().IsPrivate() || prefix.Bits() != 28 || prefix.Masked().String() != value {
		return errors.New("Docker run network subnet must be a canonical private IPv4 /28")
	}
	return nil
}
