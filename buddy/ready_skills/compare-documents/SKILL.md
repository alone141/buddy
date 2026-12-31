---
description: Compare two versions of a document or contract and list what was added, removed or changed. For PDF, Word and text files.
---
# Compare two documents

1. You need two files, and you must know which one is older. If that is not clear, ask with `ask_user`.
2. Read the older file with `read_document`. For .txt and .md files use `read_file`. If the output ends with "Continue with start_line N", call the tool again with `start_line` N.
3. Read the newer file in the same way.
4. Go through the newer file section by section. Find the same section in the older one and compare the sentences. If the files are long, read one section from both with `start_line` and `end_line`, note the differences, and go on. Write your notes in the same reply as the next tool call. A reply without a tool call ends the task.
5. Then go through the older file once more and look for sections that are missing in the newer one. They were removed.
6. Look with special care at numbers, amounts, dates, deadlines, names, and at the words "not", "must", "may" and "only". A small change there is a big change.
7. Check each difference: read the place in both files again. Take it out if both say the same.
8. Give the result as your last reply:
   - one sentence: how many differences there are, and which one matters most
   - this table, with the important rows first

   | Where | Old | New | Kind |
   |---|---|---|---|
   | Section 4, payment | "within 30 days" | "within 14 days" | Changed |

   Kind is Added, Removed or Changed. Copy the exact words, but only the part that is different. For something added, Old stays empty. For something removed, New stays empty.
9. Say below the table what you could not compare, such as pictures, scans or layout.

## Never

- Never change one of the two files.
- Never say "no differences" before you have read both files to the end.
- Do not say whether a change is good or legal. Say what changed.
