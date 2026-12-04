package jiuwenswarm

import (
	"context"
	"encoding/json"
	"testing"
)

func TestPlacementsPreserveNativeTokenSelectionInPrivateBootstrap(t *testing.T) {
	zero, positive := 0, 1234
	for _, test := range []struct {
		name  string
		value *int
		want  string
	}{{"native", nil, "null"}, {"provider", &zero, "0"}, {"explicit", &positive, "1234"}} {
		for _, placement := range []string{"embedded", "external"} {
			t.Run(placement+"/"+test.name, func(t *testing.T) {
				var staged []byte
				if placement == "embedded" {
					sandbox := &testSandbox{}
					e := testEmbedded(t, sandbox, &testNative{}, test.value)
					if err := startEmbedded(t, e, sandbox); err != nil {
						t.Fatal(err)
					}
					staged = sandbox.staged
				} else {
					deployment := &externalTestDeployment{}
					e, _, request := externalFixture(t, deployment, &testNative{}, test.value)
					if err := e.Start(context.Background(), request); err != nil {
						t.Fatal(err)
					}
					staged = deployment.staged
				}
				var spec map[string]json.RawMessage
				if err := json.Unmarshal(staged, &spec); err != nil {
					t.Fatal(err)
				}
				if string(spec["max_tokens"]) != test.want {
					t.Fatalf("native selection = %s, want %s", spec["max_tokens"], test.want)
				}
			})
		}
	}
}
