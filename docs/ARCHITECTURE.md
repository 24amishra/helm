# HELM agent architecture

Status as of 2026-11-24. ✅ built and tested · 🟡 in progress · ⬜ planned.

> **Revised 2026-11-24 (user decisions):**
> 1. **Claude reasons about and custom-builds every solution** for *this* user's
>    machine. No one-size-fits-all templates: Claude gets a **system profile**
>    (macOS version, hardware, installed apps, available tools, permissions, folder
>    structure) and must design within those constraints. Helm verifies feasibility
>    locally before anything is installed. Templates remain only as the offline
>    floor and as worked examples for Claude.
> 2. **Persistent memory via a service:** an Anthropic **memory store** per user,
>    so the agent learns from every interaction over time. Section ⑦ below.

HELM is not one big LLM loop. It's a **deterministic pipeline with an LLM
reasoning step in the middle**. Everything that touches your Mac (observing, deciding
what's allowed, executing, undoing) is plain code we can test. Claude is used only
where judgment and current knowledge matter, and its output is always validated
before it does anything.

```
                          ┌──────────────────────── CONTROL (always available) ────────────────────────┐
                          │ menu bar / CLI · state machine off/watching/paused · hotkey · never-watch   │
                          │ auto-pause · Stop & delete everything · CaptureLock (one capturer)          │
                          └──────────────┬──────────────────────────────────────────────────────────────┘
                                         │ state gates every write (db.record_event)
 ① OBSERVE  (on device, metadata only)  ▼
 ┌──────────────────────────────────────────────────────────────────────────────────────────────────┐
 │ Sampler.tick() 1/s          FolderThread 1/5s        fs_audit (once/session)   ClickCounter        │
 │ app · title(sanitized) ·    created/moved/renamed    counts by type/age,       mouse-click COUNT   │
 │ Chrome domain+page type ·   (inode, ext only)        clutter, dupes, folders   per app             │
 │ clipboard COUNT · idle ·                                                                          │
 │ lock · sleep gaps           probes fail soft · timeouts · active-seconds clock · resumable sessions │
 └───────────────┬──────────────────────────────────────────────────────────────────────────────────┘
                 ▼  events (raw, 24h)          fs_audits (24h)
 ② UNDERSTAND  (on device, deterministic) ── runs when a session ends: cli.analyze_and_save()
 ┌──────────────────────────────────────────────────────────────────────────────────────────────────┐
 │ summary.summarize      minutes/app/domain/category, switches, copy→switch, clicks, file ops        │
 │ patterns               events → abstract steps → episodes → repeated sequences + known recipes     │
 │ agent_context.snapshot freeze cloud-safe summary + fs view + pattern ids  (survives 24h prune)     │
 │ techniques.signals     evidence → signals (downloads_clutter, copy_between_apps, email_heavy, …)   │
 └───────────────┬──────────────────────────────────────────────────────────────────────────────────┘
                 ▼
 ③ KNOW  (agent knowledge, public, survives purge)
 ┌──────────────────────────────────────────────────────────────────────────────────────────────────┐
 │ technique library   28 curated + refreshed (Claude+web, sourced, validated)  → top-20 by signals   │
 │ n8n use-cases       1.5k real-world examples (metadata only)                 → top-8 by your apps  │
 └───────────────┬──────────────────────────────────────────────────────────────────────────────────┘
                 ▼
 ④ DECIDE  (what to recommend)
 ┌──────────────────────────────────────────────────────────────────────────────────────────────────┐
 │ local_recs  ✅ deterministic, always ≥1 specific rec, carries technique how-to (works offline)     │
 │ consultant  ✅ CLOUD: Claude Opus 5.5 + web search, given profile + snapshot + techniques +        │
 │                use-cases. Must cite evidence_refs that exist; observation ref required.           │
 │ ranking     confidence × minutes saved/week × ease of setup                                       │
 └───────────────┬──────────────────────────────────────────────────────────────────────────────────┘
                 ▼  recommendation → YOU: Approve / Deny / Not useful   (feedback table)
 ⑤ ACT  (install + run)
 ┌──────────────────────────────────────────────────────────────────────────────────────────────────┐
 │ builder     ✅ rec → AutomationSpec (data). Local templates per technique; asks you for what      │
 │                evidence can't know (e.g. destination folder). CLOUD option: Claude composes a    │
 │                spec from a rec or your own prompt (`helm build "…"`): validated, never code.      │
 │ actions     ✅ vetted library: move_files_rule · open_apps · open_urls · run_shortcut ·           │
 │                shell_alias · manual · script (sandboxed model-written code) · run_in_terminal     │
 │                (you + verify). Snapshots before every script → one-click "Undo everything".      │
 │ install     ✅ preview (plan) → approve (+ separate yes for system changes like ~/.zshrc) → apply │
 │ runner      ✅ while HELM is open: file rules on file-appears, daily triggers, Run now           │
 └───────────────┬──────────────────────────────────────────────────────────────────────────────────┘
                 ▼  every run timed
 ⑥ LEARN  (on device)  ─── outcomes also written to ⑦ MEMORY
 ┌──────────────────────────────────────────────────────────────────────────────────────────────────┐
 │ learning ✅ saved = manual baseline − your time with it − leftover manual steps                   │
 │          auto-revert (adds time / failing / ignored) · rollback v2→v1 · propose v2 (approval)    │
 │          running "time saved" total in the menu bar                                               │
 └──────────────────────────────────────────────────────────────────────────────────────────────────┘
```

## ⑦ MEMORY (service: Anthropic memory store) ⬜

```
            ┌──────────── HELM Agent (Anthropic Managed Agent) ────────────┐
 payload ──►│ reasons over: snapshot + system profile + techniques +       │──► recs / AutomationSpecs
 (approved) │ use-cases + MEMORY                                           │    (validated locally)
            │        ▲ reads                    │ writes inferences        │
            └────────┼──────────────────────────┼──────────────────────────┘
                     │   /mnt/memory/helm-user/ │
            ┌────────┴──────────────────────────▼──────────────────────────┐
            │ memory store (per user, versioned, audit trail, redactable)  │
            │  profile.md       role, apps, goals, constraints             │
            │  system.md        machine + tools the agent may build with   │
            │  decisions.md     approved / denied / not useful (+ notes)   │◄── HELM writes facts
            │  automations.md   what was installed, time saved, reverted   │    deterministically
            │  preferences.md   agent's inferences ("prefers keyboard…")   │    (host-side API)
            └──────────────────────────────────────────────────────────────┘
                     │ mirrored locally: ~/helm/memory/  ("What HELM remembers")
```

- **What may be stored:** learned preferences, decisions, outcomes, system facts.
  Never raw activity, titles, file names, paths, URLs, or credentials.
- **Who writes:** HELM writes facts (decisions, automation results) itself; the agent
  writes only its inferences (into preferences.md). Every write is a memory version
  you can inspect, roll back, or redact.
- **Your control:** "What HELM remembers" view, edit/delete any memory, and
  **Stop & delete everything also deletes the memory store** and its versions.
- **Why a Managed Agent:** memory stores attach to Managed Agents sessions
  (mounted as files). The consultant and builder run as one agent with custom
  tools (`submit_recommendations`, `submit_automation_spec`); sessions are deleted
  after each run so conversation history isn't retained beyond the memory you can see.
- **Offline / no-credit floor:** local recs + local templates keep working without
  the service.

## System profile (input to every build) ✅

`system_profile.py`: macOS version, chip/RAM, free disk, installed apps (names),
default browser, Shortcuts available (+ your shortcut names, local unless shared),
shell, Homebrew/Python/Node present, n8n installed?, which permissions HELM has.
Claude must design within it; `builder.verify()` re-checks every referenced app,
folder, shortcut and permission before install, and refuses specs that don't fit.

## Where the LLM is (and isn't)

| Step | Who decides | Why |
|---|---|---|
| What happened | code | must be exact, testable, private |
| What patterns exist | code | deterministic, explainable, fixture-tested |
| Which knowledge is relevant | code (signals → retrieval) | bounded context, no hallucinated matches |
| **What to recommend** | **Claude** (+ local floor) | judgment + current knowledge |
| **How to build it** | **Claude**, custom for your system + memory (templates only offline) | every solution tailored |
| Does it fit this Mac | code (`builder.verify` vs system profile) | no installs that can't work |
| Is the spec allowed | code (pydantic + action rules) | the model never gets to execute anything |
| Doing it / undoing it | code (action library) + **Claude-written scripts** in a macOS sandbox with declared perms, approved, pinned, snapshotted | do the work for you, one-click undo |
| Did it help, keep or revert | code (learning loop) | honest measurement |

## Trust boundaries

- **Never leaves the Mac:** raw events, window titles, file names, paths, URLs, bundle
  ids, full fs audit, move logs.
- **May go to Claude, after you see and approve the exact text:** profile (role, apps,
  goals), session snapshot (minutes, counts, domains, extensions), pattern
  descriptions, retrieved technique/use-case entries.
- **Goes to n8n:** only a fixed list of generic app names.
- **Untrusted inputs:** model output (validated + ref-checked), n8n community text
  (sanitized, treated as data), technique refreshes (schema + https sources).

## Robustness guarantees (each has tests)

Capture can't stall (timeouts) or die (fail-soft probes). Sleep and lock gaps count
as idle. Sessions are resumable. Nothing is recorded while paused, nor leaked after.
The agent's input is frozen at session end, so consults can be retried. Every finished
session yields ≥1 grounded recommendation, even offline. Ungrounded recommendations
are dropped. Every automation is measured and auto-reverted if it costs time.

## Data stores

`~/helm/data/helm.db` (activity, deleted by purge): sessions, events (24h),
fs_audits (24h), session_analyses, patterns + sightings, detections,
recommendations, feedback, consult_runs, automations, automation_runs,
manual_fallbacks, automation_proposals, audit_log.
`~/helm/` (preferences/knowledge, kept): config.yaml, profile.yaml,
never_watch.yaml, techniques/{catalog,usecases}.json.

## Decisions

1. ✅ Builder: **Claude custom-builds every solution** within the system profile;
   templates = offline floor + examples.
2. ✅ Memory: **Anthropic memory store** via a Managed Agent (beta; session runtime
   billed on top of tokens).
3. ✅ Rules run only while HELM is open (no launchd). ✅ Every install needs approval.
4. ✅ Memory: mem0 open source on this Mac (`memory_mem0.py`): Claude extracts and merges
   facts, fastembed bge-small embeddings, local Qdrant, all in ~/helm/data/memory/
   (purged with everything). Telemetry forced off. Writes: decisions, installs,
   turn-offs, learning-loop outcomes (background). Reads: consultant + builder.
   Guard refuses paths/emails/URLs. The API key never goes through mem0's config.

## Build safety net (live-tested 2026-11-24)
Claude's designs vary run to run. Every design is validated against the action
models (reference generated from them), verified against the system profile, and
dry-run; files whose names point at a *different* existing folder are flagged and
sent back to Claude to narrow the rule, and shown as ⚠ in your preview.
