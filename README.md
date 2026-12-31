# Buddy

Buddy is an assistant that works on tasks on your Windows PC. You describe a result, and Buddy reads files, writes files,
runs programs and uses websites to get there. It asks you before it changes anything. You use it in a window with buttons,
not in a terminal.

It is made for a PC without internet access that can reach one model server (an "OpenAI-compatible API"). Buddy sends your
tasks, and the file and page contents they need, to that server and to nobody else, unless you add a connector.

Parts of Buddy are new and not yet proven in daily use. They are listed under [Not yet proven](#not-yet-proven).

## Contents

**Every day**

- [What you need](#what-you-need)
- [Install](#install)
- [First start](#first-start)
- [Everyday use](#everyday-use)
- [Approvals](#approvals)
- [Files and documents](#files-and-documents)
- [Websites](#websites)
- [Schedules, and when something changes](#schedules-and-when-something-changes)
- [Buddies and groups](#buddies-and-groups)
- [Skills](#skills)
- [Connectors](#connectors)
- [Settings](#settings)

**When you need it**

- [What Buddy protects, and what it does not](#what-buddy-protects-and-what-it-does-not)
- [If something does not work](#if-something-does-not-work)
- [Upgrade and going back](#upgrade-and-going-back)
- [Backup and remove](#backup-and-remove)
- [Cleaning up old tasks](#cleaning-up-old-tasks)
- [Buddy can change its own code](#buddy-can-change-its-own-code)
- [Opening the page from somewhere else](#opening-the-page-from-somewhere-else)
- [A separate Windows account](#a-separate-windows-account)
- [Desktop control](#desktop-control)
- [Older internal sites](#older-internal-sites)
- [The package and its checks](#the-package-and-its-checks)
- [Not yet proven](#not-yet-proven)

## What you need

- Windows 10 version 1809 (this includes LTSC 2019) or later, 64-bit Intel or AMD
- About 2.5 GB of free space while you install: 0.4 GB for the zip, 0.9 GB for the unpacked package and 0.9 GB for Buddy.
  Afterwards you can delete the first two. An upgrade needs another 0.9 GB for a short time.
- The address of the model server, the model's name, and an API key if the server wants one

Python and a browser for Buddy's own use come with the package. You do not need administrator rights, and Buddy has no
password of its own.

## Install

**1. Make the package, on a PC with internet access.** Open PowerShell in this folder and run:

    powershell -ExecutionPolicy Bypass -File scripts\build_bundle.ps1

This downloads Python, three Python packages and Chromium from their official servers, checks them, and writes
`dist\Buddy-<version>-win64.zip`. It shows the SHA-256 of the zip, a long number that changes when the file changes. Write it
down.

**2. Copy the zip to the offline PC**, for example on a USB stick. To be sure that it is still the same file, compare its
number there:

    Get-FileHash .\Buddy-0.6.0-win64.zip

**3. Unpack the zip** (right click, Extract All) and double click **Install Buddy**.

The installer checks every file before it copies anything. It puts the program in `%LOCALAPPDATA%\Programs\Buddy` and a
**Buddy** shortcut on the desktop and in the Start Menu. If a file was changed or is missing, it stops and names the file.
This took about 20 seconds on the PC where Buddy was made, and may take a few minutes on a slower one or with an antivirus
program.

**Questions from Windows or an antivirus program.** These may come up on the offline PC:

- Windows may warn about files that came in a zip from another PC. Compare the number of the zip first (step 2). Then right
  click the zip, choose Properties, tick **Unblock** if it is there, and unpack it again.
- An antivirus program may stop `chrome.exe` in Buddy's folder, because it has no signature, or `python.exe`, because it
  starts other programs. Company rules may forbid any program in a user's own folder.
- Windows Firewall may ask about `python.exe` while Buddy tests a change to its own code. Choose Cancel. Buddy needs no
  connection from outside, unless you open its page to other computers.

Do not turn the protection off. Ask whoever looks after the PC to allow the folder `%LOCALAPPDATA%\Programs\Buddy`. If only
Chromium is stopped, use an installed Chrome: everything else in Buddy works without Chromium.

What the build checks, and what it cannot check, stands under [The package and its checks](#the-package-and-its-checks).

## First start

Double click the **Buddy** shortcut. A setup page opens and asks for:

1. **The model:** address, name and API key. Windows encrypts the key for your account. Buddy never shows it again.
2. **Folders and websites** that Buddy may use. Start with one folder that holds nothing you cannot lose.

Then run the **connection check**. It sends a few small requests and shows what your server supports. If a setting does not
fit, it suggests a better one.

At the end, press **Start using Buddy**. Buddy restarts once, and the page goes straight on.

## Everyday use

**Always open Buddy with its shortcut.** The page then opens without a password. After a restart of Buddy, an open window
goes on by itself after a few seconds. What you were writing is still there: messages, notes, standing instructions and
answers on cards.

The shortcut opens the page through a link that works once, for five minutes, and only on this PC. The page also has a new
address at every start of Buddy, so a bookmark does not work next time. Another browser, or the address
`http://127.0.0.1:8765`, shows "Open Buddy with its shortcut". Close that window and use the shortcut.

- **Tasks:** write what you want and press Enter. You see each step while Buddy works. Open a step to see its pictures, or
  **Show the whole output**. When a task has ended, you can reply to continue it. The menu with the three dots in a task has
  **Rename**, **Pin to the top** and **Files**.
- **Search:** press **Ctrl+K**, or **Search** at the top. It looks through your tasks, groups and notes. The beginning of a
  word is enough, and a click leads to the place. What a program or a file said is not searched. Right after an upgrade,
  older tasks may be missing for a few minutes. Buddy can also look into earlier tasks by itself, for example when you write
  "as last time". It gets a few short pieces, and a Buddy with a name only those of its own tasks.
- **Groups:** several Buddies that work together and talk to each other and to you. See [Buddies and
  groups](#buddies-and-groups).
- **Needs you:** everything that waits for your decision.
- **Schedules:** tasks that start by themselves, at a time or when something changes. See
  [Schedules](#schedules-and-when-something-changes).
- **Notes:** what Buddy remembers between tasks. You can change and delete all of it. Each note says which task saved or
  changed it. If you always allow saving notes, a task can save one that you have not seen. It is marked **Not looked at**, and
  Buddy does not show it to other tasks unless they search for it. Read it and press **Keep**, or change or delete it. Buddy
  always asks before it changes or deletes a note that you wrote, changed or kept.
- **Standing instructions**, in Settings: one text that Buddy reads at the start of every task, up to 8,000 characters. Only
  you can change it.
- **Skills:** instructions for a kind of work. See [Skills](#skills).

If two windows change the same thing, the second one does not overwrite the first: Buddy shows the newer state with your
changes on top.

### Writing while Buddy works

You can write to Buddy at any time. While it works, it reads your message after the steps it has already planned. **Stop this
step and read it now** ends that step; it may have happened in part. A message does not answer a request: use its buttons, or
**Deny it and send this instead**.

### Stopping

There are four ways to stop something:

- **Cancel task**, in a task, ends that task, its subtasks and the programs they started.
- **Stop everything** is on every page. It cancels every task that is working and ends every program Buddy started. Nothing
  new starts until you press **Resume**, not even after a restart. Tasks that wait stay in the list.
- **Close**, in the menu, ends Buddy completely. In a narrow window it is under **More** and is called **Close Buddy**. Tasks
  that are working stop, and continue when you start Buddy again. Schedules do not run while Buddy is closed.
- **Closing the window** does not stop anything. Tasks and schedules go on, and the shortcut opens the page again.

None of these ends a program that a command started through a Windows service, such as Task Scheduler or WMI. Windows does
not count such a program as Buddy's.

After a stop, a task or a group keeps what was said before. If you write to it again, Buddy is told that you stopped it, and
that it should go on with the old work only if your new message asks for that.

### The icon beside the clock, and starting with Windows

Buddy works on while its window is closed. In **Settings**, **Buddy**, **When this window is closed**, three switches help
with that. All are off until you turn them on. First-time setup offers them on its last step. They can be changed only on the
PC that runs Buddy.

- **Show Buddy beside the clock** puts Buddy's icon in the notification area. Windows may hide it behind the small arrow
  there; drag it out if you want to see it always. A red number says how many decisions wait for you, a green point that a
  task is running, and grey that everything is paused. A click opens Buddy. A right click offers **Open Buddy**, **Stop
  everything** and **Close Buddy**. If a task is running, **Close Buddy** opens the page, which asks first.
- **Name the task in notifications** appears when the icon is on. Without it, a notification does not say which task it is
  about: other people can see your screen, and Windows keeps old notifications in a list.
- **Start Buddy with Windows** starts Buddy when you sign in to Windows, without opening its window. Schedules then run
  without you having to think of it. Without the icon, nothing on the screen shows that Buddy is running.

**Notifications.** With the icon, Windows tells you when a task needs you, is done or has failed, or when a group has reached
its limit, while Buddy's window is not in front. A click opens that task, or only Buddy when it is not certain which one you
clicked. If Windows is set to keep quiet, it shows none. Without the icon, the page itself can do this while it is open:
**Show a notification when a task needs you or ends**. The browser then needs your permission again after each start of
Buddy, because of the new address, and the page asks for it.

**Start with Windows** makes a link called "Buddy" in your Startup folder. Turning the switch off, or uninstalling Buddy,
removes it. Windows has a switch of its own for that in the Task Manager, under **Startup**. If Buddy does not start although
its own switch is on, look there.

## Approvals

Buddy may read inside the allowed folders and on the allowed sites without asking. For everything else it stops and shows you
what it wants to do: the whole command, or the exact change to a file.

- **Approve once** allows only this step.
- **Approve and stop asking** also saves a rule for later. Read the button: it says what the rule covers. A rule for a
  command holds only in the folder where you approved it, and only for tasks that work in the same folder as this one. You
  can remove rules on the **Rules** page.
- **Deny** stops the step. You can add a reason, and Buddy tries another way.

If you are away, the task waits. Buddy never takes silence for a yes, and other tasks go on.

If Buddy or the PC stopped in the middle of a step, Buddy asks whether to run it again, because it may already have happened.
Check first.

### Allow all commands

If the questions about commands and websites are too many, you can switch them all off: **Settings**, **What it may reach**,
**Allow all commands and websites without asking**. It is off by default. It counts for every task at once, also for tasks
from a schedule and for subtasks, and it stays on until you turn it off. A card that already waits still needs your answer.

**Know what you switch on:**

- Buddy then runs every command without asking you. A command can do everything your Windows account can, also outside the
  allowed folders.
- On your allowed sites, Buddy opens pages, clicks, types, sends forms and downloads without asking you, also with your saved
  sign-ins. That can mean an order, a message or a deletion. If you allow every site with `*`, that is every site.
- If a page changes just before a step, Buddy compares it again and goes on. After three changes in a row it stops.
- If you saved a password for a site, Buddy signs in there by itself, once for each site and task. If that fails, it asks you,
  and does not use that password by itself again.
- A command can also get around the other questions. It can write files, open any website, and change Buddy, its settings and
  its rules.
- Damaged or misleading text in a file or on a web page can lead the model to run something harmful. You will not see it
  before it happens.
- What is left is the log, which shows what ran, and **Stop everything**. Neither can undo anything, and a command could even
  change the log.

These still ask, as long as Buddy uses its own tools for them and not a command: file changes, connectors, the desktop, tests
and updates of Buddy itself, new and changed skills, and changes to your own notes. Buddy also still asks before it repeats a step that may already have run before
a crash. Sites that you did not allow stay closed.

While it is on, every page shows **All commands and websites are allowed** with the button **Turn off**. One click is enough. Use the
setting only for work whose damage you could bear, and turn it off afterwards.

## Files and documents

- **Giving Buddy files:** use the paper clip, drop them on the page, or paste them. Up to 20 for one message, 50 MB each.
  Buddy puts a copy into the folder `buddy-files` in the task's folder and never replaces a file there. A copy that you do
  not send is deleted again, at the latest after about a day. If the model cannot see pictures, the page says so before you
  send.
- **Files of a task:** **Files**, at the top of a task, lists what you sent and what Buddy made, changed or deleted, with
  **Preview**, **Download** and, on this PC, **Show in folder**. The preview shows pictures and text; of a PDF or Office file
  only the text. Files that a command or a program made are not listed.
- **Reading:** Buddy reads PDF, Word (DOCX), Excel (XLSX), PowerPoint (PPTX), RTF, CSV and saved mails (EML) as text. It
  never runs a macro or a formula, and never opens a link in a document. A file may have up to 50 MB and 3 million characters
  of text, and reading may take up to 60 seconds.
- **Scanned pages** of a PDF have no text to read. If your model can see pictures and that is switched on in Settings, Buddy
  can show it the pages as pictures, up to 20 for one task. Some scans cannot be shown, for example faxes and pages with
  stamps or notes laid over them. Buddy then says why.
- **It cannot read** documents with a password, PDFs with AES encryption, or older Office files such as .doc and .xls.
- **Writing:** Buddy writes Word, Excel and PDF files. You see the whole content before it is written. For PDF it uses its
  own browser, so the browser must be switched on in Settings.
- **Put back the old one:** before Buddy overwrites or deletes a file, it keeps the old one in its trash, and you can put it
  back under the task's **Files**. If the file has changed since, Buddy asks first and keeps the present one too. This does
  not cover files that a command changes.

## Websites

### Approvals on websites

Buddy reads allowed sites without asking. It asks before it clicks, types, chooses or downloads. The card shows the address,
the label of the button or field, and the text beside it. If you allow every site with `*`, Buddy also asks before it opens a
site that you have not named.

Buddy acts only on the page that you saw. Right before the step it compares the page with that:

- **Nothing changed:** it goes on. A clock that moved on is no change. Parts that kept changing before the question stand on
  the card as "keeps changing", and new lines at the end of a list are fine if they have no numbers or addresses.
- **Something else on the page changed:** Buddy asks again and shows the difference, even if a rule covers the step. The card
  then says **Something changed, so Buddy asks again**. You said yes before, but the step has not run yet. After three cards
  for one step it gives up.
- **Something beside the button or field changed:** it stops and tells the model to read the page again.

If a page changes by itself, Buddy watches it for up to 12 seconds before it asks. Some busy pages may not work, for example
a chat with a number in every message. Pictures, drawings and embedded content are not compared, and the card says so.

The model never fills in passwords, one-time codes or payment cards. For a sign-in, Buddy asks you in a pop-up.

### Signing in and taking over

**The pop-up.** When a task meets a page to sign in, it stops, and Buddy asks you on its page. Enter your name and password
and press **Sign in**. Buddy puts them into that page, and the task goes on. If the site then wants a code, Buddy asks for
that too.

- **Check the site** that the pop-up names. Buddy enters your password only there.
- **Save for next time** keeps your password and the sign-in, encrypted for your Windows account. The next task then needs one
  click, or none if you always allow it. Buddy saves only when the page clearly shows that the sign-in worked, and tells you
  if it did not save.
- **The model never sees what you enter.** It is not in the log and not in the task either. Never write a password into a
  message: that goes to the model.
- **Not now** lets the task go on without it. It does not ask again for that site.
- **Use the browser window** opens the page in a real window. Use it if the pop-up does not work for a site, for example for a
  company sign-in, a passkey or a picture puzzle.
- Buddy tries once for each press of the button. Too many wrong passwords can lock an account at the site.
- A small sign-in box on a page about something else brings no pop-up, unless the task needs it.

**Beforehand.** You can also sign in without a task: **Settings**, **What it may reach**, **Sign in to a site** under
**Website sign-ins**. A browser window opens, you sign in yourself, and press **Done** on Buddy's page. Buddy does not see
your password then. It keeps what the site stores in the browser.

- A task may use a sign-in only after you allow it, and only on that one site. After that it reads pages there as you without
  asking each time. Clicks, entries and downloads still ask, unless you allowed them with a rule.
- If a site asked for a new sign-in, press **Sign in again**.
- **Forget** deletes a sign-in and the saved password, and closes the pages that use it. It does not sign you out at the site itself.
- Some sites cannot be kept: those that forget you when the tab closes, and those that need a new sign-in through a company
  page each time.

Signing in, also in the pop-up, forgetting a sign-in and taking over a page work only on the PC that runs Buddy, not from another computer.

**Taking over.** If a page needs you for something else, choose **Take over** while the task waits. The
page opens in a window at the same address. Text that was already typed there does not come along. Press **Give it back**
when you are ready: the task goes on with what you left, sign-ins included, until it ends. **Cancel** leaves the task's page
as it was.

While such a window is open, a bar on Buddy's page says "Buddy's browser window is open for you". **Show** brings the buttons
back.

## Schedules, and when something changes

A schedule starts a task by itself: once, every so often, on certain days, or by a cron line. If the PC was off, a missed run
starts once, not many times. Under **Who does it** you can choose a Buddy or a group.

**When something changes** starts the work not at a time, but on an event. Choose it under **When**:

- **Files in a folder:** new files in one of your allowed folders, if you like also changed ones. You can name endings, such
  as `*.pdf; *.docx`. Files that are there already do not count, and neither do files that Buddy's file tools write in this
  very work. What came while Buddy was closed counts at the next start.
- **A web page:** press **Look at the page** and choose the part to watch. Buddy looks there every 15 minutes or less often,
  without a sign-in, and only at your allowed sites. You can watch 5 pages.

What Buddy finds there is text from outside. It can give no permission, and the task asks you as always. In a task, Buddy can
also suggest to watch a folder. You see that on a card and decide.

**It pauses by itself** and says why, for example after 20 starts in one hour, when it seems to start itself again and again,
or when it cannot look any more. Press **Go on** when the reason is gone. Files that came in the meantime are not lost after
too many starts: they start one run together, and the row says how many there are. If a folder cannot be read for a while,
Buddy waits and goes on by itself.

A page with counters or changing adverts starts too often, and a part that never stands still starts nothing: choose a
quieter part. Buddy warns you before you choose such a part. If you know that files do not come from Buddy although it thinks
so, press **These files are not from Buddy**. Two such schedules can start each other through files; then only the limit of
20 starts in one hour ends that.

## Buddies and groups

You can give Buddy different roles. Each of these **Buddies** has a name, a job and its own notes. It can work alone, or in a
group with others. Without any of them, everything works as described above.

**From nothing to a working group:**

1. Open **Groups**, then **Buddies** at the top of the list.
2. Take one of the two examples, Ada, who writes, or Can, who checks what others wrote, or start with an empty form. Change
   what you like and press **Save**. Make the second one with **New Buddy**.
3. Go back to **Groups** and press **New group**. Choose two to six Buddies, who leads, and a folder, and press **Save**.
4. Write to the group. If you name nobody, the lead answers. **@Can** names one Buddy, **@everyone** all of them. A line
   under the box says who gets the message.

The Buddies can hand work to each other. Under each reply you find the steps that led to it, and at the end you see who is
working and who waits for whom. Work in a group is not listed under **Tasks**.

**When a group stops:**

- **At a limit:** after 20 messages of the Buddies, or 500,000 tokens, since you last wrote or pressed **Continue**. The
  group then stands under **Needs you**, with **Continue** and **Stop here**. You can change both numbers in the group under
  **Members**, **Limits**.
- **Stop this group** ends all its work at once, without a question. Your next message starts it again.
- **With fewer than two Buddies:** you can still read it. Add another one under **Members** to go on.

**Giving work to one Buddy:**

- **A task:** choose the Buddy beside the folder when you write a new task.
- **A schedule:** choose a Buddy or a group under **Who does it**.
- **A note:** choose under **Who uses it** whether it is for everybody or for one Buddy. A note of one Buddy is not shown to
  the others.

**What a Buddy may use:** the switches under **What it may use** only take something away. They never allow more: approvals
and rules are the same for all Buddies. Two things to know:

- A Buddy that may run commands can also change files with them.
- A Buddy can ask another one that may do more. The card then says so, for example "Ada wants to run a program, asked by
  Can". To prevent it, turn off **Buddies may hand work to each other** in the group.

**Deleting:** a deleted Buddy leaves its finished tasks and what it wrote in groups. A deleted group is gone with its
conversation, but its Buddies, their notes and all files stay. Schedules that belong to one of them are turned off, and Buddy
names them before you confirm. A Buddy that has a task of its own at work cannot be deleted until that task is stopped.

## Skills

A skill is a set of instructions for one kind of work, for example how your monthly report is made. Buddy uses a skill only
after you approved it, and any change needs your approval again. A skill never gives extra permissions.

- **Ready-made ones:** eight skills for everyday work come with Buddy, such as summarizing a document or collecting details from
  many files in Excel. Press **Ready-made skills**, open one, read it, and press **Add**. Buddy uses none of them before that.
  An added one is yours: change it as you like, and an upgrade of Buddy leaves it as it is. They are in English and written for
  models of any size, with short steps. Say in your task what you want and where the files are, for example "Collect date,
  number and amount from the invoices in C:\Work\May in an Excel table".
- **Making one:** Buddy can suggest a skill during a task. Or press **New skill** and write it yourself, or take one **From a
  file (zip)**.
- **Using one:** Buddy sees the names and descriptions of up to 20 approved skills that fit the task best, and loads the one it
  needs. So say in the description what the skill is for.
- **Changing one:** open it and edit it. **Save and approve** approves exactly what stands there. Buddy can also propose a small
  correction during a task. It always asks, and shows only the difference.
- **How it does:** the page says how often a skill was used, when last, and how many of those tasks failed. After 90 days without
  use it suggests a look. Nothing is deleted by itself.
- **History:** every version is kept. You see what changed, and **Take this version back** brings an old one back.
- **Passing it on:** **Export as a zip**. If the skill holds a key that Buddy uses, Buddy offers to leave it out. If
  something only looks like a key or a password, it warns you. A skill from a file is saved for review only: read it before
  you approve it.
- **Deleting:** a deleted skill can be brought back under **Deleted skills**, until you delete it there for good.

### What Buddy learned

When nothing else runs, Buddy looks back at a finished task and asks the model what is worth keeping: a new skill, a correction
to a skill, or a note. It does so only for tasks where something points to a lesson: you denied a step and wrote why, you wrote
again after a result, or a step failed several times before it worked. Usually there is nothing to keep.

- **You decide.** A task says **Buddy learned something here**, and **Skills** shows a number. The list has the exact text and the
  reason for each suggestion. **Save** keeps it, **Edit** lets you change it first, and after **No** Buddy does not suggest exactly
  this again. The same idea in other words can still come. For 30 days Buddy keeps the title of a note or new skill that
  you refused, and asks the model to leave it alone. Nothing counts before you save it, also when all commands are allowed.
- **Where it comes from:** under **From your words** stands what you wrote: a short message whole, of a longer one the line or sentence. Check that the
  suggestion really follows from it. **From Buddy's own work, check it** means that you did not say this. It could come from a
  page or file that wants to mislead Buddy, so read it with care.
- **What the model gets:** your messages, your words on denied steps, Buddy's own replies, the names of the steps and whether they
  worked, and the skills that were used. So that nothing is suggested twice, also your standing instructions and the titles of
  fitting notes, skills and earlier suggestions. Not what a page, file or program said, unless Buddy repeated it in a reply.
- **How often:** at most 10 times a day, first for tasks where you denied a step with words, then for the newest. It stops at once when a task arrives. It does not look at groups.
- **How long:** a suggestion goes after 30 days, or when you delete its task.

To turn it off, open **Settings**, **Buddy**, and switch off **Learn from finished work**.

### Teach by showing

You can show Buddy a job on a website, and it writes a skill from it.

1. Open **Skills**, **New skill**, **Teach by showing**. Enter the address and press **Open the window**.
2. Do the job in that window, step by step, for up to 10 minutes. What you do there really happens on the site. Then press
   **Done** on Buddy's page.
3. Read what Buddy wrote down: pages, clicks and choices, in words and without pictures. **Leave out** what does not belong.
4. **What the model gets** shows the exact text. Only **Write the skill** sends it. You approve the skill like any other.

**What you typed stays on this PC.** The model only learns that something was typed there. You decide for each line:

- **Use this text** sends what you typed.
- **Give it a name,** such as "customer name", tells Buddy what to ask you for each time.
- **Use the words of this line** gives back words that Buddy covered on a page or a button because you had typed them, or
  longer numbers.

**What to know:**

- Passwords and fields that look private are not written down. Buddy can miss such a field, so use made-up names where you
  can and read every line.
- Buddy rather covers too much. If you type an ordinary word, it is also covered on buttons until you give that line back.
- Words of one or two letters are not covered.
- Some sites sign you in and work at one and the same address. There Buddy writes down no typed text for the rest of the
  recording.
- The recording is kept for 30 minutes at most, and not when Buddy closes.
- Teaching works only on the PC that runs Buddy.

## Connectors

A connector gives Buddy more tools: a program on this PC, or an address, that speaks the Model Context Protocol (MCP). There
are such programs for mail, calendars, databases and much more. Buddy brings none along, and connectors are off until you
turn them on.

**To add one,** open **Settings**, **What it may reach**, **Connectors**, **Add a connector**:

1. Enter what its maker gives you: the program with its whole path and its arguments, or the address. Put a key only into the
   field for keys. Buddy keeps it encrypted.
2. Buddy shows exactly what would run. Go on only if you know where it comes from.
3. **Start it and see its tools.** Choose the ones that Buddy may use, save, and turn on **Use connectors**.

**Know this first:**

- **A connector program is a program like any other.** It runs with the rights of your Windows account. Buddy's allowed
  folders do not hold it back, and Buddy cannot see what it does inside.
- Buddy asks before each use, also while all commands and websites are allowed. A rule can cover one tool. It ends when you change the
  connector. After a change of the command or the address, you also enter the key again.
- Connectors can be added, changed and switched only on the PC that runs Buddy. Another computer that is signed in sees their
  names and states.
- What a connector says about itself and what it answers is text from outside. It can give no permission.
- If a tool or the program changes, Buddy stops using it until you have looked at it again.
- The program and its script must not lie in a folder that Buddy may change, or Buddy could swap them.

**What does not work:**

- Instructions that begin with `npx`, or that name a `.cmd` or `.bat` file. The program must be an `.exe`, for example
  `node.exe` with the path of the script as its first argument.
- Connectors at an address that want you to sign in through a browser. A key works. An address on another computer needs
  `https://`.
- Connectors that ask you something in the middle of their work.

**To try it out,** the package brings a small example that keeps notes in a folder. It is in the unpacked package, in
`files\version\docs\examples\notes_connector.py`. Copy it to a folder of your own that is not one of Buddy's allowed folders.
At its top it says what to enter. The first start of a connector can take up to a minute.

## Settings

**Settings** has four pages:

- **Buddy:** the model, your standing instructions, the icon and notifications
- **What it may reach:** folders, websites, sign-ins, connectors, commands, desktop
- **This page:** its address, the optional password, other computers
- **Advanced:** limits, Buddy's own code, data and trash

## What Buddy protects, and what it does not

These limits are in Buddy's program, not in the model. Text in a file or on a page cannot give permission.

- Buddy's file tools work only in the allowed folders, and never in Buddy's own settings, data and program.
- A file that Buddy's file tools delete or overwrite goes to Buddy's own trash folder first.
- Buddy's browser reaches only the allowed sites.

These things are **not** protected:

- **An approved command can do everything your Windows account can do**, also outside the allowed folders and on the network.
  The folder list does not limit it. Read a command before you approve it, and be careful with rules for commands. You can
  turn commands off in Settings, or give Buddy [its own Windows account](#a-separate-windows-account).
- **With [Allow all commands](#allow-all-commands), nobody looks at commands and steps on websites first.** Nothing in this chapter then holds for
  sure, because a command can change files, websites and Buddy itself. A separate Windows account limits the damage.
- **A connector can do what your Windows account can do,** like a command. Buddy asks before each use, but it cannot see what
  happens inside.
- **Kept website sign-ins and saved passwords are only as safe as your Windows account.** Any program that runs under it, also
  a command that you approved, could read them and act on those sites as you. Forget what you no longer need, and do not save
  the password of an important account.
- **A page or file can try to talk the model into something bad.** Your approval is the protection against that, so allow
  only sites you trust. For commands and websites, this protection is gone while all of them are allowed.
- **The log shows changes, but it is not proof against an expert.** Each line is linked to the one before, and **Activity,
  Check the log** finds edited or missing lines. The chain has no secret in it. Someone who can write to the data folder,
  such as a command you approved, could rebuild the whole chain.
- **Your Windows account is the lock.** Whoever can start programs under your Windows account can open Buddy's page, and so
  can any program that already runs there. Lock Windows when you leave the PC. Other Windows accounts and other computers
  cannot open the page, unless you [set a password](#opening-the-page-from-somewhere-else) and they know it. An administrator
  of the PC can always do everything.
- **Another program can pretend to be Buddy's page.** While Buddy is closed, a program on this PC could use its address.
  Buddy itself never asks for a password when you use the shortcut. If you have set one and open the page by its address:
  **Always open this address in a new private window, and enter the password only there. Never enter it after a certificate
  warning.** The reason: a program that held this address once can leave a script in your normal browser window, and that
  script could read the password later, even when Buddy runs. A new private window starts empty.
- **The model server sees what Buddy sends it.** With an `http://` address, others on the network could read it too, and your
  key with it. Use `https://` when the server offers it.

## If something does not work

**"HTTP 403" from the model server.** This often looks like a rejected key, but it can be the **reasoning effort**. The
server refuses values it does not know, for example "medium". Buddy accepts low, high, extra high, maximum, or a number from
1 to 100. Read the server's own words in the message, because Buddy always shows them. If they are about effort, change
**Reasoning effort** or **Where the effort goes** in Settings. The connection check tests both places.

**"HTTP 401".** The key is missing or wrong. Enter it again in Settings.

**"This key is very short".** Buddy hides your key wherever it shows or saves text. A key with fewer than 12 characters could
be an ordinary word, so Buddy hides it only in sign-in headers. If your server needs no key, leave the field empty.

**"Nothing accepts connections" or "could not be found".** Check the API address. Buddy does not use the proxy settings of
Windows. If the model server needs a proxy, enter it in Settings under the model.

**A website does not open in Buddy's browser.** Check that the site is on the list of allowed sites in Settings. Buddy's
browser does not use a company proxy, so sites that are reachable only through one do not open.

**"The certificate could not be verified".** Your organisation probably has its own certificates. Ask for the file (PEM
format) and choose it in Settings as the certificate file for the API.

**The saved key cannot be read.** It was saved by another Windows account. Enter it again.

**Buddy asks for many approvals.** Use "Approve and stop asking" for harmless steps that repeat. For commands and websites there is also
[Allow all commands](#allow-all-commands). Read first what it means.

**The shortcut does nothing.** Open Command Prompt and run this. It says what kind of error it was and where in Buddy's code,
and Buddy runs until you close the window:

    "%LOCALAPPDATA%\Programs\Buddy\launcher\buddy.cmd" start

If a setting is wrong, the same line with `probe` instead of `start` shows the whole message. That window may show a key, so
do not photograph it or send it on.

**A small window says that Buddy is waiting.** Another program holds one of Buddy's files, often the virus scanner, which
reads new files first. Buddy goes on by itself, and the window closes. If it takes longer than a minute, Buddy says so and
ends. Start it again a few minutes later.

**After an upgrade, the old Buddy runs.** The page says why. On a slow PC the new version may only have needed more time:
open **Updates** and press **Try again**.

**The page says "Open Buddy with its shortcut".** Close it and open Buddy with the shortcut on the desktop or in the Start
Menu.

**The page says "Buddy does not answer as it should".** The page goes on trying by itself. If the text stays, close the
window and open Buddy with its shortcut.

**You forgot the password for opening the page from somewhere else.** Open Buddy with its shortcut and set a new one in
Settings. If Buddy runs under a separate Windows account, use the line that `setup_account.ps1` showed, with
`start --reset-password` at its end.

**"Buddy cannot write its activity log".** Buddy then starts nothing new. Usually the disk is full, or another program holds
the log file open. It goes on by itself when the log works again.

**The installer names a missing Microsoft Visual C++ Redistributable.** Get "Microsoft Visual C++ 2015-2022 Redistributable
(x64)" from Microsoft on a connected PC and install it. That needs administrator rights.

## Upgrade and going back

Unpack the new package and double click **Install Buddy**. Your settings, tasks and logs stay. If Buddy is running, the
installer asks before it closes it.

The new version is prepared and tried out beside the old one and then takes its place. If something goes wrong, the old one
is put back. If the PC loses power in the very moment of the change, start the installer again: it puts the old version back
first.

**From an older version:** your settings, tasks, notes and rules stay as they are, and everything new that reaches further is
off until you turn it on. What is new stands in `NEWS.md`, beside this file in the package.

**Going back to 0.1.0:** it does not show what it does not know. The icon disappears then, but **Start Buddy with Windows**
goes on working. To end that, turn it off before you go back, or delete "Buddy" from your Startup folder.

**Going back to 0.2.0 or 0.1.0:** these versions know no Buddies and groups. While you use one of them:

- notes that belong to one Buddy are visible to every task
- work of a Buddy that was running goes on without its limits, but you are still asked as usual
- planned work of a Buddy runs as an ordinary task

When you return, your groups are there again. If the copy of your tasks from before had to be brought back, every group is
stopped, and your next message starts it again.

**Going back to any version before 0.4.0:** triggers, connectors, search and the history of skills are not shown there, and
nothing starts when something changes. They are kept. When you return, triggers and connectors are on again if they were on,
and files that came in the meantime start one run together. A trigger is off if its Buddy or group was deleted in the older
version. Before you go back, let work in groups finish: an older version shows the model only a part of what such work was
about.

**Going back to any version before 0.4.1:** if you forget a website sign-in there, a password saved for the site stays. Forget it
once more after you return.

**Going back to any version before 0.5.0:** that version shows every note to every task again, also those that you have not
looked at, and a rule for saving notes covers your own notes there. When you return, notes that a task saved or changed in the
meantime are marked **Not looked at**. Uses of skills are not counted there.

**If going back had to bring back an older copy of your tasks,** triggers and connectors stay off until you turn them on, and
rules must be confirmed again.

**From a version with a password:** Buddy no longer asks for it. It stays only as the option for [opening the page from
somewhere else](#opening-the-page-from-somewhere-else), and you can remove it in Settings. The entry "Reset Buddy password"
disappears from the Start Menu. If you go back to an older version, that version asks for your password again. If you never
set one, or removed it, it shows its old setup page and lets you choose one. Your tasks and settings stay.

**If Buddy has changed its own code,** the upgrade keeps those versions but selects the packaged one. Your changes are
**not** part of it, and the installer says so. You can return to one of them on the **Updates** page, or ask Buddy to make
the change again in the new version.

## Backup and remove

**Backup.** Everything of yours is in `%LOCALAPPDATA%\Buddy`: settings, tasks, notes, skills, the trash and the log. End
Buddy, then copy the whole folder.

To go back, end Buddy and put the folder in its place. The saved API key, the website sign-ins and their passwords work only for the same
Windows account on the same PC. Anywhere else, enter the key and sign in to the sites again in Settings.

**Remove.** Double click **Uninstall Buddy** in `%LOCALAPPDATA%\Programs\Buddy\launcher`. Your data in `%LOCALAPPDATA%\Buddy`
stays, and so do versions that Buddy made of itself. To delete them too, delete both folders afterwards. If you made a
separate Windows account, undo that first.

## Cleaning up old tasks

- **One task:** open it and press **Delete**. Its subtasks go with it. A task that is still working has to be cancelled
  first.
- **All finished tasks:** press **Delete finished tasks** below the list of tasks.
- **By itself:** enter a number in **Settings**, **Advanced**, under **Delete finished tasks after this many days**. 0 keeps
  everything. Files in Buddy's trash that are older than that are deleted too.

The last two leave pinned tasks alone.

**Buddy's trash** holds the old versions of files that Buddy overwrote, and the files it deleted. When something is in it,
**Settings**, **Advanced**, **Data on this PC**, has the button **Show the trash**, with the newest first, 100 at a time.
**Show older ones** brings more.

- **Put back** brings one file back.
- **Delete for good** removes one. **Empty the trash** removes everything, also what is not shown yet, except files that came
  in after the list was opened. Both ask first and cannot be undone. **Put back the old one** in a task then no longer works
  for these files.

The trash empties itself only if you have entered a number of days above.

Deleted tasks and their saved outputs cannot be brought back. What you delete is also overwritten in Buddy's database file,
and its words leave the search within about a minute. That holds for everything deleted with version 0.4.0 or later. Files
that Buddy made or changed in your folders stay. So do the log, notes, rules, schedules and versions of Buddy's code.
**Settings** shows how much space Buddy uses.

## Buddy can change its own code

You can ask Buddy to improve or extend itself, for example: "Add a page that lists all files you changed this week." It uses
the same model as for other tasks. It never changes the version that is running. It works like this:

1. Buddy copies its own code into your workspace, in a folder called `buddy-workshop`, and edits the copy there. The usual
   approvals apply.
2. It asks to run its tests on the copy. **This already runs the changed code**, with all rights of your Windows account.
   Buddy does not hand your API key to the tests, but changed code could read the key, change Buddy, or keep running after
   the test. Approve a self-test only if you trust the change you see.
3. It then asks to use the new version. You see the reason, every changed line, the result of the tests, and a warning if it
   changed code that protects you. No rule can approve this for you. The test result comes from the changed code itself, so
   bad code could claim a good result.
4. If you approve, Buddy starts the new version once no task and no program started by Buddy is running. **Restart now**, on
   the **Updates** page, does it at once. A running task then pauses and continues after the restart, but programs that Buddy
   started end.

**How long the tests take:** a few minutes, and clearly longer when the browser tests are needed. Those alone take about 11
minutes for each pass, and the first time Buddy also has to measure its present version. Once it has measured that on your
PC, the card shows the expected time.

**The browser tests** run only if a change can affect how Buddy controls the browser. For other changes, for example to texts
of the page, they are left out, and the card says so. They use Google Chrome if it is installed, and otherwise the Chromium
that comes with Buddy. If neither is there, they cannot run. The card then says so, and asks for your attention if the change
could affect how Buddy controls the browser.

Buddy goes back to the previous version by itself if the new one cannot start twice in a row, or does not report within five
minutes that it works. It also goes back if a new version keeps crashing in its first week. It then tells you on the page,
and does not try the bad version again by itself. The **Updates** page shows where in its code that version stopped, the kind
of error, and two buttons. The rest of the error text is left out, because it could contain a key.

- **Try again** starts the same version once more, for example after you made room on a full disk.
- **Ask Buddy to fix this** starts a task that reads the error and prepares a corrected version. You approve it like any
  other.

**To go back yourself,** open the **Updates** page, pick an earlier version and press **Return to this version**. It asks
once before it does that. Buddy keeps the newest 10 versions, and always the one it can go back to. Older ones are deleted.

**If the page does not work any more,** open **Go back to the previous Buddy** in the Start Menu. It asks once, closes Buddy,
and starts the version before, if that one has worked on this PC. If you open it again, it goes back one more version.

If the bad version had changed the way tasks are stored, going back also brings back the copy of your tasks from before. What
was done in between is then kept in a separate file, and Buddy tells you.

**The limit:** approved code runs with all of Buddy's rights, and passing tests do not prove that it is safe. Your approval
is the protection. If you cannot judge a change, deny it, or ask somebody who can read it.

Self-editing cannot change the small launcher that starts Buddy, nor Python or the browser. Only the installer replaces
those. An approved command or self-test could still change them, because it can do what your Windows account can do. With
[its own Windows account](#a-separate-windows-account), Buddy cannot change the launcher, Python or the browser. Its own
versions, the choice of the version to start, and that account's own data stay open to it. To turn self-editing off, open
**Settings**, **Advanced**, and switch off **Let Buddy propose changes to itself**.

## Opening the page from somewhere else

Buddy needs no password on your own PC and under your own Windows account. Set one only if you also want to open the page
from another computer or another Windows account: **Settings**, **This page**, **Open from another computer or Windows
account**, **Set password**. It needs at least 10 characters. Whoever knows it can tell Buddy what to do, and sees the whole
activity log with every command and address. Keys that Buddy knows are hidden in it.

- The Buddy shortcut still opens the page without it.
- In the other browser, open a new private window, go to Buddy's address and choose **Open with a password instead**.
- **Change password** and **Remove password** are in the same place. Setting, changing or removing it signs out every other
  window.
- Other computers always need the password. The shortcut on this PC goes on working without it.
- For another computer, Buddy must also listen on the network, and that needs a certificate and its key. Both are under
  **Open this page from other computers** in Settings.

## A separate Windows account

This is optional and needs administrator rights. With its own limited account, a command that Buddy runs can reach much less,
and Buddy can start with the PC. The account can still read what every user of the PC may read.

Read `setup_account.ps1` first. It is in `%LOCALAPPDATA%\Programs\Buddy\launcher`. Then open PowerShell with **Run as
administrator** in that folder and look at the plan:

    Set-ExecutionPolicy -Scope Process Bypass
    .\setup_account.ps1 -Folder 'C:\Work' -WhatIf

Run it again without `-WhatIf` to make the changes. It asks before it starts, and Windows asks you for the new account's
password. `-Undo` with the same folders takes everything back.

**The API key belongs to one Windows account.** The key you saved under your own account does not work for the new one. At
the end, the script shows a line that starts Buddy once as the new account. Enter the key on the page that opens.

**With this setup you need the password for the page,** because your own browser runs under another Windows account than
Buddy. Before you close the page that the line opened, go to **Settings**, **Open from another computer or Windows account**,
and press **Set password**. Then restart the PC.

After that, open `http://127.0.0.1:8765` in your browser and choose **Open with a password instead**. **Always open this
address in a new private window, and enter the password only there. Never enter it after a certificate warning.** A normal
window could still hold a script that another program left at this address. Do not use the Buddy entries in your own Start
Menu any more: they belong to your account, not to the new one. For a new password, or to go back to the version before, use
the line that the script showed. It tells you what to put at its end. Desktop control and a visible browser window do not
work with this setup.

## Desktop control

With this, Buddy can click and type in any window. It is off by default, and you turn it on in Settings. Every action asks
for approval, and no rule can change that. It also needs a model that can see pictures. Leave it off if you do not need it,
and do not use it while passwords or private documents are on the screen.

This part is not yet proven.

## Older internal sites

These have some limits:

- Sites that sign you in with your Windows account by themselves (NTLM or Kerberos) will probably not work. This has not been
  tested.
- Buddy can use the links in an image map only through the keyboard, not with a click.
- Buddy cannot read parts made with ActiveX or Java.

## The package and its checks

**About the browser:** the package brings Chromium 161, in the form that Google calls "Chrome for Testing". Buddy's browser
tests pass with it and with an installed Google Chrome 159. Buddy uses the one in the package unless you choose Chrome:

- to choose it while installing, open PowerShell in the unpacked folder and run
  `powershell -ExecutionPolicy Bypass -File .\install.ps1 -UseChrome`
- or choose it later: **Settings, Browser to use, Chrome**

If you build the package with `-SkipChromium`, the zip is about 50 MB instead of 390 MB, and the installer picks an installed
Chrome by itself.

**How far these checks go.** The published hashes come over the same connection as the files. They show a damaged download,
but not one that the network itself changed. Some company networks open encrypted connections with their own certificate, and
could do that. Digital signatures do protect against it: the build stops if a program has a wrong signature, or if a part of
Python has none. It lists the programs without a signature. For those you rely on the network you download from.

**Chromium in the package has no signature.** Google does not sign Chrome for Testing. Its only checks are the encrypted
connection and a checksum from Google's server, which shows a damaged download but not a forged one. If you do not want to
rely on that, use an installed Google Chrome, which Google signs.

## Not yet proven

These parts are written, but have not been tested the way you will use them:

- internal sites that sign you in with your Windows account (NTLM or Kerberos)
- Edge, and a visible browser window. The Chromium in the package and Chrome 159 were tested without a window.
- connectors that people really use. Buddy was tested with its own example and with a stand-in.
- watching a real web page, or a folder on a network drive
- teaching by showing in the real window. It was tested with a hidden one, and nobody has seen the real one yet.
- antivirus programs and company rules that stop parts of Buddy
- work with a real model server. The tests use a stand-in.
- what Buddy learns from finished work: whether the suggestions of a real model are worth reading
- the ready-made skills with a real model: how well it follows their steps. Try each one once with files that you know.
- the separate Windows account and its start-up task. Only the plan (`-WhatIf`) was tested.
- desktop control
- self-editing with a real model: how good its changes are, and whether you can judge them from the approval
- the icon beside the clock, its notifications, starting with Windows, and the browser window for signing in and taking over.
  The tests use a stand-in for everything you would see.
- installing on a PC other than the one Buddy was made on. The package was built from the real downloads and installed there,
  and no part of it tried to reach another computer.
