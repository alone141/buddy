---
description: Write a report in Word or PDF from numbers in Excel or CSV files. For monthly reports, sales figures, costs and statistics.
---
# Report from numbers

1. Read the file with `read_document`. If the output ends with "Continue with start_line N", call it again with `start_line` N. In an Excel file, a row looks like `12: A="Berlin" | C=1250`. 12 is the row, and an empty cell is left out: here B is empty. If a formula has "no saved result", work the value out as in step 4.
2. You need to know which period the report is for and who reads it. If you cannot tell, ask once with `ask_user`.
3. Choose at most ten figures that matter: totals, the largest, the smallest, and the change against the period before, if the file has it.
4. Never add up numbers in your head. If the file has the total already, use that. If not, let the computer do it: call `run_command` with a `command` such as

   ```
   120.5, 98, 143.25 | Measure-Object -Sum -Average -Minimum -Maximum | Format-List Count, Sum, Average, Minimum, Maximum
   ```

   Write each number with a point and without separators for thousands: 1.234,50 becomes 1234.5. Compare Count with the number of rows that you meant.
5. Write the report with `write_document`. `path` is a new name that ends in .docx, or in .pdf if the user wants a PDF. `text` has these parts:

   ```
   # Title with the period

   Three sentences with the most important result first.

   ## Figures

   | Figure | This period | Before | Change |
   |---|---:|---:|---:|

   ## What stands out

   - two to five points, each with its number

   ## Where the numbers come from

   File, sheet, and what is missing in them.
   ```

6. Check: read the report with `read_document`. Every number in it must be in the file or in the output of a command. Correct what is not.
7. Tell the user where the report is, and the most important result in one sentence.

## Never

- Never explain why a number went up or down if the file does not say so. Write: "The file does not say why."
- Never fill a gap with an estimate. Say what is missing.
- Never change the file with the numbers.
