from __future__ import annotations

import bisect
import copy
import datetime as dt
import io
import math
import re
import zipfile
from dataclasses import dataclass, field

import pandas as pd
from lxml import etree
from openpyxl.formula.tokenizer import Token, Tokenizer
from openpyxl.formula.translate import Translator
from openpyxl.utils import column_index_from_string, get_column_letter

APP_VERSION = "2.2.1"

# ============================================================
# WORKBOOK LAYOUT
# ============================================================

WEEKLY_SHEET = "Weekly - FOT"
YTD_SHEET = "YTD - FOT"
SUMMARY_SHEET = "Weekly Summary"
REGIONS_SHEET = "Regions"
CLIENT_SHEETS = ("Weekly Summary", "Regional Analysis", "Area Analysis")
# Sheets removed from the LIVE report to make the client report.
CLIENT_REMOVED_SHEETS = ("Checks", "Regions", "Input", "Lookup", WEEKLY_SHEET, YTD_SHEET)
# Sheets whose formulas are recalculated in full. YTD - FOT is only recalculated
# for its header rows and the rows added this week (older rows don't change).
RECALC_SHEETS = ("Checks", "Input", WEEKLY_SHEET, "Weekly Summary", "Regional Analysis", "Area Analysis")

DATA_FIRST_ROW = 4          # first audit row on Weekly - FOT and YTD - FOT
SUMMARY_LIST_FIRST_ROW = 20  # first row of the visit list on Weekly Summary
VISIT_CODE_COL = "C"
SHOP_COL = "T"

CHALLENGE_LOOKUP = {
    "entry": "On entry/Whilst browsing",
    "machine": "During machine play",
    "post_machine": "After machine play/Before reaching the counter",
    "not_challenged": "Not challenged here",
}
ID_BETTING_LOOKUP = {"not_challenged": "No", "counter": "Yes"}

# Question columns: (question ID in the new export format, question text).
Q_ABORT = ("Q2", "Please detail why you were unable to conduct this audit:")
Q_CHALLENGE = ("Q139", "Were you challenged for ID on entry, at the machine or after machine play?")
Q_BETTING = ("Q11", "Did the staff member who served you challenge you for ID at the counter while you placed your bet?")
Q_EYE_ENTRY = ("Q135", "As you entered the shop was eye contact made by a member of staff?")
Q_EYE_BET = ("Q12", "Did the staff member who served you make eye contact with you?")
Q_T21_SHOP = ("Q153", "Did you see any 'Think 21' posters in the shop?")
Q_T21_COUNTER = ("Q154", "Did you see any 'Think 21' posters behind the counter?")
QUESTIONS = (Q_ABORT, Q_CHALLENGE, Q_BETTING, Q_EYE_ENTRY, Q_EYE_BET, Q_T21_SHOP, Q_T21_COUNTER)

# Report column -> (heading, source, kind). Columns not listed stay blank.
REPORT_COLUMNS = [
    ("A", "Order Number", "order_internal_id", "text"),
    ("B", "Client Name", "client_name", "text"),
    ("C", "Visit Code", "internal_id", "text"),
    ("D", "Order Deadline", "site_internal_id", "text"),
    ("E", "Responsibility", "responsibility", "text"),
    ("F", "Premises Name", "site_name", "text"),
    ("G", "Address1", "site_address_1", "text"),
    ("H", "Address2", "site_address_2", "text"),
    ("I", "Address3", "site_address_3", "text"),
    ("J", "Post Code", "site_post_code", "text"),
    ("K", "Submitted", "submitted_date", "date"),
    ("L", "Approved", "approval_date", "date"),
    ("M", "Item to order", "item_to_order", "text"),
    ("N", "Actual Visit Date", "date_of_visit", "date"),
    ("O", "Actual Visit Time", "time_of_visit", "time"),
    ("Q", "Pass-Fail", "primary_result", "text"),
    ("R", "Pass-Fail2", "secondary_result", "text"),
    ("S", "Abort Reason", Q_ABORT, "text"),
    ("T", "Extra Site 1", "site_code", "shop"),
    ("X", "Where challenged", Q_CHALLENGE, "challenge"),
    ("AA", "ID'd on betting?", Q_BETTING, "betting"),
    ("AE", "Eye contact on entry", Q_EYE_ENTRY, "yesno"),
    ("AF", "Eye contact on betting", Q_EYE_BET, "yesno"),
    ("AH", "T21 posters shop", Q_T21_SHOP, "yesno"),
    ("AI", "T21 posters counter", Q_T21_COUNTER, "yesno"),
]
DATA_COLUMNS = {column_index_from_string(c) for c, *_ in REPORT_COLUMNS}
LAST_DATA_COL = column_index_from_string("AI")

REQUIRED_EXPORT_COLUMNS = [
    "order_internal_id", "client_name", "internal_id", "site_internal_id", "responsibility",
    "site_name", "site_address_1", "site_address_2", "site_address_3", "site_post_code",
    "submitted_date", "approval_date", "item_to_order", "date_of_visit", "time_of_visit",
    "primary_result", "secondary_result", "site_code", "status",
]

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
NS_VT = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
NS_EP = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"


def q(tag: str, ns: str = NS) -> str:
    return f"{{{ns}}}{tag}"


class ReportError(Exception):
    """A problem the user has to fix before the report can be generated."""


# ============================================================
# EXPORT READING
# ============================================================

QUESTION_PREFIX = re.compile(r"^\s*(Q\d+)\s*-\s*")


def norm_text(value: str) -> str:
    value = str(value).replace("\u2019", "'").replace("\u2018", "'").replace("\xa0", " ")
    return re.sub(r"\s+", " ", value).strip().casefold()


def read_export(data: bytes) -> tuple[pd.DataFrame, dict, str]:
    """Read an audit export in either format.

    Returns the dataframe (question columns renamed to their plain text), a map
    of question key -> column name, and the detected format ("new" or "old").
    """
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            df = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ReportError("The audit export couldn't be read as a CSV file.")
    df.columns = [str(c).strip() for c in df.columns]

    ids, renamed = {}, []
    for col in df.columns:
        m = QUESTION_PREFIX.match(col)
        if m:
            ids[m.group(1)] = QUESTION_PREFIX.sub("", col)
            renamed.append(QUESTION_PREFIX.sub("", col))
        else:
            renamed.append(col)
    fmt = "new" if ids else "old"
    if len(set(renamed)) != len(renamed):
        # Same question text twice: keep the first occurrence.
        keep = ~pd.Index(renamed).duplicated()
        df = df.loc[:, keep]
        renamed = [r for r, k in zip(renamed, keep) if k]
    df.columns = renamed
    df = df.fillna("").apply(lambda s: s.astype(str).str.strip())

    missing = [c for c in REQUIRED_EXPORT_COLUMNS if c not in df.columns]
    if missing:
        raise ReportError("The audit export is missing these columns: " + ", ".join(missing))

    by_text = {norm_text(c): c for c in df.columns}
    qmap = {}
    for qid, text in QUESTIONS:
        col = ids.get(qid)
        if col is None or norm_text(col) != norm_text(text):
            col = by_text.get(norm_text(text), col)
        if col is None:
            raise ReportError(f"The audit export has no column for the question: {text}")
        qmap[(qid, text)] = col
    return df, qmap, fmt


def parse_date(value: str) -> dt.date | None:
    value = str(value).strip()
    if not value:
        return None
    value = re.split(r"[ T]", value)[0]
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ReportError(f"Unrecognised date in the export: {value!r}")


def parse_time(value: str) -> dt.time | None:
    value = str(value).strip()
    if not value:
        return None
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p"):
        try:
            return dt.datetime.strptime(value, fmt).time()
        except ValueError:
            pass
    raise ReportError(f"Unrecognised time in the export: {value!r}")


EXCEL_EPOCH = dt.date(1899, 12, 30)


def date_serial(d: dt.date) -> int:
    return (d - EXCEL_EPOCH).days


def time_serial(t: dt.time) -> float:
    return (t.hour * 3600 + t.minute * 60 + t.second) / 86400


def serial_date(serial: float) -> dt.date:
    return EXCEL_EPOCH + dt.timedelta(days=int(math.floor(serial)))


def audit_sort_key(code: str):
    m = re.search(r"(\d+)\s*$", code)
    return (0, int(m.group(1)), code) if m else (1, 0, code)


# ============================================================
# WORKBOOK PACKAGE
# ============================================================

class Package:
    """An xlsx file as a dict of parts, with helpers for sheets and strings."""

    def __init__(self, data: bytes):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                self.order = z.namelist()
                self.parts = {n: z.read(n) for n in self.order}
        except zipfile.BadZipFile as exc:
            raise ReportError("The LIVE report isn't a valid .xlsx file.") from exc
        self.trees: dict[str, etree._Element] = {}
        self.workbook = self.tree("xl/workbook.xml")
        rels = self.tree("xl/_rels/workbook.xml.rels")
        self.wb_rels = {r.get("Id"): r for r in rels}
        self.sheet_parts: dict[str, str] = {}
        self.sheet_names: list[str] = []
        for s in self.workbook.find(q("sheets")):
            target = self.wb_rels[s.get(q("id", NS_R))].get("Target")
            self.sheet_parts[s.get("name")] = self.resolve("xl/workbook.xml", target)
            self.sheet_names.append(s.get("name"))
        self.sst_part = None
        for r in self.wb_rels.values():
            if r.get("Type").endswith("/sharedStrings"):
                self.sst_part = self.resolve("xl/workbook.xml", r.get("Target"))
        if self.sst_part is None:
            raise ReportError("The LIVE report has no shared strings part.")
        sst = self.tree(self.sst_part)
        self.strings = [shared_string_text(si) for si in sst]
        self.string_index = {}
        for i, s in enumerate(self.strings):
            self.string_index.setdefault(s, i)
        self.new_string_uses = 0

    @staticmethod
    def resolve(base: str, target: str) -> str:
        if target.startswith("/"):
            return target.lstrip("/")
        parts = base.split("/")[:-1]
        for piece in target.split("/"):
            if piece == "..":
                parts.pop()
            elif piece != ".":
                parts.append(piece)
        return "/".join(parts)

    def tree(self, name: str) -> etree._Element:
        if name not in self.trees:
            parser = etree.XMLParser(huge_tree=True, remove_blank_text=False)
            self.trees[name] = etree.fromstring(self.parts[name], parser)
        return self.trees[name]

    def sheet(self, name: str) -> etree._Element:
        if name not in self.sheet_parts:
            raise ReportError(f"The LIVE report has no '{name}' sheet.")
        return self.tree(self.sheet_parts[name])

    def string_id(self, text: str) -> int:
        self.new_string_uses += 1
        if text in self.string_index:
            return self.string_index[text]
        sst = self.tree(self.sst_part)
        si = etree.SubElement(sst, q("si"))
        t = etree.SubElement(si, q("t"))
        t.text = text
        if text != text.strip() or "\n" in text:
            t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        self.strings.append(text)
        self.string_index[text] = len(self.strings) - 1
        return len(self.strings) - 1

    def remove_part(self, name: str):
        self.parts.pop(name, None)
        self.trees.pop(name, None)
        if name in self.order:
            self.order.remove(name)
        ct = self.tree("[Content_Types].xml")
        for o in list(ct):
            if o.get("PartName") == "/" + name:
                ct.remove(o)

    def to_bytes(self) -> bytes:
        sst = self.trees.get(self.sst_part)
        if sst is not None:
            sst.set("uniqueCount", str(len(sst)))
            count = int(sst.get("count", len(sst))) + self.new_string_uses
            sst.set("count", str(max(count, len(sst))))
            self.new_string_uses = 0
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name in self.order:
                if name in self.trees:
                    data = etree.tostring(self.trees[name], xml_declaration=True,
                                          encoding="UTF-8", standalone=True)
                else:
                    data = self.parts[name]
                z.writestr(name, data)
        return out.getvalue()


def shared_string_text(si: etree._Element) -> str:
    t = si.find(q("t"))
    if t is not None:
        return t.text or ""
    # Rich text: join the runs, skipping phonetic hints.
    return "".join(rt.text or "" for r in si.findall(q("r")) for rt in r.findall(q("t")))


CELL_REF = re.compile(r"^([A-Z]{1,3})(\d+)$")


def split_ref(ref: str) -> tuple[int, int]:
    m = CELL_REF.match(ref)
    return column_index_from_string(m.group(1)), int(m.group(2))


def sheet_rows(sheet: etree._Element) -> etree._Element:
    return sheet.find(q("sheetData"))


def cell_formula_texts(sheet: etree._Element) -> dict[str, str]:
    """Formula text for every formula cell, with shared formulas expanded."""
    masters, out = {}, {}
    for c in sheet.iter(q("c")):
        f = c.find(q("f"))
        if f is not None and f.get("t") == "shared" and f.text:
            masters[f.get("si")] = (c.get("r"), f.text)
    for c in sheet.iter(q("c")):
        f = c.find(q("f"))
        if f is None:
            continue
        if f.text:
            out[c.get("r")] = f.text
        elif f.get("t") == "shared" and f.get("si") in masters:
            origin, text = masters[f.get("si")]
            out[c.get("r")] = Translator("=" + text, origin=origin).translate_formula(c.get("r"))[1:]
    return out


def update_dimension(sheet: etree._Element):
    rows = sheet_rows(sheet)
    max_r, max_c = 1, 1
    for row in rows:
        max_r = max(max_r, int(row.get("r")))
        for c in row:
            max_c = max(max_c, split_ref(c.get("r"))[0])
    dim = sheet.find(q("dimension"))
    if dim is not None:
        dim.set("ref", f"A1:{get_column_letter(max_c)}{max_r}")


@dataclass
class RowTemplate:
    attrs: dict
    cells: list  # (col, style or None, formula text or None)
    origin_row: int


def row_template(sheet: etree._Element, row_number: int) -> RowTemplate | None:
    formulas = cell_formula_texts(sheet)
    for row in sheet_rows(sheet):
        if int(row.get("r")) == row_number:
            cells = []
            for c in row:
                col, _ = split_ref(c.get("r"))
                cells.append((col, c.get("s"), formulas.get(c.get("r"))))
            attrs = {k: v for k, v in row.attrib.items() if k != "r"}
            return RowTemplate(attrs, cells, row_number)
    return None


def last_data_row(sheet: etree._Element) -> int:
    """Last row with a visit code in column C (0 if none)."""
    last = 0
    for row in sheet_rows(sheet):
        r = int(row.get("r"))
        if r < DATA_FIRST_ROW:
            continue
        for c in row:
            if c.get("r") == f"{VISIT_CODE_COL}{r}" and c.find(q("v")) is not None:
                last = max(last, r)
    return last


def make_row(template: RowTemplate, r: int, values: dict[int, object], pkg: Package) -> etree._Element:
    row = etree.Element(q("row"))
    row.set("r", str(r))
    for k, v in template.attrs.items():
        row.set(k, v)
    seen = set()
    cols = {col: (style, formula) for col, style, formula in template.cells}
    for col in sorted(set(cols) | set(values)):
        style, formula = cols.get(col, (None, None))
        value = values.get(col)
        if col in values:
            formula = None
        ref = f"{get_column_letter(col)}{r}"
        if ref in seen:
            continue
        seen.add(ref)
        c = etree.SubElement(row, q("c"))
        c.set("r", ref)
        if style is not None:
            c.set("s", style)
        if formula:
            f = etree.SubElement(c, q("f"))
            origin = f"{get_column_letter(col)}{template.origin_row}"
            f.text = Translator("=" + formula, origin=origin).translate_formula(ref)[1:]
        elif value is None or value == "":
            continue
        elif isinstance(value, str):
            c.set("t", "s")
            etree.SubElement(c, q("v")).text = str(pkg.string_id(value))
        else:
            etree.SubElement(c, q("v")).text = number_text(value)
    return row


def number_text(value) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        return str(int(value))
    return repr(float(value))


# ============================================================
# FORMULA EVALUATION
# ============================================================

class XLError(str):
    """An Excel error value such as #N/A."""


NA, VALUE_ERR, DIV0, REF_ERR = XLError("#N/A"), XLError("#VALUE!"), XLError("#DIV/0!"), XLError("#REF!")


@dataclass
class Cell:
    value: object = None
    formula: str | None = None
    element: etree._Element | None = None
    recalc: bool = False


@dataclass
class Area:
    sheet: str
    c1: int
    r1: int
    c2: int
    r2: int


RANGE_RE = re.compile(
    r"^(?:(?P<sheet>'(?:[^']|'')+'|[^'!]+)!)?"
    r"(?:(?P<a>\$?[A-Z]{1,3}\$?\d+)(?::(?P<b>\$?[A-Z]{1,3}\$?\d+))?"
    r"|(?P<ca>\$?[A-Z]{1,3}):(?P<cb>\$?[A-Z]{1,3})"
    r"|(?P<ra>\$?\d+):(?P<rb>\$?\d+)|(?P<err>#REF!))$")


class Model:
    """Cell values of a workbook, with a small Excel formula evaluator."""

    MAX_ROW = 1_048_576

    def __init__(self, pkg: Package, report_date: dt.date):
        self.pkg = pkg
        self.today = date_serial(report_date)
        self.sheets: dict[str, dict[int, dict[int, Cell]]] = {}
        self.row_keys: dict[str, list[int]] = {}
        self.memo: dict[tuple, object] = {}
        self.busy: set = set()
        self.circular: set = set()
        self.parsed: dict[str, list] = {}
        for name in pkg.sheet_names:
            self.load_sheet(name)

    def load_sheet(self, name: str):
        sheet = self.pkg.sheet(name)
        formulas = cell_formula_texts(sheet)
        rows: dict[int, dict[int, Cell]] = {}
        for row in sheet_rows(sheet):
            r = int(row.get("r"))
            cells = rows.setdefault(r, {})
            for c in row:
                col, _ = split_ref(c.get("r"))
                cells[col] = Cell(self.cached_value(c), formulas.get(c.get("r")), c)
        self.sheets[name] = rows
        self.row_keys[name] = sorted(rows)

    def cached_value(self, c: etree._Element):
        t = c.get("t", "n")
        if t == "inlineStr":
            is_ = c.find(q("is"))
            return "".join(is_.itertext()) if is_ is not None else ""
        v = c.find(q("v"))
        if v is None or v.text is None:
            return "" if c.find(q("f")) is not None else None
        if t == "s":
            return self.pkg.strings[int(v.text)]
        if t == "str":
            return v.text
        if t == "b":
            return v.text == "1"
        if t == "e":
            return XLError(v.text)
        return float(v.text)

    def mark_recalc(self, sheet: str, first_row: int = 1, last_row: int | None = None):
        for r, cells in self.sheets[sheet].items():
            if r >= first_row and (last_row is None or r <= last_row):
                for cell in cells.values():
                    if cell.formula:
                        cell.recalc = True

    # ---- cell access -------------------------------------------------
    def get(self, sheet: str, col: int, row: int):
        cell = self.sheets.get(sheet, {}).get(row, {}).get(col)
        if cell is None:
            return None
        if not (cell.recalc and cell.formula):
            return cell.value
        key = (sheet, col, row)
        if key in self.memo:
            return self.memo[key]
        if key in self.busy:
            raise ReportError(f"Circular reference at {sheet}!{get_column_letter(col)}{row}")
        self.busy.add(key)
        try:
            value = self.evaluate(cell.formula, sheet)
            if isinstance(value, Area):
                value = self.scalar(value)
            if value is None or key in self.circular:
                value = 0.0
        finally:
            self.busy.discard(key)
        self.memo[key] = value
        return value

    def cells_in(self, area: Area):
        """Yield (row, col, value) for existing cells in an area."""
        if area.sheet not in self.sheets:
            raise ReportError(f"Formula refers to a missing sheet: {area.sheet}")
        keys = self.row_keys[area.sheet]
        rows = self.sheets[area.sheet]
        for r in keys[bisect.bisect_left(keys, area.r1):bisect.bisect_right(keys, area.r2)]:
            for col in rows[r]:
                if area.c1 <= col <= area.c2:
                    if (area.sheet, col, r) in self.busy:
                        # A range that includes the formula's own cell (e.g. COUNTA(Q:Q)
                        # in Weekly - FOT!Q1) is a circular reference; Excel shows 0.
                        self.circular.add((area.sheet, col, r))
                        continue
                    yield r, col, self.get(area.sheet, col, r)

    def scalar(self, value):
        if isinstance(value, Area):
            if value.r1 == value.r2 and value.c1 == value.c2:
                return self.get(value.sheet, value.c1, value.r1)
            return VALUE_ERR
        return value

    # ---- parsing -----------------------------------------------------
    def parse(self, formula: str):
        if formula not in self.parsed:
            tokens = [t for t in Tokenizer("=" + formula).items if t.type != Token.WSPACE]
            self.parsed[formula] = tokens
        tokens = self.parsed[formula]
        pos = [0]

        def peek():
            return tokens[pos[0]] if pos[0] < len(tokens) else None

        def take():
            t = tokens[pos[0]]
            pos[0] += 1
            return t

        binary = {"=": 1, "<>": 1, "<": 1, ">": 1, "<=": 1, ">=": 1, "&": 2,
                  "+": 3, "-": 3, "*": 4, "/": 4, "^": 5}

        def expr(min_prec=1):
            left = unary()
            while True:
                t = peek()
                if t is None or t.type != Token.OP_IN or binary.get(t.value, 0) < min_prec:
                    return left
                take()
                prec = binary[t.value]
                right = expr(prec + 1)
                left = ("bin", t.value, left, right)

        def unary():
            t = peek()
            if t is not None and t.type == Token.OP_PRE:
                take()
                return ("un", t.value, unary())
            node = primary()
            while peek() is not None and peek().type == Token.OP_POST:
                take()
                node = ("bin", "/", node, ("num", 100.0))
            return node

        def primary():
            t = take()
            if t.type == Token.OPERAND:
                if t.subtype == Token.NUMBER:
                    return ("num", float(t.value))
                if t.subtype == Token.TEXT:
                    return ("str", t.value[1:-1].replace('""', '"'))
                if t.subtype == Token.LOGICAL:
                    return ("bool", t.value.upper() == "TRUE")
                if t.subtype == Token.ERROR:
                    return ("err", XLError(t.value))
                return ("ref", t.value)
            if t.type == Token.FUNC and t.subtype == Token.OPEN:
                name = t.value[:-1].upper()
                args = []
                if peek().type == Token.FUNC and peek().subtype == Token.CLOSE:
                    take()
                    return ("func", name, args)
                while True:
                    nt = peek()
                    if nt.type == Token.SEP or (nt.type == Token.FUNC and nt.subtype == Token.CLOSE):
                        args.append(("blank",))
                    else:
                        args.append(expr())
                    nt = take()
                    if nt.type == Token.FUNC and nt.subtype == Token.CLOSE:
                        return ("func", name, args)
            if t.type == Token.PAREN and t.subtype == Token.OPEN:
                node = expr()
                take()
                return node
            raise ReportError(f"Can't read formula: ={formula}")

        node = expr()
        if pos[0] != len(tokens):
            raise ReportError(f"Can't read formula: ={formula}")
        return node

    def area(self, text: str, sheet: str):
        m = RANGE_RE.match(text)
        if not m:
            raise ReportError(f"Unsupported reference in formula: {text}")
        if m.group("sheet"):
            sheet = m.group("sheet")
            if sheet.startswith("'"):
                sheet = sheet[1:-1].replace("''", "'")
        if m.group("err"):
            return REF_ERR
        if m.group("a"):
            c1, r1 = split_ref(m.group("a").replace("$", ""))
            c2, r2 = split_ref((m.group("b") or m.group("a")).replace("$", ""))
        elif m.group("ca"):
            c1 = column_index_from_string(m.group("ca").replace("$", ""))
            c2 = column_index_from_string(m.group("cb").replace("$", ""))
            r1, r2 = 1, self.MAX_ROW
        else:
            c1, c2 = 1, 16384
            r1, r2 = int(m.group("ra").replace("$", "")), int(m.group("rb").replace("$", ""))
        return Area(sheet, min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2))

    # ---- evaluation --------------------------------------------------
    def evaluate(self, formula: str, sheet: str):
        return self.ev(self.parse(formula), sheet)

    def ev(self, node, sheet):
        kind = node[0]
        if kind in ("num", "str", "bool", "err"):
            return node[1]
        if kind == "blank":
            return None
        if kind == "ref":
            return self.area(node[1], sheet)
        if kind == "un":
            v = self.number(self.scalar(self.ev(node[2], sheet)))
            if isinstance(v, XLError):
                return v
            return -v if node[1] == "-" else v
        if kind == "bin":
            op = node[1]
            a = self.scalar(self.ev(node[2], sheet))
            b = self.scalar(self.ev(node[3], sheet))
            if isinstance(a, XLError):
                return a
            if isinstance(b, XLError):
                return b
            if op == "&":
                return self.text(a) + self.text(b)
            if op in ("=", "<>", "<", ">", "<=", ">="):
                return self.compare(op, a, b)
            x, y = self.number(a), self.number(b)
            if isinstance(x, XLError):
                return x
            if isinstance(y, XLError):
                return y
            if op == "+":
                return x + y
            if op == "-":
                return x - y
            if op == "*":
                return x * y
            if op == "/":
                return DIV0 if y == 0 else x / y
            if op == "^":
                return x ** y
        if kind == "func":
            fn = getattr(self, "fn_" + node[1].replace(".", "_"), None)
            if fn is None:
                raise ReportError(f"Unsupported function in formula: {node[1]}")
            return fn(node[2], sheet)
        raise ReportError("Unsupported formula")

    @staticmethod
    def text(v) -> str:
        if v is None:
            return ""
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, float):
            if v.is_integer():
                return str(int(v))
            return f"{v:.15g}"
        return str(v)

    @staticmethod
    def number(v):
        if v is None:
            return 0.0
        if isinstance(v, XLError):
            return v
        if isinstance(v, bool):
            return 1.0 if v else 0.0
        if isinstance(v, (int, float)):
            return float(v)
        try:
            return float(str(v).strip())
        except ValueError:
            return VALUE_ERR

    @staticmethod
    def compare(op, a, b):
        def rank(v):
            if v is None:
                return None
            if isinstance(v, bool):
                return (2, v)
            if isinstance(v, (int, float)):
                return (0, float(v))
            return (1, str(v).casefold())
        ra, rb = rank(a), rank(b)
        if ra is None and rb is None:
            ra = rb = (0, 0.0)
        elif ra is None:
            ra = {0: (0, 0.0), 1: (1, ""), 2: (2, False)}[rb[0]]
        elif rb is None:
            rb = {0: (0, 0.0), 1: (1, ""), 2: (2, False)}[ra[0]]
        return {"=": ra == rb, "<>": ra != rb, "<": ra < rb, ">": ra > rb,
                "<=": ra <= rb, ">=": ra >= rb}[op]

    def values(self, args, sheet):
        """Flatten arguments into (value, from_range) pairs."""
        for a in args:
            v = self.ev(a, sheet)
            if isinstance(v, Area):
                for _, _, cv in self.cells_in(v):
                    yield cv, True
            else:
                yield v, False

    def fn_SUM(self, args, sheet):
        total = 0.0
        for v, in_range in self.values(args, sheet):
            if isinstance(v, XLError):
                return v
            if in_range:
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    total += v
            else:
                n = self.number(v)
                if isinstance(n, XLError):
                    return n
                total += n
        return total

    def fn_COUNTA(self, args, sheet):
        return float(sum(1 for v, _ in self.values(args, sheet) if v is not None))

    def criteria_matcher(self, crit):
        if isinstance(crit, Area):
            crit = self.scalar(crit)
        if crit is None:
            crit = ""
        if isinstance(crit, (int, float)) and not isinstance(crit, bool):
            return lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) == float(crit)
        if isinstance(crit, bool):
            return lambda v: v is crit
        s = str(crit)
        m = re.match(r"^(<>|>=|<=|=|<|>)(.*)$", s, re.S)
        op, operand = (m.group(1), m.group(2)) if m else ("=", s)
        try:
            num = float(operand)
        except ValueError:
            num = None
        if op in ("=", "<>") and num is None:
            if operand == "" and op == "=" and not m:
                matches = lambda v: v is None or v == ""
            elif re.search(r"[*?]", operand):
                pattern = "".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch)
                                  for ch in re.sub(r"~([*?~])", r"\1", operand))
                rx = re.compile(f"^{pattern}$", re.I | re.S)
                matches = lambda v: isinstance(v, str) and not isinstance(v, XLError) and bool(rx.match(v))
            else:
                low = operand.casefold()
                matches = lambda v: isinstance(v, str) and not isinstance(v, XLError) and v.casefold() == low
            return matches if op == "=" else (lambda v: not matches(v))
        if num is not None:
            def numeric(v):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return self.compare(op, float(v), num)
                if op == "<>":
                    return True
                if op == "=" and isinstance(v, str) and not isinstance(v, XLError):
                    try:
                        return float(v) == num
                    except ValueError:
                        return False
                return False
            return numeric
        return lambda v: isinstance(v, str) and not isinstance(v, XLError) and self.compare(op, v, operand)

    def fn_COUNTIF(self, args, sheet):
        return self.fn_COUNTIFS(args, sheet)

    def fn_COUNTIFS(self, args, sheet):
        pairs = []
        for i in range(0, len(args), 2):
            area = self.ev(args[i], sheet)
            if not isinstance(area, Area):
                return VALUE_ERR
            pairs.append((area, self.criteria_matcher(self.scalar(self.ev(args[i + 1], sheet)))))
        first, match = pairs[0]
        count = 0
        for r, c, v in self.cells_in(first):
            if not match(v):
                continue
            ok = True
            for area, m2 in pairs[1:]:
                rr, cc = area.r1 + (r - first.r1), area.c1 + (c - first.c1)
                if not m2(self.get(area.sheet, cc, rr)):
                    ok = False
                    break
            if ok:
                count += 1
        if match(None):
            raise ReportError("COUNTIF on blank cells isn't supported")
        return float(count)

    def fn_VLOOKUP(self, args, sheet):
        key = self.scalar(self.ev(args[0], sheet))
        table = self.ev(args[1], sheet)
        idx = self.number(self.scalar(self.ev(args[2], sheet)))
        exact = len(args) > 3 and args[3][0] != "blank" and not self.truthy(self.scalar(self.ev(args[3], sheet)))
        if isinstance(key, XLError):
            return key
        if isinstance(table, XLError):
            return table
        if not isinstance(table, Area) or isinstance(idx, XLError):
            return VALUE_ERR
        if not exact:
            raise ReportError("Approximate VLOOKUP isn't supported")
        col = table.c1 + int(idx) - 1
        if col > table.c2 or idx < 1:
            return REF_ERR
        for r, c, v in self.cells_in(Area(table.sheet, table.c1, table.r1, table.c1, table.r2)):
            if v is None or isinstance(v, XLError):
                continue
            if isinstance(key, (int, float)) and not isinstance(key, bool):
                hit = isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) == float(key)
            elif isinstance(key, str):
                hit = isinstance(v, str) and v.casefold() == key.casefold()
            else:
                hit = v == key
            if hit:
                result = self.get(table.sheet, col, r)
                return 0.0 if result is None else result
        return NA

    def truthy(self, v):
        if isinstance(v, str) and not isinstance(v, XLError):
            if v.upper() in ("TRUE", "FALSE"):
                return v.upper() == "TRUE"
            return VALUE_ERR
        n = self.number(v)
        return n if isinstance(n, XLError) else n != 0

    def fn_IF(self, args, sheet):
        cond = self.truthy(self.scalar(self.ev(args[0], sheet)))
        if isinstance(cond, XLError):
            return cond
        if cond:
            return self.scalar(self.ev(args[1], sheet)) if len(args) > 1 else True
        return self.scalar(self.ev(args[2], sheet)) if len(args) > 2 else False

    def fn_AND(self, args, sheet):
        seen = False
        for v, in_range in self.values(args, sheet):
            if isinstance(v, XLError):
                return v
            if in_range and (v is None or (isinstance(v, str))):
                continue
            t = self.truthy(v)
            if isinstance(t, XLError):
                return t
            seen = True
            if not t:
                return False
        return True if seen else VALUE_ERR

    def fn_TODAY(self, args, sheet):
        return float(self.today)

    def fn_EDATE(self, args, sheet):
        start = self.number(self.scalar(self.ev(args[0], sheet)))
        months = self.number(self.scalar(self.ev(args[1], sheet)))
        if isinstance(start, XLError):
            return start
        if isinstance(months, XLError):
            return months
        d = serial_date(start)
        m = d.month - 1 + int(months)
        y, m = d.year + m // 12, m % 12 + 1
        last = (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)).day
        return float(date_serial(dt.date(y, m, min(d.day, last))))

    def fn_TEXT(self, args, sheet):
        value = self.scalar(self.ev(args[0], sheet))
        fmt = self.text(self.scalar(self.ev(args[1], sheet)))
        if isinstance(value, XLError):
            return value
        n = self.number(value)
        if isinstance(n, XLError):
            return self.text(value)
        d = serial_date(n)
        out = re.sub(r"(?i)mmmm|mmm|mm|yyyy|yy|dd",
                     lambda m: {"mmmm": d.strftime("%B"), "mmm": d.strftime("%b"), "mm": f"{d.month:02d}",
                                "yyyy": f"{d.year:04d}", "yy": f"{d.year % 100:02d}",
                                "dd": f"{d.day:02d}"}[m.group(0).lower()], fmt)
        return out

    # ---- write-back --------------------------------------------------
    def write_back(self):
        """Store recalculated values as the cells' cached values."""
        for name, rows in self.sheets.items():
            for r, cells in rows.items():
                for col, cell in cells.items():
                    if cell.recalc and cell.formula and cell.element is not None:
                        set_cached(cell.element, self.get(name, col, r))


def set_cached(c: etree._Element, value):
    for v in c.findall(q("v")):
        c.remove(v)
    if "t" in c.attrib:
        del c.attrib["t"]
    v = etree.SubElement(c, q("v"))
    if isinstance(value, XLError):
        c.set("t", "e")
        v.text = str(value)
    elif isinstance(value, bool):
        c.set("t", "b")
        v.text = "1" if value else "0"
    elif isinstance(value, (int, float)):
        v.text = number_text(value)
    else:
        c.set("t", "str")
        v.text = "" if value is None else str(value)


# ============================================================
# PLANNING
# ============================================================

@dataclass
class Plan:
    report_date: dt.date
    export_format: str
    rows: list[dict]                       # new audits: column index -> value
    new: pd.DataFrame
    already_reported: pd.DataFrame
    not_approved: pd.DataFrame
    duplicates: int
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Shops used by new audits that aren't on the Regions tab: shop -> (audit, site name).
    missing_shops: dict = field(default_factory=dict)
    # True when missing shops mean the Store DB has to be uploaded.
    needs_store_db: bool = False
    # Shops to add to the Regions tab from the Store DB, sorted by shop number.
    region_additions: list = field(default_factory=list)
    # Existing shops whose area/region differs from the Store DB:
    # (shop, old area, old region, new area, new region), using the row VLOOKUP finds.
    region_updates: list = field(default_factory=list)
    # Store DB area/region for every shop, applied to all Regions rows when uploaded.
    store_regions: dict = field(default_factory=dict)


def map_answer(value: str, lookup: dict, label: str, audit: str, problems: list) -> str:
    raw = value.strip()
    if not raw:
        return ""
    key = raw.casefold()
    if key in lookup:
        return lookup[key]
    for mapped in lookup.values():
        if mapped.casefold() == key:
            return mapped
    problems.append(f"{audit}: unexpected answer '{raw}' for {label}")
    return raw


def yes_no(value: str) -> str:
    v = value.strip()
    return {"yes": "Yes", "no": "No"}.get(v.casefold(), v)


def build_row(rec: pd.Series, qmap: dict, problems: list) -> dict[int, object]:
    audit = rec["internal_id"]
    out = {}
    for col, heading, source, kind in REPORT_COLUMNS:
        raw = rec[qmap[source]] if isinstance(source, tuple) else rec[source]
        if kind == "text":
            value = raw
        elif kind == "date":
            d = parse_date(raw)
            value = date_serial(d) if d else ""
        elif kind == "time":
            t = parse_time(raw)
            value = time_serial(t) if t else ""
        elif kind == "shop":
            value = shop_number(raw)
            if value == "":
                problems.append(f"{audit}: no shop number (site_code) in the export")
        elif kind == "challenge":
            value = map_answer(raw, CHALLENGE_LOOKUP, "where challenged", audit, problems)
        elif kind == "betting":
            value = map_answer(raw, ID_BETTING_LOOKUP, "ID'd on betting", audit, problems)
        else:
            value = yes_no(raw)
        out[column_index_from_string(col)] = value
    return out


def shop_number(value):
    """Shop numbers are whole numbers on the Regions tab; keep anything else as text."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) if float(value).is_integer() else value
    text = str(value or "").strip()
    if re.fullmatch(r"\d+(?:\.0+)?", text):
        return int(float(text))
    return text


def reported_codes(pkg: Package) -> set[str]:
    codes = set()
    col = column_index_from_string(VISIT_CODE_COL)
    for row in sheet_rows(pkg.sheet(YTD_SHEET)):
        if int(row.get("r")) < DATA_FIRST_ROW:
            continue
        for c in row:
            if split_ref(c.get("r"))[0] == col:
                v = c.find(q("v"))
                if v is not None and v.text:
                    codes.add(pkg.strings[int(v.text)] if c.get("t") == "s" else v.text)
    return codes


def region_shops(pkg: Package) -> set:
    shops = set()
    for row in sheet_rows(pkg.sheet(REGIONS_SHEET)):
        if int(row.get("r")) < 2:
            continue
        for c in row:
            if split_ref(c.get("r"))[0] == 1:
                v = c.find(q("v"))
                if v is not None and v.text:
                    shops.add(shop_number(pkg.strings[int(v.text)] if c.get("t") == "s" else float(v.text)))
    return shops


def region_lookup(pkg: Package) -> dict:
    """Shop -> (area, region) from the first Regions row for it, as VLOOKUP sees it."""
    found = {}
    for row in sheet_rows(pkg.sheet(REGIONS_SHEET)):
        if int(row.get("r")) < 2:
            continue
        vals = {}
        for c in row:
            col = split_ref(c.get("r"))[0]
            if col in (1, 2, 3):
                v = c.find(q("v"))
                if v is not None and v.text is not None:
                    vals[col] = pkg.strings[int(v.text)] if c.get("t") == "s" else float(v.text)
        if 1 in vals:
            found.setdefault(shop_number(vals[1]), (str(vals.get(2, "")), str(vals.get(3, ""))))
    return found


# ---- Store DB ---------------------------------------------------------

STORE_DB_COLUMNS = {
    "shop": ("site code", "shop", "shop no", "shop number"),
    "area": ("area code",),
    "region": ("region",),
    "address": ("address",),
    "postcode": ("postcode", "post code"),
}


@dataclass
class StoreRecord:
    shop: object
    area: str
    region: str
    address: str
    postcode: str


def read_store_db(data: bytes) -> dict:
    """Shops from the Store DB (Master List sheet): shop number -> StoreRecord."""
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise ReportError("The Store DB couldn't be opened as an .xlsx file.") from exc
    names = sorted(wb.sheetnames, key=lambda n: norm_text(n) != "master list")
    for name in names:
        rows = wb[name].iter_rows(values_only=True)
        header = next(rows, None) or ()
        heads = [norm_text(h) if h is not None else "" for h in header]
        cols = {}
        for key, options in STORE_DB_COLUMNS.items():
            cols[key] = next((i for i, h in enumerate(heads) if h in options), None)
        if cols["shop"] is None or cols["area"] is None or cols["region"] is None:
            continue
        store, problems = {}, []
        get = lambda row, key: row[cols[key]] if cols[key] is not None and cols[key] < len(row) else None
        for row in rows:
            shop = shop_number(get(row, "shop"))
            if shop == "":
                continue
            area = str(get(row, "area") or "").strip()
            region = str(get(row, "region") or "").strip()
            if not area or not region:
                problems.append(shop)
                continue
            store.setdefault(shop, StoreRecord(shop, area, region,
                                               str(get(row, "address") or "").strip(),
                                               str(get(row, "postcode") or "").strip()))
        wb.close()
        if not store:
            raise ReportError(f"The Store DB's '{name}' sheet has no shops in it.")
        store["_incomplete"] = problems
        return store
    wb.close()
    raise ReportError("The Store DB needs a sheet (normally 'Master List') with "
                      "'Site Code', 'Area Code' and 'Region' columns.")


def prepare_plan(export_bytes: bytes, live_bytes: bytes, store_db_bytes: bytes | None = None,
                 report_date: dt.date | None = None) -> Plan:
    report_date = report_date or today_uk()
    df, qmap, fmt = read_export(export_bytes)
    pkg = Package(live_bytes)
    for name in (WEEKLY_SHEET, YTD_SHEET, SUMMARY_SHEET, REGIONS_SHEET):
        pkg.sheet(name)

    before = len(df)
    df = df[df["internal_id"] != ""].drop_duplicates("internal_id", keep="first").copy()
    duplicates = before - len(df)
    reported = reported_codes(pkg)
    approved = df["status"].str.casefold().eq("approved") & df["approval_date"].map(parse_date).notna()

    already = df[df["internal_id"].isin(reported)]
    rest = df[~df["internal_id"].isin(reported)]
    not_approved = rest[~approved.loc[rest.index]]
    new = rest[approved.loc[rest.index]].copy()
    new = new.iloc[sorted(range(len(new)), key=lambda i: audit_sort_key(new.iloc[i]["internal_id"]))]

    problems: list[str] = []
    rows = [build_row(rec, qmap, problems) for _, rec in new.iterrows()]
    errors = list(problems)
    warnings = []

    shops = region_shops(pkg)
    shop_col = column_index_from_string(SHOP_COL)
    missing = {}
    for rec, row in zip(new.itertuples(), rows):
        shop = row[shop_col]
        if shop != "" and shop not in shops:
            missing.setdefault(shop, (rec.internal_id, rec.site_name))

    additions, updates, store_regions = [], [], {}
    needs_store_db = bool(missing) and store_db_bytes is None
    if missing and store_db_bytes is not None:
        store = read_store_db(store_db_bytes)
        store.pop("_incomplete")
        store_regions = {s: (r.area, r.region) for s, r in store.items()}
        current = region_lookup(pkg)
        updates = sorted(((s, *current[s], *store_regions[s]) for s in store_regions
                          if s in current and current[s] != store_regions[s]),
                         key=lambda u: (isinstance(u[0], str), str(u[0]).zfill(10)))
        # Add every Store DB shop that's missing from Regions, not just this week's,
        # so the Store DB isn't needed again until the shop list changes.
        additions = sorted((r for s, r in store.items() if s not in shops),
                           key=lambda r: (isinstance(r.shop, str), r.shop if isinstance(r.shop, int) else 0, str(r.shop)))
        for shop, (audit, site) in missing.items():
            if shop not in store:
                errors.append(f"{audit} ({site}): shop number {shop} isn't on the Regions tab "
                              "or in the Store DB")
    if new.empty:
        errors.append("There are no new approved audits to add.")

    clients = sorted(set(new["client_name"]) - {"Betfred AV"})
    if clients:
        warnings.append("Audits for other clients are included: " + ", ".join(clients))
    return Plan(report_date, fmt, rows, new, already, not_approved, duplicates, errors, warnings,
                missing, needs_store_db, additions, updates, store_regions)


def today_uk() -> dt.date:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("Europe/London")).date()
    except Exception:
        return dt.date.today()


# ============================================================
# REPORT GENERATION
# ============================================================

def rebuild_weekly(pkg: Package, rows: list[dict]):
    sheet = pkg.sheet(WEEKLY_SHEET)
    data = sheet_rows(sheet)
    template = row_template(sheet, DATA_FIRST_ROW) if last_data_row(sheet) else None
    if template is None:
        ytd = pkg.sheet(YTD_SHEET)
        template = row_template(ytd, last_data_row(ytd))
        # YTD-only helper columns (month, duplicate count) don't belong on the weekly tab.
        template.cells = [c for c in template.cells if c[0] in DATA_COLUMNS or c[0] > LAST_DATA_COL]
    for row in list(data):
        if int(row.get("r")) >= DATA_FIRST_ROW:
            data.remove(row)
    for i, values in enumerate(rows):
        data.append(make_row(template, DATA_FIRST_ROW + i, values, pkg))
    update_dimension(sheet)


def append_ytd(pkg: Package, rows: list[dict]) -> tuple[int, int]:
    sheet = pkg.sheet(YTD_SHEET)
    data = sheet_rows(sheet)
    last = last_data_row(sheet)
    if not last:
        raise ReportError("YTD - FOT has no existing audit rows to copy the layout from.")
    template = row_template(sheet, last)
    max_row = max(int(r.get("r")) for r in data)
    for row in list(data):
        r = int(row.get("r"))
        if r > last and not any(c.find(q("v")) is not None or c.find(q("f")) is not None for c in row):
            data.remove(row)  # styled but empty rows below the data
        elif r > last:
            raise ReportError(f"YTD - FOT has content below the last audit (row {r}); please tidy it up first.")
    first = last + 1
    for i, values in enumerate(rows):
        data.append(make_row(template, first + i, values, pkg))
    update_dimension(sheet)
    return first, first + len(rows) - 1


def rebuild_summary_list(pkg: Package, count: int):
    sheet = pkg.sheet(SUMMARY_SHEET)
    data = sheet_rows(sheet)
    template = row_template(sheet, SUMMARY_LIST_FIRST_ROW)
    if template is None or not any(f for _, _, f in template.cells):
        raise ReportError("Weekly Summary has no visit list at row 20 to copy.")
    for row in list(data):
        if int(row.get("r")) >= SUMMARY_LIST_FIRST_ROW:
            data.remove(row)
    for i in range(count):
        data.append(make_row(template, SUMMARY_LIST_FIRST_ROW + i, {}, pkg))
    update_dimension(sheet)


REGION_AREA_COLS = (2, 8, 10)    # Area, StoreCode, Region/District no (all hold the area code)
REGION_REGION_COLS = (3, 9)      # Region and its copy


def set_string_cell(row: etree._Element, col: int, text: str, pkg: Package):
    ref = f"{get_column_letter(col)}{row.get('r')}"
    cell, before = None, None
    for c in row:
        ccol = split_ref(c.get("r"))[0]
        if ccol == col:
            cell = c
            break
        if ccol > col and before is None:
            before = c
    if cell is None:
        cell = etree.Element(q("c"))
        cell.set("r", ref)
        if before is not None:
            before.addprevious(cell)
        else:
            row.append(cell)
    for child in list(cell):
        cell.remove(child)
    cell.set("t", "s")
    etree.SubElement(cell, q("v")).text = str(pkg.string_id(text))


def update_regions(pkg: Package, store_regions: dict) -> int:
    """Set every Regions row's area and region to the Store DB's, for shops in the Store DB.

    Shops that aren't in the Store DB are left as they are, so older YTD audits still find them.
    Returns the number of rows changed.
    """
    changed = 0
    for row in sheet_rows(pkg.sheet(REGIONS_SHEET)):
        if int(row.get("r")) < 2:
            continue
        cells = {split_ref(c.get("r"))[0]: c for c in row}
        shop_cell = cells.get(1)
        v = shop_cell.find(q("v")) if shop_cell is not None else None
        if v is None or v.text is None:
            continue
        shop = shop_number(pkg.strings[int(v.text)] if shop_cell.get("t") == "s" else float(v.text))
        if shop not in store_regions:
            continue
        area, region = store_regions[shop]
        row_changed = False
        for cols, want in ((REGION_AREA_COLS, area), (REGION_REGION_COLS, region)):
            for col in cols:
                c = cells.get(col)
                cv = c.find(q("v")) if c is not None else None
                have = (pkg.strings[int(cv.text)] if c.get("t") == "s" else cv.text) if cv is not None else None
                if have != want:
                    set_string_cell(row, col, want, pkg)
                    row_changed = True
        changed += row_changed
    return changed


def add_regions(pkg: Package, additions: list) -> list[int]:
    """Add Store DB shops to the bottom of the Regions tab, in its existing layout."""
    if not additions:
        return []
    sheet = pkg.sheet(REGIONS_SHEET)
    data = sheet_rows(sheet)
    last_shop = 0
    for row in data:
        r = int(row.get("r"))
        if r >= 2 and any(split_ref(c.get("r"))[0] == 1 and c.find(q("v")) is not None for c in row):
            last_shop = max(last_shop, r)
    if not last_shop:
        raise ReportError("The Regions tab has no shops to copy the layout from.")
    template = row_template(sheet, last_shop)
    for row in list(data):
        r = int(row.get("r"))
        if r > last_shop and not any(c.find(q("v")) is not None or c.find(q("f")) is not None for c in row):
            data.remove(row)  # styled but empty rows below the list
    start = max([int(r.get("r")) for r in data] + [last_shop]) + 1
    added = []
    for i, rec in enumerate(additions):
        values = {1: rec.shop, 2: rec.area, 3: rec.region, 4: rec.shop, 6: rec.address,
                  7: rec.postcode, 8: rec.area, 9: rec.region, 10: rec.area}
        data.append(make_row(template, start + i, values, pkg))
        added.append(start + i)
    update_dimension(sheet)
    return added


def drop_calc_chain(pkg: Package):
    rels = pkg.tree("xl/_rels/workbook.xml.rels")
    for r in list(rels):
        if r.get("Type").endswith("/calcChain"):
            pkg.remove_part(pkg.resolve("xl/workbook.xml", r.get("Target")))
            rels.remove(r)


def set_full_calc(pkg: Package, on: bool):
    calc = pkg.workbook.find(q("calcPr"))
    if calc is None:
        calc = etree.SubElement(pkg.workbook, q("calcPr"))
    if on:
        calc.set("fullCalcOnLoad", "1")
    elif "fullCalcOnLoad" in calc.attrib:
        del calc.attrib["fullCalcOnLoad"]


def chart_parts(pkg: Package) -> list[str]:
    return [n for n in pkg.order if re.match(r"xl/charts/chart\d+\.xml$", n)]


def refresh_chart_caches(pkg: Package, model: Model):
    for part in chart_parts(pkg):
        chart = pkg.tree(part)
        for ref in list(chart.iter(q("numRef", NS_C))) + list(chart.iter(q("strRef", NS_C))):
            f = ref.find(q("f", NS_C))
            cache = ref.find(q("numCache", NS_C))
            if cache is None:
                cache = ref.find(q("strCache", NS_C))
            if f is None or cache is None:
                continue
            text = f.text.strip()
            if text.startswith("(") and text.endswith(")"):
                text = text[1:-1]
            values = []
            for piece in re.findall(r"(?:'(?:[^']|'')+'|[^,']+)![^,]+", text):
                area = model.area(piece.strip(), "")
                if not isinstance(area, Area):
                    values = None
                    break
                for r in range(area.r1, area.r2 + 1):
                    for c in range(area.c1, area.c2 + 1):
                        values.append(model.get(area.sheet, c, r))
            if values is None:
                continue
            numeric = cache.tag == q("numCache", NS_C)
            for pt in cache.findall(q("pt", NS_C)):
                cache.remove(pt)
            count = cache.find(q("ptCount", NS_C))
            if count is None:
                count = etree.SubElement(cache, q("ptCount", NS_C))
            count.set("val", str(len(values)))
            insert_at = list(cache).index(count) + 1
            for i, v in enumerate(values):
                if v is None or isinstance(v, XLError):
                    continue
                if numeric:
                    n = Model.number(v)
                    if isinstance(n, XLError):
                        continue
                    text_v = number_text(n)
                else:
                    text_v = Model.text(v)
                pt = etree.Element(q("pt", NS_C))
                pt.set("idx", str(i))
                etree.SubElement(pt, q("v", NS_C)).text = text_v
                cache.insert(insert_at, pt)
                insert_at += 1


@dataclass
class Result:
    live_bytes: bytes
    client_bytes: bytes
    live_name: str
    client_name: str
    added: int
    ytd_rows: tuple[int, int]
    summary: pd.DataFrame
    mismatches: list[str]
    regions_added: list = field(default_factory=list)
    regions_updated: list = field(default_factory=list)


def report_names(report_date: dt.date) -> tuple[str, str]:
    stamp = report_date.strftime("%d.%m.%y")
    return f"Betfred Weekly Report {stamp} LIVE.xlsx", f"Betfred Weekly Report {stamp}.xlsx"


def generate_reports(export_bytes: bytes, live_bytes: bytes, store_db_bytes: bytes | None = None,
                     report_date: dt.date | None = None) -> Result:
    """Build the LIVE and client reports. The report date is the day it's run."""
    report_date = report_date or today_uk()
    plan = prepare_plan(export_bytes, live_bytes, store_db_bytes, report_date)
    if plan.needs_store_db:
        raise ReportError("Some shops aren't on the Regions tab, so the Store DB is needed: "
                          + ", ".join(str(s) for s in plan.missing_shops))
    if plan.errors:
        raise ReportError("Please fix these first:\n- " + "\n- ".join(plan.errors))

    pkg = Package(live_bytes)
    if plan.store_regions:
        update_regions(pkg, plan.store_regions)
    add_regions(pkg, plan.region_additions)
    rebuild_weekly(pkg, plan.rows)
    first, last = append_ytd(pkg, plan.rows)
    rebuild_summary_list(pkg, len(plan.rows))
    drop_calc_chain(pkg)

    model = Model(pkg, report_date)
    for name in RECALC_SHEETS:
        if name in model.sheets:
            model.mark_recalc(name)
    model.mark_recalc(YTD_SHEET, 1, DATA_FIRST_ROW - 1)
    model.mark_recalc(YTD_SHEET, first, last)
    # Older YTD rows for shops whose area/region changed need their lookups redone.
    moved = {u[0] for u in plan.region_updates}
    if moved:
        shop_col = column_index_from_string(SHOP_COL)
        for r, cells in model.sheets[YTD_SHEET].items():
            if r >= DATA_FIRST_ROW and shop_col in cells and shop_number(cells[shop_col].value) in moved:
                model.mark_recalc(YTD_SHEET, r, r)

    # Every new audit must resolve to a result through the Input tab lookups.
    col = lambda letter: column_index_from_string(letter)
    mismatches, bad = [], []
    for i, values in enumerate(plan.rows):
        r = DATA_FIRST_ROW + i
        audit = values[col("C")]
        result = model.get(WEEKLY_SHEET, col("IS"), r)
        region = model.get(WEEKLY_SHEET, col("IK"), r)
        if isinstance(result, XLError) or isinstance(region, XLError):
            bad.append(f"{audit}: answers '{values[col('X')]}' / '{values[col('AA')]}' or shop "
                       f"{values[col('T')]} don't match the Input/Regions lookups")
        elif str(values[col("R")]).casefold() != str(result).casefold():
            mismatches.append(f"{audit}: export says '{values[col('R')]}', report works out '{result}'")
    if bad:
        raise ReportError("Please fix these first:\n- " + "\n- ".join(bad))

    model.write_back()
    refresh_chart_caches(pkg, model)
    set_full_calc(pkg, True)
    live_out = pkg.to_bytes()

    summary = summary_table(model)
    client_out = build_client(live_out)
    live_name, client_name = report_names(report_date)
    return Result(live_out, client_out, live_name, client_name, len(plan.rows), (first, last), summary,
                  mismatches, plan.region_additions, plan.region_updates)


def summary_table(model: Model) -> pd.DataFrame:
    rows = []
    for r in range(6, 14):
        label = model.get(SUMMARY_SHEET, 1, r)
        period = model.get(SUMMARY_SHEET, 3, r)
        ytd = model.get(SUMMARY_SHEET, 5, r)
        rows.append({"Result": label, "This period": period, "YTD": ytd})
    df = pd.DataFrame(rows)
    return df


# ============================================================
# CLIENT REPORT
# ============================================================

def rewrite_removed_refs(formula: str, removed: set[str]) -> str:
    def repl(m):
        name = m.group(1)
        name = name[1:-1].replace("''", "'") if name.startswith("'") else name
        return "#REF!" if name in removed else m.group(0)
    # The lookbehind skips references to other workbooks such as [1]Input!A1.
    return re.sub(r"(?<![\]\w.'])((?:'(?:[^']|'')+')|[A-Za-z_][A-Za-z0-9_.]*)!"
                  r"(?:\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?|\$?[A-Z]{1,3}:\$?[A-Z]{1,3}|#REF!)",
                  repl, formula)


def build_client(live_bytes: bytes) -> bytes:
    pkg = Package(live_bytes)
    removed = set(CLIENT_REMOVED_SHEETS)
    wb = pkg.workbook
    sheets_el = wb.find(q("sheets"))
    old_names = [s.get("name") for s in sheets_el]
    kept = [n for n in old_names if n not in removed]
    index_map = {old_names.index(n): i for i, n in enumerate(kept)}

    # Values only on the summary sheets.
    for name in CLIENT_SHEETS:
        sheet = pkg.sheet(name)
        for c in sheet.iter(q("c")):
            f = c.find(q("f"))
            if f is None:
                continue
            c.remove(f)
            t = c.get("t")
            v = c.find(q("v"))
            if t == "str":
                text = v.text if v is not None and v.text else ""
                if text:
                    c.set("t", "s")
                    v.text = str(pkg.string_id(text))
                else:
                    del c.attrib["t"]
                    if v is not None:
                        c.remove(v)
            elif v is None:
                c.attrib.pop("t", None)
    # Other kept sheets: references to removed sheets become #REF!, as Excel does.
    for name in kept:
        if name in CLIENT_SHEETS:
            continue
        sheet = pkg.sheet(name)
        for c in sheet.iter(q("c")):
            f = c.find(q("f"))
            if f is not None and f.text:
                new = rewrite_removed_refs(f.text, removed)
                if new != f.text:
                    f.text = new
                    set_cached(c, REF_ERR)

    # Drop the sheets and everything only they use.
    rels = pkg.tree("xl/_rels/workbook.xml.rels")
    for s in list(sheets_el):
        if s.get("name") not in removed:
            continue
        rid = s.get(q("id", NS_R))
        part = pkg.sheet_parts[s.get("name")]
        rel_part = part.replace("worksheets/", "worksheets/_rels/") + ".rels"
        if rel_part in pkg.parts:
            for r in pkg.tree(rel_part):
                if r.get("TargetMode") == "External":
                    continue
                target = pkg.resolve(part, r.get("Target"))
                still_used = any(
                    n.endswith(".rels") and n != rel_part and target.split("/")[-1].encode() in pkg.parts[n]
                    for n in pkg.parts)
                if not still_used and target in pkg.parts:
                    pkg.remove_part(target)
            pkg.remove_part(rel_part)
        pkg.remove_part(part)
        for r in list(rels):
            if r.get("Id") == rid:
                rels.remove(r)
        sheets_el.remove(s)

    names = wb.find(q("definedNames"))
    if names is not None:
        for d in list(names):
            local = d.get("localSheetId")
            if local is not None:
                if int(local) not in index_map:
                    names.remove(d)
                    continue
                d.set("localSheetId", str(index_map[int(local)]))
            if d.text and rewrite_removed_refs(d.text, removed) != d.text:
                names.remove(d)
        if len(names) == 0:
            wb.remove(names)

    view = wb.find(q("bookViews"))
    first_visible = kept.index("Weekly Summary") if "Weekly Summary" in kept else 0
    if view is not None:
        for v in view:
            v.set("activeTab", str(first_visible))
            v.set("firstSheet", str(first_visible))
    for i, name in enumerate(kept):
        for sv in pkg.sheet(name).iter(q("sheetView")):
            if i == first_visible:
                sv.set("tabSelected", "1")
            elif "tabSelected" in sv.attrib:
                del sv.attrib["tabSelected"]
    set_full_calc(pkg, False)
    update_app_titles(pkg, kept)
    return pkg.to_bytes()


def update_app_titles(pkg: Package, names: list[str]):
    if "docProps/app.xml" not in pkg.parts:
        return
    app = pkg.tree("docProps/app.xml")
    titles = app.find(q("TitlesOfParts", NS_EP))
    pairs = app.find(q("HeadingPairs", NS_EP))
    if titles is None or pairs is None:
        return
    vec = titles.find(q("vector", NS_VT))
    for child in list(vec):
        vec.remove(child)
    for n in names:
        etree.SubElement(vec, q("lpstr", NS_VT)).text = n
    vec.set("size", str(len(names)))
    variants = pairs.find(q("vector", NS_VT)).findall(q("variant", NS_VT))
    for i in range(0, len(variants) - 1, 2):
        label = variants[i].find(q("lpstr", NS_VT))
        if label is not None and label.text == "Worksheets":
            variants[i + 1].find(q("i4", NS_VT)).text = str(len(names))


# ============================================================
# STREAMLIT APP
# ============================================================

def main():
    import streamlit as st

    st.set_page_config(page_title="Betfred Weekly Report Generator", layout="wide")
    st.title("Betfred Weekly Report Generator")
    st.caption(f"Version {APP_VERSION}")
    st.write(
        """
        1. Export the last 2 weeks of Betfred AV audits (old or new export format).
        2. Upload the export and last week's **LIVE** report.
        3. If any shops are missing from the Regions tab, you'll be asked for the Store DB.
        4. Check the summary below, generate, and download the LIVE and client reports.
        """
    )

    c1, c2 = st.columns(2)
    export_file = c1.file_uploader("Audit export (audit_export.csv)", type=["csv"])
    live_file = c2.file_uploader("Previous LIVE report (.xlsx)", type=["xlsx"])
    if not (export_file and live_file):
        return
    report_date = today_uk()

    try:
        plan = prepare_plan(export_file.getvalue(), live_file.getvalue(), None, report_date)
    except ReportError as exc:
        st.error(str(exc))
        return

    store_file = None
    if plan.missing_shops:
        st.info(
            "These shops aren't on the LIVE report's Regions tab yet, so the Store DB is needed "
            "to add them:\n\n"
            + "\n".join(f"- Shop {shop}: {site} ({audit})" for shop, (audit, site) in plan.missing_shops.items()))
        store_file = st.file_uploader("Store DB (e.g. Betfred MASTER - Oct26-Sep27.xlsx)", type=["xlsx", "xlsm"])
        if store_file:
            try:
                plan = prepare_plan(export_file.getvalue(), live_file.getvalue(), store_file.getvalue(), report_date)
            except ReportError as exc:
                st.error(str(exc))
                return

    st.subheader("What will be added")
    m1, m2, m3 = st.columns(3)
    m1.metric("New audits to add", len(plan.new))
    m2.metric("Already reported (skipped)", len(plan.already_reported))
    m3.metric("Not approved (skipped)", len(plan.not_approved))
    st.caption(f"Report date {report_date:%d/%m/%Y} · export format: "
               f"{'new (Q-number headings)' if plan.export_format == 'new' else 'old (question headings)'}"
               + (f" · {plan.duplicates} duplicate rows ignored" if plan.duplicates else ""))

    for w in plan.warnings:
        st.warning(w)
    if plan.errors:
        st.error("Please fix these before generating:\n\n" + "\n".join(f"- {e}" for e in plan.errors))

    if plan.region_additions:
        with st.expander(f"Shops to add to the Regions tab from the Store DB ({len(plan.region_additions)})",
                         expanded=True):
            st.dataframe(pd.DataFrame([{"Shop": r.shop, "Area": r.area, "Region": r.region,
                                        "Address": r.address, "Post Code": r.postcode}
                                       for r in plan.region_additions]), hide_index=True, width="stretch")

    if plan.region_updates:
        with st.expander(f"Shops whose area/region will change to match the Store DB ({len(plan.region_updates)})",
                         expanded=True):
            st.caption("Their earlier YTD audits move to the new area/region too.")
            st.dataframe(pd.DataFrame([{"Shop": u[0], "Area now": u[1], "Region now": u[2],
                                        "New area": u[3], "New region": u[4]} for u in plan.region_updates]),
                         hide_index=True, width="stretch")

    if not plan.new.empty:
        preview = pd.DataFrame(
            [{h: r.get(column_index_from_string(c), "") for c, h, *_ in REPORT_COLUMNS} for r in plan.rows])
        for c in ("Submitted", "Approved", "Actual Visit Date"):
            preview[c] = preview[c].map(lambda v: serial_date(v).strftime("%d/%m/%Y") if v != "" else "")
        preview["Actual Visit Time"] = preview["Actual Visit Time"].map(
            lambda v: f"{int(round(v * 1440)) // 60:02d}:{int(round(v * 1440)) % 60:02d}" if v != "" else "")
        preview = preview.astype(str)
        with st.expander(f"New audits ({len(plan.new)})", expanded=False):
            st.dataframe(preview, hide_index=True, width="stretch")
    if not plan.not_approved.empty:
        with st.expander(f"Not approved ({len(plan.not_approved)})"):
            st.dataframe(plan.not_approved[["internal_id", "site_name", "status", "approval_date"]],
                         hide_index=True, width="stretch")

    signature = (export_file.name, export_file.size, live_file.name, live_file.size,
                 store_file.name if store_file else None, store_file.size if store_file else None, report_date)
    saved = st.session_state.get("betfred_result")
    if saved is not None and saved[0] != signature:
        st.session_state.pop("betfred_result")
        saved = None

    blocked = bool(plan.errors) or plan.needs_store_db
    if st.button("Generate reports", type="primary", disabled=blocked):
        try:
            with st.spinner("Building the LIVE and client reports…"):
                result = generate_reports(export_file.getvalue(), live_file.getvalue(),
                                          store_file.getvalue() if store_file else None, report_date)
            st.session_state["betfred_result"] = (signature, result)
            saved = (signature, result)
        except ReportError as exc:
            st.error(str(exc))
            return

    if saved is None:
        return
    result: Result = saved[1]
    message = f"Added {result.added} audits. YTD - FOT rows {result.ytd_rows[0]}–{result.ytd_rows[1]}."
    if result.regions_added:
        message += f" Added {len(result.regions_added)} shops to the Regions tab."
    if result.regions_updated:
        message += f" Updated the area/region of {len(result.regions_updated)} shops."
    st.success(message)
    for m in result.mismatches:
        st.warning("Pass-Fail2 check: " + m)
    summary = result.summary.copy()
    for col in ("This period", "YTD"):
        summary[col] = [f"{v:.1%}" if lbl == "Pass Rate" and isinstance(v, float) else
                        str(int(v)) if isinstance(v, float) else str(v)
                        for lbl, v in zip(summary["Result"], summary[col])]
    st.dataframe(summary, hide_index=True)
    try:
        buttons = st.container(horizontal=True)   # side by side, left-aligned
        d1 = d2 = buttons
    except TypeError:                              # older Streamlit without horizontal containers
        d1, d2, _ = st.columns([1, 1, 2])
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    d1.download_button(f"Download {result.live_name}", result.live_bytes, file_name=result.live_name, mime=xlsx)
    d2.download_button(f"Download {result.client_name}", result.client_bytes, file_name=result.client_name, mime=xlsx)


if __name__ == "__main__":
    main()
