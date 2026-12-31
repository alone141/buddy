"""Makes DOCX and XLSX files, and the HTML that the browser prints as PDF. Standard library only.

What comes out holds no macro, no link to the outside and no picture. Text stays text: in a sheet, only a cell
that is given as a formula becomes one, and only with harmless functions.
"""

from __future__ import annotations

import html
import io
import re
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .document_readers import DocumentError

MAX_CELLS = 200_000
MAX_COLUMNS = 16_384
MAX_ROWS = 1_048_576
MAX_CELL_CHARS = 32_767  # a limit of Excel itself

# --- A small Markdown --------------------------------------------------------


@dataclass(frozen=True)
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False


@dataclass(frozen=True)
class Block:
    kind: str  # "heading" | "paragraph" | "bullet" | "number" | "table" | "code"
    spans: tuple[Span, ...] = ()
    level: int = 0  # of a heading (1 to 6) or a list item (0 to 8)
    rows: tuple[tuple[tuple[Span, ...], ...], ...] = ()
    lines: tuple[str, ...] = field(default=())
    first: bool = False  # a numbered item that starts a new list


_ITEM = re.compile(r"( *)(?:([-*+])|(\d{1,9})[.)]) +(.*)")
_RULE = re.compile(r" *\|?(?: *:?-+:? *\|)* *:?-+:? *\|? *")
_BAD_CHARACTER = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def check_text(text: str) -> None:
    """Refuse what the file format cannot hold. Leaving it out quietly would differ from what the user approved."""
    found = _BAD_CHARACTER.search(text)
    if found:
        raise DocumentError(f"The text contains the character U+{ord(found[0]):04X}, which such a document cannot hold.")


def _spans(text: str) -> tuple[Span, ...]:
    """**bold**, *italic* and `code`. A mark without its partner stays as it is written."""
    found: list[Span] = []
    at = 0
    plain: list[str] = []

    def settle() -> None:
        if plain:
            found.append(Span("".join(plain)))
            plain.clear()

    while at < len(text):
        for mark, style in (("**", {"bold": True}), ("*", {"italic": True}), ("`", {"code": True})):
            if not text.startswith(mark, at):
                continue
            start = at + len(mark)
            end = text.find(mark, start, start + 2_000)
            if end > start and not text[start].isspace() and not text[end - 1].isspace():
                settle()
                found.append(Span(text[start:end], **style))
                at = end + len(mark)
            else:
                plain.append(mark)
                at = start
            break
        else:
            plain.append(text[at])
            at += 1
    settle()
    return tuple(found)


def _table_row(line: str) -> list[str]:
    cells = re.split(r"(?<!\\)\|", line.strip().removeprefix("|"))
    if cells and not cells[-1].strip():
        cells.pop()
    return [cell.strip().replace("\\|", "|") for cell in cells]


def parse_markdown(text: str) -> list[Block]:
    """Headings, paragraphs, lists, tables and code blocks. Everything else is an ordinary paragraph."""
    check_text(text)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[Block] = []
    paragraph: list[str] = []
    at = 0

    def settle() -> None:
        if paragraph:
            blocks.append(Block("paragraph", _spans(" ".join(paragraph))))
            paragraph.clear()

    while at < len(lines):
        line = lines[at]
        at += 1
        level = len(line) - len(line.lstrip("#"))
        heading = 1 <= level <= 6 and line[level:level + 1] == " "
        item = _ITEM.fullmatch(line)
        if line.startswith("```"):
            settle()
            code = []
            while at < len(lines) and not lines[at].startswith("```"):
                code.append(lines[at])
                at += 1
            at += 1
            blocks.append(Block("code", lines=tuple(code)))
        elif heading:
            settle()
            title = line[level:].strip()
            closed = title.rstrip("#")  # "# Title #" is an old way to write a heading
            blocks.append(Block("heading", _spans(closed.rstrip() if closed.endswith(" ") else title), level))
        elif item:
            settle()
            numbered = item[3] is not None
            before = blocks[-1].kind if blocks else ""
            blocks.append(Block("number" if numbered else "bullet", _spans(item[4]), min(8, len(item[1]) // 2),
                                first=numbered and before not in ("number", "bullet")))
        elif "|" in line and at < len(lines) and "-" in lines[at] and len(lines[at]) < 5_000 \
                and _RULE.fullmatch(lines[at]):
            settle()
            rows = [_table_row(line)]
            at += 1
            while at < len(lines) and "|" in lines[at]:
                rows.append(_table_row(lines[at]))
                at += 1
            width = max(map(len, rows))
            blocks.append(Block("table", rows=tuple(
                tuple(_spans(cell) for cell in row + [""] * (width - len(row))) for row in rows)))
        elif not line.strip():
            settle()
        else:
            paragraph.append(line.strip())
    settle()
    return blocks


# --- Archives ----------------------------------------------------------------


_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"


def _archive(parts: dict[str, str]) -> bytes:
    """A zip that is the same for the same content, so that the approved and the written file are equal."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, (_XML + content).encode("utf-8"))
    return stream.getvalue()


def _types(parts: Iterable[tuple[str, str]]) -> str:
    kinds = "".join(f'<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-officedocument.{kind}+xml"/>'
                    for name, kind in parts)
    return (f'<Types xmlns="{_PACKAGE}/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Default Extension="xml" ContentType="application/xml"/>{kinds}</Types>')


def _relations(targets: Iterable[tuple[str, str]]) -> str:
    links = "".join(f'<Relationship Id="rId{number}" Type="{_OFFICE}/{kind}" Target="{target}"/>'
                    for number, (kind, target) in enumerate(targets, start=1))
    return f'<Relationships xmlns="{_PACKAGE}/relationships">{links}</Relationships>'


def _escape(text: str) -> str:
    return html.escape(text, quote=True)


# --- Word --------------------------------------------------------------------


_WORD = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_HEADING_SIZES = (32, 28, 26, 24, 22, 22)


def _word_styles() -> str:
    headings = "".join(
        f'<w:style w:type="paragraph" w:styleId="Heading{level}"><w:name w:val="heading {level}"/><w:basedOn w:val="Normal"/>'
        f'<w:next w:val="Normal"/><w:pPr><w:keepNext/><w:spacing w:before="240" w:after="80"/><w:outlineLvl w:val="{level - 1}"/>'
        f'</w:pPr><w:rPr><w:b/><w:sz w:val="{size}"/></w:rPr></w:style>'
        for level, size in enumerate(_HEADING_SIZES, start=1))
    borders = "".join(f'<w:{side} w:val="single" w:sz="4" w:space="0" w:color="808080"/>'
                      for side in ("top", "left", "bottom", "right", "insideH", "insideV"))
    return (f'<w:styles {_WORD}><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" '
            'w:cs="Calibri"/><w:sz w:val="22"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:after="120" '
            'w:line="264" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
            f'{headings}'
            '<w:style w:type="paragraph" w:styleId="Code"><w:name w:val="Code"/><w:basedOn w:val="Normal"/><w:pPr>'
            '<w:spacing w:after="0"/></w:pPr><w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:cs="Consolas"/>'
            '<w:sz w:val="19"/></w:rPr></w:style>'
            f'<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>{borders}'
            '</w:tblBorders></w:tblPr></w:style></w:styles>')


def _word_numbering(lists: int) -> str:
    def levels(numbered: bool) -> str:
        return "".join(
            f'<w:lvl w:ilvl="{level}"><w:start w:val="1"/><w:numFmt w:val="{"decimal" if numbered else "bullet"}"/>'
            f'<w:lvlText w:val="{f"%{level + 1}." if numbered else "\u2022"}"/><w:lvlJc w:val="left"/>'
            f'<w:pPr><w:ind w:left="{360 * (level + 1)}" w:hanging="360"/></w:pPr></w:lvl>' for level in range(9))

    numbers = "".join(
        f'<w:num w:numId="{number}"><w:abstractNumId w:val="1"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/>'
        '</w:lvlOverride></w:num>' for number in range(2, lists + 2))
    return (f'<w:numbering {_WORD}><w:abstractNum w:abstractNumId="0">{levels(False)}</w:abstractNum>'
            f'<w:abstractNum w:abstractNumId="1">{levels(True)}</w:abstractNum>'
            f'<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>{numbers}</w:numbering>')


def _word_runs(spans: Iterable[Span], bold: bool = False) -> str:
    runs = []
    for span in spans:
        style = ("<w:rFonts w:ascii=\"Consolas\" w:hAnsi=\"Consolas\" w:cs=\"Consolas\"/>" if span.code else "") + (
            "<w:b/>" if span.bold or bold else "") + ("<w:i/>" if span.italic else "")
        runs.append(f'<w:r>{f"<w:rPr>{style}</w:rPr>" if style else ""}<w:t xml:space="preserve">{_escape(span.text)}</w:t></w:r>')
    return "".join(runs)


def make_docx(text: str) -> bytes:
    body: list[str] = []
    lists = 0
    for block in parse_markdown(text):
        if block.kind == "heading":
            body.append(f'<w:p><w:pPr><w:pStyle w:val="Heading{block.level}"/></w:pPr>{_word_runs(block.spans)}</w:p>')
        elif block.kind in ("bullet", "number"):
            lists += block.first
            number = 1 if block.kind == "bullet" else max(1, lists) + 1
            body.append(f'<w:p><w:pPr><w:numPr><w:ilvl w:val="{block.level}"/><w:numId w:val="{number}"/></w:numPr></w:pPr>'
                        f'{_word_runs(block.spans)}</w:p>')
        elif block.kind == "code":
            body += [f'<w:p><w:pPr><w:pStyle w:val="Code"/></w:pPr>{_word_runs([Span(line)])}</w:p>'
                     for line in block.lines or ("",)]
        elif block.kind == "table":
            rows = "".join(
                "<w:tr>" + "".join(f'<w:tc><w:tcPr><w:tcW w:w="0" w:type="auto"/></w:tcPr><w:p>{_word_runs(cell, not index)}'
                                   '</w:p></w:tc>' for cell in row) + "</w:tr>" for index, row in enumerate(block.rows))
            grid = '<w:gridCol w:w="1000"/>' * len(block.rows[0])
            body.append(f'<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="0" w:type="auto"/></w:tblPr>'
                        f'<w:tblGrid>{grid}</w:tblGrid>{rows}</w:tbl><w:p/>')
        else:
            body.append(f"<w:p>{_word_runs(block.spans)}</w:p>")
    page = '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" ' \
           'w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>'
    return _archive({
        "[Content_Types].xml": _types((("word/document.xml", "wordprocessingml.document.main"),
                                       ("word/styles.xml", "wordprocessingml.styles"),
                                       ("word/numbering.xml", "wordprocessingml.numbering"))),
        "_rels/.rels": _relations([("officeDocument", "word/document.xml")]),
        "word/document.xml": f'<w:document {_WORD}><w:body>{"".join(body)}{page}</w:body></w:document>',
        "word/_rels/document.xml.rels": _relations([("styles", "styles.xml"), ("numbering", "numbering.xml")]),
        "word/styles.xml": _word_styles(),
        "word/numbering.xml": _word_numbering(max(1, lists)),
    })


# --- Excel -------------------------------------------------------------------


_FUNCTIONS = frozenset("""ABS AND AVERAGE AVERAGEIF AVERAGEIFS CEILING CONCAT CONCATENATE COUNT COUNTA COUNTBLANK COUNTIF
COUNTIFS DATE DAY DAYS EDATE EOMONTH EXP FALSE FIND FLOOR HLOOKUP HOUR IF IFERROR IFNA IFS INDEX INT ISBLANK ISERROR ISNUMBER
ISTEXT LARGE LEFT LEN LN LOG LOG10 LOWER MATCH MAX MAXIFS MEDIAN MID MIN MINIFS MINUTE MOD MONTH NETWORKDAYS NOT NOW OR PI POWER
PRODUCT PROPER QUOTIENT RANK RIGHT ROUND ROUNDDOWN ROUNDUP ROW SEARCH SECOND SIGN SMALL SQRT STDEV SUBSTITUTE SUBTOTAL SUM SUMIF
SUMIFS SUMPRODUCT TEXT TIME TODAY TRIM TRUE TRUNC UPPER VALUE VAR VLOOKUP WEEKDAY WEEKNUM WORKDAY XLOOKUP YEAR""".split())
# These are younger than the file format. Without the prefix, Excel shows #NAME? instead of a value.
_YOUNGER = frozenset("CONCAT DAYS IFNA IFS MAXIFS MINIFS XLOOKUP".split())
_CELL = r"\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}(?![A-Za-z0-9_(.!])"
_FORMULA = re.compile(
    r"""(?P<text>"(?:[^"]|"")*")|(?P<call>[A-Za-z][A-Za-z0-9.]*)\(|(?P<word>(?:TRUE|FALSE)(?![A-Za-z0-9_(.!]))"""
    r"""|(?P<sheet>'(?:[^'\[\]]|'')+'!|[A-Za-z_\u0080-\uffff][\w.\u0080-\uffff]*!)?"""
    rf"""(?P<cells>{_CELL}(?::{_CELL})?|\$?[A-Za-z]{{1,3}}:\$?[A-Za-z]{{1,3}}(?![A-Za-z0-9_(.!]))"""
    r"""|(?P<number>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?(?![A-Za-z0-9_.]))"""
    r"""|(?P<sign><>|<=|>=|[-+*/^&=<>%(),])|(?P<blank>\s+)""", re.IGNORECASE)


def check_formula(formula: str, sheets: Iterable[str]) -> str:
    """The formula as Excel stores it, if it only calculates and is complete. Everything else is refused."""
    text = formula.strip().removeprefix("=").strip()
    if not text or len(text) > 8_000:
        raise DocumentError("A formula is empty or too long.")
    shown = repr(formula[:100])
    known = {name.casefold() for name in sheets}
    parts: list[str] = []
    brackets: list[bool] = []  # is it the bracket of a function?
    ready = False  # does a value stand here, or is one still to come?
    after_comma = False
    at = 0
    while at < len(text):
        match = _FORMULA.match(text, at)
        if match is None:
            raise DocumentError(f"The formula {shown} is not allowed at {text[at:at + 20]!r}. It may use cells of this file, "
                                "numbers, texts, signs and common functions, with commas between their values. No other file, "
                                "program or address.")
        at = match.end()
        part, sign = match[0], match["sign"]
        if match["blank"]:
            parts.append(" ")
            continue
        if sign == ")":
            if not brackets or not ready and not (brackets[-1] and (after_comma or parts[-1].endswith("("))):
                raise DocumentError(f"The formula {shown} is not complete, or its brackets do not match.")
            brackets.pop()
            ready, after_comma = True, False
        elif sign == ",":
            if not brackets or not brackets[-1] or not ready and not after_comma and not parts[-1].endswith("("):
                raise DocumentError(f"The formula {shown} has a comma where none can be.")
            ready, after_comma = False, True
        elif sign == "%":
            if not ready:
                raise DocumentError(f"The formula {shown} has a % without a number.")
        elif sign == "(" or match["call"]:
            if ready:
                raise DocumentError(f"The formula {shown} lacks a sign between two values.")
            if match["call"]:
                name = match["call"].upper()
                if name not in _FUNCTIONS:
                    raise DocumentError(f"The function {name[:40]} is not allowed in a formula.")
                part = f"_xlfn.{part}" if name in _YOUNGER else part
            if len(brackets) > 60:
                raise DocumentError(f"The formula {shown} has too many brackets inside each other.")
            brackets.append(bool(match["call"]))
            after_comma = False
        elif sign:
            if not ready and sign not in "+-":
                raise DocumentError(f"The formula {shown} lacks a value before {sign!r}.")
            ready = after_comma = False
        else:
            if ready:
                raise DocumentError(f"The formula {shown} lacks a sign between two values.")
            if match["sheet"]:
                name = match["sheet"][:-1]
                name = name[1:-1].replace("''", "'") if name.startswith("'") else name
                if name.casefold() not in known:
                    raise DocumentError(f"The formula {shown} uses a sheet that this file does not have.")
            for column, row in re.findall(r"\$?([A-Za-z]{1,3})\$?([0-9]*)", match["cells"] or ""):
                if len(column) == 3 and column.upper() > "XFD" or row and int(row) > MAX_ROWS:
                    raise DocumentError(f"The formula {shown} uses a cell that a sheet does not have.")
            ready, after_comma = True, False
        parts.append(part)
    if brackets or not ready:
        raise DocumentError(f"The formula {shown} is not complete, or its brackets do not match.")
    return "".join(parts)


def _column(number: int) -> str:
    name = ""
    while number:
        number, rest = divmod(number - 1, 26)
        name = chr(65 + rest) + name
    return name


def check_sheets(sheets: list[dict[str, Any]]) -> None:
    if not sheets:
        raise DocumentError("A workbook needs at least one sheet.")
    names = [sheet["name"] for sheet in sheets]
    for name in names:
        check_text(name)
        if not 1 <= len(name) <= 31 or re.search(r"[\[\]:*?/\\\n\t]", name) or name.startswith("'") or name.endswith("'") \
                or not name.strip():
            raise DocumentError(f"{name[:60]!r} cannot be the name of a sheet: at most 31 characters, and none of []:*?/\\.")
    if len({name.casefold() for name in names}) != len(names):
        raise DocumentError("Two sheets have the same name.")
    count = 0
    for sheet in sheets:
        if len(sheet["rows"]) > MAX_ROWS or any(len(row) > MAX_COLUMNS for row in sheet["rows"]):
            raise DocumentError(f"The sheet {sheet['name']!r} is larger than a workbook can hold.")
        count += sum(map(len, sheet["rows"]))
        for row in sheet["rows"]:
            for cell in row:
                if isinstance(cell, dict):
                    check_text(cell["formula"])
                    check_formula(cell["formula"], names)
                elif isinstance(cell, str):
                    check_text(cell)
                    if len(cell) > MAX_CELL_CHARS:
                        raise DocumentError(f"A cell can hold at most {MAX_CELL_CHARS:,} characters.")
                elif isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    if not abs(cell) < 1e308:
                        raise DocumentError("A number is too large for a cell.")
                    if isinstance(cell, int) and len(str(abs(cell)).rstrip("0")) > 15:
                        raise DocumentError(f"Excel keeps only 15 digits, so it would change the number {cell}. Give it as a text "
                                            f"in quotes: \"{cell}\".")
    if count > MAX_CELLS:
        raise DocumentError(f"The workbook has {count:,} cells, and Buddy writes at most {MAX_CELLS:,}.")


def make_xlsx(sheets: list[dict[str, Any]]) -> bytes:
    check_sheets(sheets)
    names = [sheet["name"] for sheet in sheets]
    parts = {}
    for number, sheet in enumerate(sheets, start=1):
        rows = []
        for row_number, row in enumerate(sheet["rows"], start=1):
            cells = "".join(_cell(f"{_column(column)}{row_number}", value, names, bold=row_number == 1)
                            for column, value in enumerate(row, start=1) if value is not None and value != "")
            rows.append(f'<row r="{row_number}">{cells}</row>')
        parts[f"xl/worksheets/sheet{number}.xml"] = (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetFormatPr defaultRowHeight="15"/><sheetData>{"".join(rows)}</sheetData></worksheet>')
    listed = "".join(f'<sheet name="{_escape(name)}" sheetId="{number}" r:id="rId{number}"/>'
                     for number, name in enumerate(names, start=1))
    font = '<name val="Calibri"/><family val="2"/>'
    # Styles: 0 plain, 1 bold, 2 text that starts like a formula, 3 the same in bold. quotePrefix keeps such a text
    # a text even when somebody edits the cell or copies it.
    styles = ('<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              f'<fonts count="2"><font><sz val="11"/>{font}</font><font><b/><sz val="11"/>{font}</font></fonts>'
              '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
              '</fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="4">'
              + "".join(f'<xf numFmtId="0" fontId="{bold}" fillId="0" borderId="0" xfId="0" applyFont="1"'
                        f'{" quotePrefix=\"1\"" if quoted else ""}/>' for quoted in (0, 1) for bold in (0, 1))
              + '</cellXfs></styleSheet>')
    count = len(sheets)
    return _archive({
        "[Content_Types].xml": _types([
            ("xl/workbook.xml", "spreadsheetml.sheet.main"), ("xl/styles.xml", "spreadsheetml.styles"),
            *((f"xl/worksheets/sheet{number}.xml", "spreadsheetml.worksheet") for number in range(1, count + 1))]),
        "_rels/.rels": _relations([("officeDocument", "xl/workbook.xml")]),
        "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                           f'xmlns:r="{_OFFICE}"><sheets>{listed}</sheets><calcPr calcId="0" fullCalcOnLoad="1"/></workbook>',
        "xl/_rels/workbook.xml.rels": _relations([
            *(("worksheet", f"worksheets/sheet{number}.xml") for number in range(1, count + 1)), ("styles", "styles.xml")]),
        "xl/styles.xml": styles,
        **parts,
    })


def formula_like(sheets: list[dict[str, Any]]) -> int:
    """How many text cells start like a formula. They stay text here, but not in every other program."""
    return sum(isinstance(cell, str) and cell.lstrip()[:1] in tuple("=+-@\uff1d\uff0b\uff0d\uff20")
               for sheet in sheets for row in sheet["rows"] for cell in row)


def _cell(place: str, value: Any, sheets: list[str], bold: bool) -> str:
    if isinstance(value, dict):
        return f'<c r="{place}" s="{int(bold)}"><f>{_escape(check_formula(value["formula"], sheets))}</f></c>'
    if isinstance(value, bool):
        return f'<c r="{place}" s="{int(bold)}" t="b"><v>{int(value)}</v></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{place}" s="{int(bold)}"><v>{value!r}</v></c>'
    style = int(bold) + (2 if value.lstrip()[:1] in tuple("=+-@") else 0)
    value = re.sub(r"_(?=x[0-9A-Fa-f]{4}_)", "_x005F_", value)  # else Excel would read _x0041_ as the letter A
    return f'<c r="{place}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{_escape(value)}</t></is></c>'


# --- HTML for the PDF --------------------------------------------------------


_STYLE = """body{font:11pt/1.45 Calibri,"Segoe UI",sans-serif;color:#111;font-variant-ligatures:none}h1{font-size:18pt}h2{font-size:15pt}h3{font-size:13pt}
h4,h5,h6{font-size:11pt}h1,h2,h3,h4,h5,h6{break-after:avoid;margin:1.1em 0 .4em}p{margin:0 0 .7em}table{border-collapse:collapse;
margin:0 0 1em}th,td{border:1px solid #888;padding:3pt 6pt;text-align:left;vertical-align:top}th{background:#eee}tr{break-inside:avoid}
pre{font:9.5pt/1.35 Consolas,monospace;background:#f4f4f4;padding:6pt;white-space:pre-wrap;overflow-wrap:anywhere}
code{font-family:Consolas,monospace}td,p,li{overflow-wrap:anywhere}"""


def _html_spans(spans: Iterable[Span]) -> str:
    parts = []
    for span in spans:
        text = _escape(span.text)
        for wanted, tag in ((span.code, "code"), (span.italic, "em"), (span.bold, "strong")):
            text = f"<{tag}>{text}</{tag}>" if wanted else text
        parts.append(text)
    return "".join(parts)


def make_html(text: str, title: str) -> str:
    body: list[str] = []
    number = 0
    for block in parse_markdown(text):
        if block.kind == "heading":
            body.append(f"<h{block.level}>{_html_spans(block.spans)}</h{block.level}>")
        elif block.kind == "bullet":
            body.append(f'<ul style="margin:0 0 .2em {block.level * 1.5}em"><li>{_html_spans(block.spans)}</li></ul>')
        elif block.kind == "number":
            number = 1 if block.first else number + 1
            body.append(f'<ol start="{number}" style="margin:0 0 .2em {block.level * 1.5}em"><li>{_html_spans(block.spans)}'
                        "</li></ol>")
        elif block.kind == "code":
            body.append(f"<pre>{_escape(chr(10).join(block.lines))}</pre>")
        elif block.kind == "table":
            rows = [f"<tr>{''.join(f'<{tag}>{_html_spans(cell)}</{tag}>' for cell in row)}</tr>"
                    for row, tag in zip(block.rows, ["th"] + ["td"] * len(block.rows))]
            body.append(f"<table>{''.join(rows)}</table>")
        else:
            body.append(f"<p>{_html_spans(block.spans)}</p>")
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{_escape(title)}</title><style>{_STYLE}</style></head>'
            f"<body>{''.join(body)}</body></html>")
