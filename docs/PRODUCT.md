# HELM: product vision (2026-11-23)

A real Mac app (Wispr Flow-like feel), not a CLI. Brand: **HELM**, burnt orange +
white + peach.

## Flow
1. Log in (placeholder for now).
2. "What will you use HELM for?": teacher/educator · professional · small business
   owner · student · creator · other.
3. "Your top 3 most-used apps" (pick from installed apps).
4. Home → **Deploy your agent**: a 15-minute "first look".
5. Work normally; no special actions. Breaks are fine: the 15 minutes are
   *active* minutes (idle and paused time don't count). Progress ring + encouraging copy.
6. At 15 active minutes the agent makes a few recommendations, **ultra-specific to
   what it saw** (each cites the evidence), not from a fixed list.
7. It doesn't just discover, it **installs**: accept a recommendation → HELM
   walks you through it, doing the steps it can itself (preview → do → verify →
   undo available) and guiding you through the rest.
8. After that, the learning loop: running time saved, auto-revert, evolve.

## What the agent observes (metadata, never content)
- Apps opened/used and for how long, app category (from the app bundle), switches.
- Clicks: *counts* per app, as a measure of manual effort (no coordinates, no keystrokes).
- File system audit: Downloads/Desktop/Documents structure: folder names
  (depth ≤2), file counts by type, age, clutter, duplicates. File names never leave the Mac.
- Chrome domain + page type, clipboard *counts*, file events.

## Agent knowledge: daily technique library
A research job (Claude + web search) collects new automation techniques into a
structured, dated catalog. Each entry records who it's for (occupation, apps), the
signals that show it's needed, the steps, and which HELM actions can install it. The
agent retrieves the ~20 most relevant entries into context for each user. It's
refreshed daily or weekly, download-only on the client, and sends no user data.
