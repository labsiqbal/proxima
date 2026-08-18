import React from "react";
import type {
	ChatMessage,
	RunEvent,
	ActivityItem,
	OutputLink,
	Profile,
} from "../../types";
import { MessageContent } from "./MessageContent";
import { QuestionForm } from "./QuestionForm";
import { splitOnQuestionForms } from "./questionForm";
import { respondPermission } from "../../api/runs";
import { previewTurnRestore, restoreTurn } from "../../api/sessions";
import { designFromImage, isSvgPath, previewUrl } from "../../api/files";
import { useRawBlobUrl } from "../../hooks/useRawBlobUrl";
import { usePrefersReducedMotion } from "../../hooks/usePrefersReducedMotion";
import { ApiError } from "../../api/client";
import { IconArrowDown } from "../shell/icons";
import { MessageReviewSidecar } from "./MessageReviewSidecar";
import { formatRunError } from "./runError";
import { confirmDialog } from "../ui/Dialog";
import { ChatEmpty } from "./ChatEmpty";
import {
	applyThreadScrollFollow,
	isThreadPinnedNearBottom,
} from "./threadScroll";

const ROLE_LABEL: Record<string, string> = {
	user: "You",
	assistant: "Agent",
	error: "Run error",
	system: "Proxima",
};

// Parse a DB timestamp (treat naive timestamps as UTC) → Date, or null.
const parseTs = (s?: string | null): Date | null => {
	if (!s) return null;
	const d = new Date(
		s.replace(" ", "T") + (/[zZ]|[+-]\d\d:?\d\d$/.test(s) ? "" : "Z"),
	);
	return isNaN(d.getTime()) ? null : d;
};
const dayLabel = (d: Date): string => {
	const now = new Date(),
		yest = new Date(Date.now() - 86400000);
	if (d.toDateString() === now.toDateString()) return "Today";
	if (d.toDateString() === yest.toDateString()) return "Yesterday";
	return d.toLocaleDateString(undefined, {
		day: "numeric",
		month: "short",
		...(d.getFullYear() !== now.getFullYear() ? { year: "numeric" } : {}),
	});
};
const timeLabel = (d: Date): string =>
	d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });

type ApprovalOption = { optionId: string; name?: string; kind?: string };

function TurnRestoreButton({ token, message }: { token?: string; message: ChatMessage }) {
	const [busy, setBusy] = React.useState(false);
	const [restored, setRestored] = React.useState(false);
	const [error, setError] = React.useState("");
	if (!token || !message.id || !message.turn_restore?.available || restored) return null;
	const run = async () => {
		if (busy) return;
		setBusy(true); setError("");
		try {
			const impact = await previewTurnRestore(token, message.id!);
			const detail = `${impact.paths.length} path${impact.paths.length === 1 ? "" : "s"}:\n${impact.paths.join("\n")}${impact.warning ? `\n\nWarning: ${impact.warning}` : ""}`;
			const ok = await confirmDialog({ title: "Restore files from before this turn?", message: detail, confirmLabel: "Review restore", danger: true });
			if (!ok) return;
			if (impact.active_master_tasks.length > 0) {
				const acceptConflict = await confirmDialog({
					title: "Master work is active in this project",
					message: `Restoring now may overwrite work from: ${impact.active_master_tasks.map(job => job.title).join(", ")}`,
					confirmLabel: "Restore anyway",
					danger: true,
				});
				if (!acceptConflict) return;
			}
			await restoreTurn(token, message.id!, impact.active_master_tasks.length > 0);
			setRestored(true);
			window.dispatchEvent(new CustomEvent("proxima:files-changed"));
		} catch (err) { setError(err instanceof Error ? err.message : String(err)); }
		finally { setBusy(false); }
	};
	return <div className="turn-restore"><button type="button" className="text-button" disabled={busy} onClick={() => void run()}>{busy ? "Restoring…" : `Restore ${message.turn_restore.paths_count} changed path${message.turn_restore.paths_count === 1 ? "" : "s"}`}</button>{error && <span role="alert">{error}</span>}</div>;
}

// Detect a multiple-choice block at/near the end of an agent message (a) b) c)
// or 1. 2. 3.), since Claude over ACP asks in plain text rather than a tool.
// Returns the option labels so we can render clickable quick-reply buttons.
// Smoothly reveal streamed text. ACP delivers deltas in bursts (a clause at a
// time, with gaps), which reads as choppy. We hold the full text as a target and
// advance a displayed cursor toward it every frame — eased so bursts flow out
// smoothly instead of snapping in. Decouples display cadence from arrival.
function useSmoothReveal(target: string, active: boolean): string {
	const reduced = usePrefersReducedMotion();
	const [shown, setShown] = React.useState(0);
	const targetRef = React.useRef(target);
	targetRef.current = target;
	// Hold the last non-empty target: completion (active=false) clears `target`
	// as the saved message takes over, but the reveal should drain to completion
	// instead of snapping the full text in mid-reveal.
	const heldRef = React.useRef(target);
	if (target) heldRef.current = target;
	// Mutable cursor mirror so the rAF loop can decide continuation synchronously
	// (setState updaters run too late for that).
	const shownRef = React.useRef(0);
	const wasActiveRef = React.useRef(active);
	React.useEffect(() => {
		// A new stream starting (possibly mid-drain from the last one) reveals
		// from scratch.
		if (active && !wasActiveRef.current) {
			shownRef.current = 0;
			setShown(0);
		}
		wasActiveRef.current = active;
		if (reduced) {
			shownRef.current = 0;
			setShown(0);
			return;
		}
		if (!active && heldRef.current.length === 0) {
			shownRef.current = 0;
			setShown(0);
			return;
		}
		let raf = 0;
		const tick = () => {
			const goal = active ? targetRef.current : heldRef.current;
			const prev = shownRef.current;
			if (prev >= goal.length) {
				// Inactive and fully drained: reset for the next stream and stop the
				// loop — the saved message has taken over. While active, keep idling
				// (the next delta can arrive any frame).
				if (!active) {
					if (prev !== 0) {
						shownRef.current = 0;
						setShown(0);
					}
					return;
				}
			} else {
				// Steady cadence: cap chars/frame so big bursts drain smoothly instead
				// of dumping then stalling. ~6/frame ≈ 360 chars/s; the gentle /12
				// catch-up keeps backlog flowing.
				const remaining = goal.length - prev;
				const next =
					prev +
					Math.min(
						remaining,
						Math.max(2, Math.min(6, Math.ceil(remaining / 12))),
					);
				shownRef.current = next;
				setShown(next);
			}
			raf = requestAnimationFrame(tick);
		};
		raf = requestAnimationFrame(tick);
		return () => cancelAnimationFrame(raf);
	}, [active, reduced]);
	if (reduced) return target;
	if (active) return target.slice(0, shown);
	// Draining after completion; once drained (cursor reset), hand off.
	return shown > 0 ? heldRef.current.slice(0, shown) : target;
}

// True when `text` hasn't changed for `ms` while active — i.e. the stream has
// stalled (agent is thinking between steps with nothing currently arriving), so
// we can show a "working" indicator during the otherwise-blank gap.
function useStalled(text: string, ms: number, active: boolean): boolean {
	const [stalled, setStalled] = React.useState(false);
	React.useEffect(() => {
		if (!active) {
			setStalled(false);
			return;
		}
		setStalled(false);
		const id = setTimeout(() => setStalled(true), ms);
		return () => clearTimeout(id);
	}, [text, active, ms]);
	return active && stalled;
}

// Isolated so the per-frame reveal re-renders ONLY this bubble, not the whole
// thread (which would re-run the message list 60×/s and cause stutter).
const StreamingBubble = React.memo(function StreamingBubble({
	target,
	active,
	agentLabel,
	token,
	slug,
}: {
	target: string;
	active: boolean;
	agentLabel: string;
	token?: string;
	slug?: string;
}) {
	const shown = useSmoothReveal(target, active);
	if (!shown) return null;
	// Render as markdown (same as the final message) so there's no plain→formatted
	// snap when the stream hands off to the saved message.
	return (
		<div className="chat-line assistant">
			<strong>{agentLabel}</strong>
			<MessageContent content={shown} token={token} slug={slug} />
		</div>
	);
});

// Whimsical cycling status words (Claude-style "spinner words") shown shimmering
// while the agent reasons, so a working pause reads as alive, not stuck.
const THINK_WORDS = [
	"Thinking",
	"Pondering",
	"Brewing",
	"Percolating",
	"Cogitating",
	"Noodling",
	"Simmering",
	"Mulling",
	"Tinkering",
	"Conjuring",
	"Untangling",
	"Scheming",
];
const ThinkingIndicator = React.memo(function ThinkingIndicator({
	agentLabel,
	showLabel,
}: {
	agentLabel: string;
	showLabel: boolean;
}) {
	const reduced = usePrefersReducedMotion();
	const [i, setI] = React.useState(0);
	React.useEffect(() => {
		if (reduced) return;
		const id = setInterval(() => setI((x) => x + 1), 2400);
		return () => clearInterval(id);
	}, [reduced]);
	return (
		<div className="chat-line pending">
			{showLabel && <strong>{agentLabel}</strong>}
			<span className="shimmer">{THINK_WORDS[i % THINK_WORDS.length]}…</span>
		</div>
	);
});

// Compact shimmer for a collapsed collaboration card that is still working —
// same cycling words as ThinkingIndicator, without the chat-line wrapper.
// `seed` offsets the word cycle so parallel cards don't chant in unison.
const CardThinking = React.memo(function CardThinking({
	seed = 0,
}: {
	seed?: number;
}) {
	const reduced = usePrefersReducedMotion();
	const [i, setI] = React.useState(0);
	React.useEffect(() => {
		if (reduced) return;
		const id = setInterval(() => setI((x) => x + 1), 2400);
		return () => clearInterval(id);
	}, [reduced]);
	return (
		<span className="shimmer">
			{THINK_WORDS[(seed + i) % THINK_WORDS.length]}…
		</span>
	);
});

// "Baked for 6m 9s" — playful elapsed-time label on a finished reply.
const BAKE_VERBS = [
	"Baked",
	"Cooked",
	"Brewed",
	"Crafted",
	"Forged",
	"Simmered",
	"Conjured",
	"Wrangled",
];
const fmtDur = (s: number): string => {
	const m = Math.floor(s / 60);
	return m ? `${m}m ${s % 60}s` : `${s}s`;
};
// Hide the goal-loop sentinel ("GOAL_STATUS: CONTINUE") from the chat — it's a
// control signal for Proxima, not content for the user.
const stripGoalStatus = (s: string): string =>
	s.replace(/\n*GOAL_STATUS:[\s\S]*$/i, "").trimEnd();

// A design-chat reply embeds the whole scene as <design-scene>{…}</design-scene>.
// If such a session ever renders in the main chat (e.g. opened from Home activity),
// strip that block so the raw JSON never leaks — including a still-forming block
// mid-stream (open tag, no close yet). Any prose summary around it is kept.
const stripDesignScene = (s: string): string =>
	s
		.replace(/<design-scene[^>]*>[\s\S]*?<\/design-scene>/gi, "")
		.replace(/<design-scene[^>]*>[\s\S]*$/i, "")
		.trimEnd();
const cleanAssistant = (s: string): string =>
	stripRunnerPreamble(stripDesignScene(stripGoalStatus(s)));

function parseChoices(content: string): string[] {
	const lines = content
		.split("\n")
		.map((l) => l.trim())
		.filter(Boolean);
	const re = /^(?:[-*]\s*)?([a-zA-Z]|\d{1,2})[).]\s+(.{2,90})$/;
	const opts: string[] = [];
	// Walk from the end: collect a trailing run of choice-looking lines.
	for (let i = lines.length - 1; i >= 0; i--) {
		const m = lines[i].match(re);
		if (m) opts.unshift(m[2].trim());
		else if (opts.length) break; // run ended
	}
	// Only treat as choices if there are 2–6 (avoid normal numbered prose/lists).
	return opts.length >= 2 && opts.length <= 6 ? opts : [];
}

// Interactive card: agent asked for permission / a choice. Clicking an option
// sends it back to the waiting agent via the run's permission endpoint.
function ApprovalCard({
	title,
	options,
	runId,
	requestId,
	token,
}: {
	title: string;
	options: ApprovalOption[];
	runId: number;
	requestId: string;
	token?: string;
}) {
	const [chosen, setChosen] = React.useState<string | null>(null);
	// The optionId currently being sent — only that button shows the busy label,
	// so the card's content doesn't reflow and the user keeps their place.
	const [busyId, setBusyId] = React.useState<string | null>(null);
	const [error, setError] = React.useState("");
	const mountedRef = React.useRef(true);
	const actionSeq = React.useRef(0);
	React.useEffect(() => {
		mountedRef.current = true;
		return () => {
			mountedRef.current = false;
			actionSeq.current += 1;
		};
	}, []);
	React.useEffect(() => {
		actionSeq.current += 1;
		setChosen(null);
		setBusyId(null);
		setError("");
	}, [runId, requestId]);
	const pick = async (o: ApprovalOption) => {
		if (busyId || chosen || !token) return;
		const seq = ++actionSeq.current;
		setBusyId(o.optionId);
		setError("");
		try {
			await respondPermission(token, runId, requestId, o.optionId);
			if (mountedRef.current && seq === actionSeq.current)
				setChosen(o.name || o.optionId);
		} catch (e) {
			if (mountedRef.current && seq === actionSeq.current) {
				setError(
					e instanceof ApiError && e.status === 409
						? "This approval request is no longer active."
						: e instanceof Error
							? e.message
							: String(e),
				);
				setBusyId(null);
			}
		}
	};
	const variant = (k?: string) =>
		k?.startsWith("allow")
			? "primary"
			: k?.startsWith("reject")
				? "danger"
				: "";
	return (
		<div
			className={`approval-card enter ${chosen ? "answered" : ""}`}
			role="group"
			aria-label={title}
		>
			<div className="approval-kicker">Approval request</div>
			<div className="approval-title">{title}</div>
			{chosen ? (
				<div className="approval-chosen">
					<span>✓</span>
					{chosen}
				</div>
			) : (
				<div className="approval-options">
					{options.map((o) => (
						<button
							key={o.optionId}
							type="button"
							className={`approval-btn ${variant(o.kind)}`}
							disabled={busyId != null || !token}
							onClick={() => void pick(o)}
						>
							{busyId === o.optionId ? "Sending..." : o.name || o.optionId}
						</button>
					))}
				</div>
			)}
			{error && <div className="approval-error">{error}</div>}
		</div>
	);
}

// Persisted tool/subagent activity for a finished reply — collapsed by default so
// the swarm's work stays inspectable without cluttering the thread. 'Task' items
// are subagent spawns and get highlighted.
function ActivityPanel({ items }: { items: ActivityItem[] }) {
	const [open, setOpen] = React.useState(false);
	const subagents = items.filter((i) => i.subagent).length;
	const summary =
		subagents > 0
			? `${subagents} subagent${subagents > 1 ? "s" : ""} · ${items.length} step${items.length > 1 ? "s" : ""}`
			: `${items.length} step${items.length > 1 ? "s" : ""}`;
	return (
		<div className={`activity-panel ${open ? "open" : ""}`}>
			<button
				className="activity-toggle"
				onClick={() => setOpen((o) => !o)}
				aria-expanded={open}
			>
				<span className={`activity-caret ${open ? "open" : ""}`}>▸</span>
				<span className="activity-summary">Agent activity</span>
				<span className="activity-count">{summary}</span>
			</button>
			{open && (
				<div className="activity-items">
					{items.map((it, i) => (
						<div
							key={i}
							className={`activity-item ${it.status} ${it.subagent ? "subagent" : ""}`}
						>
							<span className="tool-dot" />
							<span className="activity-title">{it.title}</span>
							{it.subagent && <span className="activity-badge">subagent</span>}
						</div>
					))}
				</div>
			)}
		</div>
	);
}

const outputTypeLabel = (t: string) =>
	t === "design"
		? "Design"
		: t === "video-file"
				? "Video"
				: t === "app"
					? "App"
					: t === "page"
						? "Page"
						: t === "doc"
							? "Document"
							: t === "image"
								? "Image"
								: "File";

const outputHint = (o: OutputLink) =>
	o.type === "design"
		? "Editable layered design"
		: o.type === "video-file"
				? "Rendered video file"
				: o.type === "app"
					? o.command
						? `Runnable app · ${o.command}`
						: "Runnable app"
					: o.type === "page"
						? "HTML page"
						: o.type === "doc"
							? "Document"
							: o.path;

/** Spaced accessible name for a Created-outputs open control (avoids ImageTitlepathOpen smash). */
export function resultCardAriaLabel(link: Pick<OutputLink, "type" | "title" | "path">): string {
	const kind = outputTypeLabel(link.type);
	const title = (link.title || link.path || "output").trim();
	return `Open ${kind}, ${title}`;
}

function ResultImage({
	token,
	slug,
	path,
	target,
}: {
	token: string;
	slug: string;
	path: string;
	target?: OutputLink["target"];
}) {
	const blob = useRawBlobUrl(
		isSvgPath(path) ? token : undefined,
		isSvgPath(path) ? slug : undefined,
		path,
		target,
	);
	const src = isSvgPath(path)
		? blob.url || ""
		: previewUrl(slug, path, target);
	if (!src) return null;
	return <img src={src} alt="" loading="lazy" />;
}

function ResultCards({
	links,
	onOpen,
	token,
	slug,
}: {
	links: OutputLink[];
	onOpen?: (link: OutputLink) => void;
	token?: string;
	slug?: string;
}) {
	const [busy, setBusy] = React.useState("");
	const [actionError, setActionError] = React.useState("");
	if (!links.length) return null;
	// Generated media renders right in the thread — no trip to Artifacts needed.
	const projectOf = (link: OutputLink) => link.project_slug || slug;
	const mediaSrc = (link: OutputLink): string => {
		const project = projectOf(link);
		if (!token || !project || isSvgPath(link.path)) return "";
		return previewUrl(project, link.path, link.target);
	};
	// Bridge a generated image into a fresh Design Studio scene (full-bleed layer).
	const toDesignStudio = async (link: OutputLink) => {
		const project = projectOf(link);
		if (!token || !project) return;
		setBusy(`design:${link.path}`);
		setActionError("");
		try {
				const d = await designFromImage(
					token,
					project,
					link.path,
					link.title,
					link.target,
				);
			onOpen?.({ type: "design", id: d.id, title: d.title, path: d.path, project_slug: project });
		} catch (e) {
			setActionError(String(e));
		} finally {
			setBusy("");
		}
	};
	return (
		<div className="result-cards" aria-label="Created outputs">
			<div className="result-cards-title">Created outputs</div>
				{links.map((link, i) => {
					const src = mediaSrc(link);
					const canEditDesign = link.type === "image";
				return (
					<div className="result-item" key={`${link.type}:${link.path}:${i}`}>
						{link.type === "image" && token && projectOf(link) && (src || isSvgPath(link.path)) && (
							<button
								type="button"
								className="result-media"
								onClick={() => onOpen?.(link)}
								disabled={!onOpen}
								title={link.path}
								aria-label={resultCardAriaLabel(link)}
							>
								<ResultImage
									token={token}
									slug={projectOf(link)!}
									path={link.path}
									target={link.target}
								/>
							</button>
						)}
						{link.type === "video-file" && src && (
							<div className="result-media">
								<video src={`${src}#t=0.1`} controls playsInline preload="metadata" />
							</div>
						)}
						<button
							type="button"
							className="result-card"
							onClick={() => onOpen?.(link)}
							disabled={!onOpen}
							title={link.path}
							aria-label={resultCardAriaLabel(link)}
						>
							<span className={`result-badge rt-${link.type}`} aria-hidden="true">
								{outputTypeLabel(link.type)}
							</span>
							<span className="result-main" aria-hidden="true">
								<strong>{link.title || link.path}</strong>
									<small>{outputHint(link)}</small>
							</span>
							<span className="result-open" aria-hidden="true">Open</span>
						</button>
							{canEditDesign &&
								token &&
							projectOf(link) && (
								<div className="result-actions">
									{canEditDesign && (
										<button
											type="button"
											className="ghost-button"
											disabled={busy !== ""}
											onClick={() => void toDesignStudio(link)}
										>
											{busy === `design:${link.path}` ? "Opening…" : "Edit in Design Studio"}
										</button>
									)}
								</div>
							)}
					</div>
				);
			})}
			{actionError && <small className="error-text">{actionError}</small>}
		</div>
	);
}

type CollaborationCard = {
	runId: number;
	parentRunId: number;
	mode: string;
	agentName: string;
	runnerId: string;
	role: string;
	roundLabel: string;
	status: string;
	text: string;
	error?: string;
	order: number;
};

type CollaborationGroup = {
	parentRunId: number;
	mode: string;
	cards: CollaborationCard[];
};

const COLLAB_EVENT_PREFIX = "collaboration.child.";

function buildCollaborationGroups(
	events: RunEvent[],
): Map<number, CollaborationGroup> {
	const groups = new Map<number, CollaborationGroup>();
	const cards = new Map<number, CollaborationCard>();
	for (const event of events) {
		if (!event.type.startsWith(COLLAB_EVENT_PREFIX)) continue;
		const p = event.payload as Record<string, unknown>;
		const parentRunId = Number(p.parent_run_id || 0);
		const runId = Number(p.run_id || event.run_id || 0);
		if (!parentRunId || !runId) continue;
		const mode = String(p.mode || "brainstorm");
		let group = groups.get(parentRunId);
		if (!group) {
			group = { parentRunId, mode, cards: [] };
			groups.set(parentRunId, group);
		}
		let card = cards.get(runId);
		if (!card) {
			card = {
				runId,
				parentRunId,
				mode,
				agentName: String(p.agent_name || "Agent"),
				runnerId: String(p.runner_id || "agent"),
				role: String(p.role || "participant"),
				roundLabel: String(p.round_label || "Agent response"),
				status: String(p.status || "queued"),
				text: "",
				order: event.id,
			};
			cards.set(runId, card);
			group.cards.push(card);
		}
		card.agentName = String(p.agent_name || card.agentName);
		card.runnerId = String(p.runner_id || card.runnerId);
		card.role = String(p.role || card.role);
		card.roundLabel = String(p.round_label || card.roundLabel);
		card.status = String(p.status || card.status);
		if (event.type === "collaboration.child.delta") {
			card.status = "running";
			card.text += String(p.text || "");
		} else if (event.type === "collaboration.child.completed") {
			card.status = "done";
			card.text = String(p.text || card.text);
		} else if (event.type === "collaboration.child.failed") {
			card.status = "failed";
			card.error = String(p.error || "Agent failed");
		} else if (event.type === "collaboration.child.cancelled") {
			card.status = "cancelled";
		}
	}
	return groups;
}

function renderableCollaborationCards(
	group?: CollaborationGroup,
): CollaborationCard[] {
	// Synthesis is delivered as the final chat message (both modes), so its
	// card would be a duplicate.
	return (group?.cards || [])
		.filter((card) => card.role !== "synthesis")
		.sort((a, b) => a.order - b.order);
}

/** Head control label for a collab card - never includes body text. */
export function collabCardAriaLabel(
	card: { agentName: string; roundLabel: string; status: string },
	closed: boolean,
): string {
	const action = closed ? "Expand" : "Collapse";
	return `${card.agentName}, ${card.roundLabel}, ${card.status}. ${action}`;
}

/**
 * Drop leading runner banners/skills dumps (Pi often prefixes the real answer
 * with `pi v…` plus a Skills catalog). Used for main chat bubbles, collab
 * previews, and matches server-side strip_runner_preamble for stored rows.
 * Handles compact markdown (`## Skills - /path`) and plain multiline catalogs
 * (`Skills\n/path\n/path`). Real answers may start with a ## heading OR
 * bold/plain prose, so the dump ends on skill path lines and --- separators.
 */
export function stripRunnerPreamble(text: string): string {
	if (!text) return "";
	let cleaned = text.trim();
	// Skill path item: markdown bullet, bare absolute path line, or whitespace.
	const skillItem = "(?:[ \\t]*-[ \\t]+\\/\\S+|[ \\t]*\\n[ \\t]*\\/\\S+|\\s)";
	const piPreamble = new RegExp(
		`^\\s*pi\\s+v[\\d.]+\\b(?:\\s*---|\\s*##\\s+skills\\b${skillItem}+|\\s*skills\\b${skillItem}+)*\\s*(?:---\\s*)?`,
		"i",
	);
	const skillsHeading = new RegExp(
		`^\\s*(?:##\\s+)?skills\\b${skillItem}*(?:---\\s*)?`,
		"i",
	);
	// Backticked Run: command (older Pi) or bare rest-of-line (current ACP).
	const updateNotice =
		/^\s*New version available:\s*\S+(?:\s*\([^)]*\))?(?:\.\s*Run:\s*(?:`[^`]+`|[^\n]+))?\s*/i;
	for (let i = 0; i < 3; i += 1) {
		const next = cleaned
			.replace(piPreamble, "")
			.replace(skillsHeading, "")
			.replace(updateNotice, "")
			.replace(/^[ \t\r\n-]+/, "");
		if (next === cleaned) break;
		cleaned = next;
	}
	return cleaned.trim();
}

function CollaborationCards({
	group,
	token,
	slug,
}: {
	group?: CollaborationGroup;
	token?: string;
	slug?: string;
}) {
	const cards = renderableCollaborationCards(group);
	// Debate reads as a conversation: alternate cards left/right per speaker
	// (first-seen agent = left, opponent = right).
	const debateSide = new Map<number, string>();
	if (group?.mode === "debate") {
		const agentSides = new Map<string, number>();
		for (const card of cards) {
			const key = `${card.agentName}|${card.runnerId}`;
			if (!agentSides.has(key)) agentSides.set(key, agentSides.size);
			debateSide.set(
				card.runId,
				(agentSides.get(key) || 0) % 2 ? "side-right" : "side-left",
			);
		}
	}
	// Brainstorm and debate cards share one behavior (clickable, collapse to a
	// 2-line preview once every agent finished) so the UI stays familiar.
	const isCollapsibleMode =
		group?.mode === "brainstorm" || group?.mode === "debate";
	// Cards stay collapsed by default — including while streaming (a compact
	// shimmer shows live work instead of an ever-growing expanded card). The
	// user can expand any card at any time; expanded ones are never re-closed.
	const cardIdsKey = cards.map((card) => card.runId).join("|");
	const [collapsed, setCollapsed] = React.useState<Set<number>>(() =>
		isCollapsibleMode ? new Set(cards.map((card) => card.runId)) : new Set(),
	);
	const [touched, setTouched] = React.useState<Set<number>>(() => new Set());
	React.useEffect(() => {
		if (!isCollapsibleMode || !cardIdsKey) return;
		const runIds = cardIdsKey.split("|").map((id) => Number(id));
		setCollapsed((current) => {
			const next = new Set(current);
			let changed = false;
			for (const runId of runIds) {
				if (!touched.has(runId) && !next.has(runId)) {
					next.add(runId);
					changed = true;
				}
			}
			return changed ? next : current;
		});
	}, [cardIdsKey, isCollapsibleMode, touched]);
	if (!group || cards.length === 0) return null;
	const title = group.mode === "debate" ? "Debate rounds" : "Brainstorm agents";
	const toggle = (runId: number) => {
		setTouched((current) => {
			const next = new Set(current);
			next.add(runId);
			return next;
		});
		setCollapsed((current) => {
			const isClosed = current.has(runId);
			if (isCollapsibleMode && isClosed) {
				const next = new Set(cards.map((card) => card.runId));
				next.delete(runId);
				return next;
			}
			const next = new Set(current);
			if (isClosed) next.delete(runId);
			else next.add(runId);
			return next;
		});
	};
	return (
		<div className={`collab-cards ${group.mode}`}>
			<div className="collab-cards-title">{title}</div>
			<div className="collab-card-grid">
				{cards.map((card) => {
					const closed = collapsed.has(card.runId);
					const isBrainstormCard = isCollapsibleMode;
					const bodyText = stripRunnerPreamble(card.text || "");
					const preview = (bodyText || card.error || "Waiting for this agent…")
						.replace(/\s+/g, " ")
						.trim();
					const cardClass = `collab-card ${card.status} ${closed ? "collapsed" : ""} ${isBrainstormCard ? "clickable" : ""} ${debateSide.get(card.runId) || ""}`;
					// Mouse users can still click the collapsed preview body; keyboard
					// focus stays on the head button (the only real control).
					const toggleOnClick = (event: React.MouseEvent<HTMLDivElement>) => {
						if (!isBrainstormCard) return;
						const target = event.target as HTMLElement;
						if (target.closest("a, button, input, textarea, select")) return;
						toggle(card.runId);
					};
					const busy = ["queued", "running"].includes(card.status);
					const content = closed ? (
						<div className="collab-card-preview">
							{busy ? (
							<CardThinking seed={card.runId} />
						) : (
							preview || "No output yet."
						)}
						</div>
					) : bodyText.trim() ? (
						<MessageContent content={bodyText} token={token} slug={slug} />
					) : card.error ? (
						<div className="collab-card-error">{formatRunError(card.error)}</div>
					) : (
						<div className="collab-card-empty">Waiting for this agent…</div>
					);
					const headLabel = collabCardAriaLabel(card, closed);
					return (
						<div
							key={card.runId}
							className={cardClass}
							onClick={toggleOnClick}
						>
							{/* Head is the real control so body text never becomes the name. */}
							<button
								className="collab-card-head"
								type="button"
								onClick={(event) => {
									event.stopPropagation();
									toggle(card.runId);
								}}
								aria-expanded={!closed}
								aria-label={headLabel}
							>
								{!isBrainstormCard && (
									<span className="collab-card-caret" aria-hidden="true">
										{closed ? "▸" : "▾"}
									</span>
								)}
								<span className="collab-card-title">
									<strong>{card.agentName}</strong>
									{/* Leading space keeps fallback names from reading as "DefaultIdea lane 1". */}
									<span> {card.roundLabel}</span>
								</span>
								<span className="collab-card-controls">
									<em>{card.status}</em>
									{isBrainstormCard && (
										<span className="collab-card-action" aria-hidden="true">
											{closed ? "Expand" : "Collapse"}
										</span>
									)}
								</span>
							</button>
							{!isBrainstormCard && (
								<div className="collab-card-meta">{card.runnerId}</div>
							)}
							<div className="collab-card-body">{content}</div>
						</div>
					);
				})}
			</div>
		</div>
	);
}

export function ChatThread({
	messages,
	events,
	pendingRunId,
	token,
	slug,
	agentName,
	profiles,
	onQuickReply,
	onOpenOutput,
	onMessageUpdated,
	emptyContent,
	scrollAnchor,
	onScrollAnchorChange,
	scrollRestoreKey,
	surfaceActive = true,
	sending = false,
}: {
	messages: ChatMessage[];
	events: RunEvent[];
	pendingRunId?: number | null;
	token?: string;
	slug?: string;
	agentName?: string;
	profiles?: Profile[];
	onQuickReply?: (text: string) => void;
	onOpenOutput?: (link: OutputLink) => void;
	onMessageUpdated?: (messageId: number, content: string) => void;
	/** Surface-specific teaching copy for embedded empty threads. */
	emptyContent?: React.ReactNode;
	scrollAnchor?: number | null;
	onScrollAnchorChange?: (scrollTop: number) => void;
	scrollRestoreKey?: string | null;
	/** False while the keep-alive Chat pane is hidden behind another surface. */
	surfaceActive?: boolean;
	/** True between optimistic send and the run landing — shows the thinking
	 * indicator immediately instead of waiting 2 RTTs for pendingRunId. */
	sending?: boolean;
}) {
	// Label = recorded author (username for people, profile/agent name for the
	// agent); falls back to the live agent name or the generic role label.
	const labelFor = (m: ChatMessage) =>
		m.author ||
		(m.role === "assistant"
			? agentName || "Agent"
			: ROLE_LABEL[m.role] || "Proxima");
	const agentLabel = agentName || "Agent";
	const reducedMotion = usePrefersReducedMotion();
	// The live streaming bubble shows while a run is pending. The owner clears
	// pendingRunId only AFTER reloading the stored message, so the live text never
	// double-renders with (or vanishes before) the saved message (anti-flicker).
	// `sending` covers the pre-run gap (optimistic send → createRun resolves).
	const live = !!pendingRunId || sending;
	const streaming = pendingRunId
		? events
				.filter((e) => e.type === "message.delta" && e.run_id === pendingRunId)
				.map((e) => String(e.payload.text || ""))
				.join("")
		: "";
	// Prose to stream (everything before a forming <question-form>), revealed smoothly.
	const formCut = streaming.indexOf("<question-form");
	const prose = cleanAssistant(
		formCut >= 0 ? streaming.slice(0, formCut).trimEnd() : streaming,
	);
	const waiting = live && !streaming;
	const stalled = useStalled(streaming, 700, live);
	// Stable ref so memoized message elements don't invalidate each render.
	const onQuickReplyRef = React.useRef(onQuickReply);
	onQuickReplyRef.current = onQuickReply;
	const stableReply = React.useCallback(
		(t: string) => onQuickReplyRef.current?.(t),
		[],
	);

	// Compact tool-activity cards for the live run (from ACP tool.start/tool.complete).
	const tools: { id: string; title: string; status: string }[] = [];
	if (live) {
		const byId = new Map<
			string,
			{ id: string; title: string; status: string }
		>();
		for (const e of events) {
			if (e.run_id !== pendingRunId) continue;
			if (e.type === "tool.start") {
				const id = String(e.payload.id ?? e.id);
				byId.set(id, {
					id,
					title: String(e.payload.title || "tool"),
					status: "running",
				});
			} else if (e.type === "tool.complete") {
				const id = String(e.payload.id ?? "");
				const card = byId.get(id);
				if (card) card.status = String(e.payload.status || "completed");
			}
		}
		tools.push(...byId.values());
	}
	// Show a "thinking" indicator while the run is live but momentarily producing
	// nothing — before the first token, or in the gap after a tool finishes while
	// the agent reasons about its next step (no running tool, stream stalled).
	const hasRunningTool = tools.some((t) => t.status === "running");

	// Interactive approval/question cards for the live run.
	const approvals: {
		requestId: string;
		title: string;
		options: ApprovalOption[];
	}[] = [];
	if (live) {
		const byId = new Map<
			string,
			{ requestId: string; title: string; options: ApprovalOption[] }
		>();
		for (const e of events) {
			if (e.run_id !== pendingRunId || e.type !== "approval.request") continue;
			const requestId = String(e.payload.request_id);
			byId.set(requestId, {
				requestId,
				title: String(e.payload.title || "Permission required"),
				options: (e.payload.options || []) as ApprovalOption[],
			});
		}
		approvals.push(...byId.values());
	}

	const collaborationGroups = React.useMemo(
		() => buildCollaborationGroups(events),
		[events],
	);
	const liveCollaborationGroup = pendingRunId
		? collaborationGroups.get(pendingRunId)
		: undefined;
	// Suppress the bubble/thinking only while cards are actively working (their
	// shimmer covers it). Once every card is done, the synthesis phase streams
	// into the parent bubble like a normal reply — with the thinking indicator
	// filling any silent gap before/between deltas.
	const hasBusyCollaborationCards = renderableCollaborationCards(
		liveCollaborationGroup,
	).some((card) => ["queued", "running"].includes(card.status));
	const showThinking =
		live &&
		!hasRunningTool &&
		!hasBusyCollaborationCards &&
		(waiting || stalled);

	const scrollRef = React.useRef<HTMLDivElement>(null);
	// Default pinned so an overflowing session open lands on latest once.
	// Short threads that fit the viewport never force a bottom jump (see
	// applyThreadScrollFollow) — content stays top-anchored under the header.
	const pinnedRef = React.useRef(true);
	const restoredScrollRef = React.useRef(false);
	const restoreIdentityRef = React.useRef<string | null | undefined>(undefined);
	const pageLeavingRef = React.useRef(false);
	const [atBottom, setAtBottom] = React.useState(true);
	const restoreIdentity = scrollRestoreKey ?? null;

	React.useEffect(() => {
		const leaving = () => { pageLeavingRef.current = true; };
		window.addEventListener("beforeunload", leaving);
		window.addEventListener("pagehide", leaving);
		return () => {
			window.removeEventListener("beforeunload", leaving);
			window.removeEventListener("pagehide", leaving);
		};
	}, []);

	if (restoreIdentityRef.current !== restoreIdentity) {
		restoreIdentityRef.current = restoreIdentity;
		restoredScrollRef.current = false;
		pinnedRef.current = true;
	}

	const onScroll = () => {
		const el = scrollRef.current;
		if (
			!el ||
			pageLeavingRef.current ||
			el.closest<HTMLElement>("[hidden]") != null
		) return;
		// A newly mounted thread can emit scrollTop=0 before its messages arrive.
		// Do not let that transient boot position overwrite a persisted anchor.
		if (
			!restoredScrollRef.current &&
			scrollAnchor != null &&
			scrollAnchor > 0
		) return;
		const pinned = isThreadPinnedNearBottom(
			el.scrollHeight,
			el.scrollTop,
			el.clientHeight,
		);
		pinnedRef.current = pinned;
		setAtBottom(pinned);
		onScrollAnchorChange?.(el.scrollTop);
	};

	// Follow new content only when pinned AND the thread actually overflows.
	// Short conversations stay at the top (no messenger-style bottom glue).
	// While a keep-alive Chat surface is still hidden, or a persisted anchor has
	// not been applied yet, do not force the bottom - hidden layout reports
	// clientHeight 0 and would clamp/steal the restore.
	React.useLayoutEffect(() => {
		const el = scrollRef.current;
		if (!el || !surfaceActive) return;
		if (el.closest<HTMLElement>("[hidden]") != null || el.clientHeight <= 0) return;
		if (
			!restoredScrollRef.current &&
			scrollAnchor != null &&
			scrollAnchor > 0
		) {
			return;
		}
		applyThreadScrollFollow(el, pinnedRef.current);
	}, [
		messages,
		streaming,
		waiting,
		tools.length,
		collaborationGroups,
		scrollAnchor,
		surfaceActive,
	]);

	React.useLayoutEffect(() => {
		const el = scrollRef.current;
		if (!el || scrollAnchor == null || !surfaceActive) return;

		const tryRestore = () => {
			if (restoredScrollRef.current) return true;
			if (messages.length === 0 && scrollAnchor > 0) return false;
			// Keep-alive Chat mounts under [hidden] while Design/Workflows is primary.
			// Restoring then clamps to 0 and latches restoredScrollRef - defer until visible.
			if (el.closest<HTMLElement>("[hidden]") != null || el.clientHeight <= 0) {
				return false;
			}
			el.scrollTop = Math.min(
				scrollAnchor,
				Math.max(0, el.scrollHeight - el.clientHeight),
			);
			const pinned = isThreadPinnedNearBottom(
				el.scrollHeight,
				el.scrollTop,
				el.clientHeight,
			);
			pinnedRef.current = pinned;
			setAtBottom(pinned);
			restoredScrollRef.current = true;
			return true;
		};

		if (tryRestore()) return;
		if (typeof ResizeObserver === "undefined") return;
		const ro = new ResizeObserver(() => {
			tryRestore();
		});
		ro.observe(el);
		return () => ro.disconnect();
	}, [messages.length, restoreIdentity, scrollAnchor, surfaceActive]);

	const scrollToBottom = () => {
		const el = scrollRef.current;
		if (el) {
			el.scrollTo({
				top: el.scrollHeight,
				behavior: reducedMotion ? "auto" : "smooth",
			});
			pinnedRef.current = true;
			setAtBottom(true);
		}
	};

	const empty = messages.length === 0 && !live;

	// Memoized so the message list isn't rebuilt on every streaming tick — only
	// when messages / live actually change. Keeps streaming light.
	const messageEls = React.useMemo(
		() =>
			messages.map((message, index) => {
				const ts = parseTs(message.created_at);
				const prevTs =
					index > 0 ? parseTs(messages[index - 1].created_at) : null;
				const showDay =
					ts && (!prevTs || ts.toDateString() !== prevTs.toDateString());
				const messageCollaboration =
					message.role === "assistant" && message.run_id
						? collaborationGroups.get(message.run_id)
						: undefined;
				return (
					<React.Fragment
						key={message.id != null ? `persisted-${message.id}` : `optimistic-${index}`}
					>
						{showDay && (
							<div className="chat-day-sep">
								<span>{dayLabel(ts!)}</span>
							</div>
						)}
						{messageCollaboration && (
							<CollaborationCards
								group={messageCollaboration}
								token={token}
								slug={slug}
							/>
						)}
						{/* No entrance animation on assistant messages — they stream in (or load from
          history), so re-animating on stream→saved handoff causes an end-of-reply flicker. */}
						<div
							className={`chat-line ${message.role}${message.role === "assistant" ? "" : " enter"}`}
						>
							<strong>
								{labelFor(message)}
								{/* Leading space keeps screen readers from reading "owner04:16 AM". */}
								{ts && <span className="chat-time"> {timeLabel(ts)}</span>}
							</strong>
							{message.role === "assistant" &&
							message.content.includes("<question-form") ? (
								splitOnQuestionForms(message.content).map((seg, si) =>
									seg.kind === "form" ? (
										<QuestionForm
											key={si}
											form={seg.form}
											disabled={live || index !== messages.length - 1}
											onSubmit={stableReply}
										/>
									) : (
										cleanAssistant(seg.text).trim() && (
											<MessageContent
												key={si}
												content={cleanAssistant(seg.text)}
												token={token}
												slug={slug}
											/>
										)
									),
								)
							) : (
								<MessageContent
									content={
										message.role === "assistant"
											? cleanAssistant(message.content)
											: message.role === "error"
												? formatRunError(message.content)
												: message.content
									}
									token={token}
									slug={slug}
								/>
							)}
							{message.role === "assistant" &&
								message.output_links &&
								message.output_links.length > 0 && (
									<ResultCards
										links={message.output_links}
										onOpen={onOpenOutput}
										token={token}
										slug={slug}
									/>
								)}
							{message.role === "assistant" &&
								message.activity &&
								message.activity.length > 0 && (
									<ActivityPanel items={message.activity} />
								)}
							{message.role === "assistant" && message.duration_s ? (
								<div className="msg-duration">
									{BAKE_VERBS[(message.id || 0) % BAKE_VERBS.length]} for{" "}
									{fmtDur(message.duration_s)}
								</div>
							) : null}
							{message.role === "assistant" && message.id && (
								<TurnRestoreButton token={token} message={message} />
							)}
							{message.role === "assistant" && message.id && (
								<MessageReviewSidecar
									token={token}
									message={message}
									events={events}
									tokenSlug={slug}
									profiles={profiles}
									onMessageUpdated={onMessageUpdated}
								/>
							)}
						</div>
					</React.Fragment>
				);
			}),
		[
			messages,
			live,
			token,
			slug,
			stableReply,
			onOpenOutput,
			onMessageUpdated,
			profiles,
			events,
			collaborationGroups,
		],
	);

	return (
		<div className="thread" ref={scrollRef} onScroll={onScroll}>
			<div className="chat-log">
				{empty && (emptyContent ?? <ChatEmpty />)}
				{messageEls}
				{(tools.length > 0 ||
					(live && streaming.includes("<question-form"))) && (
					<div className="tool-cards enter">
						{tools.map((t) => (
							<div key={t.id} className={`tool-card ${t.status}`}>
								<span className="tool-dot" />
								{t.title}
							</div>
						))}
						{live && streaming.includes("<question-form") && (
							<div className="tool-card running">
								<span className="tool-dot" />
								Creating interactive form…
							</div>
						)}
					</div>
				)}
				{liveCollaborationGroup && (
					<CollaborationCards
						group={liveCollaborationGroup}
						token={token}
						slug={slug}
					/>
				)}
				{approvals.map((a) => (
					<ApprovalCard
						key={`${pendingRunId}:${a.requestId}`}
						title={a.title}
						options={a.options}
						runId={pendingRunId as number}
						requestId={a.requestId}
						token={token}
					/>
				))}
				{(() => {
					// Quick-reply buttons: when the agent finished asking (not live) and its
					// last message ends in a choice list, let the user click instead of type.
					if (live || !onQuickReply || messages.length === 0) return null;
					const last = messages[messages.length - 1];
					if (last.role !== "assistant") return null;
					const choices = parseChoices(last.content);
					if (!choices.length) return null;
					return (
						<div className="quick-replies enter">
							{choices.map((c, i) => (
								<button
									key={i}
									className="quick-reply-btn"
									onClick={() => onQuickReply(c)}
								>
									{c}
								</button>
							))}
						</div>
					);
				})()}
				<StreamingBubble
					target={hasBusyCollaborationCards ? "" : prose}
					active={live}
					agentLabel={agentLabel}
					token={token}
					slug={slug}
				/>
				{showThinking && (
					<ThinkingIndicator agentLabel={agentLabel} showLabel={!prose} />
				)}
			</div>
			{!atBottom && (
				<button
					className="scroll-bottom"
					onClick={scrollToBottom}
					aria-label="Scroll to latest"
					title="Scroll to latest"
				>
					<IconArrowDown size={18} />
				</button>
			)}
		</div>
	);
}
