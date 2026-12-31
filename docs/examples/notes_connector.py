"""An example of a connector for Buddy: a folder of notes. One file, nothing to install or download.

It gives three tools: list_notes, read_note and add_note. A note is a text file in one folder. The connector never
changes or deletes a note that exists, and never looks outside its folder.

To try it:
1. Copy this file to a folder of your own that is not one of Buddy's allowed folders, for example C:\\Connectors.
   (Buddy refuses to start a program that Buddy itself could change.)
2. Make a folder for the notes, for example C:\\Notes.
3. In Buddy: Settings, Connectors, Add, "A program on this PC".
   Program:   python.exe, with its whole path. Any Python from 3.10 on will do, also the one in Buddy's own folder.
   Arguments: C:\\Connectors\\notes_connector.py and C:\\Notes, one in each line.
4. Read what Buddy shows, say yes, choose the tools, and turn connectors on.
5. Ask Buddy: "Add a note named shopping with milk and bread."

How it works, if you want to write your own: Buddy starts this program and writes one JSON message per line to its
standard input. The program answers with one JSON message per line on its standard output. That is the Model Context
Protocol (MCP). Anything for people goes to standard error; Buddy shows it as the connector's log.
"""

import json
import re
import sys
from pathlib import Path

NAME, VERSION = "notes-example", "1"
NEW_VERSIONS = ["2026-07-28"]  # each message stands for itself
OLD_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]  # the caller says "initialize" first
MAX_NOTE = 100_000  # characters

NOTE = {"type": "string", "description": "Name of the note: letters, digits, spaces, - and _, without an ending."}
TOOLS = [
    {"name": "list_notes", "description": "List the names of all notes.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "read_note", "description": "Read one note.",
     "inputSchema": {"type": "object", "properties": {"name": NOTE}, "required": ["name"], "additionalProperties": False}},
    {"name": "add_note", "description": "Save a new note. A note that exists is never changed.",
     "inputSchema": {"type": "object", "properties": {"name": NOTE, "text": {"type": "string"}}, "required": ["name", "text"],
                     "additionalProperties": False}},
]


# Windows takes these names for devices, in every folder and also with an ending. Writing to "nul" would lose the note.
RESERVED = re.compile(r"(?i)(?:con|prn|aux|nul|conin\$|conout\$|clock\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])")


class Problem(Exception):
    """Something that the caller should know. The tool failed, but the connector goes on."""


def place_of(folder: Path, name: object) -> Path:
    """The file of a note. The name comes from a model, so it must not be able to lead anywhere else."""
    if not isinstance(name, str) or not re.fullmatch(r"\w(?:[\w -]{0,78}\w)?", name):
        raise Problem("A name has 1 to 80 letters, digits, spaces, - and _, and starts and ends with a letter or a digit.")
    if RESERVED.fullmatch(name.split(".")[0].rstrip(" ")):
        raise Problem("Windows reserves this name. Choose another one.")
    path = folder / f"{name}.txt"
    if path.resolve().parent != folder:  # for example a link that leads elsewhere
        raise Problem("This name does not lead into the folder of the notes.")
    return path


def use(folder: Path, tool: object, arguments: dict) -> str:
    if tool == "list_notes":
        return "\n".join(sorted(path.stem for path in folder.glob("*.txt"))) or "There are no notes yet."
    if tool == "read_note":
        try:
            with open(place_of(folder, arguments.get("name")), encoding="utf-8", errors="replace", newline="") as file:
                text = file.read(MAX_NOTE + 1)
        except FileNotFoundError:
            raise Problem("There is no note with this name.") from None
        return text if len(text) <= MAX_NOTE else text[:MAX_NOTE] + "\n[The note goes on.]"
    if tool == "add_note":
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_NOTE:
            raise Problem(f"The text must have 1 to {MAX_NOTE:,} characters.")
        try:  # "x" only makes new files
            with open(place_of(folder, arguments.get("name")), "x", encoding="utf-8", errors="replace", newline="") as file:
                file.write(text)
        except FileExistsError:
            raise Problem("There is a note with this name already. Choose another name.") from None
        return "Saved."
    raise Problem("There is no such tool.")


def answer(folder: Path, method: object, params: dict) -> dict:
    """The answer to one request: {"result": ...} or {"error": ...}."""
    if method == "server/discover":  # the new way: say what this program is, without a greeting
        return {"result": {"resultType": "complete", "supportedVersions": NEW_VERSIONS, "capabilities": {"tools": {}},
                           "_meta": {"io.modelcontextprotocol/serverInfo": {"name": NAME, "version": VERSION}}}}
    if method == "initialize":  # the old way
        asked = params.get("protocolVersion")
        return {"result": {"protocolVersion": asked if asked in OLD_VERSIONS else OLD_VERSIONS[0], "capabilities": {"tools": {}},
                           "serverInfo": {"name": NAME, "version": VERSION}}}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"resultType": "complete", "tools": TOOLS}}
    if method == "tools/call":
        arguments = params.get("arguments")
        try:
            text, failed = use(folder, params.get("name"), arguments if isinstance(arguments, dict) else {}), False
        except (Problem, OSError, ValueError) as error:
            text, failed = str(error), True
        return {"result": {"resultType": "complete", "content": [{"type": "text", "text": text}], "isError": failed}}
    return {"error": {"code": -32601, "message": "This connector does not know that method."}}


def main() -> int:
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        print("Give the folder of the notes as the only argument. It must exist.", file=sys.stderr)
        return 2
    folder = Path(sys.argv[1]).resolve()
    print(f"The notes are in {folder}.", file=sys.stderr, flush=True)
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(message, dict) or "id" not in message or "method" not in message:
            continue  # a notification, which wants no answer
        params = message.get("params")
        body = answer(folder, message["method"], params if isinstance(params, dict) else {})
        # json.dumps writes everything outside plain English letters as \uXXXX, so the encoding of the output does not matter.
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], **body}) + "\n")
        sys.stdout.flush()
    return 0  # Buddy closed the input: time to end


if __name__ == "__main__":
    sys.exit(main())
