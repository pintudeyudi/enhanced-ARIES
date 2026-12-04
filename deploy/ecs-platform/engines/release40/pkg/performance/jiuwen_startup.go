package performance

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

var jiuwenStartupMilestones = []string{
	"bootstrap_entered", "native_utils_import_started", "native_utils_import_finished",
	"workspace_prepare_started", "workspace_prepare_finished", "configuration_started", "configuration_finished",
	"handlers_import_started", "handlers_import_finished", "project_prepare_started", "project_prepare_finished",
	"prepared_proof_finished", "agentserver_exec_requested", "native_extension_entered", "before_ws_start",
}

const jiuwenStartupCompletion = "startup_milestones_only_readiness_observed_by_controller"
const jiuwenStartupCategory = "jiuwen_startup"

func otlpStartupEvent(name string) bool {
	return strings.HasPrefix(name, "jiuwen.startup.") && slices.Contains(jiuwenStartupMilestones, strings.TrimPrefix(name, "jiuwen.startup."))
}

// JiuwenStartupObservation is the finite startup source, not an HTTP readiness
// span. Its local monotonic anchor survives execv in the same process.
type JiuwenStartupObservation struct {
	SchemaVersion   int                  `json:"schema_version"`
	RunID           string               `json:"run_id"`
	TaskID          string               `json:"task_id"`
	PID             int                  `json:"pid"`
	ClockDomain     string               `json:"clock_domain"`
	OriginNS        int64                `json:"origin_monotonic_ns"`
	UnixNS          int64                `json:"origin_unix_ns"`
	BeforeNS        int64                `json:"anchor_before_monotonic_ns"`
	AfterNS         int64                `json:"anchor_after_monotonic_ns"`
	Events          []JiuwenStartupEvent `json:"events"`
	RecordingErrors int64                `json:"recording_errors"`
	Completion      string               `json:"completion"`
}

type JiuwenStartupEvent struct {
	Sequence uint64 `json:"sequence"`
	Name     string `json:"name"`
	OffsetNS int64  `json:"offset_ns"`
}

func (o JiuwenStartupObservation) Complete() bool {
	return len(o.Events) == len(jiuwenStartupMilestones) && o.RecordingErrors == 0
}

func ParseJiuwenStartupObservation(raw []byte, runID, taskID string) (JiuwenStartupObservation, error) {
	var o JiuwenStartupObservation
	if len(raw) > 16<<10 || identityJSON(raw, &o, true) != nil ||
		requireFields(raw, "schema_version", "run_id", "task_id", "pid", "clock_domain", "origin_monotonic_ns", "origin_unix_ns",
			"anchor_before_monotonic_ns", "anchor_after_monotonic_ns", "events", "recording_errors", "completion") != nil ||
		o.SchemaVersion != 1 || o.RunID != runID || o.TaskID != taskID || o.PID <= 1 ||
		!strings.HasPrefix(o.ClockDomain, "jiuwen-startup-") || !nativeSpanID(strings.TrimPrefix(o.ClockDomain, "jiuwen-startup-"), 32) ||
		o.BeforeNS <= 0 || o.AfterNS < o.BeforeNS || o.OriginNS != o.BeforeNS+(o.AfterNS-o.BeforeNS)/2 || o.UnixNS <= 0 ||
		o.RecordingErrors < 0 || o.Completion != jiuwenStartupCompletion || len(o.Events) == 0 || len(o.Events) > len(jiuwenStartupMilestones) {
		return o, errors.New("Jiuwen startup observation invalid")
	}
	var fields struct {
		Events []json.RawMessage `json:"events"`
	}
	_ = json.Unmarshal(raw, &fields)
	previous, offset := -1, int64(0)
	for i, event := range o.Events {
		position := slices.Index(jiuwenStartupMilestones, event.Name)
		if requireFields(fields.Events[i], "sequence", "name", "offset_ns") != nil || event.Sequence != uint64(i+1) ||
			position <= previous || event.OffsetNS < offset || i == 0 && position != 0 {
			return o, errors.New("Jiuwen startup milestones invalid or out of order")
		}
		previous, offset = position, event.OffsetNS
	}
	return o, nil
}

func (s *AnalysisSnapshot) jiuwenStartupSnapshot(root string, a traceAttempt) {
	base := filepath.Join(a.OccurrenceID, "harness")
	indexFile, rawFile := filepath.Join(base, "startup-observation-index.json"), filepath.Join(base, "startup-observation.json")
	indexRaw, indexErr := readIdentityEvidence(root, indexFile)
	raw, rawErr := readIdentityEvidence(root, rawFile)
	if os.IsNotExist(indexErr) && os.IsNotExist(rawErr) {
		return // Historical/L0 absence is not a measured zero or a newly failed run.
	}
	ref := s.source(indexFile, indexRaw, "identity_only", "not_a_clock", indexErr)
	c := SourceCoverage{Source: "jiuwen_startup", AttemptID: a.AttemptID, Integrity: "incomplete", Status: "incomplete",
		Missing: []string{"http_readiness_in_this_clock", "cross_host_clock_alignment"}}
	defer func() { s.Coverage = append(s.Coverage, c) }()
	var index struct {
		Schema   int    `json:"schema_version"`
		Run      string `json:"run_id"`
		Task     string `json:"task_id"`
		Expected *bool  `json:"expected"`
		Status   string `json:"collection_status"`
		File     string `json:"raw_file"`
		SHA      string `json:"raw_sha256"`
		Complete *bool  `json:"milestones_complete"`
	}
	if indexErr != nil || identityJSON(indexRaw, &index, true) != nil || index.Schema != 1 || index.Run != s.RunID || index.Task != a.OccurrenceID ||
		index.Expected == nil || !*index.Expected || index.File != "startup-observation.json" {
		s.problem("Jiuwen startup collection index unavailable or invalid for " + a.AttemptID)
		return
	}
	if index.Status != "collected" || rawErr != nil {
		c.Missing = append(c.Missing, "startup_raw_collection")
		s.source(rawFile, raw, "identity_only", "not_a_clock", rawErr)
		s.problem("Jiuwen startup raw observation unavailable for " + a.AttemptID)
		return
	}
	o, err := ParseJiuwenStartupObservation(raw, s.RunID, a.OccurrenceID)
	if err != nil || index.SHA != fmt.Sprintf("%x", sha256.Sum256(raw)) || index.Complete == nil || *index.Complete != o.Complete() {
		s.problem("Jiuwen startup raw identity, clock, or collection hash invalid for " + a.AttemptID)
		return
	}
	rawRef := s.source(rawFile, raw, o.ClockDomain, "local_monotonic_anchor", nil)
	origin := time.Unix(0, o.UnixNS).UTC()
	if !s.clock(AnalysisClock{ID: o.ClockDomain, OriginUTC: &origin, Alignment: "local_monotonic_anchor", EvidenceRef: rawRef}) {
		return
	}
	c.Integrity, c.Status, c.ObservedEvents = "complete", "complete", uint64(len(o.Events))
	if !o.Complete() {
		c.Status = "incomplete"
		c.Missing = append(c.Missing, "all_declared_startup_milestones")
	}
	if o.RecordingErrors != 0 {
		c.Integrity = "incomplete"
		s.problem("Jiuwen startup observer reported recording errors for " + a.AttemptID)
	}
	// Known finite milestones are a schema declaration, not a producer loss count.
	c.ExpectedEvents, c.DroppedEvents, c.WriteFailedEvents = nil, nil, nil
	identity := AnalysisIdentity{Identity: Identity{OccurrenceID: a.OccurrenceID, LogicalTaskID: a.LogicalTaskID, ArrivalID: a.ArrivalID, Purpose: "task"}, AttemptID: a.AttemptID}
	parentID := stableAnalysisID("operation", rawRef, "startup-observed-window")
	points := map[string]AnalysisEvent{}
	for _, event := range o.Events {
		attrs := map[string]any{"parent_analysis_operation_id": parentID, "startup_pid": o.PID,
			"startup_sequence": event.Sequence, "json_pointer": fmt.Sprintf("/events/%d", event.Sequence-1)}
		point := analysisEvent(rawRef, 0, "jiuwen.startup."+event.Name, jiuwenStartupCategory, o.ClockDomain,
			"startup_process_milestone_not_controller_readiness", event.OffsetNS, identity, attrs)
		point.ID, point.Sequence = stableAnalysisID("startup-event", rawRef, fmt.Sprint(event.Sequence)), event.Sequence
		s.Events = append(s.Events, point)
		points[event.Name] = point
	}
	attributes := map[string]any{"startup_pid": o.PID, "recording_errors": o.RecordingErrors,
		"milestones_complete": o.Complete(), "completion": o.Completion, "origin_monotonic_ns": o.OriginNS,
		"clock_anchor_uncertainty_ns": o.AfterNS - o.BeforeNS, "collection_evidence_ref": ref,
		"coverage_scope": "declared_startup_milestones_not_all_process_work_or_http_readiness"}
	s.interval(parentID, "jiuwen.startup.observed_window", jiuwenStartupCategory,
		"first_to_last_recorded_startup_milestone_not_http_readiness", "observed", points[o.Events[0].Name], points[o.Events[len(o.Events)-1].Name], attributes)
	for _, phase := range []struct{ name, start, end, scope string }{
		{"native_utils_import", "native_utils_import_started", "native_utils_import_finished", "native_package_and_common_utils_import_wall_wait_not_pure_cpu"},
		{"workspace_prepare", "workspace_prepare_started", "workspace_prepare_finished", "native_prepare_workspace_call_including_builtin_skill_copy"},
		{"configuration", "configuration_started", "configuration_finished", "launcher_configuration_and_optional_process_observer_verification"},
		{"handlers_import", "handlers_import_started", "handlers_import_finished", "native_handler_import_and_flash_mode_resolution"},
		{"project_prepare", "project_prepare_started", "project_prepare_finished", "native_create_or_restore_project_call"},
		{"interpreter_module_prepare", "agentserver_exec_requested", "native_extension_entered", "execv_request_to_native_extension_entry_including_interpreter_and_module_preparation"},
		{"extension_to_pre_ws", "native_extension_entered", "before_ws_start", "native_extension_entry_to_before_websocket_start_not_http_ready"},
	} {
		start, hasStart := points[phase.start]
		end, hasEnd := points[phase.end]
		if hasStart {
			c.Started++
		}
		if !hasStart || !hasEnd {
			continue
		}
		c.Paired++
		id := stableAnalysisID("operation", rawRef, phase.name)
		s.interval(id, "jiuwen.startup."+phase.name, jiuwenStartupCategory, phase.scope, "observed", start, end,
			map[string]any{"parent_analysis_operation_id": parentID, "phase_start_boundary": phase.start, "phase_end_boundary": phase.end})
		s.Edges = append(s.Edges, AnalysisEdge{From: parentID, To: id, Kind: "parent", Correlation: "exact_id", EvidenceRefs: []string{rawRef}})
	}
}
