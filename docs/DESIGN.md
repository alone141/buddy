# Buddy: design

Buddy is a small, auditable, always-on agent for an offline Windows PC that can
reach only a hosted, OpenAI-compatible model API. `buddy/types.py` is the code
half of this contract. If the two disagree, `types.py` wins.

## Ground rules

- Python 3.13, Windows x64. The core uses the **standard library only**. The one
  third-party runtime dependency is Playwright, imported lazily by the browser tool,
  so everything else works without it.
- No downloads at install or run time. No telemetry, no CDN links in the UI.
- Threads, not asyncio. Type hints everywhere. Small modules, plain names.
  Comments only where the code cannot carry the reason.
- Tests use `unittest` and need no network beyond 127.0.0.1. Every test uses its own
  temp folder and a free port. Run: `py -3.13 -m unittest discover -s tests -v`.
- The API key and internal addresses never appear in code, docs, logs, the
  database, tool output or child process environments.

## Safety model

1. Code decides, not the model. Policy is computed from the tool and its arguments.
   Text from files, pages, commands, notes, skills or sub-agents cannot grant permission.
2. `READ` runs freely inside the allowed folders and sites. Everything else asks
   unless a standing rule made by the user covers it. The user can also allow all commands (`run_command`,
   `start_process`, `stop_process`) and the external steps on allowed sites (`_SITE_TOOLS` in `policy.py`), for every
   task, until they turn it off. Nothing else comes under that switch. `forbid` still holds, so other sites stay closed. A
   step on a site whose page changed is compared again and goes on without a card (`Policy.goes_on`), three times at most.
3. `forbid` cannot be overridden by an approval or a rule.
4. **Nobody there means pause, not deny.** The task is parked, the worker is freed,
   and nothing runs until the user answers.
5. A shell command is not contained by path checks. The Windows account that runs
   Buddy is the boundary. The docs and approval card must not claim otherwise.
6. Buddy's own data folder, config and code are off limits to file tools, both read
   and write, even when they sit inside an allowed folder. Buddy changes its own code only through
   "Self-editing" below, never in place.
7. What a person approves is shown exactly. Only the real registered key is hidden there, never text that merely looks like one,
   and the card says so when it happens.
8. Approvals, rules, the switch for all commands, sign-in, config and the audit log have no agent tool. Only the
   user changes them, through the web page or the command line. A command that runs is not held back by this: see 5.
9. What Buddy learned from finished work is a suggestion on the page. It becomes a note or a skill only when the user presses Save on its exact
   text. No tool, rule or switch does that, and no prompt of a task holds it before. Only the learning call itself gets the titles of earlier ones, as data.

## Layout and ownership

| File | Contents |
|---|---|
| `buddy/types.py` | Shared types. Do not edit without telling the orchestrator. |
| `buddy/config.py` | `Config`, `load_config` |
| `buddy/audit.py` | `AuditLog` |
| `buddy/llm.py` | `LLMClient` |
| `buddy/store.py` | `Store` (SQLite) |
| `buddy/schedule.py` | `next_run` for once, interval and cron |
| `buddy/policy.py` | `Policy` |
| `buddy/groups.py` | `Groups` (as `store.groups`): Buddies, their groups, whose turn it is |
| `buddy/triggers.py` | `Triggers` (as `store.triggers`), `Watcher` (as `runner.triggers`): work that starts when files come or a page changes |
| `buddy/search.py` | `Search` (as `store.finder`): full-text search for the page |
| `buddy/learning.py` | `Learner` (as `runner.learner`): suggestions from finished work, which only the user can save |
| `buddy/loop.py` | `AgentLoop`: runs one task until it ends or waits |
| `buddy/context.py` | System prompt, history shortening |
| `buddy/runner.py` | `Runner`: workers, scheduler thread, recovery, stop |
| `buddy/processes.py` | `ProcessManager`: child processes in Job Objects |
| `buddy/skills.py`, `ready_skills/` | `SkillLibrary`: skills, their history, import and export, and the skills that come with Buddy |
| `buddy/connectors.py`, `connector_protocol.py`, `tools/connectors.py` | `ConnectorService`: tools of other programs over MCP |
| `buddy/tools/__init__.py` | `build_tools(config) -> dict[str, Tool]` |
| `buddy/tools/files.py`, `shell.py`, `notes.py`, `agents.py`, `schedules.py`, `skills.py` | Tools |
| `buddy/tools/browser.py`, `desktop.py` | Tools, plus `BrowserService` |
| `buddy/web/server.py`, `api.py`, `auth.py`, `static/` | Web interface |
| `buddy/web/files.py` | Uploads, downloads, previews and "Put back the old one" |
| `buddy/web/corner.py` | What the icon beside the clock shows, and when Windows notifies |
| `buddy/app.py`, `__main__.py` | Wiring and command line |
| `tests/fake_api.py` | Stand-in model API |

Each tool module exposes `tools(config) -> list[Tool]`. `build_tools` imports each
and skips the browser or desktop when disabled in config.

## Config (`config.py`)

`load_config(path: Path | None) -> Config`. Path: argument, else `BUDDY_CONFIG`, else
`%LOCALAPPDATA%\Buddy\config.toml`. Parsed with `tomllib`. Unknown keys are an error
that names the key. Frozen dataclasses:

```
Config: path, data_dir: Path, api, limits, files, shell, browser, desktop, web, self_edit, workers: int = 2
SelfEdit: enabled=true
Api:     base_url, model, key_env="BUDDY_API_KEY", key_file: Path|None, ca_file: Path|None,
         reasoning_effort="high", effort_location="chat_template_kwargs" ("top_level"|"none"),
         timeout_seconds=300, max_retries=4, context_tokens=64000, max_output_tokens=8192,
         stream=false, images=false, tool_mode="native" ("text")
Limits:  max_steps=100, max_active_seconds=3600, max_tokens=2_000_000, command_timeout=120,
         max_command_timeout=1800, tool_output_chars=20000, max_depth=2, max_children=8
Files:   allowed: list[Path] (the first is the default workspace), denied: list[Path]
Shell:   enabled=true, env_block: extra variable names to strip
Browser: enabled=true, channel="chromium"|"chrome"|"msedge", executable: Path|None,
         headless=true, allowed_hosts: list[str] ("*.example" wildcards; "*" is any host), downloads=false
Desktop: enabled=false
Web:     host="127.0.0.1", port=8765, tls_cert, tls_key: Path|None, session_hours=12
```

- `reasoning_effort`: `low|high|xhigh|max` or an integer 1 to 100. Anything else,
  `medium` included, fails at load with the accepted list.
- `Config.api_key()` reads the key on demand: environment, then `key_file`, then the DPAPI file `data_dir/api_key.dpapi`
  (`save_api_key(config, key)` writes it). The key is never a dataclass field.
- `write_config(path, values: dict)` validates, then replaces the file atomically. `load_config` with no file gives
  `Config` defaults with `Config.ready == False`, so the page can run first-time setup. New settings apply at the next
  start; the settings screen offers a restart when no task is running.
- `web.host` other than loopback requires `tls_cert` and `tls_key`, else load fails.

## Model client (`llm.py`)

`LLMClient(config, audit)`, `complete(messages: list[dict], tools: list[dict], cancel: Event,
task_id: str) -> LLMReply`. Standard library HTTP. Raises `LLMError`.

- Effort goes where `effort_location` says. Never both places.
- Every non-2xx error shows status **and** the server's body, redacted and capped. A 403 is
  not reported as a rejected key unless the body says so. Suggest the effort setting when
  the body mentions it.
- Retry with backoff and jitter on 408, 429, 5xx and connection errors, honouring
  `Retry-After`. Never retry other 4xx. `cancel` interrupts waits and in-flight requests.
- Detect context overflow from the status and body, and set `context_overflow`.
- `stream=true` parses server-sent events, including split tool-call arguments.
- `tool_mode="text"` is the fallback for an API with no tool calling: describe tools in the
  system message, parse one fenced `tool_call` JSON block per call, and send results as user
  messages. The rest of Buddy sees no difference.
- System proxies are ignored for the model API unless configured.

`buddy probe` sends small real requests and reports each unconfirmed item: tool calling,
streaming, effort at top level, images, usage numbers.

## Audit (`audit.py`)

`AuditLog(config)`, `write(kind: str, task_id: str | None, **fields)`, `redact(text) -> str`,
`verify() -> tuple[bool, str]`. JSON Lines, one file per day in `data_dir/audit`. Each line holds the hash of
the previous one, so edits are detectable. The file is flushed and fsynced per line. The key and anything that
looks like a bearer token are redacted. Kinds: `llm_request`, `llm_reply`, `llm_error`, `tool_proposed`,
`tool_decision`, `tool_start`, `tool_end`, `approval`, `rule`, `policy` (the switch for all commands), `message` (from the user, without
its text), `instructions` (length and hash only), `learning`, `task`, `schedule`, `auth`, `system`.

## Store (`store.py`)

`Store(path)`. SQLite in WAL mode with `synchronous=FULL`, one connection per thread, `BEGIN IMMEDIATE`
for each write, schema version in `user_version`. Every multi-row change is one transaction. IDs are
`secrets.token_hex(8)`. Methods return dataclasses from `types.py`, and every state change also
appends an `Event` in the same transaction.

What came after 0.1.0 is added without a new schema version, so that 0.1.0 can go on with the file: columns only in `tasks`,
`messages` and `calls`, whose columns 0.1.0 names when it writes, and new tables without foreign keys. What an older Buddy leaves
behind in them goes at the next start.

```
create_task(prompt, workspace, title=None, source="user", parent_id=None, parent_call_id=None,
            schedule_id=None, depth=0, attachments=()) -> Task
get_task(id) -> Task|None        list_tasks(status=None, parent_id=None, limit=200, pinned=None) -> list[Task]
rename_task(id, title) / pin_task(id, on) -> Task          # a pinned task and its family stay out of every clean-up
claim_next_task() -> Task|None   # atomically queued -> running, oldest first
set_task_status(id, status, *, result=None, error=None)   # terminal is final; see children below
add_usage(id, steps=0, tokens_in=0, tokens_out=0, active_seconds=0.0)
request_cancel(id)               # includes descendants; a queued or waiting task is cancelled at once
continue_task(id, text)          # add a user message to a finished task and queue it again
add_user_message(task_id, text, attachments=(), *, key=None, urgent=False) -> Message   # a task in any state; see below
pending_messages(task_id) / read_user_messages(task_id)    # not read yet; the second is for the loop only
mark_urgent(task_id) / urgent_since(task_id)
deny_and_send(approval_id, text, attachments=(), *, key=None, by) -> Message   # deny a card and send this instead

append_message(task_id, role, content, tool_calls=None, tool_call_id=None) -> int
append_assistant(task_id, content, calls: list[ToolCallRequest], usage) -> list[ToolCall]  # one transaction
messages(task_id, include_archived=False) -> list[Message]
replace_history(task_id, archive_seqs, summary)            # archives rows, inserts the summary in place

calls(task_id, message_seq=None) -> list[ToolCall]
set_call_state(call_id, state, *, risk=None, summary=None)
finish_call(call_id, state, result_text, message_content, data=None, *, files=(), output=None, images=())
    # call result, tool message, and what the step left for the user together
task_files(task_id) -> list[TaskFile] / task_file(task_id, n)    # each path once, with its net change
call_records(task_id) -> dict[call_id, CallRecord]         # names of saved outputs and pictures

create_approval(task_id, call_id, kind, summary, detail, offers, task_status) -> Approval
    # approval, call state and task status in one transaction, so nothing is lost at a crash
decide_approval(id, status, by, answer=None, rule: RuleOffer|None=None) -> Approval
    # only from pending; adds the rule, updates the call, queues the task again
list_approvals(status=ApprovalStatus.PENDING) / get_approval(id) / approval_for_call(call_id)

add_rule / list_rules / delete_rule
allowed_by(task_id) -> dict                                # calls that ran because all commands are allowed
add_schedule / update_schedule / delete_schedule / list_schedules / due_schedules(now)
    # update_schedule, update_note, delete_note and triggers.update take expect={field: as the user saw it}: Conflict if one is different by now
    # both take buddy_id or group_id: who does it. Turning one on again needs that Buddy or group to be there still
drop_connector_rules(connector) -> int                     # rules of kind "tool" of a deleted connector
fire_schedule(schedule_id, next_run_at) -> Task            # creates the task and advances the time together
add_note / update_note / delete_note / get_note / search_notes(query, limit, reader)   # FTS5, else LIKE
    # the first three take task_id and call_id: who does it, and whether there was a card. See "Notes: looked at, and whose"
keep_note(id, expect) -> Note      notes_to_look_at() -> list[Note]                    # both for the page only
fitting_notes(text, limit, reader) -> (list[Note], total)  # looked at, and sharing telling words with a text; for the prompt
give_note(id, buddy_id | None)                             # reader: a Buddy sees its own notes and those for everybody
recoverable_tasks() -> list[Task]                          # status running at start-up
events_after(seq, limit=500, task_id=None) -> list[Event]  add_event(task_id, kind, payload)
skill_hash(name) / approve_skill(name, sha256) / revoke_skill(name) / approved_skills() -> {name: hash}
use_skill(name, sha256, task_id) / skill_uses() -> {name: {used, failed, last, quiet}} / forget_skill_uses(name)
get_setting(key) / set_setting(key, value)
add_session / get_session / delete_session / purge_sessions   # token hashes only
```

When a task with a `parent_call_id` ends, the same transaction checks its siblings. If all have
ended and the parent is `WAITING_CHILDREN`, the parent becomes `QUEUED`. Creating children and
suspending the parent must not miss a child that finishes first.

A message of the user for an unfinished task waits in `user_input` until the loop is between two steps. Reading it is one
transaction, so a crash neither loses it nor has it read twice. `key` names a message, so a repeat after a lost reply adds nothing.
A task that would end as done or failed with an unread message goes on with it. After a cancel only a message that came later does
that; an earlier one joins the history, and `unanswered_tasks()` names such tasks, so that the page can offer an answer. A card that
waits is not answered by a message. `create_task` takes a `key` for the same reason; it is remembered for a day.

**A call that a crash cut off may have had its effect.** From its first `RECOVERY` question on (`may_have_run`), nothing says "not run" of
it: every way to end it without running goes through `_close_unrun`, which says that the outcome is unknown. Each later card for it is a
`RECOVERY` card too, and no rule decides about it. The same holds for the same action in a new call (`action_in_doubt`: same tool,
arguments and folder, in the task, its subtasks, the task above or the whole group), until the user approved one and it gave a result.

### Notes: looked at, and whose

A note that a task saves can come from a hostile page. With the rule "Always allow saving and changing notes" nobody has seen it. The table `note_checks` keeps two facts of each note:

- `looked`: the user has seen this text. True when he saved it in the page, when the call that saved it was approved on a card, or after **Keep**. The store
  finds that out itself, in the transaction that saves: it looks for the approved card of this very call (`_on_a_card`). No tool, text or model can say so. A
  change by a rule makes it false again.
- `own`: the user wrote, changed or kept the note. It stays true, also when a task changes the note with a card.

A note that is not looked at is never named in a system prompt, only counted. `search_notes` and `read_note` say that the user has not looked at it.
For an `own` note, `save_note` and `delete_note` have the risk CONTROL, so no rule covers them, and the card says that it is the user's text. The store checks
the same once more when it writes. If the user saved or kept the note after the decision, or it is not the text of the card any more, the task gets nothing
done and the card comes again with the present text (`AskAgain`). A save of the user on an older state gets `Conflict`, and the page shows both. So one of them wins, and the user's text stays.

An older Buddy knows nothing of this. `stamp` holds `notes.updated_at`: a row that is missing or has another stamp shows at the next start what the
older one wrote. Everything from before the first start with 0.5.0 counts as looked at. Later it does so only if the user wrote it.

The index of the notes holds each word that is not plain ASCII a second time as `search.folded` has it, because SQLite keeps "ı" apart from "i". The words of a
query and of a task are folded the same way. What an older Buddy indexed is completed at the next start, each note once.

Titles are saved without line breaks (`one_line`), tags on one line and without characters that nobody sees (`plain_tag`), before keys are masked. An
older note can hold them still, so `search_notes` and `read_note` clean both once more, and cards mark them. Otherwise a tag could look like another note.

The runner looks regularly for a task that counts as running although no worker has it, and for a parent whose children have all
ended, and puts them back in the queue. Neither should ever happen.

## Loop (`loop.py`) and recovery

`AgentLoop(config, store, audit, llm, tools, policy, services).run(task, cancel) -> None`

State lives in the store, so running, resuming after an approval and recovering after a crash are
the same code path:

1. If the last assistant message has unfinished calls, handle them in order. Otherwise ask the model.
2. The tools are looked up anew for each step: built-in ones, those of connectors (`services["connectors"].tools(task_id)`, only with `__` in the
   name), without what the task's Buddy may not use. `PROPOSED`: parse and validate the arguments (invalid gives an error result to the model), then
   `forbid`, then policy. `ALLOW` runs, `ASK` creates an approval and returns, `DENY` gives an error result.
3. `APPROVED`: re-check `forbid`, set `RUNNING`, run, `finish_call`.
4. `RUNNING` when a task starts means a crash. A `READ` call runs again. Anything else creates a
   `RECOVERY` approval: "this may already have run". No rule and no switch answers it. Approve runs it again. Deny tells the model that the
   outcome is unknown and that it must check before continuing.
5. `SUSPENDED`: call `resume`.
6. A reply with no calls ends the task, and its text is the result, unless a message of the user waits.
7. Between two steps, never between a call and its result, waiting messages of the user go into the history. The limits start
   again with each.

`interrupt(task_id)` ends only the present step (`ToolContext.cancel` is set for that step), so that an urgent message is read. The
call's result says that the user interrupted it and that it may have partly happened. The other calls of the step do not start, except
one that the user approved after that wish. Cards and child tasks are left alone, and a call cut off by a crash keeps its question.

One waiting call does not stop earlier ones, but calls in one message are never reordered.
Limits on steps, active time and tokens end the task as failed with a clear reason. Waiting time does
not count. Three identical calls in a row with identical results get a warning message, and six end the task.
Every tool exception becomes an error result. Tool output is capped, with the full text saved under
`data_dir/outputs`. Tool output is framed as untrusted data. The system prompt says so too.

`context.py` shortens history at 75% of `context_tokens` and after a context overflow: first trim old tool
output, then summarise the oldest whole turns with the model. Never split a call from its result. Keep the
original request and the recent turns. A summary is labelled as Buddy's own summary, not as the user's words.
What belongs to the user's words stays beside them: the note that the user cancelled the task (`CANCEL_NOTE`) and the event that started it
(`EVENT_NOTE`, shortened when room is short). A message that came after a cancel starts the task again, with that note before it. A second
cancel before the run has ended wins over such a message: the task stays cancelled, and the message waits for an answer.

The system prompt also holds the user's **standing instructions** (`set_standing_instructions`, up to 8,000 characters, changed only by
the user; after a restore they stay in force, marked `from_copy`) and the titles of up to 20 **notes** that fit the task's words, framed as data with the hint to read them. Neither grants
anything. Together they take at most about a quarter of the room, with the skills below.

It names up to 20 **skills** with their descriptions, in at most 3,200 bytes (about 1,000 tokens): those that the task's Buddy prefers, then those that share the most
words with the task, then the others by name. `SkillLibrary.fitting` gives only skills that are approved and unchanged. A skill is read again only if its approval, or
name, size or time of a file, is different, so 200 skills take about a tenth of a second for each step. Even if somebody kept size and time, the prompt shows only
the description that was approved, and `use_skill` compares every byte. Descriptions are cut to 160 characters and disarmed. The prompt also asks to finish the
work first when a skill was wrong, and then to propose the correction with `change_skill`. A library that is missing or fails only means that no skills are named.

Files that the user adds to a message are named to the model by
path. Pictures (PNG, JPEG, GIF, WebP by content, up to 5 MB) are shown when `api.images` is on. They are read through `PathGuard` for each
request, the newest first, and are left out before anything is summarised. Long messages of the user are shortened in the request when
there is no room, but never the newest one. Messages of the user that follow each other are sent as one. If even the shortest version is
too long, the task ends with an advice in plain words.

## Runner (`runner.py`)

`Runner(config, store, audit, loop, services)`, `start()`, `stop(timeout)`, `wake()`,
`cancel(task_id)`, `add_message(task_id, text, attachments=(), *, key=None, interrupt=False)`, `interrupt(task_id)`, `stop_all()`,
`status() -> dict`.
Worker threads claim tasks. One thread fires due schedules. A schedule missed while the machine was off runs once,
not once per miss. A schedule does not start again while its previous task is unfinished. A single-instance
lock covers the data folder. `stop_all` pauses claiming, cancels running tasks and kills every child process.
`resume()` starts claiming again. The paused state survives a restart.

## Buddies and groups (`groups.py`, `tools/groups.py`)

A **Buddy** has a name, a job (its standing instructions), skills it looks at first, its own notes, and `can`: which kinds of tools it
may use (`files`, `change_files`, `commands`, `browser`, `desktop`, `connectors`). Only the user makes and changes one. The model may
suggest one, on a card that shows all of it.

`can` only takes away. `Policy.forbidden` checks it before every rule and the switch for all commands, at each decision and again after an
approval; the model is not told of the other tools. A tool without an entry in `policy._NEEDS` is only for Buddies that may do everything.
Subtasks and schedules made by a Buddy belong to it and have the same limits. A Buddy that may run commands can change files with them.

A **group** has a folder, 2 to 6 Buddies and a lead. Each Buddy has one lasting task in it. A turn is one message into that task, so it
is read once, gets fresh limits and survives a crash like a message of the user. The words of the group are stored in `group_messages` only;
the task holds "messages 14 to 19", and the text is put together for each request.

- The user's message goes to the Buddies it names, else to the lead. `say_to_group(text, to)` is the only way in which a Buddy starts
  another one; names in ordinary text start nothing. The user can turn this off per group.
- Who was asked answers with the last reply of its turn, which goes back to the one who asked. That one gets one new turn once all whom it
  asked have answered or failed. While a Buddy waits for others itself, its reply is not yet its answer.
- Storing a message, counting it and starting the turns that follow from it are one transaction. `say_to_group` uses the call's id as key, so
  a repeat after a crash finds the first message. That is why it needs neither a card nor a recovery question.
- Buddies and groups have a `version` that each change raises. A change says which one it is based on (`expect`), so that an old form cannot give
  back a right that was taken away. Names that look alike are refused beside each other.
- When a Buddy is deleted or leaves a group, its turn there ends. Whoever waited for it is told. A group with fewer than two Buddies stops and
  says so; it stays readable, and goes on once a second one is there.
- A Buddy never has two turns at once. What comes for it while it works is read between two steps, and its last reply is held back until then.
- The words of other Buddies are framed as data. They grant nothing. Each turn shows the user's latest message as the goal.

**Limits**, counted from the user's latest message: messages of Buddies (20, a setting from 1 to 100) and tokens of all turns with their
subtasks (500,000). A turn starts only if there is room for its last word. When somebody waits and nobody may start, the group stops and
asks the user. "Stop this group" and "Stop everything" end all turns; a new message of the user starts the group again. In a restored older
database every group is stopped.

A schedule of the user may write to a group instead of starting a task. It waits while the group still works. A group that is stopped, or
that asks the user at a limit, gets the message but is not started by it.

A turn enters the task queue only when a worker is free (`Store.claim_next_task`). While an ordinary task waits, groups use at most all
workers but one, and always at least one. **Going back to 0.2.0:** that version knows no Buddies. A turn that was running goes on there without
the limits of `can`, though with all cards, and without its group's messages, so the group later gets what it wrote only as a note of the
program; turns that wait do not start. A Buddy's own notes are visible to every task there. Schedules of a Buddy run as ordinary tasks there.

At the start of a turn the earlier ones are folded (`ContextBuilder.fold`): what came in, a list of the steps, the reply. Only the last 6 stay
like this, older ones become a line or two. No model is asked for it.

## Triggers (`triggers.py`)

A trigger starts work when files come into a folder (or change there), or when a part of a web page changes. The user makes it on the page; the
model can propose one for a folder with `add_trigger`, on a card without a rule offer. Its work is a task, a task for one Buddy, or a message to
a group.

- **Looking.** Two threads of the runner, one for files (every 5 seconds, a large folder less often) and one for pages (each every 15 minutes or more, 5 pages at most,
  through `BrowserService.read_page_part`). Only names, sizes, times and file numbers are read. Links are not followed, places that are off limits are
  not looked into. A folder that cannot be read as a whole changes nothing: it would look like deleted files.
- **What counts.** A file counts once it has not changed for 5 seconds; the files of one copy make one event. What was there when the trigger was made
  or turned on does not count. What came while Buddy was off does. A path that was gone and is there again is new, whatever its time says; so is
  one that the last run moved or deleted, even if no look came in between.
- **Its own work.** The file tools report what they write, and the store keeps size, time and file number of it (`call_files.state`). A file that still
  stands there exactly like that does not start the next run; for a folder this holds for its first 1,000 files. Nobody can tell what commands and other
  programs wrote, so such files count. But after three runs in a row that were started only by files which came during the run before or within
  10 seconds after it, the fourth does not start: the trigger is off, "This task seems to start itself." (`why` "loop"). One file that came later begins the
  count again. Runs that only read, that used tools which write no files, or that reported everything they wrote, never count as that. The user can say
  that the files are not Buddy's (`ignore_loops`); then only the hourly limit is left.
- **Starting** is one transaction with remembering what was seen (`Triggers.fire`), so a crash neither loses an event nor starts it twice. It checks
  there that Buddy is not paused and that the user has not changed meanwhile what the trigger looks at. The event reaches the model as framed data
  after the user's words.
- **Limits.** One run at a time; what happens meanwhile waits. 20 runs an hour, then the trigger is off until the user turns it on. When Buddy itself
  turned it off for its many runs (`why` "often" or "loop"), the files that waited start one run together then; after the user's own switch or a restore,
  what is there does not count. Nothing starts while Buddy is paused, and "Stop everything" ends a look at a page. After a restore every trigger is off, also when an
  older version made the restore: the next start of a version that knows triggers sees its event ("set aside") and turns them off.
- **Problems** are never taken for a change. A folder that cannot be read (a drive that is away, too many files, no longer allowed, a slow PC) is named at
  once; after 15 minutes the trigger is "away": still on, looked at once a minute, and it goes on by itself. A page is off after 4 problems in a
  row, and after 5 readings in a row at which the part did not stand still (`why` "restless").

Two triggers can start each other through files. Only the hourly limit ends that.

## Search (`search.py`)

`find` looks through the titles and messages of tasks (what the user and the model said, not the output of tools), notes, and groups. The index is a
contentless FTS5 table: it holds words and places, no text. It is filled in the background, the newest tasks first, and right before a search.

- **Letters** are composed (NFC) and folded one for one before they go in, so that small and capital letters, accents and the four kinds of i make no
  difference. "ß" is not "ss".
- **Together:** 3.80 and a_b are looked for as they are written, side by side. If that finds nothing, all words anywhere will do, and for a query of several
  parts any of them.
- **Without the index:** a query with Chinese, Japanese, Korean, Thai or similar letters is looked for in the texts themselves, anywhere in a word. So is
  every query on an SQLite without such tables. That reads the last 2,000 tasks, notes and groups, for 3 seconds at most.
- **Deleting** takes something out of the index in the same transaction. Within about a minute the index is written anew, because FTS5 keeps old words in
  its blocks, and the write-ahead log is emptied. `secure_delete` overwrites everything that is deleted from the database.
- **A broken index** never stops anything else. It is thrown away and made again in the background, three times at most; the plain search answers until then.

`find(..., among=)` limits a search to the ids that a query gives, before the best are chosen. **`search_tasks`** (`tools/history.py`) uses it, so that
what others did neither shows nor takes a place: an ordinary task finds other ordinary tasks, a named Buddy only its own ones, a group only its own
messages. The present task is left out with everything above and below it. At most 8 results with 3 short pieces each, framed like any tool output.

## What Buddy learned (`learning.py`)

A lesson can come from a hostile page. So the model only suggests, and only the user keeps.

- **When.** One thread of the runner looks every 15 seconds, only while no task runs or is about to (one that waits for the user may do so for days, so it does not count), Buddy is not paused and the log
  works. A main task counts two minutes after its end if it ended since learning is on (`learning.since`: the first start of 0.5.0, or when the user turned it on). `_claim`, "Stop everything", the switch and
  the end of Buddy cut a request off at once.
- **Signs** are facts in the store, not words: a card denied with words or answered by a message instead; a message of the user after a result; a tool that failed twice in a row and then
  worked; a tool that failed after `use_skill`. Signs in subtasks count for their main task. Without a sign a task is marked as seen and costs nothing. The lasting tasks of groups are left out.
- **Order.** Tasks in which something was denied with words come first, then the newest. A task is not looked at while a suggestion of its own is open, nor 30 days after its end. The limits
  (10 a day, 20 open ones) are checked before any task is read. A clock that is set back does not begin a new day; if the noted day is more than a week ahead, the clock was wrong before, and the count goes on from today.
- **Once.** `begin_review` counts the request and the try in one transaction before it is made: 10 a day, and for one state of a task a second try only if the first one was cut off, failed
  or crashed. An answer ends it, whatever it says. A new message of the user makes the task count again, from that message on. `end_review` keeps nothing if the task went on or was deleted meanwhile.
- **The model gets** the user's messages and his words on denied cards, framed as data Buddy's replies and the prompts of schedules and triggers (a model may have written them), the names and outcomes of
  tools, and the text of the approved skills that were loaded. Also, as data, what needs no suggestion: the standing instructions, the titles of fitting notes that the user has looked at, names and descriptions of fitting
  skills, and the titles of suggestions that are open or were refused. Titles of notes only from the work of the same Buddy. Never a result, a summary or a card, never an event, never the prompts and replies of subtasks, and not the answers to `ask_user`. At most 30,000 characters: the
  beginning and the newest part. No tools, the user's own settings, one HTTP request without a repeat, at most 8,192 tokens back.
- **The answer** is one JSON object; words around it do not matter. Each suggestion is checked by itself, and the first two good ones stay. One is left out if a field is missing or too long, if it holds a hidden character, a known key, something
  that looks like one or a mark of Buddy, names a new skill or note that is there, or a fix that is made already, that `look_at_fix` refuses or for a skill the model was not shown. No-break spaces become spaces, and U+FE0F goes. The log gets
  the kind of reason for each (`left_out`), never a text of the model.
- **"From your words"** only if the quote (10 characters or more; capital letters, accents, quotation marks and line breaks aside) stands in a message or on a denied card of the user. Shown is never the quote but `words_around` it, taken from the
  user's text: a message of up to 400 characters whole, of a longer one the whole line (with the line that a list stands under), all lines of a sentence that goes on, or the sentence of a long line, with "…" where something stands before or after. A quote alone could leave out the "never" before it. The first message does not count for schedules, triggers, taught skills and the repair of a version.
- **Keeping.** `shown()` makes the view from what is stored now; `form` in it is what Save would keep, for a fix with the hash of the skill. A new skill goes through `SkillLibrary.edit`, a fix through `fix`, both with `how="suggested"`. After a crash before
  the suggestion ended, `_is_saved` and `_is_in` see that the skill has it already. A note is saved in one transaction with the end of its suggestion (`add_note(suggestion=)`). It counts as the
  user's own; one from the work of a named Buddy is for that Buddy, if it is still there.
- **After Save or No** the text goes. Keyed hashes of its name and text stay (`suggestion_keys`), so exactly the same thing is not suggested again. Of a refused note or new skill the title stays (`refused_suggestions`) for 30 days or until its task is deleted, and the
  model is asked to leave the idea alone. Whether it does is up to the model, and the page says so. A suggestion ends with its task, and after 30 days. With 20 open ones Buddy asks for no more.
- **After a restore** learning is off (`stop_learning`), because the user may have turned it off since. The key is not in `OFF_AFTER_RESTORE`: without it, learning is on.

## Processes (`processes.py`)

`ProcessManager.run(argv_or_command, cwd, env, timeout, cancel, on_output) -> ProcessResult`,
`start(...)` for background processes, plus `list()`, `kill(id)` and `kill_all()`. Each child tree is in a Job Object with
kill-on-close. The child is created suspended inside its job in one step (`PROC_THREAD_ATTRIBUTE_JOB_LIST`), so a crash of
Buddy ends the children at any moment. Should Windows refuse that, the child is assigned to the job before it runs any code.
The launcher starts Buddy in a job in the same way.
Limit: a program started through another Windows service, such as WMI or the Task Scheduler, is outside the Job Object. Neither
stop, a time limit nor a crash of Buddy ends it. The approval cards and the README say so.
The API key variable and `env_block` names are stripped. Output is captured with a cap. No console window appears.

## Tools

| Tool | Risk |
|---|---|
| `read_file`, `list_folder`, `search_files` | read |
| `write_file`, `edit_file`, `move_path`, `delete_path` (to a Buddy trash folder) | write |
| `read_document` / `write_document` | read / write |
| `run_command` (PowerShell or an argv list), `start_process` | execute |
| `list_processes`, `read_process` | read |
| `stop_process` (only Buddy's own) | write |
| `ask_user`, `report_progress` | read |
| `search_notes`, `read_note` | read |
| `save_note`, `delete_note` | write; control for a note that the user wrote, changed or kept |
| `run_subtasks` | write; children have their own approvals and can never exceed the parent. Each line of their results begins with "\|", as in `read_group`, so that none can imitate another |
| `list_schedules` / `add_schedule`, `remove_schedule` | read / write |
| `list_skills`, `use_skill` | read; only approved, unchanged skills load |
| `search_tasks` | read; short pieces of the asker's own earlier work |
| `save_skill`, `change_skill` | control, always asks |
| `self_status` | read |
| `self_checkout` | write |
| `self_test` | execute |
| `self_propose_update` | control, always asks |
| `browser_open`, `browser_read`, `browser_screenshot`, `browser_back`, `browser_scroll` | read on allowed hosts |
| `browser_click`, `browser_type`, `browser_select`, `browser_key`, `browser_download` | external |
| `browser_sign_in` | external; read once the task has that sign-in, and when there is none (it only opens the address then) |
| `desktop_screenshot`, `desktop_windows` | control |
| `desktop_click`, `desktop_type`, `desktop_key`, `desktop_scroll` | control, always asks |

- Paths are resolved fully (links, junctions, short names, case, `\\?\`, device names, alternate data
  streams) before the check. Write approvals show a diff. `edit_file` replaces an exact, unique string.
- Browser: Playwright runs on one dedicated thread with one context per task. Each task's traffic goes through a small loopback
  proxy that accepts only Buddy's own browser processes and checks every connection against the allowlist, redirects, subresources,
  WebSockets and downloads included. Local schemes, Buddy's own page and the model API host are always refused. With `*`, a host
  that the user has not named asks first. `browser_read` returns text plus numbered elements, and actions refer to those numbers.
  An approval shows the page address, the element's real label, and the nearest heading and text. Right before the one click, the
  page is compared with what the user saw. **No silent exemption:** Buddy acts only if every text and state it can read is the
  same, or is covered by a line on the card. Covered are only: a clock that moved by the time that passed; a part that changed at
  least twice before the question, listed with its value as "keeps changing"; and new entries without numbers or addresses at the end
  of a real list. Anything near the element that changed is refused, and anything else asks again with the difference
  (`AskAgain`), at most three cards for one call. Every covered change is named in the result. Pictures, canvas, embedded objects and
  colours outside rows and lists are not compared, and the card says so. Private fields are never filled by the model.
  The code is in `tools/browser_parts/`; `tools/browser.py` holds the tool list and passes on the public names.
- Signing in from the pop-up (`login.py`). When a tool that shows a page ends at a page to sign in, it makes a `QUESTION` for the user and returns `Suspend`; `Tool.resume`
  gives the model the page after it. **Which pages:** one visible field for a password (or, at an address to sign in, one for the name) in a frame of the page's own host, and
  the page is there for that: its address, its title, status 401 or 403, or a short page. Two password fields or `new-password` are not. The model can ask for it with
  `browser_sign_in`. **The way of the password:** page of Buddy, `POST approvals/<id>/sign-in` (only from this PC), `BrowserService.enter_login`, the field. The request names the
  host that the pop-up showed; if the page is at another host or origin now, nothing is entered and the pop-up asks anew. One request is one try: it names the `turn` that the pop-up showed, checked
  under the lock of the session, and every entry raises it. Buddy waits up to 40 seconds for a site that has not answered, and a form whose fields are turned off counts as busy.
  Only real fields for one-time codes are filled with a code (`one_time_code`), never on a page with a field for a card. Nothing of it is in the
  approval, an event, the log, an error text or the result: `Session.hide` takes it out of everything the model gets from that task, in every spelling (from four characters
  on), and an address that holds it is shortened. An answer or a comment to such a question is refused, so that nobody saves a password as one. **Saved** only if the user
  wants it and the page shows that it worked (`_let_in`: a way to sign out, or no error status, no words about an error on a short page, no address to sign in, and something new that the
  site keeps in the browser): `Logins`, one DPAPI file for each host beside the sign-ins, used only at exactly the same origin, plus the lasting sign-in. Whatever the user forgot in the meantime is not
  written again (`forgets`). No tool can ask for it. Buddy uses it after a click, or by itself while the user allows everything without asking (`nothing_asks`), once for each host and
  task, one task after the other (`own_entry`), with a line in the log before, and never again by itself after the site refused it. "Not now", a denial included, holds for the host until
  the task ends, for its child tasks as well, and also when its pages are closed in between (`SignInMemory`). A field for a code counts only right after an entry, or within three minutes
  after one that did not show whether it worked: a bank asks for codes for other things, too, so the pop-up also shows the title of the page. After a restart the pages are gone, and the pop-up offers to open them again. By hand: `login_by_hand` is a take over, and giving the page back answers the question.
  Limits: a site that lets the user in without any visible sign is entered but not saved; a page with a field for the password and one for a code needs the window; no passkeys, no HTTP Basic sign-in, no picture puzzles; a site can show a page that only looks like a sign-in, so the pop-up names the host; short passwords
  under four characters are not taken out of page text; a page that lists common words can show by a gap in the list which one is the password.
- Lasting sign-ins (`signins.py`): none until the user makes one, in the pop-up or in Settings. `begin_signin(address)` opens the one visible window (`window.py`), the user
  signs in by hand, and `end_hand_window(save=True)` keeps the cookies and the storage of that one host, encrypted with DPAPI, one file in `data_dir/signins`.
  In this window Buddy never sees the password, and passkeys are not copied. A task gets a sign-in through `browser_sign_in` only, with a card or a standing rule for that host, in
  a browser context of its own. Cookies for a whole company are cut down to that host, are not sent from frames of other sites, and never leave an https
  site unencrypted. Other ports of the host are refused there. What the site renews is kept, but only over the version that the task had, never after "Forget", and not
  once the site asked for a new sign-in. A company-wide cookie counts only if an answer of the host itself set it, since any subdomain can set one too. So one that a script of the
  site writes under a name of the sign-in is dropped, and the old value stays; such a site may ask for a new sign-in. "Forget" also reaches
  a task that is just opening the sign-in and a window that works with it. The window reaches every allowed site, because many sign-ins lead through another host.
  Limits: a command that the user approves runs as the user and can read the kept sign-ins (see 5 in the safety model). A page can change something just because its address
  is opened, and such an address needs no card. Also, when a site sets a new cookie for all its subdomains, a request that the page makes in the next
  few milliseconds can still carry it. A page of a sibling subdomain in the same context counts as the same site for the browser, so it can send
  requests with the sign-in, as in every browser. A sign-in in `sessionStorage` or through another host's cookies is not kept.
- Taking over: `take_over(task_id)` copies the browser state of a waiting task into the visible window at the same address. Meanwhile its browser calls fail. Given back, the
  page that was lent, and no other, has the user's state and address. All element numbers and every browser call proposed before are void, and the task must read again. A lasting sign-in never changes through this.
  Closing the window, the time limit (15 minutes to sign in, 30 to take over), the end of the task and "Stop everything" save nothing.
- Teaching (`teaching.py`, `lesson.py`): `begin_teaching(address, use_sign_in=False)` opens the visible window, and the user does the job by hand for up to 10 minutes. Buddy writes one
  line for each step: pages, clicks by label and nearest heading, choices, switches, the final text of ordinary fields, and Enter. The recorder runs in a world of its own in every
  frame, so the page cannot see it or fake a step, and only what stood in a field after the last real input of the user counts.
  **What is left out:** the text of a private field (`private.py`) never leaves the page; nothing typed is recorded while a password field can be seen, nor later at the same
  address; and neither are card numbers, saved keys, boxes for single characters and short numbers without a label. A click on a single letter or digit is "Clicks a key", and several
  in a row are one line without the keys. The line says why a text is missing.
  **What the model gets:** `teaching_text(drop, use, names)`, and only after the user read the list. `<text 1>` stands for everything typed. Every typed word of three or more letters
  or digits, however it is written, is covered in all titles, labels, headings and addresses, earlier lines included. Longer numbers and codes of the page are covered too. `use` with a
  step where something was typed gives that text back everywhere; with another step it gives back the words of that one line. The rules cover too much rather than too little.
  The recording stays in memory only and is deleted after 30 minutes; the log gets only its host and number of steps. "Cancel" and "Stop everything" delete it; closing the window or
  the time limit keeps it for the user to read. A user name from a sign-in page is kept only as salted marks, to cover it on later pages.
  Limits: a field that says nothing about itself can hold something private; the user sees it, the model only after a click. Words of one or two letters, other spellings of a name, and
  the host name of a site are not covered. Ordinary words that the user typed are covered on buttons as well, until he gives the line back.
- Page triggers (`watching.py`): `page_parts(url)` lists the parts of a page, `read_page_part(url, part_id, known, cancel)` reads one, each time in a new browser context
  without cookies or sign-ins. A part is found again by its kind, the heading above it and its number there. A change counts only if a second reading 5 seconds
  later agrees; a part that never looks the same twice is reported as such. Clocks near the present time and "5 minutes ago" do not count, other numbers do. An error page or
  frame, a page read only in part, a sign-in page, another host or a missing part is a problem (`BrowserError`) and never a change.
- `BrowserService.print_pdf(html) -> bytes`: HTML from Buddy itself, printed by a hidden browser without script, network and cookies.
- `AskAgain`: a tool may return it from `run` when its target changed after the approval and no click, key or text was sent. Moving the pointer or the
  cursor is the only thing that may have happened, and the notice or the card's detail then says so. The loop then
  makes a new approval, even when a standing rule covers the call.
- Desktop: `ctypes` only. Off by default. Screenshots need `api.images`. An approval names the window. The action fails
  if a different window is in front when it runs. Every window of Buddy's own browser is off limits, and there is no picture of a whole screen while
  the user works in its visible window.
- Skills: a folder in `data_dir/skills/<name>/SKILL.md` with plain instructions. Approval stores the hash
  of the whole folder, and any change needs approval again. A skill grants no permissions.
- What the user writes, renames or takes back in the page is approved by that act, exactly as it was sent. What a task writes needs the card. What
  comes from a zip, or was changed by hand in the folder, needs a look and "Approve". The model cannot rename, delete, import or export a skill.
- Ready-made skills: `buddy/ready_skills/<name>/SKILL.md`, part of the program and one text each. `ready_made()` lists them, and `add_ready(name, sha256)` copies the
  one that the user has read into the folder of the skills and approves it. Nothing adds one by itself, the model does not hear of those that are not added, a skill of the
  same name is never replaced, and an upgrade never changes a copy. They are written for models that do literally what stands there: at most 4,000 characters, exact
  names of tools and arguments, one check at the end, and what never to do. In long work each one says to write findings into the same reply as the next call, because
  older tool output is cut to 600 characters and a reply without a call ends the task. `test_skills.ReadyTest` checks names, arguments, examples and quoted words against the code.
- Every change names the hash that the page showed. If the skill is another one by then, nothing happens. The old folder is set aside, read once more, and
  only then replaced; a crash in between is put right at the next start. One lock covers changes and reads, so a task gets the old skill or the new one.
  `use_skill` names the version, so that the model notices when files come from two of them.
- History: `data_dir/skill-history/<name>/<id>.json`, one file for each version, at most 20 for a skill and 100 MB in all, the newest of each skill always.
  Nothing is replaced before it is kept there. Taking back adds a version. A deleted skill stays in the history until the user deletes that as well.
- A zip has at most 2 MB, 1 MB unpacked and 100 files, with `SKILL.md` on its own or in one folder. It is unpacked in memory only. Links, passwords, other
  packing than the usual one, names that Windows would read differently and names that differ only in small and capital letters are refused.
  `export(name, without_keys=True)` puts "[key removed]" in place of every key that Buddy uses, also those of connectors, which only the shared log knows.
- `change_skill(name, file, old, new)` replaces one text that is there exactly once (`look_at_fix`, `fix`). The skill must be approved as it is now, or a yes to the small
  change would also approve what somebody else wrote. The card shows only the difference, with hidden characters, the hash after saving, and the state before. If the skill is
  another one by then, nothing is saved. All other files, the line breaks and a byte order mark stay. The history calls the version "task", or "suggested" if the user saved a suggestion of Buddy.
- `skill_uses` holds one row for each skill and task, from `use_skill`. A task that failed counts as failed also after it was deleted. Renaming takes the count along, deleting ends it.
  A skill that is approved and was not used for 90 days gets a hint on the page. The days count from its last use or approval, and at the earliest from the first start with 0.5.0.
- A preferred skill of a Buddy that does not exist or is not approved is left out. `store.rename_skill` changes the preferred names as well.

## Documents and results (`documents.py`, `document_readers.py`, `document_writers.py`, `paths.py`)

- `read_document` turns PDF (`pypdf`, a plain refusal without it), DOCX, XLSX, PPTX, RTF, CSV and EML into text with marks for
  pages, sheets and slides, and pages through it like `read_file`. The kind is told by the content, not by the name.
- `documents.read_document` parses in a child process through `ProcessManager.run(..., memory=, output_limit=)`: 50 MB of file, 60 s,
  1 GB of memory, 300 MB unpacked, 3 million characters. What was cut off is said. Nothing is unpacked to the disk, no
  macro or formula runs, no link is followed, and XML with a document type definition is refused. PDFs with AES protection
  and older Office files are refused in plain words. A PDF without text is named as a probable scan (see below). At most two readers run at once.
- Values come out as the sheet means them: durations as hours, dates with Excel's own calendar of 1900 or 1904, percent. A number is the stored one, not a
  rounded one. A currency or word such as `kg` follows only where it is certain: not for formats in thousands or with conditions. Text cells
  stand in quotes, so that `"12"` and `12` differ. A formula without a saved result says so.
- Text that a person would not see is marked `[hidden: ...]`: hidden, white or tiny text in Word, RTF, mails and cells, and hidden rows, columns, sheets,
  slides and shapes. Limits: white text in PDF and PowerPoint, and hiding through style sheets of a mail, are not seen; for PDF with invisible
  text and for mails with their own styles a note says so. Text counts as unseen when its colour
  and that of its ground (letters, paragraph, cell, box or page) are nearly the same. Where one of them is not
  certain, it counts as seen: themes, table styles that colour cells, style sheets of mails, pictures behind the text.
- Scans: with `api.images` on, `read_document(pictures_from_page=n)` hands up to 3 pages in a call, and 20 in a task, to the model as pictures. Nothing is
  drawn, so a page counts only when it is certain that a person sees exactly this: its commands draw one picture, once, that fills the page (up to 5% of white
  at the sides), upright or in quarter turns, and nothing else that could be seen. Refused: masks, layers, transparency, clips, crops, mirrored pictures,
  forms, comments and fields, and every command that is not on the short list in `_only_drawing`. Invisible text is allowed and named.
- JPEG is taken apart and put together again from what is needed to draw it, so places, thumbnails and second pictures do not go out. Points become PNG, and get
  smaller above 4.5 MB. Fax (CCITT), JBIG2, JPEG 2000, CMYK and unusual colour settings are refused in plain words.
- Lines with `---`, `[hidden: ...]` and `[picture]` are Buddy's marks. Where the document's own text looks like one, a backslash stands before it. In hidden text
  every `]` has one, so that the text cannot end its mark.
- `write_document` makes DOCX and PDF from a small Markdown, and XLSX from typed cells. A text cell stays text whatever it starts with.
  Only a cell given as `{"formula": ...}` calculates, from a list of harmless functions and without other files. The card names text cells
  that start like a formula, and whole numbers of more than 15 digits are refused, because Excel rounds them. PDF is printed by
  `BrowserService.print_pdf(html) -> bytes` from HTML that holds only escaped text. The card shows the whole content.
- Every file tool reports `ToolResult.data["files"]`: `{"path", "change": "created" | "changed" | "deleted", "kept"?, "sha256"?, "folder"?}`.
  A move is one "deleted" and one "created". `move_path` never replaces anything. Commands report nothing.
- Before a file is overwritten, its content is kept in `data_dir/trash/<id>`. `paths.put_back(config, id, force=False, left=None)` puts it, or a
  deleted file or folder, back at the user's wish. It raises `paths.Changed` when something else is there now, and with `force` that
  goes to the trash first. A second click within a minute counts as done. If that fails half-way, the present file comes back, or the message names both places.
- Old versions have limits: 10 for a file and 2 GB in all, the oldest first out, but the first one of each task last, because "put back" needs it.
  Deleted files are never dropped for this. 50 MB of the disk stay free. When a version cannot be kept, the card says so, and a call that
  a rule would allow is refused instead.
- `paths.trash_ids(config)` names everything in the trash quickly, `paths.trash_entries(config, ids=...)` describes some of it, and
  `paths.delete_trash(config, ids)` deletes exactly the named entries for good, at the user's wish. `limits.retention_days` empties it as well.
  Sizes are measured without entering links, for at most 2 s and 200,000 entries each. A deleted folder's size is then remembered in its record;
  `TrashEntry.more` says that there is more than was counted. Writing waits for none of this, nor for a long "put back" or delete.
- Files from the user: `paths.new_upload(guard, workspace, name, size)` saves into `<workspace>/buddy-files` under a cleaned name, never over
  an existing file, through no link, and leaves nothing behind when it fails. `paths.is_upload` recognises such a file.

## Connectors (`connectors.py`, `connector_protocol.py`, `tools/connectors.py`)

A connector is a program or an address that gives Buddy more tools over the Model Context Protocol (MCP). Everything is off until the user turns it on.

- **Two yeses.** `plan(spec)` says exactly what would run: program, arguments, start folder, names of keys, and each file named in the command with its
  SHA-256. Nothing runs before the user confirms its mark. `try_out` then shows the tools, and `add` saves those that the user chose.
- **What runs.** Programs go through `ProcessManager.connect` in a job object, with Buddy's cleaned environment. A program, checked file or start folder in a
  folder that Buddy may change is refused, at every start again. Without a folder of its own a connector starts in `data_dir/connector-start/<id>`. The
  checked files are held while it starts. What the program loads besides them is not checked, and the page says so. A changed file pauses the connector.
- **Foreign text.** Names, descriptions, arguments and results are data. `instructions`, `title` and `annotations` are used nowhere. A definition that is not strict
  JSON, is too large or has argument names that a model service could refuse leaves out that tool only. A changed definition waits for the user.
- **Risk.** Every call is `EXTERNAL` and asks, also with "allow all commands". A rule and a waiting card are bound to the tool's definition and to
  `Saved.identity`: a random mark from the adding, and the confirmed plan. After any change the old rules match nothing (`is_void`), and a waiting card is
  asked again.
- **Keys** lie encrypted in `data_dir/connectors/<id>.dpapi`. They reach the program as variables, or the address in one header. A saved key is only used for the
  same command or address.
- **Two windows.** Every change of one connector can name the `identity` that the window showed (`overview`; "" for none yet). If it is another one by then,
  `ConnectorChanged` comes and nothing changes, so that a key never lands in a connector that only has the same name.
- **Protocol.** Buddy asks `server/discover` first (2026-07-28) and greets with `initialize` otherwise (2024-11-05 to 2025-11-25). A program has 3 s before it is
  greeted as well, an address 10 s. No `tools/call` is ever repeated by Buddy itself; only an answer "input_required" with a state continues a call, at most
  4 times. Not supported: questions to the user or the model, resources, prompts, subscriptions, tasks, and HTTP with two addresses of 2024.
- **Limits.** 20 connectors, 40 tools each, 100 in all and a fifth of the context; 4 calls at once; 2 MB a message, 40 MB a minute; 8 waiting questions; 30 s for a
  list of tools, which is read again after 5 minutes. A connector ends after 10 idle minutes, and pauses after 3 crashes in 10 minutes. What the user stopped and
  a forgotten session are no crash.

## Self-editing (`selfedit.py`, `tools/selfedit.py`, `launcher/launcher.py`)

Buddy can change and extend its own code with the configured model. The running code is never edited.

1. `self_checkout` copies the source of the running version (`buddy/`, `tests/`, `docs/`) into
   `<task workspace>/buddy-workshop/<id>`. The ordinary file tools edit it under the ordinary rules.
2. `self_test` takes a snapshot, hashes it, and runs the tests (the browser tests, which are
   `test_browser` and every `test_browser_<name>`, one after the other and only if the change can matter to them, and the card says so) on the snapshot in a child process with a
   temporary data folder and no API key. The outcome is stored against the hash. It asks first, because it runs changed code.
3. `self_propose_update` needs a completed `self_test` for the same hash. It asks with the reason, the full diff, the test
   outcome and a clear warning when safety code changed (policy, loop, store, approvals, paths, processes, audit,
   self-editing, sign-in, or a changed or removed test). Failed tests are allowed only with that fact at the top of the card.
   No standing rule can cover it, and sub-agents cannot call it.
4. On approval the snapshot becomes `versions/<id>` and is selected for the next start. Buddy restarts once no task is
   running; the user can also restart at once.

`launcher/launcher.py` lives outside `versions/`. It is small, standard library only, and cannot be changed by a
self-edit. It verifies the hash of the selected version, copies the database before a new version's first start, waits for that version to
report that it is healthy, and otherwise goes back to the previous version, says so in the page and the log, and does not try
the bad one again. If the new version changed the database schema, going back restores the copy; work done in between is
kept in a separate file and reported, never silently lost.

**Slow PCs and virus scanners.** A file that another program holds (access denied, in use, a database that cannot be opened) says nothing about a
version. The launcher waits for it up to 60 seconds, tells the user why after 5, and then blames the PC (`PcProblem`): nothing is started and
nothing is decided. Only when a version's own files cannot be read at 3 starts in a row (`held` in `current.json`) does it count as unusable. A missing
or altered file counts at once, also after waiting, and whenever something was waited for the files are checked again before the start. "Go back" works
meanwhile, and a second start opens no second Buddy. A version that cannot start gets one second try after 10 seconds, with the database copy from
before the first. It has 300 seconds for its first report. The installer waits in the same way.

A version records its parent, reason, diff, hash, test outcome, task and approval time. The page has an Updates screen to read
them and to return to an earlier version. An offline package install is a version too. Self-editing never adds a
dependency and downloads nothing. `[self_edit] enabled = true` turns it on or off, and only the user can change that.

Honest limit: approved code runs with all of Buddy's rights, and passing tests do not prove it safe. The approval is the protection.

## Web interface (`web/`)

`http.server.ThreadingHTTPServer`, JSON API under `/api/`, live updates by server-sent events from
`events_after`. Plain HTML, CSS and JavaScript with no build step and no external files.

- `create_server(config, store, runner, audit) -> ThreadingHTTPServer`.
- **This page is the main interface.** Everything a user does day to day, first-time setup included, works here without
  a terminal. A `Start Buddy` shortcut runs Buddy without a console window and opens the page in its own app window
  (`--app=` with an installed Chromium browser, else the default browser). Starting it twice just opens the page.
- The first start opens first-time setup, already signed in. There the user enters the API address, model, effort, allowed folders and allowed sites, then runs the connection check
  (the same checks as `buddy probe`). The API key is typed by the user there and stored with Windows DPAPI for the
  current account, never shown again. The same settings are editable later on a settings screen.
- The page shows a badge and, if the user allows it, a browser notification when a task needs an answer or ends.
- **Every start has a new address**, `http://<32 random digits>.localhost:<port>`. Another program can hold the port while Buddy
  is away. What a browser keeps from it, such as cached scripts and service workers, belongs to an address, so it never
  meets a later start. (A new browser profile for each start would not help when the user's own browser opens the page.)
  Browsers lead names under `.localhost` to this computer by themselves, without a proxy or a name server. They may try `::1` first,
  so Buddy holds `127.0.0.1` and `::1` on its port, and uses another port if it cannot have both. A default browser that
  is not known to do this gets no link if Windows would look the name up elsewhere. The page is never loaded again at an old
  address. Browser permissions belong to an address too, so the page asks again for notifications after a start.
- **Doors.** Those two loopback doors are the owner's and are always open, without a certificate, since nothing leaves the computer.
  If `web.host` is another address, a third door with TLS opens there for other computers. Links and renewal work only at the
  owner's doors, so opening Buddy to the network never locks its owner out.
- **Signing in needs no typing.** Every `buddy start` opens the page with a one-time link (`#open=` and a random token). Only
  its hash is kept, in the store, so a second start can make one for the Buddy that runs. It works once, for five minutes,
  from loopback, for the address of this start (`Origin`), and not after the next start. This gives nobody more than they have:
  whoever can start Buddy as this Windows account could set a password too. The link is printed only at a terminal, or when
  no window could be opened, because the launcher keeps output.
- A session needs two secrets: a cookie (`HttpOnly`, `SameSite=Strict`, `Secure` with TLS) and a proof that the page keeps and
  sends in a header, since cookies reach every port of the computer. All sessions end at each start, and when the password is
  set, changed or removed.
- **An open page goes on by itself** after a restart, a crash or the end of its session. It holds a renewal key in JavaScript
  memory only and never sends it: it answers a fresh nonce with HMAC-SHA256 over the nonce, its own random value, the key's
  id and its address. Buddy proves the key as well and names its new address. Both sides work out the token of the page's next
  one-time link from the key, so nothing secret crosses, and the page goes there with its screen and its unsent text.
  If the answer gets lost, the same key gives another one for a minute, until its link was used.
  Nonces count once, for a minute; a key counts once, for seven days; at most 20 keys, 10 for a session and 2 for a window. A key is
  saved only while its session is good. The store must hold these keys themselves, not hashes.
- **Nothing is sent on trust.** Which start of Buddy runs is public, so another program could name the right one. After every break,
  before every request with content, and before every request at all while there is no live stream, Buddy proves the window's key for
  a random value of the page's choice, which does not use the key up. "Stop everything" has no content, so it goes out directly
  while the stream is live. When the page moves to another port nobody can prove anything beforehand, so unsent text stays in the old window.
- **Only what is proved ends a window.** Ended keys are kept for a while, so that Buddy can prove that one has ended. Then the
  window says: open Buddy with its shortcut. A refusal without proof may come from another program: the page keeps its screen and
  its key, asks less and less often, and never asks for a password. The bare address also points to the shortcut.
- If the activity log cannot be written, links and renewal are refused, because nobody may get in without a trace. Stop
  everything still works in a window that is open.
- A password (scrypt) is an option, only for opening the page from another computer or another Windows account. It is set,
  changed and removed in Settings or with `buddy set-password`; `buddy start --reset-password` opens that part of Settings.
  Attempts are rate limited.
- What makes Buddy less strict, going back to a version, and allowing all commands need `confirmed: true` in the request. Without
  it the server refuses and gives the reasons, which the page shows with a button.
- Check `Host` and `Origin` on every request, and a CSRF header on every change. Strict CSP. All agent, page and file text is
  inserted as text, never as HTML.
- Screens: updates (versions, diffs, return to an earlier version), tasks with progress, a task's chat and steps, waiting approvals with full detail and rule offers,
  schedules, notes, rules, skills, running processes, and a stop-everything button on every screen.
- A user may start, name, pin and delete a task, write to it in any state, answer questions, approve, deny, cancel and resume.

### Writing at any time

- `POST tasks/<id>/reply {text, files, key, how}`. `key` is the page's own mark for one message, so sending it again after a lost reply
  adds nothing. `how: "interrupt"` ends the present step first. `how: "deny"` with `approval` denies that card and sends the
  message in one step. Without it, a message never answers a card, and the page says so while the user writes.
- A message that waits is shown with the moment when it is read. `POST tasks/<id>/interrupt` is "Stop this step and read it now".
- `POST tasks` takes a `key` too, so a lost reply never creates a task twice. `POST tasks/<id>/answer` starts a finished task whose last message nobody
  answered; the page shows it with "Answer it".
- What is typed and chosen lives in one place per task (`composer.js`), outlives a change of screen, and goes along when the page moves to the
  address of a new start. So do unsaved standing instructions, a half-written note, and answers and reasons on cards (`unsent.js`). What is too long
  for an address (about 900,000 characters) is shown to be copied. Notes and Settings ask before they are left with unsaved text.
  A file whose upload was cut off is named there and has to be chosen again.

### Files

- `POST tasks/uploads` takes one file as a raw body (`application/octet-stream`, name and folder in headers) with the same cookie, proof,
  `Host` and `Origin` checks as everything else, and the page sends it only after Buddy has proved itself. It goes straight to the disk: up to 50 MB
  each, 20 for a message. The page sends two at a time, Buddy takes three, and one more waits up to 15 seconds.
  A cut connection leaves nothing behind.
- A copy is made as soon as the file is chosen. `web.uploads` keeps its place and SHA-256 for a day. A copy that is taken out of the message again, or
  was never sent, is deleted, but only if it is still exactly what was uploaded. An open page renews the day of the copies it holds (`tasks/uploads/keep`), and
  after a start or a long sleep cleaning waits ten minutes for that. A message may only name copies on that list.
- `GET tasks/<id>/files`, `.../files/<n>`, `.../files/<n>/preview`, `POST .../files/<n>/show` and `.../back`. Only files that a step or a message recorded, and
  each one is checked again by `PathGuard` when it is opened. Bytes always leave as `application/octet-stream`, `attachment`, `nosniff`.
- The page fetches bytes like every other request. It paints pictures on a canvas, after the server has recognised them by their content, so an SVG is
  text. Documents, HTML and SVG are shown as text only. The CSP needs no exception, and nothing in a file can act.
- Pictures and the full output of a step come from `data_dir/outputs/<task>` by name only (`.../calls/<id>/images/<n>`, `.../output`).
- **The trash** (`GET trash`, `POST trash/back`, `POST trash/delete {ids}`): Settings lists what Buddy keeps, puts one back, or deletes for good. It lists a hundred at a time. The page names the entry
  it deletes, or for all of them the newest one it showed, so nothing goes that came in after the user looked.
- "Show in folder" marks the file in Explorer, does not open it, and works only from this PC.

### Buddies and groups

- `people.py` puts what `buddy/groups.py` knows into the page's shapes, and `groups.js`, `buddies.js` and `mention.js` draw it. A group uses the task page's own parts:
  the conversation's frame (`feed.js`), the message box, step lines, cards and files. Its tasks are not among the tasks.
- `GET groups`, `groups/<id>?after=|before=`, `.../messages/<n>/steps`, `.../files`, `POST groups`, `groups/<id>`, `.../say {text, files, key}`, `.../title`, `.../stop`, `.../continue`, `.../delete`.
  `GET/POST buddies`, `buddies/<id>`, `.../delete`. Who is meant by `@name` is decided by the core; the page only shows it beforehand.
- A card says "Ada wants to ..." with the name from the user's own list. "Stop this group" asks nothing, because a new message starts it again.
- The forms for a Buddy and for a group's members send only what was changed, with the state they were opened on. If something else is stored by then, the save is refused, and the form shows the
  newer state with the user's own changes on top, so an old form never gives back a right that was taken away. Every change and delete also names the core's `version`.
- A Buddy may ask another one that may do more. A card says who asked ("Ada wants to run a program, asked by Can"), and the switch "Buddies may hand work to each other" says what it means.
- Before a Buddy or a group is deleted, the page names the schedules that this turns off. For a Buddy it also says what becomes of each of its groups. `can` only takes tools away, and the page says that commands can change files as well.
- A schedule can be for a Buddy or write to a group; its words stand in the chat as the user's own, with the schedule's name.
- The icon tells of a group's cards and of a group that has reached its limit, not of each turn that ends.

### Skills

- `skills.js` reads a skill first and edits it only then, because an edit field cannot show hidden characters. "Save and approve" sends every file that the user did not touch
  as None, so it keeps each byte. A skill that holds the API key is not edited here: the page shows the key hidden, and saving would destroy it.
- `GET skills`, `skills/<name>`, `.../versions`, `.../difference?older=&newer=`, `.../export`, `POST skills`, `.../edit`, `.../approve`, `.../revoke`, `.../delete`, `.../take-back`, `.../forget`.
  `uses` in the first two says how often, when last, how many failed, and `quiet`. Every change names the hash that the page showed. An old version can be taken back only after its difference was shown.
- `GET ready-skills` gives the ready-made skills with their whole text and `taken`, and `POST ready-skills/<name>` adds one, with the hash of the text that the page showed.
  The address `skills/_ready` cannot be the name of a skill.
- `POST skills/import` takes a zip (up to 2 MB) with the checks of every upload and only looks at it. `GET skills/import/<token>/difference?name=` compares it with a skill of that name, and
  `POST skills/import/<token>` saves it, never approved.

### Settings

Four pages: "Buddy", "What it may reach", "This page" and "Advanced"; a phone shows them as a list first. `PAGES` in `settings.js` says where each part is, so an address such as
`#/settings/sites` opens the right page and focuses that field. Unsaved changes are asked about before a page is left.

### Notes on the page

- Notes that nobody looked at come first in the list, with a mark, and their number stands beside **Notes** (`notes_to_look_at` in the state). Such a note says why, and has the button
  **Keep** (`POST notes/<id>/keep` with `seen`, as for deleting). If it holds hidden characters, the exact text is shown above the fields. Once the user types, only **Save** is left, which keeps the note as well.

### Connectors on the page

- `connectors.js` is a part of "What it may reach" and saves by itself. Adding takes three steps: what to start, `POST connectors/plan` with exactly that once more, and after the yes `POST connectors/try`,
  which starts it and shows the tools. No tool is ticked beforehand. `POST connectors` saves it, off until "Use connectors" is on.
- Whatever a tool says about itself stands under "The connector says:". A changed tool shows its difference and stays off until the user ticks it.
- Changing a connector says before the last step what ends: the old permissions always, and the key when it is another command or address (`same` in the reply to `plan`).
- Every change of connectors works only on this PC, like sign-ins. On another computer the list shows names and states only. The activity log is the same for
  everybody who is signed in, also with the commands and addresses of connectors, and with keys hidden. Each change names the `identity` that the window shows; if
  another connector has that name by now, nothing happens and the page shows the new one.
- One try runs at a time. A newer one, closing the form and "Stop everything" end it. A key goes to the server and never comes back.
- A rule for a tool that changed says that it is no longer valid (`void`).

### What Buddy learned, on the page

- `learning.js`: the screen `#/learned` below Skills, the quiet line on a task, the link on the Skills page and the switch in Settings. The number at Skills is the skills to review plus the suggestions (`suggestions` in `GET state`). No pop-up, no notification.
- `GET suggestions`, `POST suggestions/<id>/save` with `seen` (all of `form`) and what the user changed (`saveForm`, 409 `changed_elsewhere`), `POST suggestions/<id>/no`, `POST settings/learning`. Only name, title and text can be changed. A second window gets 409 `suggestion_gone`.
- The buttons use `guard.js` like cards, and after a decision the focus goes to the heading, so that no second click or key decides about the next one. A card that is being edited is not drawn anew.

### Teaching on the page

- `teaching.js`: an address and the tick "Use my sign-in for this recording", then the dialog and the bar that signing in has. All routes under `teaching` answer only on this PC.
- The list shows what was typed, for the user's eyes. The model gets a placeholder unless the user presses "Use this text", and a placeholder can get a name. Other lines leave out
  what repeats a typed text, longer numbers and single keys. The page shows the whole line beside it (`original`), and "Use the words of this line" gives it back. The last view is exactly `teaching_text()`.
- Every recording has a random name from the server. What the user decides about it, the text, "Write the skill" and deleting it name it, and the server refuses another one (`other_recording`).
  The page then shows the newer recording from the beginning, with nothing allowed.
- `POST teaching/write` makes that text again on the server and refuses when it is not what the page showed. It starts an ordinary task with the text as `event`, then forgets the recording.
- The addresses `skills/_new` and `skills/_steps` cannot be names of skills.

### When something changes

- A trigger is one more choice under "When" in the schedule editor, and a row in the same list: what it watches, the last run, how often today and in the last hour, the limit of 20, and why it
  is paused, with "Go on" and what happens then to what waited (`GET triggers/<id>/waiting`, asked only for a paused row). After "loop" the user can say that the files are not from Buddy. "away" is no pause: Buddy looks again by itself, so the row only says what it waits for. A part of a page that is not steady is
  warned about before the trigger is made. A schedule cannot become a trigger or the other way round.
  Both forms send only what was changed, with the state they were opened on, like those of Buddies and groups. Otherwise an old form could give the work back to somebody who may do more.
- "Run now" for a web page answers at once and looks on a thread of its own.
- `_message` in `api.py` knows the message that `store._add_event_message` writes by its form and by being a list, which no user's message is. The page shows it as "What started it", as plain text.

### Search

- `search.js` opens from the top of every page and with Ctrl+K. `GET search?q=` gives `store.finder.find`, and `behind` while old tasks are still being read in, which the page says.
- A result leads to `tasks/<id>/<seq>`, `groups/<id>/<n>` or `notes/<id>`. `feedFrame().reach(number)` shows that message, or the last one before it. A group reads older messages first if it has to.

### One way for every form

A form that changes something stored goes through `saveForm` in `forms.js`: it sends only what the user changed, and `seen`, the state it was opened on. `_changed_fields` in `api.py` compares that
with what is stored and answers 409 `changed_elsewhere` with the present state, which the page then shows with the user's changes on top. So an old window never gives back a right, a folder or a
reader that was taken away. Used by Buddies, groups, schedules, triggers and notes. Settings do the same for each changed setting (`_check_seen`). Skills name the hash, connectors the identity, the
standing instructions their time. Single switches and new names need none: the one value is what the user has just pressed or typed. A new form has to use this way.
Deleting a note, a schedule or a trigger names the same state (`deleteSeen`, `_still_as_seen`), so a newer text is never deleted unread. For notes, schedules and triggers the core compares once more in
its transaction (`expect`), which also covers a task that changes them in the same moment. Deleting a schedule or a trigger has only the check of the page.

### Settings of their own

- Standing instructions have a form of their own. No tool can write them. After an older copy of the database came back, the page says so until the user saves them.
- **The pop-up to sign in** (`signin.js`, `GET/POST approvals/<id>/sign-in`). It opens by itself, once for each request and window, not while somebody types, not over another
  dialog, and not on another computer. Enter counts after 0.6 seconds. What was entered is in no storage of the browser and leaves the field when it is sent.
- **Buddy's browser window** (`GET signins`, `POST signins`, `signins/forget`, `tasks/<id>/take-over`, `GET window`, `POST window/end`). While it is open, a dialog tells what to do in
  it, and a bar on every screen leads back to that dialog.
- **Only on this PC.** What happens on the screen of this PC, or with the sign-ins of its user, is refused to a page on another computer: opening and ending the browser window,
  taking over a page, saving and forgetting sign-ins, the icon, starting with Windows, and "Show in folder". What the window is for, the saved sign-ins and the switches cannot be read there either. The page says so instead of offering it.
- Two windows never overwrite each other's standing instructions: a save names the version it began with, and otherwise both texts are shown.
- **The icon** (`GET/POST settings/tray`): `Corner` follows the store, not the page. It sends a notification for a new card and for a main task that is done or has failed, unless a page
  is in front. A page says so itself (`POST front`), and that counts only for a page on this PC while its live stream is open. The task is named only with the
  switch "Name the task in notifications". A click opens one window through a new one-time link that leads to
  the task. `launch.open_again` guards against a flood whatever its callers do: one window in three seconds, ten in a minute, then a line in the log. "Close Buddy" lets the page ask first while a task runs. While the icon is shown, pages on this PC send no notifications.

## Command line

For starting and maintenance only. `buddy start` (runner, web page, opens the window), `buddy run` (the same without
opening a window, for the start-up task), `buddy task "..."` (one task in the terminal, with approval prompts),
`buddy probe`, `buddy set-password`, `buddy verify-log`, `buddy init` (writes a commented config).

## The icon and starting with Windows (`tray.py`)

`Tray(on_open, on_stop, on_quit, on_error)` with `start() -> bool`, `update(waiting, busy, paused)`, `notify(title, text, task_id)`
and `close()`. It only talks to Windows, through `ctypes`. `app.py` decides whether it runs, what it shows, and whether a
notification may hold text of a task.

- The icon has its own thread with a hidden window. Calls from other threads are left there and never wait for Windows.
  What the user clicks is called on one more thread. All are daemons, and `close` waits at most 3 seconds, so the icon
  never keeps Buddy from closing.
- When Explorer is new (`TaskbarCreated`) or late, the icon is added again. A timer tries every 3 seconds until it is there.
- Notifications are shown one at a time, because Windows does not say which one was clicked. When that is not certain, the page opens
  without a task.
- `set_startup(root, on)` makes or removes `Buddy.lnk` in the user's Startup folder. It runs the launcher with `run`. A link of
  that name that leads elsewhere is never replaced or deleted, neither here nor by the uninstaller.
- Without a desktop (session 0) and with `BUDDY_NO_WINDOW` there is no icon, and the Startup folder is not touched. Tests
  replace the two calls that show something, `_notify_icon` and `_track_menu`.

## Offline package

`tests/run_installed.py` runs test modules from the present source with the package's own `pythonw.exe`, without a console and without
building the package. It reports failures and every new window. The browser tests take an installed Chrome first; `--chromium` makes
them use the package's own browser.

`scripts/build_bundle.ps1` runs on a connected machine and produces one zip: embeddable Python, Buddy, the wheels in
`requirements.txt` (Playwright, greenlet, pypdf) and Chromium, with a file listing versions and SHA-256 hashes. `scripts/install.ps1` runs on the
offline PC, checks the hashes and installs without network. Installed layout: `<root>/launcher/`, `<root>/python/`,
`<root>/chromium/`, `<root>/versions/<id>/` (source with tests and docs) and `<root>/current.json`. The bundle therefore includes `tests/`.
The account that runs Buddy needs write access to `versions/` and `current.json` only. `scripts/setup_account.ps1` creates the limited
Windows account and a start-up task. The user reads and runs it. No agent runs it.
