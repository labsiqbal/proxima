// The single owner. No role: Proxima has exactly one principal.
export type User = {
	id: number;
	username: string;
	os_user: string;
};
export type Profile = {
	id: number;
	slug: string;
	name: string;
	default_model?: string | null;
	is_default: boolean;
	hermes_home?: string;
	runner_id?: string;
	instructions?: string | null;
	capabilities?: CapabilitySelection | null;
};
export type CapabilitySelection = { skills?: string[]; mcp?: string[] };
export type DetectedSkill = { id: string; name: string; description?: string; source?: string; group?: string };
export type DetectedMcp = { name: string; kind: string; detail?: string };
export type RunnerCapabilities = {
	runner_id: string;
	skills: DetectedSkill[];
	mcp: DetectedMcp[];
	warnings?: string[];
	roots?: string[];
};
export type ContainerIdentity = {
	slug: string;
	name: string;
	path: string;
	owner: string;
	visibility: "private" | "shared";
};
// Whether a project's folder is still where its record says (prune C6):
// "bound" is the healthy case; the others are actionable - the owner points
// Proxima at the folder's real location (rebind) or unlinks the project.
export type ProjectLocationState = "bound" | "missing" | "moved" | "unavailable";
export type ProjectLocation = {
	state: ProjectLocationState;
	path: string;
	message: string;
};
export type ProjectIdentityFacts = {
	label: string | null;
	summary: string | null;
	source: string | null;
};
export type ProjectIdentityComparison = {
	matches: boolean;
	stored: ProjectIdentityFacts;
	found: ProjectIdentityFacts;
};
// One-release compatibility name for the current /api/projects readers and UI.
export type Project = ContainerIdentity & {
	location: ProjectLocation;
};
export type ProjectRebindResult = {
	rebound: boolean;
	path: string;
	previous_path: string;
	identity: ProjectIdentityComparison;
	repaired: {
		ops_path: string | null;
		layout: string[];
		code_areas_dropped: string[];
	};
	project: Project;
};
export type ContainerLiveState = {
	running_tasks: number;
	queued_tasks: number;
	open_attention: number;
};
export type ContainerAreaInventory = {
	total: number;
	code: number;
	ops: number;
};
export type ContainerHealth = {
	registry: "ready" | "unavailable";
	areas: "ready" | "pending" | "attention";
	ops_migration: string;
	graph_freshness: null;
};
export type Container = ContainerIdentity & {
	id: number;
	identity_label: string | null;
	summary: string | null;
	// Which existing doc identified the container (prune C5): container-root
	// relative, e.g. "AGENTS.md" or "ops/container.md"; null = folder-name
	// fallback. No Proxima frontmatter is required anywhere.
	identity_source: string | null;
	source_hash: string | null;
	indexed_at: string | null;
	last_activity_at: string | null;
	live: ContainerLiveState;
	area_inventory: ContainerAreaInventory;
	health: ContainerHealth;
};
// A code area's detected git remote (T9, slice 11). Only present on the
// dedicated areas endpoints; web_url + gh_authenticated are GitHub-only
// enrichment (BYO: the host's own git/gh, Proxima brokers nothing).
export type AreaRemote = {
	name: string;
	url: string;
	web_url: string | null;
	gh_authenticated?: boolean;
};
// The project's work-container areas (T1, slice 1): git-repo subfolders as code
// areas ("." = the root itself) plus the single ops area for everything else.
// push_on_merge is the per-area T9 opt-in (default off); `remote` is undefined
// on payloads that skip detection (project lists) and null when none exists -
// and with no remote the push toggle is never offered.
export type ProjectAreas = {
	code_areas: { id: number; rel_path: string; source: string; push_on_merge?: boolean; remote?: AreaRemote | null }[];
	ops_area: { id: number; rel_path: string } | null;
};
export type OpsMigrationPath = {
	path: string;
	destination: string;
	expected_kind: "directory" | "file";
	legacy_state: string;
	physical_state: string;
	layout: "legacy" | "physical" | "both" | "unavailable";
	usable_from_active_ops: boolean;
};
export type OpsMigrationDetail = {
	project: { id: number; slug: string; name: string };
	phase: string;
	migration_version: number;
	stored_reason: string | null;
	active_ops_path: string | null;
	legacy_owned_paths: OpsMigrationPath[];
	physical_ops: {
		path: string;
		state: string;
		entries: { path: string; kind: string }[];
	};
	inspection: {
		legacy_root: { inspectable: boolean; reason: string | null };
		physical_root: { inspectable: boolean; reason: string | null };
	};
	conflicts: { path: string; reason: string }[];
	retry_safe: boolean;
	retry_action: "adopt" | "migrate" | "revalidate" | null;
	/** Every write a safe "migrate" would perform beyond the planned moves;
	 * null unless retry_action is "migrate" (prune C2 preview contract).
	 * container_doc "generate" only appears for stored pre-C5 migration
	 * manifests; new plans never generate an identity document (prune C5). */
	planned_writes: {
		container_doc: "move" | "generate" | null;
		git_exclude: boolean;
	} | null;
	validation_reason: string | null;
	what_remains_usable: {
		legacy_ops_active: boolean;
		physical_ops_active: boolean;
		available_paths: string[];
		unavailable_paths: string[];
		summary: string;
	};
	attention: {
		status: string;
		created_at: string | null;
		resolved_at: string | null;
	};
	timestamps: {
		started_at: string | null;
		completed_at: string | null;
		updated_at: string | null;
	};
};
// The per-project layout map (prune C4) + memory-writes toggle (prune C5):
// where this project keeps its wiki/artifacts/scripts/uploads (detected from
// the real tree, fixed names as defaults) and whether Proxima's automatic
// memory writers (log.md append + wiki index) are enabled for it.
export type ProjectLayoutArea = {
	path: string;
	source: "detected" | "default";
	exists: boolean;
};
export type ProjectLayout = {
	ops_path: string;
	areas: {
		wiki: ProjectLayoutArea;
		artifacts: ProjectLayoutArea;
		scripts: ProjectLayoutArea;
		uploads: ProjectLayoutArea;
	};
	memory_writes: { enabled: boolean };
};
export type ContainerArea = {
	id: number;
	kind: "code" | "ops";
	rel_path: string;
	source: "auto" | "manual";
	push_on_merge: boolean;
	push_remote_url: string | null;
	remote: AreaRemote | null;
};
export type ContainerAreas = {
	container_id: number;
	container_slug: string;
	code_areas: ContainerArea[];
	ops_area: ContainerArea;
};
export type Runner = {
	id: string;
	displayName: string;
	installed: boolean;
	path?: string | null;
	binary?: string | null;
	hasAdapter: boolean;
	detectionOnly: boolean;
	runnable: boolean;
	/** Server-declared static prerequisite for the Master chat-only contract. */
	masterChatOnly?: boolean;
	/** Server-verified host eligibility for Master, including install and version. */
	masterEligible?: boolean;
	masterUnavailableReason?: string | null;
	notes?: string;
};
export type ChatSession = {
	id: number;
	title: string;
	runner_id: string;
	profile_id?: number | null;
	profile_slug?: string | null;
	profile_name?: string | null;
	project_slug?: string | null;
	project_name?: string | null;
	visibility: "private" | "project";
	updated_at?: string;
	job_id?: number | null;
	workflow_id?: number | null;
	mode?: "chat" | "design" | string;
};
export type ActivityItem = { title: string; status: string; subagent: boolean };
export type FileAreaTarget = {
	kind: "container" | "ops" | "code";
	id: number | null;
};
export type FileTarget = {
	project: string;
	area: FileAreaTarget;
	path: string;
};
export type OutputLink = {
	type:
		| "design"
		| "video-file"
		| "app"
		| "page"
		| "doc"
		| "file"
		| "image"
		| string;
	title: string;
	path: string;
	id?: string;
	dir?: string;
	command?: string;
	project_slug?: string | null;
	target?: FileTarget;
};
export type MessageReview = {
	id: number;
	source_message_id: number;
	session_id: number;
	run_id?: number | null;
	mode: "validate" | "brainstorm" | "debate" | "compare" | string;
	status: "queued" | "running" | "done" | "failed" | string;
	source_runner?: string | null;
	source_profile_id?: number | null;
	reviewer_profile_id?: number | null;
	reviewer_profiles: { id: number; name: string; runner_id: string }[];
	verdict?: string | null;
	gaps: string[];
	depends_on_input: string[];
	revised_content?: string | null;
	suggested_next_move?: string | null;
	raw_transcript?: string | null;
	merge_transcript?: string | null;
	source_original_content?: string | null;
	applied_at?: string | null;
	error?: string | null;
	created_at?: string;
	updated_at?: string;
};
export type ChatMessage = {
	id?: number;
	role: "user" | "system" | "assistant" | "error";
	content: string;
	author?: string | null;
	run_id?: number | null;
	activity?: ActivityItem[];
	output_links?: OutputLink[];
	created_at?: string;
	duration_s?: number;
	turn_restore?: { available: boolean; paths_count: number };
	master_target?: {
		focus_mode: "fleet" | "container";
		focus_container_id: number | null;
		target_mode: "auto" | "explicit";
		target_container_id: number | null;
		target_area_id: number | null;
	};
	/** Immutable Master attribution. Present only on the canonical Master thread. */
	message_focus?: {
		focus_epoch_id: number | null;
		focus_container_id: number | null;
		subject_container_id: number | null;
	};
};
// Autonomous goal loop state for a session.
export type GoalState = {
	objective: string;
	status: "running" | "done" | "blocked" | "capped" | "cancelled" | string;
	iteration: number;
	max: number;
};
export type RunEvent = {
	id: number;
	seq: number;
	type: string;
	run_id: number;
	session_id: number;
	project_id?: number | null;
	payload: Record<string, unknown>;
	created_at: string;
};
export type WikiDraft = {
	title: string;
	path: string;
	body: string;
	related: string[];
	conflicts: string[];
	action: "new" | "merge";
	target?: string | null;
	unparsed?: boolean;
};
// A declared workflow input — collected in the Run modal and used to fill
// {{id}} placeholders in step text on the backend.
export type WorkflowInput = {
	id: string;
	label: string;
	kind: "text" | "url" | "number" | "file";
	required: boolean;
	default?: string;
};
// A reusable recipe step. When creating a workflow only {name, instruction,
// expected_output?, type?} need to be sent; the server fills in the rest.
export type WorkflowStep = {
	id: string;
	name: string;
	instruction: string;
	expected_output: string;
	type: string;
	rules: string | null;
	skill_ids: string[] | null;
	review_required: boolean;
	depends_on: string[] | null;
};
export type Workflow = {
	id: number;
	project_id: number | null;
	name: string;
	description: string;
	category: string;
	status: "active" | "draft" | "archived";
	inputs: WorkflowInput[];
	steps: WorkflowStep[];
	created_by: number | null;
	created_at: string;
	updated_at: string;
};
// A draft promoted from a chat — opens straight into the editor (unsaved).
export type WorkflowDraft = {
	name: string;
	description?: string;
	category?: string;
	inputs?: WorkflowInput[];
	steps: {
		name: string;
		instruction: string;
		expected_output?: string;
		type?: string;
	}[];
};

export type GraphOutputKind = "text" | "json" | "artifact-ref";

// "script" (slice 6, T6) is a deterministic step: it runs a saved script from the
// project's scripts/ library — no LLM, no agent — under the same node state machine.
export type GraphNodeType = "agent" | "trigger" | "script";
// Entry mode stays on the trigger node rather than creating a separate execution path.
export type GraphTriggerKind = "manual" | "scheduled";

export type GraphScheduleConfig = {
	cron: string;
	timezone: string;
	overlap_policy: "skip" | "allow";
	enabled: boolean;
};

export type GraphNodeDefinition = {
	id: string;
	// Absent on graphs authored before node types existed; those are agent nodes.
	type?: GraphNodeType;
	name: string;
	instruction: string;
	// What a good result is, and the constraints on how to get there — the detail a
	// linear recipe step carried. Prose for the runner; output_kind/output_schema
	// stay the enforced contract. Absent when blank: blank is not a constraint.
	expected_output?: string;
	rules?: string;
	// Skill hints for the runner — suggestions in the prompt, not a capability grant;
	// the node's agent profile still decides what is actually enabled.
	skill_ids?: string[];
	// The ONE work area this job binds to (T1/T2, slice 3): a project code area's
	// rel_path (".", "apps/web", …) or "ops". Absent on pre-slice-3 plans.
	target?: string | null;
	// Derived server-side from target — never authored. True means the job runs
	// against the target repo (isolated worktree when the repo flag is on).
	touches_repo?: boolean;
	// The slicer could not decide where this job works: the plan surfaces the
	// question and refuses to start until the owner picks a target.
	target_ambiguous?: boolean;
	target_question?: string | null;
	output_kind: GraphOutputKind;
	output_schema?: Record<string, unknown>;
	review_required?: boolean;
	// Ticket metadata from the slicer (model 2): acceptance is the done-criteria
	// the node's output is judged against; spec_ref anchors the node to a section
	// of the plan spec. Display-only on the canvas — never authored by hand.
	acceptance?: string;
	spec_ref?: string;
	trigger_kind?: GraphTriggerKind;
	// Trigger nodes own the manual intake contract and scheduled cadence.
	inputs?: WorkflowInput[];
	schedule?: GraphScheduleConfig;
	// Script nodes only: the library script this step runs (a path inside the
	// project's scripts/ folder) plus its CLI args. First run — or any run after
	// the script's bytes changed — needs a one-time approval (hash-bound trust).
	command?: string;
	args?: string[];
	// The agent this step runs as. Null/absent = the job's own agent.
	profile_id?: number | null;
	// Canvas position. Absent until the owner drags the node, which is what lets
	// an un-dragged node stay auto-laid-out.
	x?: number;
	y?: number;
};

export type GraphEdge = { from: string; to: string };
export type WorkflowGraph = { nodes: GraphNodeDefinition[]; edges: GraphEdge[] };

export type GraphWorkflowDraft = {
	name: string;
	description?: string;
	category?: string;
	graph: WorkflowGraph;
	steps?: [];
};

export type GraphNodeStatus =
	| "pending"
	| "ready"
	| "running"
	| "review"
	| "done"
	| "failed"
	| "stale";

export type GraphNodeState = {
	id: number;
	job_id: number;
	node_id: string;
	status: GraphNodeStatus;
	output_kind: GraphOutputKind;
	inputs?: unknown;
	output?: unknown;
	checkpoint?: unknown;
	error?: string | null;
	version: number;
	run_id?: number | null;
	started_at?: string | null;
	finished_at?: string | null;
	// Decision-hold (slice 12): a node that surfaced a genuine open decision
	// parks in 'review' with the question; the owner's answer re-runs it.
	question?: string | null;
	answer?: string | null;
	contract_failures?: number;
};

// One satpam supervision action on a job (slice 12, T10): steer (automatic
// corrective prompt), restart (automatic for non-repo work; 'pending' is the
// repo-job approval card), or escalate (plan paused with a plain-language why).
export type SatpamIntervention = {
	id: number;
	job_id: number;
	node_id: string | null;
	action: "steer" | "restart" | "escalate";
	detection: "stalled" | "looping" | "confused";
	status: "applied" | "pending" | "approved" | "dismissed";
	reason: string;
	created_at: string;
	resolved_at: string | null;
};

export type GraphTemplate = {
	id: number;
	project_id?: number | null;
	project_slug?: string | null;
	name: string;
	description?: string;
	category?: string;
	status: string;
	graph: WorkflowGraph;
	// Compatibility projection of graph.trigger.inputs for RunModal and old clients.
	inputs?: WorkflowInput[];
};

// A repo job's isolated-worktree lifecycle (slice 2), attached to job payloads
// only when a worktree row exists — flag-off installs never see it.
export type JobWorktree = {
	area_id: number | null;
	branch: string;
	base_branch: string;
	base_commit: string;
	status: "active" | "merging" | "merged" | "conflict" | "discarded";
	merge_commit: string | null;
	error: string | null;
	worktree_path: string;
	// Push-after-merge outcome (T9, slice 11): null until a push is attempted.
	// push_error carries the exact failing command + output for the blocker
	// card; push_web_url is the GitHub repo link when the remote is GitHub.
	push_status?: "pushed" | "failed" | null;
	push_error?: string | null;
	push_remote?: string | null;
	push_web_url?: string | null;
};

export type RunProjection = {
	status: JobStatus;
	started_at: string | null;
	finished_at: string | null;
	duration_seconds: number | null;
};
export type ProjectionRepair = {
	kind: "status" | "recovery" | "recovery_history";
	state: "pending" | "failed_attribution";
	failure_code: string | null;
	task_event_id: number;
};

export type GraphJob = {
	id: number;
	project_id?: number | null;
	project_slug?: string | null;
	project_name?: string | null;
	workflow_id?: number | null;
	session_id: number;
	title: string;
	status: JobStatus;
	input?: Record<string, unknown>;
	engine: "graph";
	graph: WorkflowGraph;
	node_states: GraphNodeState[];
	// The slicer's spec artifact (model 2): markdown the owner reviews/edits in the
	// plan editor. Null on plans created before specs existed — the spec panel
	// stays hidden then.
	spec_markdown?: string | null;
	// Plan-approval gate (model 2): 'required' drafts must be approved before
	// start; 'exempt' (template/schedule origins) skip the gate entirely.
	// Absent on pre-gate payloads — treat as no gate.
	plan_approval?: "required" | "exempt";
	// Set when the owner approved the exact graph+spec hash on screen. Any edit
	// after this makes the approval stale (start refuses 409 plan_approval_stale).
	plan_approved_at?: string | null;
	worktree?: JobWorktree;
	// Satpam supervision timeline (slice 12); attached only when non-empty.
	satpam?: SatpamIntervention[];
	// The owner's one-line why from the reject-at-review action (slice 4);
	// set only when status became 'failed' through a rejection.
	rejected_reason?: string | null;
	created_at?: string;
	updated_at?: string;
	started_at?: string | null;
	finished_at?: string | null;
	run_projection?: RunProjection;
	projection_repair?: ProjectionRepair | null;
};
// A cron schedule that fires a workflow on a cadence. `cron` is a standard
// 5-field expression (min hour day-of-month month day-of-week).
export type Schedule = {
	id: number;
	workflow_id: number;
	project_id: number | null;
	cron: string;
	timezone: string;
	bindings: Record<string, unknown>;
	input: any;
	overlap_policy: "skip" | "allow";
	enabled: boolean;
	ready: boolean;
	unresolved_inputs: string[];
	unresolved_labels?: string[];
	last_run_minute: string | null;
	last_tick_at: string | null;
	created_by: number | null;
	created_at: string;
	updated_at: string;
};
export type JobStatus =
	| "queued"
	| "running"
	| "review"
	| "done"
	| "failed"
	| "cancelled";
// One step's live execution state inside a job (Step fields + run state).
export type JobStep = WorkflowStep & {
	status: "queued" | "running" | "done" | "failed" | "skipped";
	run_id: number | null;
	output_summary: string | null;
	started_at: string | null;
	finished_at: string | null;
	error: string | null;
	produced_designs?: { id: string; title: string }[];
	produced_artifacts?: import("./api/files").Artifact[];
};
export type Job = {
	id: number;
	project_id: number | null;
	project_slug?: string | null;
	project_name?: string | null;
	workflow_id: number | null;
	session_id: number;
	origin_master_session_id?: number | null;
	title: string;
	status: JobStatus;
	// 'linear' (classic steps) or 'graph' — decides which surface can act on the job,
	// e.g. a review opens on the canvas rather than in TaskWorkspace.
	engine?: string;
	current_step_idx: number;
	input: any;
	steps_state: JobStep[];
	worktree?: JobWorktree;
	// Satpam supervision timeline (slice 12); attached only when non-empty.
	satpam?: SatpamIntervention[];
	// The owner's one-line why from the reject-at-review action (slice 4).
	rejected_reason?: string | null;
	// Durable explanation for a queued delegated Task whose prerequisites are
	// not ready or have failed.
	blocked_reason?: string | null;
	delegation?: {
		id: number;
		origin_session_id?: number | null;
		origin_message_id?: number | null;
		container_id: number;
		target_area_id: number;
		routing_mode: "explicit" | "auto";
		routing_reason?: string | null;
		start_state: "pending" | "blocked" | "starting" | "started" | "failed";
		blocked_reason?: string | null;
	};
	dependencies?: {
		task_id: number;
		depends_on_task_id: number;
		required_status: "review" | "done";
	}[];
	// A non-approval owner decision supersedes the generic review verdict.
	master_decision?: import("./api/master").MasterDecision;
	schedule_id: number | null;
	created_by: number | null;
	created_at: string;
	updated_at: string;
	started_at: string | null;
	finished_at: string | null;
	archived_at: string | null;
	run_projection?: RunProjection;
	projection_repair?: ProjectionRepair | null;
};
export type View =
	| "home"
	| "chat"
	| "master"
	| "projects"
	| "artifacts"
	| "workflows"
	| "activity"
	| "task"
	| "design"
	| "inbox"
	| "profiles"
	| "settings";
export type FileEntry = {
	name: string;
	/** "symlink" entries are warn-and-skip (prune C7): shown so the folder
	 * reads honestly, never followed, and never openable. */
	type: "dir" | "file" | "symlink";
	size: number;
	target?: FileTarget;
	skipped?: boolean;
	reason?: string;
};
