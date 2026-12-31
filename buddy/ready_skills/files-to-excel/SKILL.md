---
description: Collect the same details from many files, such as invoices or forms, into one Excel table. For PDF, Word, mail and text files.
---
# Files to Excel

1. Find the files: call `search_files` with `path` for the folder and `glob` for the ending, such as `*.pdf`. Count them.
2. You need the names of the columns. If the user did not name them, read one file, then ask with `ask_user` and suggest columns.
3. Read one file at a time with `read_document`. For .txt files use `read_file`.
4. Before each next file, write one line with what you found: file name | value | value. Write it in the same reply as the next tool call. A reply without a tool call ends the task. Older output is cut, so these lines are your memory.
5. If a detail is not in the file, leave it empty and write the reason under Note. Never guess.
6. If there are more than ten files: after the first three, show their lines with `ask_user` and ask whether they are right.
7. When all files are read, call `write_document` once. `path` is a new name that ends in .xlsx. `sheets` looks like this:

   ```
   [{"name": "Data", "rows": [
     ["File", "Date", "Number", "Amount", "Note"],
     ["a.pdf", "2026-03-14", "00417", 1234.5, ""],
     ["b.pdf", "2026-03-20", "00418", null, "No amount in the file"]
   ]}]
   ```

   - An amount is a number without quotes, with a point and without a currency: 1.234,50 EUR becomes 1234.5. Put the currency into a column of its own.
   - A date is a text: "2026-03-14".
   - Invoice numbers, customer numbers and account numbers are texts in quotes, so that zeros at the start stay.
8. Check: read the new file with `read_document`. It must have one row for each file, and one for the names of the columns. Compare the first, the middle and the last row with their files.
9. Tell the user where the table is, how many files it holds, and which rows have a note.

## More than 40 files

Make one table for each 40 files, with "part 1", "part 2" and so on in the name. Tell the user so.

## Never

- Never write over an Excel file that is there already. Choose a new name.
- Never leave a file out silently. If one cannot be read, it gets a row with the reason under Note.
