package modelreplay

import (
	"fmt"
	"net/http"
	"path/filepath"
	"regexp"
	"time"

	"github.com/hyscale-lab/aries/pkg/performance"
)

const auxiliaryParentHeader = "X-Aries-Auxiliary-Parent-Call-ID"
const auxiliaryTriggerHeader = "X-Aries-Auxiliary-Trigger"
const auxiliaryRoleHeader = "X-Aries-Auxiliary-Role"
const auxiliarySkillHeader = "X-Aries-Auxiliary-Skill"

const auxiliaryCanceledBeforeDelivery = "downstream_canceled_before_response_delivery"

// This records a request terminal, not an invented model completion. The first
// supported cancellation has delivered no downstream response. Buffered JSON
// bytes remain evidence only and are never emitted as a successful completion.
type AuxiliaryCancellation struct {
	Kind            string `json:"kind"`
	OffsetNS        int64  `json:"offset_ns"`
	HeadersOffsetNS *int64 `json:"upstream_headers_offset_ns,omitempty"`
	ContentType     string `json:"upstream_content_type,omitempty"`
	BufferedJSON    []byte `json:"upstream_buffered_json,omitempty"`
	BodyComplete    bool   `json:"upstream_body_complete,omitempty"`
}

var semanticTrigger = regexp.MustCompile(`^llm_thinking_loop\.(llm_reasoning|llm_output)\.[1-9][0-9]{0,9}$`)
var semanticSkill = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,96}$`)

// AuxiliaryOrigin binds a native detector job to its actual parent model call.
// Native call IDs vary between runs; the admitted parent turn is stored in Tape.
type AuxiliaryOrigin struct {
	Parent  string `json:"parent_branch"`
	Turn    int    `json:"parent_turn"`
	Trigger string `json:"native_trigger"`
	Role    string `json:"role"`
	Skill   string `json:"skill"`
}

func (o AuxiliaryOrigin) branch() string {
	if !semanticTrigger.MatchString(o.Trigger) || (o.Role != "detection" && o.Role != "recovery") || !semanticSkill.MatchString(o.Skill) {
		return ""
	}
	return fmt.Sprintf("%s/ras-%d-%s.%s.%s", o.Parent, o.Turn, o.Trigger, o.Role, o.Skill)
}

// Called with b.mu held; the parent may still be streaming. Waiting for it to
// settle would deadlock a native detector that runs while consuming that stream.
func (b *Bundle) serveAuxiliary(w http.ResponseWriter, r *http.Request, parentName string, received time.Time) {
	parent := b.root
	if parentName != "main" {
		parent = b.children[parentName]
	}
	origin := AuxiliaryOrigin{Parent: parentName, Trigger: r.Header.Get(auxiliaryTriggerHeader), Role: r.Header.Get(auxiliaryRoleHeader), Skill: r.Header.Get(auxiliarySkillHeader)}
	valid := false
	if b.root.options.SessionProtocol == AuxiliaryBranchProtocol && parent != nil {
		parent.mu.Lock()
		origin.Turn, valid = parent.nativeCalls[r.Header.Get(auxiliaryParentHeader)]
		valid = valid && parent.failed == ""
		parent.mu.Unlock()
	}
	branch := origin.branch()
	if !valid || branch == "" {
		b.failed = "UNBOUND_AUXILIARY_BRANCH"
		b.mu.Unlock()
		b.reject(w, "UNSUPPORTED", 409, received)
		return
	}
	child := b.children[branch]
	if child == nil {
		o := b.root.options
		o.HistoryDialect = JiuwenSubagentHistoryDialect
		o.OutputDir = filepath.Join(o.OutputDir, "branches", digest(branch))
		o.ObservationLevel = performance.ObservationL0
		if o.Mode == "replay" {
			tape, exists := b.root.tape.Children[branch]
			if !exists || b.root.tape.Auxiliary[branch] != origin {
				b.failed = "UNRECORDED_AUXILIARY_BRANCH"
				b.mu.Unlock()
				b.reject(w, "REPLAY_DIVERGED", 409, received)
				return
			}
			o.Tape = &tape
		}
		var err error
		child, err = newServer(o, false, true)
		if err != nil {
			b.failed = "AUXILIARY_BRANCH_SETUP_FAILED"
			b.mu.Unlock()
			b.reject(w, "UNSUPPORTED", 409, received)
			return
		}
		child.recordInParent = true
		child.branch, child.boundaries = branch, b.root.boundaries
		b.children[branch], b.auxiliary[branch] = child, origin
	}
	b.mu.Unlock()
	child.ServeHTTP(w, r)
}
