# Proxima — Documentation Hub

**Start here.** This is the single entry point to every doc. It separates the
**durable reference** (the source of truth — kept accurate) from **living logs**
(session notes, snapshots) and **historical** point-in-time docs (design plans,
audits — kept for context, not maintained).

> **One-line what-it-is:** a self-hosted, single-user **control plane for AI
> agents** - a FastAPI backend + React PWA that drives Claude Code / Codex / Grok /
> Hermes / Pi over ACP. It ships no model and no credentials of its own; the work it
> orchestrates (chat → plans of reviewable jobs → workflows, plus designs and
> artifact records) is domain-neutral — code, content, and ops alike.

**New here?** Start with the **[visual tour](tour.md)** — screenshots of every surface.

---

## 📘 Reference — the source of truth

Keep these accurate. If the code changes, update the matching doc (the API and
Database docs update themselves — see [Keeping docs fresh](#keeping-docs-fresh)).

| Doc | What it answers | Maintained |
| --- | --- | --- |
| [reference/tech-stack.md](reference/tech-stack.md) | What is it built with? (backend, frontend, runtime, ops) | by hand |
| [reference/architecture.md](reference/architecture.md) | How is it structured, and how do the main flows work? | by hand |
| [adr/README.md](adr/README.md) | Why significant architecture and policy decisions are in force | append-only records |
| [reference/api.md](reference/api.md) | Every HTTP/WebSocket endpoint | **generated** |
| [reference/database.md](reference/database.md) | Every table, column, index | **generated** |
| [CAPABILITIES.md](CAPABILITIES.md) | What every feature does + why (code-derived feature map) | by hand |
| [ui-shell.md](ui-shell.md) | Shell IA: the single-workspace flow navigation, tool rail, gates, accessibility, and extension points | by hand |
| [workflow-graph.md](workflow-graph.md) | How the default workflow graph engine plans, executes, reviews, and corrects DAGs | by hand |
| [task-delegation.md](task-delegation.md) | Durable scoped Task creation, replay, dependencies, recovery, and caller extension contract | by hand |
| [master-supervision.md](master-supervision.md) | Master queue-start authority, durable Task/Satpam chat projection, and session event contract | by hand |
| [master-persistence-migration.md](master-persistence-migration.md) | In-place Alpha-to-Master identity, compatibility, invariants, and recovery matrix | by hand |
| [master-integrated-acceptance.md](master-integrated-acceptance.md) | Final Master-orchestrator requirement matrix and disposable-fixture acceptance evidence | by hand |
| [linux-daily-driver-acceptance.md](linux-daily-driver-acceptance.md) | Linux Mint server and CachyOS/Tailscale daily-driver support matrix | by hand |
| [runner-conformance.md](runner-conformance.md) | Runner contracts and the fail-closed chat-only Master boundary | by hand |
| [adding-workflow-node-type.md](adding-workflow-node-type.md) | Extension playbook and invariants for node execution/output contracts | by hand |
| [reference/feature-map.md](reference/feature-map.md) | Per-feature grid: where the code lives, tables/events touched, relations, status | by hand |
| [reference/feature-guides.md](reference/feature-guides.md) (+ [general.md](reference/feature-guides/general.md), [design.md](reference/feature-guides/design.md)) | The per-feature quality-bar guides injected into runner preambles | by hand |
| [product/vision.md](product/vision.md) · [product/core-flows.md](product/core-flows.md) | Product direction + the intended user flows | by hand |
| [security-boundaries.md](security-boundaries.md) · [prompt-injection-hardening.md](prompt-injection-hardening.md) | Threat model + hardening | by hand |
| [DESIGN-STUDIO.md](DESIGN-STUDIO.md) | Design Studio: agent contract, scene schema, flag | by hand |
| [../bundled-skills/README.md](../bundled-skills/README.md) | The shipped capability bundle: bundled skills, opt-out, recommended-tools list | by hand |
| [tour.md](tour.md) | Visual tour — screenshots of every surface | by hand |
| [evidence/auth-onboarding-accessibility/README.md](evidence/auth-onboarding-accessibility/README.md) | Disposable real-browser auth/onboarding pass, redacted GET-only Tailscale entry check, Lighthouse report, and before/after screenshots | `npm --prefix apps/web run test:accessibility` |
| [evidence/linux-daily-driver/README.md](evidence/linux-daily-driver/README.md) | Disposable real-browser platform labels, Master state, and validated PNG evidence | `scripts/capture-linux-daily-driver-evidence.mjs` |
| [evidence/scheduled-workflow-trust/README.md](evidence/scheduled-workflow-trust/README.md) | Disposable real-browser scheduled-workflow trust pass with stable before/after PNGs (missing binding refusal and Run now exact job) | `npm run test:e2e:schedules` (assertions); add `--screenshots docs/evidence/scheduled-workflow-trust` to regenerate captures |
| [evidence/master-desk-chat-surface/README.md](evidence/master-desk-chat-surface/README.md) | Disposable real-browser before/after for the Delegate Master desk becoming a chat surface, plus its tightened rail, at desktop and narrow widths in both themes (#152) | by hand (recipe in that README) |
| [evidence/collapsed-sidebar-rail/README.md](evidence/collapsed-sidebar-rail/README.md) | Disposable real-browser before/after for the collapsed Work sidebar becoming one tile column, with measured geometry, in three themes (#153) | by hand (recipe in that README) |
| [evidence/mobile-shell-and-composer/README.md](evidence/mobile-shell-and-composer/README.md) | Disposable real-browser before/after for Delegate collapse parity, the ten-item 390px phone inventory in both modes, and the floating Master trigger clearing the composer, with measured geometry (#154) | by hand (recipe in that README) |
| [evidence/inbox-destination/README.md](evidence/inbox-destination/README.md) | Disposable real-browser capture of the Inbox destination and the ephemeral header at desktop and 390px in both themes, plus the dismiss/persistence assertions and the two phone-width sheet bugs it exposed (#157/#158) | by hand (recipe in that README) |
| [evidence/artifact-toolbar-back/README.md](evidence/artifact-toolbar-back/README.md) | Disposable real-browser before/after for the artifact editor's way back moving to the head of its toolbar, with the app-wide back-placement survey (#159) | by hand (recipe in that README) |
| [evidence/tool-dock-collapse-and-phone/README.md](evidence/tool-dock-collapse-and-phone/README.md) | Disposable real-browser before/after for the right dock's header collapse control, its removal at phone width, and the Preview tool's duplicate close button, with measured geometry in both themes (#160/#156/#161) | by hand (recipe in that README) |
| [evidence/dark-status-surfaces/README.md](evidence/dark-status-surfaces/README.md) | Dark-theme danger/warning/success token surfaces captured from a disposable stylesheet harness, no live app or data (#155) | by hand (`harness.html` kept in that folder) |

**Operations & contributing:** [installation.md](installation.md) ·
[backup.md](backup.md) · [development-tools.md](development-tools.md) ·
[RELEASING.md](RELEASING.md) ·
[../CONTRIBUTING.md](../CONTRIBUTING.md)

**Root-level intros (audience-facing):** [../README.md](../README.md) (users) ·
[../PRODUCT.md](../PRODUCT.md) (product pitch) · [../QUICKSTART.md](../QUICKSTART.md)
(get running) · [../DESIGN.md](../DESIGN.md) (design language) ·
[../MAP.md](../MAP.md) (repo map: open-first index, layout, edges) ·
[../AGENTS.md](../AGENTS.md) (rules for agents working in this repo).

## 📝 Living logs — current state, not reference

These change constantly and describe *now*, not the durable design. Read for the
latest state; don't treat as spec.

| Doc | Role |
| --- | --- |
| [ROADMAP.md](ROADMAP.md) | What's next / planned. |
| `STATUS.md` · `bugfix-log.md` · `wiki/` · `CLAUDE-HANDOFF.md` | Maintainer-local living logs and session handoffs (untracked; present on maintainer machines only). |

## 🧭 Pending design

- **Meeting Mode** — cross-model critique loop, approved & parked on branch
  `feat/meeting-mode` (not in `main`). Its design note lives in `docs/plans/`, which is
  **git-ignored** (internal planning docs are kept out of the public repo); consult it
  locally before reviving that feature.

## 🗄️ Historical

Frozen audit/history docs live in the maintainer-local `archive/` folder
(untracked; maintainer machines only).

These tracked docs are kept for the trail but are **not maintained** — they describe
a point in time, not current behavior:

| Doc | What it froze |
| --- | --- |
| [PRUNE-SPEC.md](PRUNE-SPEC.md) | The executed minimal-prune plan (#123–#142, closed 2026-08-02/03) — historical record of what was removed and why |
| [ui-flow-status-m2-m8.md](ui-flow-status-m2-m8.md) | M2–M8 UI-flow milestone status mirror (Alpha-era names, pre-rename) |
| [alpha/STATUS.md](alpha/STATUS.md) | Alpha build status, completed 2026-07-24 — predates the Alpha→Master rename |
| [pr/alpha-composer-rail-running/](pr/alpha-composer-rail-running/) | PR screenshot JPGs from the Alpha composer/rail work — images only, no README |
| [architecture.md](architecture.md) | Moved stub — the maintained reference is [reference/architecture.md](reference/architecture.md) |

---

## Keeping docs fresh

The two reference docs that go stale fastest — **API** and **Database** — are
generated straight from the code, so they can't drift:

```bash
# from the repo root, after changing routes or the DB schema:
python3 scripts/gen_docs.py
# (or, if the bare python can't import the app package:)
apps/api/.venv/bin/python scripts/gen_docs.py
```

This updates `reference/api.md` (parsed from the route decorators) and
`reference/database.md` (introspected from a throwaway DB built with the app's own
`init_db` + migrations) only when their semantic content changes. An unchanged run
preserves the existing generation footer so the drift check stays clean. Both files
are marked **GENERATED - do not edit by hand**.

For the hand-maintained docs, the rule of thumb: **change the code and its doc in the
same commit.** When you add a feature, update [CAPABILITIES.md](CAPABILITIES.md); when
you change a flow or component, update [reference/architecture.md](reference/architecture.md);
when you change a dependency, update [reference/tech-stack.md](reference/tech-stack.md).

## Doc map at a glance

```text
docs/
├── README.md              ← you are here (the hub / single entry point)
├── reference/             ← SOURCE OF TRUTH (keep accurate)
│   ├── tech-stack.md          hand-maintained
│   ├── architecture.md        hand-maintained (structure + flows)
│   ├── api.md                 GENERATED  ← scripts/gen_docs.py
│   └── database.md            GENERATED  ← scripts/gen_docs.py
├── CAPABILITIES.md        ← feature map (source of truth for "what does X do")
├── workflow-graph.md      ← graph workflow feature and operator guide
├── adding-workflow-node-type.md ← graph extension playbook
├── product/               ← vision + core flows
├── *.md (ops/dev/security)← installation, backup, developing, security…
├── plans/                 ← pending design (meeting-mode)
├── alpha/ · pr/           ← historical (see the Historical table above)
└── ROADMAP.md             ← what's next (living)
```
