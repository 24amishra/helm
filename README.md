# HELM

**A Mac app that learns how you work and sets up automations for you.**

HELM sits in your menu bar. When you ask, it watches how you work for about 15 minutes.
It only notes *what kind* of thing happens: which app is in front, app switches, that a
file was downloaded and then moved. It never records *what* you type or see. Then it finds
the small repetitive things that eat your time:

- filing downloads by hand
- copy-pasting between the same two apps
- reopening the same five pages every morning

For each one it suggests a fix. Approve one and HELM designs it for *your* Mac, shows you
exactly what it will do, sets it up, and keeps a running count of the time it saves you.
Anything it sets up can be undone in one click.

> Early preview. It works on the author's Mac and is now being tried by friends. Expect rough
> edges, and please [open an issue](../../issues) when something breaks.

## What you need

- A Mac with **macOS 13 (Ventura) or newer** (Apple silicon or Intel)
- About **500 MB** of free disk space
- **git**, to download it. If `git --version` asks you to install developer tools, say yes.
- *Optional but recommended:* an **Anthropic API key** for Claude, which designs your
  automations and suggests new ideas. Get one at
  [console.anthropic.com](https://console.anthropic.com/settings/keys). You pay Anthropic
  directly for what you use, usually a few cents per automation designed. Without a key,
  HELM still watches, spots habits and suggests fixes on your Mac.

## Install (about 3 minutes)

Open **Terminal** (⌘-Space, type "Terminal") and paste:

```bash
git clone https://github.com/<your-username>/helm.git ~/helm
cd ~/helm
./install.sh
```

The installer explains each step as it goes:

1. Checks your Mac.
2. Installs [uv](https://docs.astral.sh/uv/), a Python package manager, if you don't have
   it. It asks first and uses Homebrew.
3. Sets up HELM's own Python in `~/helm/.venv`. Nothing is installed system-wide and
   `sudo` is never used.
4. Builds **Helm.app** and puts it in `~/Applications`.
5. Asks for your Anthropic API key. You can skip this and add it in the app later.
6. Opens HELM.

### First launch

A short welcome asks what you use your Mac for and your top three apps. It then offers a
quick, read-only look at your Downloads, Desktop and Documents. It counts files and
never opens them. Then you'll see your dashboard. Click **Start a 15-minute session**,
work as you normally do, and HELM shows what it found.

macOS asks for some permissions along the way. Each one is optional and adds one signal:

| Permission | Why |
|---|---|
| Files & Folders (Downloads, Desktop, Documents) | notice files being downloaded and moved (names are never stored) |
| Automation → Google Chrome | the current site's *domain* only, and whether a window is Incognito (so HELM pauses) |
| Accessibility | window titles (kept on your Mac, cleaned up) |
| Automation → Reminders / Calendar / Notes | only if you approve an automation that uses them |

The full list, with what HELM does *not* do, is in [docs/permissions.md](docs/permissions.md).

**If macOS says "Helm can't be opened":** right-click Helm.app in ~/Applications → Open → Open.
The app is built on your own Mac, so this is rare.

## Privacy, in short

- Everything HELM records stays in `~/helm/data/` on your Mac. Raw activity is deleted
  after 24 hours.
- Never recorded: keystrokes, screenshots, clipboard contents, page contents, full URLs,
  file contents.
- HELM pauses automatically in password managers, private windows, banking and health
  sites, and anything you add to *Never watch*.
- HELM sends something to Claude only after you ask (designing an automation, or
  personalized ideas). It shows you exactly what will be sent first. Window titles,
  file names, paths and URLs are never sent.
- HELM watches only while it's open. Pause any time with **⌃⌥⌘P**. **Privacy & settings →
  Delete everything** wipes it all.

## Automations HELM can set up

- **Files:** auto-file downloads by type or name, route screenshots, archive old files.
  Every move is logged and can be moved back.
- **Routines:**
  - open your work apps and pages in one click
  - reminders
  - repeating focus blocks in Calendar
  - daily notes from a template
  - nudges
  - quitting distracting apps
- **Developer setups:** install tools, connect Claude Code to Notion or GitHub, terminal
  aliases. These run as sandboxed scripts: you see the full code and a dry run before
  approving, they can only write where they declare, and each one comes with an undo.

Every automation shows a preview first, runs only while HELM is open, and has **Undo
everything**.

## Update / uninstall

```bash
cd ~/helm && git pull && ./install.sh   # update
cd ~/helm && ./uninstall.sh             # remove (asks before deleting your data)
```

## For developers

```bash
uv venv --python 3.13 .venv && uv pip install -e ".[dev,app]"
.venv/bin/pytest                         # tests (no network, no real apps touched)
packaging/build_app.sh                   # rebuild packaging/dist/Helm.app (runs this folder's code)
.venv/bin/helm --help                    # CLI: sessions, recs, automations, memory…
```

Architecture: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Product direction:
[docs/ROADMAP.md](docs/ROADMAP.md). Rules every change follows: [CLAUDE.md](CLAUDE.md).
Your data folder is `~/helm`; set `HELM_HOME` to use another one.

## License

MIT. See [LICENSE](LICENSE).
