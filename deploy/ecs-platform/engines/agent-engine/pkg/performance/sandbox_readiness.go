package performance

// command_nonce_v1 confirms exit 0 and the requested nonce on stdout through
// the real sandbox command path. It does not assert file, HTTP or Agent readiness.
const sandboxReadinessContract = "command_nonce_v1"

// These are observed controller intervals, not extra task stages or ToolCalls.
// create_request and wait_ready partition create_to_ready on the same clock;
// failed attempts retain their elapsed interval without claiming readiness.
// Old evidence without these operations does not gain an inferred interval.
func sandboxReadinessScope(name string) string {
	switch name {
	case "sandbox.create_request":
		return "controller_sandbox_create_request"
	case "sandbox.create_to_ready":
		return "controller_sandbox_create_to_ready_or_failure"
	case "sandbox.wait_ready":
		return "controller_sandbox_wait_ready_or_failure"
	case "adapter_rpc.ready":
		return "controller_adapter_readiness_probe"
	default:
		return ""
	}
}
