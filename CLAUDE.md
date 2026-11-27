# Helm: CLAUDE.md

A consumer, Cofia-style agent (see `docs/ROADMAP.md`): it watches *how* I work
(metadata only), mines repeated patterns, builds automations from a vetted action
library, and offers them for review → launch, with undo. A "consultant" also
recommends current AI/workflow tools from my profile + sessions. Every
recommendation/automation ends in an explicit approve/deny. Built for my own Mac
first, then everyday consumers. Original brief: `prompt.MD`; direction: ROADMAP.
CLIL
helm session, then helm show, then helm consult --session, then helm recs approve N.
## Non-negotiables (every change, every phase)
1. **Local by default; one opt-in cloud exception.** Observation, detection,
   ranking and narration are local (Ollama behind a swappable `Narrator`; Helm
   must still work with NO model). The ONLY cloud call is consultant mode
   (`consultant.py`, Anthropic API, decided 2026-11-23). Its payload is built
   solely from `profile.yaml` (user-written) + titles of already-decided recs.
   Never events, detections, window titles, files, domains or bundle ids. The
   user sees the exact payload and approves every send; each send is stored in
   `consult_runs`. With `--session` / the menu flow, it also sends the
   session summary from `summary.summarize()`: app names, minutes, switch counts,
   Chrome domains + page types, clipboard/file counts and extensions. Window
   titles, file names, paths, URLs and bundle ids are never sent (tests
   `test_capture.py::test_summary_..._cloud_safety`, `test_consultant.py`).
   Every consult with a session must return ≥1 rec `based_on: observed_session`
   with evidence; otherwise nothing is stored.
2. **Metadata only.** Never capture keystroke content, passwords, screenshots,
   clipboard content, full URLs or page content. Browser = domain + coarse path
   type. `Event` is `extra="forbid"`; don't loosen it.
3. **Auto-pause** in never-watch apps/sites and private windows (`privacy.py`).
   When unsure, block. Labels shown to the user never contain the domain.
4. **Retention:** raw `events` deleted after `retention_hours` (24). Only
   detections/recommendations/automations/feedback persist.
5. **One data folder:** everything Helm records is in `~/helm/data/` (gitignored).
   `config.yaml`, `never_watch.yaml` (and the user profile) live in `~/helm/` and survive purge.
6. **Always stoppable & visible:** menu-bar icon always shows off / watching /
   paused; pause, hotkey (⌃⌥⌘P), Stop & delete everything. Capture writes go
   through `db.record_event`, which only inserts while state == watching (one
   SQL statement, so there's no race window). Never bypass it.
7. **Model-written code runs only as a sandboxed, approved, reversible script**
   (decided 2026-11-24; was "no code execution"). Prefer vetted actions; scripts
   (`scripts.py`) for the long tail; `run_in_terminal` for steps that need the person.
   Every script: declared perms enforced by macOS Seatbelt (writes only where declared
   + a private temp dir; network denied unless declared; secrets unreadable), safety
   scan (no sudo, no curl|sh, no Keychain/secrets; system changes flagged and need a
   separate OK), full code + dry run (HELM_DRY_RUN=1, all writes denied) shown before
   approval, SHA-256 pinned, env scrubbed of keys/tokens, timeout, and an undo script.
   **One-click undo:** files in declared home folders are snapshotted before every run;
   `automations.undo_everything` restores them, runs undo scripts, moves files back,
   reverts config. Never weaken these to make a design pass.
   **A step only "worked" if** it exited 0, the sandbox blocked nothing (denials read
   from the system log, matched by a per-run tag), and its `verify` check passes. Exit
   0 with error-looking output and no check → Claude judges. Otherwise
   `troubleshoot.py` diagnoses (sandbox denial → exact-path permission fix; else
   Claude) and proposes a fix the person approves; failed attempts are rolled back
   first; lessons go to memory.
8. **Detection is deterministic** (pure functions over events, pytest fixtures).
   The LLM narrates and breaks ties; it is not the detector.
9. **Every recommendation (observed or consultant) ends in an explicit approve/deny.**
   Preview → approve → apply → one-click undo for anything Helm applies. Consultant
   setup steps are shown to the user, never executed.
   Every applied fix is in `automations` with a working undo.
10. **Never install system-wide anything** (launchd jobs, Shortcuts, Ollama,
    shell rc edits) without showing exactly what will be installed and getting a yes.

## Stack & layout
- Python 3.13 (pinned: pyobjc), `uv venv` + `uv pip install -e ".[dev]"`; rumps,
  pyobjc, pydantic v2, PyYAML, pytest. `quickmachotkey` for the hotkey (Carbon
  RegisterEventHotKey: sees only our combo, needs no Accessibility).
- `src/helm/`: `schema.py` (all contracts), `db.py` (SQLite, migrations,
  capture guard), `state.py` (state machine), `privacy.py` (never-watch),
  `maintenance.py` (prune, purge), `menubar.py`, `cli.py` (`helm …`),
  `profile.py` + `consultant.py` (cloud consultant: `helm profile|consult|recs`).
- Consultant model: `claude-opus-5-5`, effort high, web search, server-side refusal
  fallback (`fallbacks="default"`); results come back through a strict tool and
  are re-validated with pydantic before storage. Key: `ANTHROPIC_API_KEY` or `~/helm/.env`.
- Capture: `capture.Sampler.tick()` once a second (menu-bar timer, or `helm session`),
  OS calls only in `macos.py`, URLs reduced in `browser.py`, aggregates in
  `summary.py`. One capturer at a time (`CaptureLock`). Browser window titles are
  never recorded (page titles = content); other titles are sanitized and stay local.
- Run as `packaging/dist/Helm.app` (`packaging/build_app.sh`, py2app alias mode,
  ad-hoc signed) so macOS permissions belong to Helm, not Terminal.
- Menu app and CLI share state only through the DB (1s poll). Short-lived
  connections everywhere so purge never leaves a live handle.
- Schema changes = append to `db.MIGRATIONS`; never edit a shipped migration.

## Agent pipeline (guarantees: keep them tested)
session ends (`cli.analyze_and_save`) →
  1. `patterns`: mine + save (abstract, persistent)
  2. `agent_context.snapshot_session`: freeze the cloud-safe summary; the agent's input
     survives the 24h raw-event prune, so failed consults can be retried later
  3. `local_recs.generate`: ≥1 deterministic, session-specific rec (works offline)
  4. `learning.after_session`: score/revert/evolve automations
consult (optional, cloud) → `agent_context.build` (bounded, versioned, ref ids) →
  Claude must cite `evidence_refs` that exist; ungrounded "observed" recs are dropped.
Phase B signals: click COUNTS per app (NSEvent global mouse monitor, no permission,
no positions; discarded while unwatched), app categories (bundle + overrides),
per-session file-system audit (`fs_audit.py`: counts/ages/clutter/dupes; file names
never stored; folder names local unless `share_folder_names`; full audit pruned with
raw events, cloud view kept in the snapshot).
Technique library (`techniques.py`): curated seed (`techniques_seed.json`, real
features only) + refreshes (Claude + web search; payload = role + apps + library
titles; every entry must validate and cite https sources) in ~/helm/techniques/
(survives purge: knowledge, not activity). Retrieval is local + deterministic:
signals derived from evidence → top-20 techniques in the agent context as
`technique:` refs. A technique ref alone never grounds an "observed" rec.
Auto-refresh only while role+apps equal what the user approved.
Use-cases (`usecases.py`): n8n public template metadata (title, short desc, apps,
AI flag, views, link; no workflow JSON) imported with a FIXED app-name list only;
matched locally to apps you use (profile + desktop + Chrome web apps) → up to 8
`usecase:` refs in the agent context. Community text is sanitized and treated as
data; usecase/technique refs never ground an observed rec. Check n8n's terms
before shipping this to other users.
Act layer: `system_profile.py` (this Mac's constraints) → `builder.py` (Claude designs
an AutomationSpec within the action library; reference generated from the pydantic
models; check_draft = validate + verify + misfile warnings, sent back once) →
`automations.py` (verify, plan, install with separate OK for system changes, Runner
while HELM is open, execute → learning.record_run, turn_off, undo_moves) →
`actions.py` (the only executable actions; HELM_FILES_HOME sandboxes tests).
Everyday actions (no code, for non-developers): reminder, calendar_block (a repeating
event created once at install; removed on turn-off/undo), create_note, notify, quit_apps
(never Finder/Dock/HELM), open_folder. AppleScript gets every value as argv, never spliced
into script text. Whatever they create is logged in `automation_items` and deleted by undo.
`memory.py`: facts from helm.db (+ optional mem0 backend) feed the builder.
App UI: `menubar.py` is the controller (minimal menu: status, saved, Open HELM, Pause,
Quit; capture, sessions, runner, notifications). The HELM window = `ui_window.AppWindow`
(WKWebView, Dock icon while open) loading `ui/app.html`, which calls `api.Api` methods
(`m_*`; slow ones threaded) and receives `emit` events (status, session_done, setup,
ran, recs_changed). First launch shows onboarding (welcome → role → top 3 apps →
audit permission → audit results → dashboard); the audit is a zero-minute session so
its findings become first recommendations. No native alerts in the page: use sheets.
Live recommendations (`live_recs.py`): while watching, about once a minute, the same
deterministic detectors run over the session so far. A clear habit becomes one rec at once
(≥3 active min, ≤2 per session, ≥5 min apart, each habit surfaced live only once, automated
or dismissed habits skipped). The macOS notification is generic (no sites/files), and
session-end recs skip what was already surfaced.
Opportunities (`opportunities.py`): services you use (apps, top apps, Chrome sites) × AI tools
you have (Claude Code, Claude app) − what's already connected (server NAMES only from
~/.claude.json) → "HELM can build it" recs, each with an offline template whose every step has a
verify. Background mode (`background.py`, ~/helm/settings.json, off by default): rolling
sessions while open; optional design-ahead with Claude (≤ N/day) that NEVER installs. Every
install still needs approval. Stop turns background off. Manual/terminal steps carry verify
checks; setups end with a final re-check. Each automation's code is exported read-only to
`data/automations/<id>-<name>/` (`code_export.py`); HELM runs the pinned copy, not these files.
Recording invariants: probes fail soft; sleep/lock gaps are idle; sessions count
active seconds; interruptions pause as `interrupted` (resumable), never "watching".

## Conventions 
- Boring code, legible end-to-end. Atomic writes. Audit every action in
  `audit_log` (actions only, never activity data).
- Recipes / detectors / fix templates / playbook items must stay general:
  the small-business version will need dozens, mostly non-developer.
  Tag dev-only recipes `audience: dev`.
- Download-sorting fixes integrate with fileAgent (`~/workspaceManager`), not duplicate it.
- Commit after each phase; stop for review after each phase.

## Known open items
- Phase 5: purge must first list un-undone automations and offer to undo them.
- Default never-watch keywords include `insurance`/`tax`/`health`. Fine for me, but
  they would blind Helm for insurance agencies/tax preparers in the SMB version.
- Menu-action capture (Export/Save As) and zsh-history fingerprints are deferred to
  Phase 3, added only if a detector needs them.
- Wispr Flow pastes via the clipboard, which inflates clipboard counts; detectors must discount it.
