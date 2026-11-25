# HELM app: frontend plan (parked; backend first)

Status: **built (2026-11-24).** `src/helm/ui/app.html` (single-page app in a WKWebView),
`src/helm/ui_window.py` (native window, Dock icon while open), `src/helm/api.py` (the
page's API). Login is still a placeholder (not shown).
Product vision: `docs/PRODUCT.md`. Roadmap: `docs/ROADMAP.md`.

## Feel & brand
- A real Mac app with a Wispr Flow-like feel: one calm window + a menu-bar icon.
- Name **HELM**. Palette: burnt orange (primary), white (surfaces), peach (accents,
  highlights, progress). Friendly, plain-language copy; never technical jargon.

## Screens
1. **Log in**: placeholder (accounts later).
2. **"What will you use HELM for?"**: teacher/educator · professional · small
   business owner · student · creator · other. → profile.role
3. **"Your top 3 apps"**: pick from installed apps (with icons). → profile.apps
4. **Home**: time saved (all time / this week), "Deploy your agent" button,
   automations summary, latest recommendations.
5. **First look (15 active minutes)**: progress ring fills only while you're
   active; breaks and pauses are fine. Copy: "Work like you normally do. No
   special actions needed." Pause button + hotkey hint. Live, private status
   ("Watching Chrome · Code · Finder"). Never-watch auto-pause shown clearly.
6. **Your recommendations**: 2–4 cards, each: what we saw (evidence), what we'd
   set up, minutes saved/week, what it touches (local / account / cloud), buttons
   **Set it up** · Not now · Show me what you saw.
7. **Set it up (guided install)**: step list; HELM does its steps (preview →
   do → verify, with undo), you do yours with clear instructions; "Done" checks.
8. **My automations**: on/off, run now, history, time saved each, undo,
   auto-reverted ones explained ("it was adding time, so we turned it off").
9. **Privacy**: what's recorded, never-watch list, Stop & delete everything.

## Tech (proposed)
- pywebview (WKWebView) inside the same Python process as the backend, plus a
  native NSStatusItem, so macOS permissions stay with one app (HELM).
- UI = HTML/CSS/JS talking to a small typed Python API (the same functions the
  CLI uses). No server port needed.

## Backend contracts the UI will need (keep stable)
- profile get/set · session start/pause/resume/stop/progress (active seconds)
- latest analysis + recommendations · decide(approve/deny) · install steps
- automations list/toggle/run/undo · time saved totals · privacy/purge
