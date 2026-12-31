---
description: Tidy up a folder - sort files into subfolders and rename them after one rule. Shows the plan first and deletes nothing.
---
# Tidy a folder

1. Call `list_folder` with the `path` of the folder. If the user did not say which folder, ask with `ask_user`.
2. Choose one simple rule that fits these files: by year, by customer, by project or by kind. If the user named a rule, use that one.
3. If a name does not say what a file is, look into it with `read_document` or `read_file`. Do that for at most 20 files. Leave the others where they are.
4. Make a plan with one line for each file:

   `scan0012.pdf -> 2026\2026-03-14 Invoice Miller.pdf`

   - The ending stays as it is.
   - A date in a name is written 2026-03-14, so that the files are in order.
   - These characters cannot be in a name: \ / : * ? " < > |
   - No two files may get the same name. Put (2) behind the second one.
   - A file that you are not sure about stays where it is.
5. Show the whole plan with `ask_user`. `choices` are "Do it", "Change something" and "Stop". Add this sentence to the question: "Buddy asks again before each move. To avoid that, open 'Approve and stop asking' on the first card and choose this folder."
6. Move nothing before the user said "Do it". If the user wants a change, change the plan and show it again.
7. Then call `move_path` once for each file. `source` is the full path now. `destination` is the full new path, with the name of the file. Missing folders are made by themselves.
8. If a move fails, leave that file where it is and go on. Try it once more at the end.
9. Check: call `list_folder` for the folder and for each new subfolder. Together there must be as many files as before.
10. Tell the user how many files were moved, which ones stayed and why, and which ones look like duplicates.

## Never

- Never delete a file, also not a duplicate. Only name it.
- Never move a folder of a program, or files that end in .exe, .dll, .ini or .lnk.
- Never use `run_command` to move files. With `move_path` the user sees each step.
