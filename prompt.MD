Build prompt: Workflow Scout (personal MVP)

Paste everything below into Claude Code from an empty project folder on your Mac. "Workflow Scout" is a working name. Rename freely.

You're helping me build Workflow Scout, a local-first macOS agent that quietly watches how I work for 15 minutes, finds one inefficient habit, and offers one easy fix. I'm building it for myself first, centered on my own workflow, before adapting it for non-technical small-business owners. Optimize for "useful to me this week," not for scale.

Who I am and what I already have
I'm a Python developer on macOS. I've built local agents before. My repo fileAgent (workspace-manager) has launchd agents (janitor, download sorter, reporter), a config.yaml pattern, logs and state under ~/workspaceManager/, and a "never delete, every move logged and reversible" rule. Reuse those patterns and conventions where they fit.
I also built sreAgents, which uses pydantic-validated handoffs between stages, state that persists so runs can resume, and a hard rule that nothing applies without human review. Use the same discipline here.
The product in one paragraph

I start a session from the menu bar. For 15 minutes the agent silently records metadata only about how I work: which app is in front, window titles, file events, browser domains, menu actions like Export or Save As, and clipboard activity (never content). When the session ends, it matches what it saw against a library of known inefficient patterns ("recipes"), ranks the matches, and shows me exactly one recommendation in plain English. It says what it saw, how much time it costs me, and what the fix is. I can click Set it up (with a preview), Not now, or Show me what you saw. Every fix it applies can be undone in one click. Afterward it offers to keep watching longer to find more.

Non-negotiable constraints
Fully local. No cloud LLM calls and no network calls with my activity data. Use a local model through Ollama (recommend a small model that runs well on my Mac and justify the choice), with a clean interface so the model can be swapped later.
Privacy by construction:
Never capture keystroke content, passwords, screenshots, or clipboard content.
Auto-pause in password managers, private or incognito browser windows, and anything on a user-editable "never watch" list (apps and domains).
Raw events are deleted after 24 hours by default; only detected patterns and recommendations persist.
All data lives in one local SQLite file under a single app folder.
Always stoppable. The menu-bar icon always shows the state (watching / paused / off). There is a one-click Pause, a global hotkey to pause, and a Stop & delete everything action. Build these controls before the capture features.
No arbitrary code execution on fixes. Fixes come from vetted templates (Apple Shortcuts, Folder Actions, launchd jobs, text replacements, Mail rules, Finder smart folders, small scripts I've reviewed). The local model may only fill in template parameters and write explanations. It never writes code that gets run.
Preview, then apply, with undo for everything. Every applied fix is recorded in a "My automations" list with a working undo.
The LLM is a narrator and ranker, not the detector. Detection is deterministic rules over events, so it's testable. The model ranks candidate matches and writes the plain-English explanation.
Step 0: interview me first (before writing code)

Ask me focused questions to map my real workflow:

What I do most days on my computer, and in which apps (editor, terminal, browser, email, docs, spreadsheets, Slack, etc.)
Tasks that feel repetitive or annoying to me
Which apps or sites must never be watched
My Mac model and RAM, for picking the model
Whether I prefer Python (rumps + pyobjc) or Swift for the menu-bar app. Recommend one for a fast MVP and explain the tradeoff.

Then propose the first 5 recipes, chosen from my answers plus common "old way" patterns. Candidates:

Export or save a file, then attach it to an email by hand
Download a file, then drag it into a folder by hand (overlaps my fileAgent download sorter; integrate rather than duplicate)
Copy-paste back and forth between two apps 3+ times (data moved by hand)
Opening the same set of sites or apps in sequence at the start of a work block
Searching for or re-navigating to the same file or folder repeatedly
Running the same terminal command sequence over and over (relevant for me, not for the small-business version)

Wait for my confirmation of the recipe list before building detectors.

Build phases (stop for my review after each)

Phase 1: Shell and controls. Menu-bar app with the states, pause/resume, global hotkey, Stop & delete everything, a never-watch list, the SQLite schema, and the 24-hour retention job. Explain each macOS permission it needs (Accessibility, Automation for browser URLs, etc.) in plain English, and request only what's needed.

Phase 2: Capture. Event collectors writing to SQLite: frontmost app changes, window titles (Accessibility API), FSEvents on Downloads/Desktop/Documents, current browser URL reduced to domain + path type via AppleScript for Safari/Chrome, menu actions where detectable, clipboard change counter (no content). Add a scout session --minutes 15 CLI and a debug view so I can see exactly what was captured.

Phase 3: Detectors. One detector per confirmed recipe, as pure functions over the event stream. For each, write a fixture by recording myself doing the task the "old way," and add a pytest test that the detector fires on the fixture and stays quiet on a normal-work fixture.

Phase 4: Ranking and the one recommendation. Score = confidence × estimated minutes saved per week × ease of setup. The local model writes a 1–2 sentence explanation that names what it saw and the time cost. Show it as a native notification plus a small window with Set it up / Not now / Show me what you saw.

Phase 5: Fixes. One vetted fix template per recipe, with preview, apply, a "My automations" list, and working undo. Test undo for every template.

Phase 6: Dogfooding loop. Log every recommendation and my response (accepted / dismissed / not useful, plus an optional note) to a local feedback table. Add scout report to print: sessions run, recommendations shown, acceptance rate, estimated minutes saved, and which detectors never fire.

How to work with me
Plan before coding, and keep changes small and reviewable. Commit after each phase.
Write a CLAUDE.md in the repo recording these constraints, so they hold across sessions.
Never install system-wide changes, launchd jobs, or Shortcuts on my machine without showing me exactly what will be installed and getting a yes.
When unsure about a privacy-related choice, pick the more private option and tell me.
Keep the detector + recipe + fix-template interfaces general enough to add many more recipes later. The small-business version will need dozens, and most won't be developer workflows.
Definition of done for the personal MVP
I can run a 15-minute session, see exactly what was captured, and get one recommendation that's genuinely about my own work.
At least 3 of the 5 recipes fire correctly on my real usage.
I can apply a fix, see it in "My automations," and undo it.
Pause, stop and delete everything work every time, and no data leaves the machine (verify with a quick test that no outbound connections are made during a session, apart from the local Ollama port).
After one week of use, scout report gives me an acceptance rate I can use to judge whether the core idea works.