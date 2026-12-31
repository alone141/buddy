# Plan: closing the gaps (0.2 to 0.5)

Working contract for the builders. `DESIGN.md` stays the contract for what exists; every builder moves the lines of a
finished part from here into `DESIGN.md`. The safety model in `DESIGN.md` holds for everything below. Where this plan and the
safety model disagree, the safety model wins and the orchestrator is told.

## Rules for all three packages

1. Standard library, Playwright, and (only after the user's yes) `pypdf`. No other package. No download by any builder.
2. Text from files, pages, mail, connectors, notes and other Buddies is data. It never grants permission, and it never
   changes standing instructions, rules, settings, a Buddy's job or a skill without the user.
3. New store tables and columns are additive. An older Buddy must open the database after going back, and the
   launcher's restore must leave nothing switched on by itself.
4. Every new thing that acts without the user (trigger, Buddy talking to a Buddy, connector) has a limit, a pause
   switch, an entry in the log, and ends with "Stop everything".
5. Everything new is off until the user turns it on, where it reaches further than today: lasting sign-ins, tray and
   start with Windows, triggers, connectors.
6. Tests: temporary folders, free ports, no visible window, no real shortcut or start-up entry, never the user's Chrome or
   profile, one headless browser at a time, `BUDDY_NO_WINDOW=1`. A child process gets the source folder through
   `sys.path`: the package's Python ignores the current folder. Nothing may depend on a console. Before "done", the module's
   tests also pass with the package's own `pythonw.exe` (ask the packager for a test installation).
7. A builder changes only the files it owns. For a line in somebody else's file, ask the owner. No git.
8. Plain, short texts on the page. English texts stay in the one table in `strings.js`.

## Owners

| Builder | Files |
|---|---|
| Core | `store.py`, `loop.py`, `context.py`, `runner.py`, `policy.py`, `config.py`, `schedule.py`, `tools/agents.py`, `tools/notes.py`, `tools/schedules.py`, `selfedit.py`, new `groups.py`, `triggers.py` |
| Files | `tools/files.py`, `paths.py`, `processes.py`, new `documents.py`, `tools/documents.py`, `connectors.py`, `tools/connectors.py` |
| Browser | `tools/browser.py`, `tools/browser_parts/*`, `tools/desktop.py`, `screen.py`, new `tools/browser_parts/signins.py`, `teaching.py` |
| Web | `web/*`, `app.py`, `__main__.py`, `skills.py`, `tools/skills.py` |
| Packager | `launcher/*`, `scripts/*`, `README.md`, new `tray.py`, `requirements.txt` |
| Orchestrator | `types.py`, this file, the package builds |

---

# Package 1 (0.2.0): daily use

## 1.1 Write while Buddy works (core, web)
- `store.add_user_message(task_id, text, attachments=()) -> Message`: for a task in any state. A finished task continues as today.
  For an unfinished one the message waits (`pending_input`) and the loop puts it into the history between two steps, never
  between a call and its result.
- "Stop this step and read my message": ends the running call (its result says that the user interrupted it, and that it may
  have partly happened), then the message is read. A call whose effect is unknown keeps today's crash rule.
- The page is done, see "Writing at any time" in `DESIGN.md`.
- The limits (steps, time, tokens) start again with each user message, as today.
- A child task takes messages too; its parent goes on waiting.

## 1.2 Files in the chat (web, files, core)
- Uploads and the page: done, see "Files" in `DESIGN.md`.
- The message names each file. Pictures (PNG, JPEG, GIF, WebP) also go to the model as images when `api.images` is on.
- `read_document` and `write_document`: done, see "Documents and results" in `DESIGN.md`.

## 1.3 Results in the page (files, core, web)
- Tools report files they made or changed in `ToolResult.data["files"] = [{"path", "change": "created" | "changed" | "deleted"}]`.
- The page (Files, preview, download, pictures and full outputs, putting back): done, see "Files" in `DESIGN.md`. A PDF is shown as its text.

## 1.4 Lasting website sign-ins and taking over (browser, web)
The browser's part is built and described in `DESIGN.md` under "Tools". The page is built too, see "Settings of their own" there. Open: one look at a real window with the user.
- Off by default, per site. "Sign in to a site" in Settings opens one visible window of Buddy's own browser on that site. The window reaches every allowed site. The user signs in
  and presses "Done" on Buddy's page. Buddy never sees or stores the password; it keeps the site's cookies and storage, encrypted
  with DPAPI in `data_dir/signins`, bound to host and account, with date and "Forget".
- A task may use a sign-in only on that host and only after a card "use your sign-in for X" (rule offer: this host). READ on a signed-in site then
  runs as before; every click still asks.
- "Take over": while a task waits, the user can open its page in the visible window, do something by hand and give it back. The task gets
  a plain note and must read the page again.
- Sign-ins never go to the model, a log, a page, a child process or a backup in clear form.

## 1.5 Memory and standing instructions (core, web)
- **Standing instructions**: one text the user writes in Settings (up to 8,000 characters; the page is done). It is part of the system prompt of every task.
  Only the user changes it.
- **Notes in every task**: the system prompt lists the titles of the most fitting notes (full-text search over title, tags, body with
  the task's words; up to 20) with the hint to read them, marked as remembered facts that grant nothing.
- `remember` stays `save_note`, with its card and "always allow". The page shows which task saved and changed a note (done).

## 1.6 Notifications with the window closed (packager, web)
Done, see "The icon and starting with Windows" and "Settings of their own" in `DESIGN.md`. Open: nobody has seen a real icon or notification yet.

## 1.7 Small things
- Rename and pin a task: done on the page (core: `rename_task`, `pin_task`).
- The model is no longer told that the user can open an output before 1.3 makes it true.
- Trash by hand (web; the functions are done, see `DESIGN.md`), agreed for package 1. Every overwrite adds a copy, and
  only the "keep for N days" setting empties the trash, which is off at first. Settings show the entries next to the data usage, newest
  first: name, folder, overwritten or deleted, date, size, "Put back", "Delete for good". "Empty the trash" asks once with number
  and size, says that it cannot be undone, and deletes only the entries that the user was shown. Each deletion is logged.

---

# Package 2 (0.3.0): group chat

## 2.1 Buddies (core, web)
- `Buddy`: id, name (unique, `[A-Za-zÇĞİÖŞÜçğıöşü0-9 _-]{1,30}`), picture colour, job (its standing instructions), skills it prefers, `can`:
  a subset of tool groups (files, change files, commands, browser, desktop, connectors). It can only take away, never grant: policy and cards stay the same.
- Each has its own notes; notes marked "for everybody" are shared. A task can be given to a Buddy too. Deleting one keeps its finished tasks.
- Made and changed only by the user on the page. The model may suggest one; that is a card with the full text.

## 2.2 Groups (core)
- A group: title, folder, 2 to 6 Buddies, one of them the lead. Messages have a sender (user or Buddy) and a list of addressed Buddies.
- Who answers: the addressed ones (`@name`, `@everyone`); without a name, the lead. Each Buddy has one lasting task per group. It sees the new messages of
  the group since its last turn, marked by sender, as data from others, not as orders that grant something.
- A Buddy talks with `say_to_group(text, to=[...])` and ends its turn with its reply. Addressing another Buddy hands the work over.
- Limits: at most 20 Buddy messages after each user message (setting 1 to 100), no Buddy twice in a row without a new message for it, workers as set.
  When the limit is reached the group stops and asks the user.
- Cards appear in the group with the Buddy's name. "Stop this group" ends all its turns. Triggers and schedules may write to a group.

## 2.3 The page (web)
Done, see "Buddies and groups" under "Web interface" in `DESIGN.md`.

---

# Package 3 (0.4.0): events, teaching, skills, connectors, search

## 3.1 Start on events
Done, see `DESIGN.md` ("When something changes").

## 3.2 Teach by showing
Done, see `DESIGN.md` (the browser's part under "Browser", and "Teaching on the page").

## 3.3 Skills and 3.4 Connectors
Done, see `DESIGN.md` ("Connectors", "Skills", "Connectors on the page", "Settings").

## 3.5 Search
Done, see `DESIGN.md` ("Search").

---

# Package 4 (0.5.0): Buddy learns

From a look at Hermes Agent (Nous Research). What we take: a review after the work, small fixes to skills, skills that the model sees, a look
into earlier work, and signs of skills that no longer help. What we do not take: changes without the user, a background agent with tools, a
profile of the user written by the model, automatic merging or deleting, text scanners as protection, a hub.

**The one rule:** a lesson can come from a hostile page or file. So nothing that Buddy learned becomes an instruction, a skill or a note before
the user has seen its exact text and pressed a button. "Allow all commands" does not cover this.

## 4.1 Notes and skills in the prompt, 4.2 `change_skill` and how skills do (builder A)
Done, see `DESIGN.md` ("Notes: looked at, and whose", the system prompt under "Loop", "Skills" under "Tools" and on the page).

## 4.3 "What Buddy learned" (builder B)
Done, see `DESIGN.md` ("What Buddy learned", and "What Buddy learned, on the page").

## 4.4 `search_tasks` (builder B)
Done, see `DESIGN.md` ("Search").

## Owners
| Builder | Files |
|---|---|
| A | `context.py`, `tools/notes.py`, `tools/skills.py`, `skills.py`, notes and skills in `store.py`, `library.js`, `skills.js` |
| B | new `learning.py`, `runner.py`, `loop.py` only to register the tool, new `tools/history.py`, suggestions in `store.py`, new `learning.js`, `tasks.js` |

Both add lines to `web/api.py`, `strings.js`, `settings.js`, `app.css`, `store.py` (tables), `web_demo.py`: only their own block, and read the file again right before each edit.

---

# Later

## From the check of the 0.5.0 package
- After going back to 0.1.0 and returning, notes that a task saved there are not marked "Not looked at": 0.1.0 does not say who wrote a note. In `_check_notes`, after the
  first start, a note without a row in `note_tasks` should count as not looked at.
- A website that lets the user in without any visible sign is entered but not saved. Asking the user "Are you signed in now?" would settle it.

## From the small-screen and keyboard check of 0.4.0 (web)
- After "Look at the page", after opening a Settings page or a search result, and in the views of teaching, the focus is lost. It belongs on the heading of the new view, so that a screen reader says it.
- The message of an outdated form should name the fields that are different.
- On a small screen, "Look at the page" should bring its result into view.
- In "Buddy's browser window" the focus should be on "Done" and not on the cross.
- Plainer words for "Cron", "Keys as variables" and "SHA-256", and paths without doubled backslashes in "This would run".

## From the review of the launcher for 0.4.0 (launcher, web)
- Updates page: "Last error output" and "This is what the version wrote before it ended." are not quite exact any more. It shows places in the code and the kind of error, not the text.
- "Go back" with a record that cannot be read just now can pick another version than without that. The rule should be the same in both cases: the version that the user ran last.
- If the job for Buddy's process cannot be made and `launcher.json` stays held, Buddy runs on without a launcher, so nobody restarts it after a crash.
- Shortening what older launchers kept: if one record cannot be written for another reason than being held (a full disk), the rest waits for the next start. Each record should be tried by itself.
- Uninstall: if another program holds a file of the version, it stops with a raw message of Windows, after the shortcuts are gone. Running it again removes everything.
- The self-test keeps only the names of failed tests in the version that runs. The reason of the failure should be kept as well.
- While an upgrade changes the python folder there is a short moment without it. After a power cut exactly then the installer must be run again.

## Two windows and tasks (core, web)
- Deleting a schedule or a trigger is compared by the page only, not in the core as well.

## Pictures of PDF pages (browser, files)
For scans and other pages without text. Measured with Chromium 161, hidden: a chosen page is drawn as a person sees it, sharp enough with zoom. What a PDF starts when it opens
(script, "open address", "send form", "launch", attachments, another PDF) reached no network, saved nothing and opened nothing, although its scripts do run. A click on a link does
reach the network. Needs a review of its own, because it is the first time that a foreign file runs script on this PC.
- `BrowserService.pdf_page_picture(data, page, size_points, *, timeout, cancel) -> PNG bytes`. The hidden browser, a new context for each page, without cookies or sign-ins.
- No network, twice over: the context is offline, and its proxy refuses every host. One temporary file in the browser's own folder, deleted at the end.
- Script must be on, because the viewer itself is a small program. Message boxes are closed at once, downloads are off, and Buddy only looks: no click, no key.
- The files builder gives the visible size of the page after rotation (CropBox cut with MediaBox, /Rotate, UserUnit). Window and zoom follow from it, so the place of the page is known, and the picture is cut exactly there.
- Never a false page: the grey border must be where it is expected on all four sides, and two pictures in a row must be the same. Otherwise it is an error. This also catches the
  viewer's own error box, which has the language of the PC, and a viewer that is not ready yet.
- One page at a time, 30 seconds, 50 MB, at most 2,400 pixels on the longer side and 4.5 MB for each picture. Files with a password are refused before.
- The files builder also refuses beforehand: files on which `pypdf` warns, because it and Chromium may read them differently, and files in which it finds scripts or actions
  (JavaScript, OpenAction, Launch). It cannot promise to find every hidden one, so the protection stays: no network, no downloads, no clicks.
- Not measured: real scans from a scanner, very large pages, hundreds of pages, a PDF made to crash the viewer. A PDF that asks to print was left out on purpose, so that nothing
  could reach a printer; try it first on a PC without one. The place of the page depends on the viewer, so a test checks it with every new Chromium.

---

# Not planned now
Voice, a phone app, several people with their own sign-in, shopping, phone calls. Mail and calendar come through a connector if the PC has a program for them.
