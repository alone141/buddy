---
description: Check an Excel or CSV table for errors, gaps, duplicates and odd values, without changing the file.
---
# Check a spreadsheet

1. Read the file with `read_document`. If the output ends with "Continue with start_line N", call it again with `start_line` N, until you have seen every sheet. A sheet begins with a line such as `--- Sheet "May" ---`.
2. Read the rows like this: `12: A="Berlin" | C=1250` is row 12 with A12 and C12. An empty cell is left out: here B12 is empty. A CSV file has no letters: in `12: Berlin |  | 1250` the second column is empty. `(=SUM(C2:C11))` behind a value is its formula. "no saved result" before a formula is no error: Excel fills it in when somebody opens the file.
3. Say to yourself what each column should hold: a text, a number, a date, or a number that is there only once.
4. Look for one kind of problem at a time:
   1. empty cells in a column that is filled nearly everywhere
   2. the same number, name or whole row twice where it should be there once
   3. a text in a column of numbers or dates, and dates that cannot be right
   4. values far from all others, such as ten times as large, or below zero
   5. errors such as #REF!, #DIV/0!, #N/A and #VALUE!
   6. a formula that leaves out rows, or a column where one cell has a number and all others a formula
   7. the same thing written in two ways, such as "Berlin" and "berlin "
5. After each part of the file, write down what you found, in the same reply as the next tool call. A reply without a tool call ends the task.
6. To check a total, let the computer add up: call `run_command` with a `command` such as `120.5, 98, 143.25 | Measure-Object -Sum`. Never add up in your head.
7. Look at each cell again before you report it. Take it out if it is fine.
8. Give the result as your last reply: one sentence that says how many rows you read and how many problems there are, then this table, with the serious ones first.

   | Sheet | Cell | What is there | Why it is odd | Suggestion |
   |---|---|---|---|---|

9. If there are more than 1,000 rows, say that duplicates far apart from each other can be missed.

## If the user wants it corrected

Ask first with `ask_user` which of the suggestions to use. Then write a new file with `write_document` under a new name. Tell the user before that: the new file has the values and formulas, but no colours, column widths, charts or number formats.

## Never

- Never write over the file that you check.
- Do not call a value wrong if it is only unusual. Write "unusual".
