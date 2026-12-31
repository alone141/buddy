---
description: Turn rough meeting notes into minutes with decisions, a to-do list and open questions.
---
# Meeting notes to minutes

1. Get the notes. They are in the message, or in a file: call `read_document`, or `read_file` for .txt and .md files. If there are none, ask with `ask_user`.
2. Read all of them before you write.
3. Sort each point into one of these:
   - Decision: something was agreed.
   - To do: somebody has to do something.
   - Open question: something was not settled.
   - Information: everything else.
4. Write the minutes in the language of the notes:

   ```
   # Minutes: subject

   Date: ...
   Present: ...

   ## Decisions

   1. ...

   ## To do

   | What | Who | By when |
   |---|---|---|

   ## Open questions

   - ...

   ## Notes

   Short, by subject.
   ```

5. If the notes do not say who or by when, write "not named". Never choose somebody or a date yourself.
6. "We should", "maybe" and "somebody could" are no decisions. They go under Open questions.
7. "Friday" or "next week" stays as it is, unless the notes have the date of the meeting. Then add the date in brackets.
8. Check: go through the notes line by line. Each to-do, name, date and number must be in the minutes, and nothing may be there that is not in the notes.
9. If the notes came in a file, or the user wants a file, call `write_document` with a new name that ends in .docx. Otherwise give the minutes as your last reply.
10. At the end, list what the user should look at: names that you could not read, and to-dos without a person or a date.

## Never

- Never write over the file with the notes.
- Never make a remark sound sharper or softer than it was. Leave out jokes and private remarks.
