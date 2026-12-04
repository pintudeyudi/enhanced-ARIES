package docker

import (
	"context"
	"errors"
	"net/netip"
	"testing"
)

func TestRunSubnetUsesExplicitIPAMAndRetainsOwnership(t *testing.T) {
	ctx := context.Background()
	f := &environmentClient{fakeClient: &fakeClient{}}
	e := (&Manager{client: f}).NewRunEnvironmentWithSubnet("slot-100-run", "10.253.6.48/28")
	if _, err := e.Start(ctx); err != nil {
		t.Fatal(err)
	}
	if f.networkOptions.IPAM == nil || len(f.networkOptions.IPAM.Config) != 1 || f.networkOptions.IPAM.Config[0].Subnet.String() != "10.253.6.48/28" {
		t.Fatal(f.networkOptions.IPAM)
	}
	if err := e.validate(ctx); err != nil {
		t.Fatal(err)
	}
	f.networkOptions.IPAM.Config[0].Subnet = netip.MustParsePrefix("10.253.6.64/28")
	if e.validate(ctx) == nil || e.Stop(ctx) == nil || f.removeCalls != 0 {
		t.Fatal("foreign subnet accepted or removed")
	}
	f.networkOptions.IPAM.Config[0].Subnet = netip.MustParsePrefix("10.253.6.48/28")
	labels := f.networkOptions.Labels
	f.networkOptions.Labels = map[string]string{"aries.run": "foreign-run"}
	if e.Stop(ctx) == nil || f.removeCalls != 0 {
		t.Fatal("foreign owner removed")
	}
	f.networkOptions.Labels = labels
	if err := e.Stop(ctx); err != nil || f.networkExists {
		t.Fatal(err)
	}
}

func TestInvalidRunSubnetNeverCreatesNetwork(t *testing.T) {
	f := &environmentClient{fakeClient: &fakeClient{}}
	e := (&Manager{client: f}).NewRunEnvironmentWithSubnet("run", "10.253.0.0/16")
	if _, err := e.Start(context.Background()); err == nil || f.networkExists {
		t.Fatal("invalid subnet reached daemon")
	}
}

func TestExplicitSubnetLostCreateResponseRecoversOnlyOwnedNetwork(t *testing.T) {
	f := &environmentClient{fakeClient: &fakeClient{}, omitIdentity: true, createFailure: errors.New("ACK lost")}
	e := (&Manager{client: f}).NewRunEnvironmentWithSubnet("run", "10.253.0.0/28")
	if _, err := e.Start(context.Background()); err == nil {
		t.Fatal("lost ACK accepted")
	}
	if err := e.Stop(context.Background()); err != nil || f.networkExists {
		t.Fatalf("owned recovery: %v", err)
	}
}

func TestLegacyRunSubnetDoesNotOverrideDaemonIPAM(t *testing.T) {
	f := &environmentClient{fakeClient: &fakeClient{}}
	e := (&Manager{client: f}).NewRunEnvironment("run")
	if _, err := e.Start(context.Background()); err != nil || f.networkOptions.IPAM != nil {
		t.Fatal(err, f.networkOptions.IPAM)
	}
}
