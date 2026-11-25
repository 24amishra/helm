# Helm roadmap: a consumer, Cofia-style automation agent

Model (2026-11-23): **Cofia** (YC W26) for everyday people instead of ops teams.
Cofia "learns how you work and proactively automates your repetitive tasks. No
more prompting or workflow builders": it watches system events, mines repeatable
patterns, builds a custom agent, and offers it; you review and launch it.

Helm does the same for one person on their own Mac, local-first:

    watch (metadata) → mine repeated patterns → build an automation → offer it
         → you review (plain-English preview + dry run) → launch → undo anytime

## Deliberate differences from Cofia
- **No network-traffic capture.** Signals: frontmost app, idle, Chrome domain +
  page type, file events, clipboard *counts*, sanitized titles (local only).
- **Automations are data, not code.** Claude composes an `AutomationSpec` from a
  fixed, vetted action library; Helm validates, previews, dry-runs, executes, and
  can undo every action. No model-written code ever runs.
- **Cloud sees abstractions only** (pattern tokens + counts + your profile),
  previewed before sending. Raw events never leave the Mac.
- **Consumer surface:** menu bar + a small inbox window, a time-saved card,
  a trust ladder you climb deliberately.

## Done
- Phase 1: menu-bar shell, state machine, pause/hotkey/delete-everything, never-watch.
- Phase 1b: consultant (profile → current AI/workflow recs, approve/deny).
- Phase 2: capture + session summary; consultant recs grounded in a session.

- Learning loop (`learning.py`): every run is scored against the manual baseline
  (saved = manual time - your time with it - leftover manual steps). Automations
  that add time, keep failing, or get ignored are auto-reverted (the safe direction;
  re-enable in one click). A v2 that is worse than v1 is rolled back. Repeated
  leftover steps become a *proposed* v2 (needs approval). Running "time saved"
  is shown in the menu bar and by `helm saved`.

- Backend hardening (2026-11-23): active-minute sessions, sleep/lock gaps, fail-soft
  probes with timeouts, folder thread, resumable interruptions; agent context
  snapshots, evidence-ref validation, local fallback recs.

- Phase B (2026-11-23): click counts per app, app categories, file-system audit,
  file-system findings in local recs and the agent context.

- Phase C (2026-11-23): technique library: 28 curated seed techniques across roles,
  evidence→signals retrieval, approved cloud refresh (validated, sourced, deduped),
  library in consult context + local recs, optional gated auto-refresh.

- Use-cases (2026-11-23): 1.5k real-world examples from n8n's public templates,
  matched to your apps, given to the agent as inspiration. Future: prompt-to-build
  automations: local ones as HELM action specs, cross-account ones as n8n
  workflows the user runs in local/self-hosted n8n (templates as examples).

- Phase D/E (2026-11-24): system profile, Claude-designed automations tailored to
  the Mac (template fallback offline), vetted action library, verify/plan/install,
  runner while HELM is open, undo, misfile safety net, memory facts. Live-tested.

- 2026-11-25: live recommendations mid-session (live_recs.py + "Spotted just now" card,
  notification opens HELM); everyday actions for non-developers (Reminders, Calendar
  blocks, Notes, notifications, quit apps for focus, open folder) with one-click undo.

## Next (re-planned 2026-11-23 around docs/PRODUCT.md)
- **Phase A: HELM app shell.** One process: native window (WKWebView via pywebview,
  HTML/CSS UI in burnt orange/white/peach) + menu-bar item. Onboarding (login
  placeholder → occupation → top 3 apps), home (time saved, deploy agent), live
  first-look screen (15 *active* minutes, breaks OK).
- **Phase B: richer observation.** App categories, click counts per app, file-system
  audit (structure, types, age, clutter, duplicates).
- **Phase C: technique library.** Daily/weekly research job → structured catalog →
  retrieval into the agent's context.
- **Phase D: the agent.** Session evidence + patterns + FS audit + occupation/apps
  + retrieved techniques → specific recommendations, each with evidence and an
  install plan.
- **Phase E: install.** Vetted action library executed by HELM (preview, dry run,
  verify, undo) + guided steps for the rest; feeds the learning loop.
- **Phase F: keep learning + weekly report** (learning loop core already built).
