---
description: Summarize a long PDF, Word, PowerPoint or text file, with page numbers. For a summary, an overview or the key points.
---
# Summarize a document

1. Find the file. If the user named none, call `list_folder`. If several files could be meant, ask with `ask_user`.
2. Call `read_document` with its `path`. For .txt and .md files call `read_file`.
3. Does the output end with "Continue with start_line N"? Then call the same tool again with `start_line` N. Go on until that line no longer comes. Do not write the summary before you have read everything.
4. Before each next part, note up to five points of the part you have just read, each with its page. Lines such as `--- Page 3 of 20 ---` and `--- Slide 3 ---` tell you where you are. In Word files, name the heading instead. Write these notes in the same reply as the next tool call. A reply without a tool call ends the task.
5. Write the summary from your notes, in the language the user writes in:
   - one sentence that says what the document is
   - the three to seven main points, each with its page, such as (page 3)
   - dates, amounts and deadlines
   - what the reader has to decide or do, if the document says so
6. Check every number, date and name in your summary. Read the place again with `start_line` and `end_line` if you are not sure. Take out what you cannot find.
7. Give the summary as your last reply. Make a file only if the user asked for one: call `write_document` with a new name that ends in .docx.

## Scanned pages

If the output says that pages are scans, do what it says there: call `read_document` with `pictures_from_page`. If you cannot look at pictures, summarize the rest and say which pages you could not read.

## Never

- Never add something that is not in the document. If it leaves something open, say so.
- Never summarize only the first part and call it the whole document.
