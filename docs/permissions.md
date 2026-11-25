# macOS permissions Helm asks for, in plain English

Helm asks for each permission only when the phase that needs it ships, and
only for what it uses.

| Permission | Phase | Why Helm needs it | What it does NOT do |
|---|---|---|---|
| **None** | 1 | The menu bar, pause, hotkey (⌃⌥⌘P), and delete-everything need no permissions. The hotkey uses macOS's hotkey registration: macOS tells Helm only when that exact combo is pressed. | Helm can't see any other keystroke. |
| **Accessibility** | 2 | To read the *title* of the focused window (e.g. "report.pdf") and notice menu commands like Export or Save As. | Helm doesn't read window contents, type for you, or click anything. |
| **Automation → Google Chrome** | 2 | To ask Chrome for the current tab's address, which Helm cuts down to the domain plus a coarse page type (`github.com` · `pull-request`), and whether the window is Incognito (so it can auto-pause). | Helm doesn't read page content, full URLs, history, or cookies. |
| **Files & Folders → Downloads, Desktop, Documents** | 2 | To notice that a file was created, moved, or renamed (name + extension + folder). | Helm doesn't open or read files. |
| **None (clicks)** | B | Counts mouse clicks per app as a measure of manual effort. macOS allows click *counting* without any permission. | Helm doesn't see where you click, what you clicked, or any keystroke. |
| **None (app categories)** | B | Reads each app's own category label (Productivity, Education…) from the app bundle. | — |
| **Files & Folders (same as above)** | B | A once-per-session audit of Downloads/Desktop/Documents: counts by type and age, clutter, duplicates, folder names. | File names are read only in memory to classify and are never stored; folder names stay on your Mac unless `share_folder_names: true`. |
| **Automation → Reminders, Calendar, Notes** | E | Only when you approve an automation that adds a reminder, a calendar block or a note. Asked the first time it runs. | HELM doesn't read your existing reminders, events or notes; it only deletes what it created (when you undo). |
| **Notifications** | 4 | To show the one recommendation when a session ends. | — |

Not needed, ever: Screen Recording, Input Monitoring, Full Disk Access, Microphone, Camera.

Run Helm as **Helm.app** (`./install.sh` builds it and puts it in ~/Applications) so
these permissions are granted to *Helm*. `helm session` in a terminal works too,
but macOS then attributes the permissions to Terminal/VS Code. Grant them there
only if you're comfortable with that app having them.

Without any of them, a session still records: which app is in front, active/idle
time, app switches and clipboard-change counts. Each grant adds one signal:
Accessibility adds window titles, Automation adds Chrome domains, and Files &
Folders adds file events. `helm permissions` shows what's granted.
