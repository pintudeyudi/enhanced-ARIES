package e2b

import "testing"

func TestNativeCloudBindingIdentityAndEvidence(t *testing.T) {
	for _, provider := range []string{"tencent-ags", "aliyun-agentsandbox", "volcengine-vefaas"} {
		t.Run(provider, func(t *testing.T) {
			binding := testTaskTemplateBinding()
			binding.Provider, binding.Template = provider, "native-resource-123"
			validate := func() error {
				return binding.Validate(binding.TaskID, binding.BenchmarkRevision, binding.Template, binding.RequestedEnvironment)
			}
			if err := validate(); err != nil {
				t.Fatal(err)
			}
			for _, selected := range []string{"e2b-cloud", "huawei-agentsphere", "tencent-ags", "aliyun-agentsandbox", "volcengine-vefaas"} {
				if err := binding.ValidateProvider(selected); (err == nil) != (selected == provider) {
					t.Fatalf("binding %s selected %s: %v", provider, selected, err)
				}
			}
			binding.BuildEvidenceSHA256 = ""
			if err := validate(); err == nil {
				t.Fatal("native resource accepted without build evidence")
			}
			binding.BuildEvidenceSHA256 = testTaskTemplateBinding().BuildEvidenceSHA256
			binding.SourceImageDigest = "image:latest"
			if err := validate(); err == nil {
				t.Fatal("native resource accepted without image digest")
			}
			binding.SourceImageDigest = testTaskTemplateBinding().SourceImageDigest
			binding.Provider = ""
			if err := validate(); err == nil {
				t.Fatal("legacy E2B binding lost its pinned build requirement")
			}
		})
	}
}
