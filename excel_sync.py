"""Offline XLSX round-trip codec and planner. No storage or network access.

Keep ExportBaseline on the server. The uploaded workbook supplies edits, never
original values or conflict decisions. Identity columns are bound to that
baseline; changing the order of complete rows is allowed.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from io import BytesIO
import re
from secrets import token_urlsafe
from stat import S_ISLNK
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter

from client_identity import uuid_key
from client_manager import CLIENT_FIELDS, DEFAULT_CLIENT, VALID_STATUSES


VERSION = "CRM-SYNC-1"
FIELDS = tuple(CLIENT_FIELDS)
HEADERS = ("client_uuid", "row_handle", "clear_fields", *FIELDS)
_EXPORT_WIDTHS = {
    "client_uuid": 38, "row_handle": 26, "clear_fields": 24,
    "name": 26, "email": 34, "phone": 18, "address": 36, "budget": 16,
    "areas": 26, "requirements": 44, "status": 16, "notes": 48,
    "birthday": 13, "last_contact": 17, "next_followup": 17,
}
_WRAPPED_FIELDS = {"address", "areas", "requirements", "notes"}
DATE_FIELDS = frozenset(("birthday", "last_contact", "next_followup"))
CLEARABLE = frozenset(FIELDS) - {"name", "status"}
MAX_ROWS = 500
MAX_BYTES = 2 * 1024 * 1024
MAX_EXPANDED_BYTES = 12 * 1024 * 1024
MAX_ENTRIES = 32
MAX_CELL_LENGTH = 4096
_TOKEN = re.compile(r"[A-Za-z0-9_-]{24}")
_CELL_REF = re.compile(r"([A-Z]{1,2})([1-9][0-9]{0,3})")
_INVALID_XML_CHAR = re.compile(r"[\ud800-\udfff\ufffe\uffff]")
_ALLOWED_PART = re.compile(
    r"(?:\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:app|core)\.xml|"
    r"xl/(?:workbook\.xml|styles\.xml|sharedStrings\.xml|theme/theme1\.xml|"
    r"_rels/workbook\.xml\.rels|worksheets/sheet[12]\.xml))"
)
_UNSAFE_NODES = {
    "f", "formula", "formula1", "formula2", "definedName", "externalReference", "externalLink", "hyperlink",
    "oleObject", "control", "drawing", "legacyDrawing", "mergeCell",
}
_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_PACKAGE_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_CONTENT_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_WORKBOOK_CONTENT = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
_WORKSHEET_CONTENT = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
_STRINGS_CONTENT = "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
_SYNC_MAX_ROWS = 10
_SYNC_MAX_COLUMNS = 5
_DEFAULT_CONTENT_TYPES = {
    "xml": "application/xml",
    "rels": "application/vnd.openxmlformats-package.relationships+xml",
}
# Numbers declares these extensions even when the workbook contains no such parts.
# The archive and relationship allowlists still reject all corresponding payloads.
_NUMBERS_UNUSED_CONTENT_TYPES = {
    "jpeg": "image/jpg",
    "png": "image/png",
    "bmp": "image/bmp",
    "gif": "image/gif",
    "tif": "image/tif",
    "pdf": "application/pdf",
    "mov": "application/movie",
    "vml": "application/vnd.openxmlformats-officedocument.vmlDrawing",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class WorkbookError(ValueError):
    """A fixed validation error safe to show without raw workbook contents."""


@dataclass(frozen=True, repr=False)
class SnapshotRow:
    client_id: str
    values: tuple[str, ...]


@dataclass(frozen=True, repr=False)
class ExportBaseline:
    export_id: str
    rows: tuple[tuple[str, SnapshotRow], ...]


@dataclass(frozen=True, repr=False)
class UploadRow:
    number: int
    client_id: str
    handle: str
    clear_fields: tuple[str, ...]
    values: tuple[object, ...]


@dataclass(frozen=True, repr=False)
class UploadedWorkbook:
    export_id: str
    rows: tuple[UploadRow, ...]


@dataclass(frozen=True, repr=False)
class FieldChange:
    field: str
    expected: str
    value: str


@dataclass(frozen=True, repr=False)
class Update:
    client_id: str
    fields: tuple[FieldChange, ...]


@dataclass(frozen=True, repr=False)
class Conflict:
    export_id: str
    client_id: str
    field: str
    original: str
    current: str
    proposed: str


@dataclass(frozen=True, repr=False)
class Resolution:
    conflict: Conflict
    choice: str  # keep_crm or use_excel


@dataclass(frozen=True, repr=False)
class MergePlan:
    export_id: str
    updates: tuple[Update, ...] = ()
    new_clients: tuple[tuple[str, ...], ...] = ()  # FIELDS order, no assigned UUID
    conflicts: tuple[Conflict, ...] = ()
    errors: tuple[str, ...] = ()
    preview_updates: tuple[Update, ...] = ()
    preview_new_clients: tuple[tuple[str, ...], ...] = ()

    @property
    def ready(self) -> bool:
        return not self.conflicts and not self.errors


def _snapshot_index(rows, limit=None):
    indexed = {}
    for row in rows:
        if limit is not None and len(indexed) >= limit:
            raise WorkbookError("Too many snapshot rows.")
        if (not row.client_id or uuid_key(row.client_id) != row.client_id or row.client_id in indexed
                or len(row.values) != len(FIELDS) or not all(isinstance(value, str) for value in row.values)):
            raise WorkbookError("Invalid or duplicated snapshot identity or fields.")
        indexed[row.client_id] = row
    return indexed


def export_workbook(rows) -> tuple[bytes, ExportBaseline]:
    indexed = _snapshot_index(rows, MAX_ROWS)
    baseline = ExportBaseline(token_urlsafe(18), tuple((token_urlsafe(18), row) for row in indexed.values()))
    if len({handle for handle, _ in baseline.rows}) != len(baseline.rows):
        raise WorkbookError("Could not allocate unique row handles.")
    workbook = Workbook()
    metadata = workbook.active
    metadata.title = "Sync"
    metadata.append((VERSION, baseline.export_id))
    sheet = workbook.create_sheet("Clients")
    workbook.active = sheet
    sheet.append(HEADERS)
    sheet.freeze_panes = "A2"
    for column, header in enumerate(HEADERS, 1):
        sheet.column_dimensions[get_column_letter(column)].width = _EXPORT_WIDTHS[header]
    wrapped = Alignment(wrap_text=True, vertical="top")
    try:
        for number, (handle, row) in enumerate(baseline.rows, 2):
            if any(len(value) > MAX_CELL_LENGTH or ILLEGAL_CHARACTERS_RE.search(value) for value in row.values):
                raise WorkbookError("Snapshot text exceeds workbook bounds.")
            sheet.append((row.client_id, handle, None, *row.values))
            for header, cell in zip(HEADERS, sheet[number], strict=True):
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                if header in _WRAPPED_FIELDS:
                    cell.alignment = wrapped
        output = BytesIO()
        workbook.save(output)
    except WorkbookError:
        raise
    except (ValueError, TypeError, OverflowError):
        raise WorkbookError("Snapshot contains text that cannot be exported.") from None
    finally:
        workbook.close()
    data = output.getvalue()
    _check_archive(data)
    return data, baseline


def _check_sheet(root, *, max_row, max_columns, metadata=False):
    containers = root.findall(f"{_SHEET_NS}sheetData")
    if root.tag != f"{_SHEET_NS}worksheet" or len(containers) != 1:
        raise WorkbookError("Invalid worksheet structure.")
    container, = containers
    if metadata:
        dimensions = root.findall(f"{_SHEET_NS}dimension")
        if len(dimensions) > 1:
            raise WorkbookError("Invalid Sync worksheet dimensions.")
        if dimensions:
            bounds = dimensions[0].get("ref", "").split(":")
            if (len(bounds) > 2 or any(not re.fullmatch(r"[A-E](?:10|[1-9])", ref) for ref in bounds)
                    or bounds[0][0] > bounds[-1][0] or int(bounds[0][1:]) > int(bounds[-1][1:])):
                raise WorkbookError("Invalid Sync worksheet dimensions.")
        for column in root.findall(f"{_SHEET_NS}cols/{_SHEET_NS}col"):
            first, last = column.get("min", ""), column.get("max", "")
            in_padding = re.fullmatch(r"[1-5]", first) and re.fullmatch(r"[1-5]", last) and first <= last
            # Numbers also emits one formatting range for the rest of the grid.
            # This metadata does not change the five-column cell bound below.
            if not in_padding and (first, last) != ("6", "16384"):
                raise WorkbookError("Invalid Sync worksheet column formatting bounds.")
    rows = set(container)
    cells = set()
    previous_row = 0
    for row in container:
        position = row.get("r", "")
        if (row.tag != f"{_SHEET_NS}row" or not re.fullmatch(r"[1-9][0-9]{0,3}", position)
                or not previous_row < int(position) <= max_row):
            raise WorkbookError("Invalid worksheet row bounds.")
        previous_row = int(position)
        spans = row.get("spans")
        if metadata and spans is not None and not (
            re.fullmatch(r"[1-5]:[1-5]", spans) and spans[0] <= spans[-1]
        ):
            raise WorkbookError("Invalid Sync worksheet row formatting bounds.")
        previous_column = -1
        for cell in row:
            reference = _CELL_REF.fullmatch(cell.get("r", ""))
            if (cell.tag != f"{_SHEET_NS}c" or reference is None
                    or reference[2] != position or len(reference[1]) != 1):
                raise WorkbookError("Invalid worksheet column bounds.")
            column = ord(reference[1]) - ord("A")
            if not previous_column < column < max_columns:
                raise WorkbookError("Invalid worksheet column bounds.")
            if metadata and (position != "1" or column >= 2):
                if (len(cell) or (cell.text or "").strip() or cell.get("t") not in (None, "n")
                        or set(cell.attrib) - {"r", "s", "t"}):
                    raise WorkbookError("Sync worksheet padding must be formatting only.")
            previous_column = column
            cells.add(cell)
    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1]
        if ((name == "sheetData" and element is not container)
                or (name == "row" and element not in rows)
                or (name == "c" and element not in cells)):
            raise WorkbookError("Misplaced worksheet row or cell.")


def _relationships(parts, path, allowed, *, directory=""):
    root = parts[path]
    if root.tag != f"{_PACKAGE_REL_NS}Relationships":
        raise WorkbookError("Invalid workbook relationships.")
    resolved = {}
    targets = set()
    for relation in root:
        target = relation.get("Target", "")
        target = target[1:] if target.startswith("/") else directory + target
        identifier = relation.get("Id")
        if (relation.tag != f"{_PACKAGE_REL_NS}Relationship" or len(relation)
                or relation.get("TargetMode") not in (None, "Internal")
                or not identifier or identifier in resolved
                or target not in parts or target not in allowed or target in targets
                or relation.get("Type") != allowed[target]):
            raise WorkbookError("Invalid workbook relationship.")
        resolved[identifier] = target
        targets.add(target)
    return resolved


def _check_package(parts):
    sheet_paths = {"xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"}
    package_links = _relationships(parts, "_rels/.rels", {
        "xl/workbook.xml": f"{_DOC_REL}/officeDocument",
        "docProps/app.xml": f"{_DOC_REL}/extended-properties",
        "docProps/core.xml": f"{_PACKAGE_REL_NS[1:-1]}/metadata/core-properties",
    })
    if "xl/workbook.xml" not in package_links.values():
        raise WorkbookError("Missing workbook relationship.")
    workbook_links = _relationships(parts, "xl/_rels/workbook.xml.rels", {
        **dict.fromkeys(sheet_paths, f"{_DOC_REL}/worksheet"),
        "xl/styles.xml": f"{_DOC_REL}/styles",
        "xl/theme/theme1.xml": f"{_DOC_REL}/theme",
        "xl/sharedStrings.xml": f"{_DOC_REL}/sharedStrings",
    }, directory="xl/")
    manifest = parts["[Content_Types].xml"]
    overrides = {}
    seen_defaults = set()
    if manifest.tag != f"{_CONTENT_NS}Types":
        raise WorkbookError("Invalid workbook content types.")
    for entry in manifest:
        content = entry.get("ContentType", "")
        if entry.tag == f"{_CONTENT_NS}Default":
            extension = entry.get("Extension")
            allowed_default = _DEFAULT_CONTENT_TYPES.get(extension) or _NUMBERS_UNUSED_CONTENT_TYPES.get(extension)
            if (allowed_default is None or content != allowed_default or extension in seen_defaults
                    or len(entry) or (extension in _NUMBERS_UNUSED_CONTENT_TYPES
                                      and any(path.endswith(f".{extension}") for path in parts))):
                raise WorkbookError("Invalid workbook content types.")
            seen_defaults.add(extension)
            continue
        part = entry.get("PartName", "")
        if (entry.tag != f"{_CONTENT_NS}Override" or not part.startswith("/")
                or part[1:] not in parts or part[1:] in overrides or len(entry)):
            raise WorkbookError("Invalid workbook content types.")
        overrides[part[1:]] = content
    required = {"xl/workbook.xml": _WORKBOOK_CONTENT, **dict.fromkeys(sheet_paths, _WORKSHEET_CONTENT)}
    if "xl/sharedStrings.xml" in parts:
        required["xl/sharedStrings.xml"] = _STRINGS_CONTENT
    allowed_overrides = {
        **required,
        "xl/styles.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml",
        "xl/theme/theme1.xml": "application/vnd.openxmlformats-officedocument.theme+xml",
        "docProps/core.xml": "application/vnd.openxmlformats-package.core-properties+xml",
        "docProps/app.xml": "application/vnd.openxmlformats-officedocument.extended-properties+xml",
    }
    if (any(overrides.get(path) != content for path, content in required.items())
            or any(allowed_overrides.get(path) != content for path, content in overrides.items())):
        raise WorkbookError("Invalid workbook part declarations.")

    workbook = parts["xl/workbook.xml"]
    containers = workbook.findall(f"{_SHEET_NS}sheets")
    if workbook.tag != f"{_SHEET_NS}workbook" or len(containers) != 1:
        raise WorkbookError("Invalid workbook sheets.")
    sheets = list(containers[0])
    if ([sheet.get("name") for sheet in sheets] != ["Sync", "Clients"]
            or any(sheet.tag != f"{_SHEET_NS}sheet" for sheet in sheets)):
        raise WorkbookError("Invalid workbook sheets.")
    targets = [workbook_links.get(sheet.get(f"{{{_DOC_REL}}}id")) for sheet in sheets]
    if set(targets) != sheet_paths:
        raise WorkbookError("Invalid worksheet targets.")
    _check_sheet(parts[targets[0]], max_row=_SYNC_MAX_ROWS, max_columns=_SYNC_MAX_COLUMNS, metadata=True)
    _check_sheet(parts[targets[1]], max_row=MAX_ROWS + 1, max_columns=len(HEADERS))


def _check_archive(data: bytes):
    if len(data) > MAX_BYTES:
        raise WorkbookError("Workbook exceeds the file size limit.")
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or len({entry.filename for entry in entries}) != len(entries):
                raise WorkbookError("Invalid workbook archive entries.")
            remaining = MAX_EXPANDED_BYTES
            parts = {}
            for entry in entries:
                if (not _ALLOWED_PART.fullmatch(entry.filename) or entry.flag_bits & 1
                        or S_ISLNK(entry.external_attr >> 16)
                        or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
                    raise WorkbookError("Unsupported workbook archive content.")
                if entry.file_size > remaining:
                    raise WorkbookError("Workbook exceeds the expanded size limit.")
                with archive.open(entry) as source:
                    part = source.read(remaining + 1)
                remaining -= len(part)
                if remaining < 0:
                    raise WorkbookError("Workbook exceeds the expanded size limit.")
                text = part.decode("utf-8-sig")
                if "\x00" in text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.I):
                    raise WorkbookError("Unsafe workbook XML.")
                root = ET.fromstring(text)
                parts[entry.filename] = root
                for element in root.iter():
                    tag = element.tag.rsplit("}", 1)[-1]
                    if (tag in _UNSAFE_NODES or element.get("TargetMode", "").casefold() == "external"
                            or (tag == "c" and element.get("t") == "e")
                            or "macroenabled" in element.get("ContentType", "").casefold()):
                        raise WorkbookError("Unsupported workbook feature.")
            _check_package(parts)
    except WorkbookError:
        raise
    except Exception:
        raise WorkbookError("Invalid workbook archive.") from None


def _text_cell(value):
    if value is not None and not isinstance(value, str):
        raise WorkbookError("Workbook metadata must be text.")
    return value or ""


def _blank(value):
    return value is None or isinstance(value, str) and not value.strip()


def read_workbook(data: bytes) -> UploadedWorkbook:
    _check_archive(data)
    workbook = None
    try:
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
        if workbook.sheetnames != ["Sync", "Clients"]:
            raise WorkbookError("Invalid workbook sheets.")
        for sheet in workbook:
            sheet.reset_dimensions()
        metadata_rows = iter(workbook["Sync"].values)
        metadata = next(metadata_rows, ())
        if (not 2 <= len(metadata) <= _SYNC_MAX_COLUMNS or metadata[0] != VERSION
                or any(value is not None for value in metadata[2:])
                or not _TOKEN.fullmatch(_text_cell(metadata[1]))):
            raise WorkbookError("Invalid workbook version or export ID.")
        for number, row in enumerate(metadata_rows, 2):
            if number > _SYNC_MAX_ROWS or len(row) > _SYNC_MAX_COLUMNS or any(value is not None for value in row):
                raise WorkbookError("Invalid Sync worksheet padding.")
        rows = workbook["Clients"].values
        if next(rows, None) != HEADERS:
            raise WorkbookError("Invalid workbook columns.")
        parsed = []
        for number, cells in enumerate(rows, 2):
            if number > MAX_ROWS + 1 or len(cells) > len(HEADERS) or any(isinstance(value, str) and len(value) > MAX_CELL_LENGTH
                                                for value in cells):
                raise WorkbookError("Workbook cell bounds exceeded.")
            if all(map(_blank, cells)):
                continue
            padded = (*cells, *((None,) * (len(HEADERS) - len(cells))))
            identity, handle, clear = map(_text_cell, padded[:3])
            fields = tuple(item.strip() for item in clear.split(",")) if clear else ()
            if len(set(fields)) != len(fields) or not set(fields) <= CLEARABLE:
                raise WorkbookError("Invalid clear_fields instructions.")
            parsed.append(UploadRow(number, identity, handle, fields, padded[3:]))
        return UploadedWorkbook(metadata[1], tuple(parsed))
    except WorkbookError:
        raise
    except Exception:
        raise WorkbookError("Invalid workbook structure.") from None
    finally:
        if workbook is not None:
            workbook.close()


def _line_endings(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _edited_value(field, value):
    if field in DATE_FIELDS:
        if isinstance(value, datetime):
            if value.time() != time.min:
                raise ValueError
            value = value.date()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value.strip()):
            return date.fromisoformat(value.strip()).isoformat()
        raise ValueError
    if (not isinstance(value, str) or len(value) > MAX_CELL_LENGTH
            or ILLEGAL_CHARACTERS_RE.search(value) or _INVALID_XML_CHAR.search(value)):
        raise ValueError
    value = _line_endings(value).strip()
    if field == "status":
        value = value.casefold()
        if value not in VALID_STATUSES:
            raise ValueError
    elif field == "email" and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise ValueError
    elif field == "phone" and (not re.fullmatch(r"[+0-9(). -]+", value) or not re.search(r"[0-9]", value)):
        raise ValueError
    return value


def _row_edits(row, original, errors):
    edits = {}
    for field, raw, prior in zip(FIELDS, row.values, original, strict=True):
        if field in row.clear_fields:
            if not _blank(raw):
                errors.append(f"Row {row.number}: clear_fields requires a blank {field} cell.")
            else:
                edits[field] = ""
        elif not _blank(raw) and (
            not isinstance(raw, str) or _line_endings(raw) != _line_endings(prior)
        ):
            try:
                edits[field] = _edited_value(field, raw)
            except ValueError:
                errors.append(f"Row {row.number}: invalid {field}.")
    return edits


def _duplicate_key(field, value):
    if field == "phone":
        return re.sub(r"[^0-9]", "", value)
    return " ".join(value.casefold().split())


def _check_duplicates(current, updates, new_clients):
    keys = ("name", "email", "phone")
    final = {client_id: dict(zip(FIELDS, row.values)) for client_id, row in current.items()}
    check = []
    for update in updates:
        record = final[update.client_id]
        for change in update.fields:
            if change.field in keys:
                key = _duplicate_key(change.field, change.value)
                if key and key != _duplicate_key(change.field, change.expected):
                    check.append((change.field, key))
            record[change.field] = change.value
    additions = [dict(zip(FIELDS, values)) for values in new_clients]
    for record in additions:
        check.extend((field, key) for field in keys if (key := _duplicate_key(field, record[field])))
    counts = Counter((field, key) for record in (*final.values(), *additions)
                     for field in keys if (key := _duplicate_key(field, record[field])))
    return tuple(f"Duplicate {field} in proposed records."
                 for field in keys if any(item[0] == field and counts[item] > 1 for item in check))


def validate_merge_plan(plan: MergePlan) -> None:
    """Reject blocked, malformed, mutable, or noncanonical write proposals."""
    if (type(plan) is not MergePlan or type(plan.export_id) is not str
            or not _TOKEN.fullmatch(plan.export_id)
            or any(type(items) is not tuple for items in (plan.updates, plan.new_clients, plan.errors, plan.conflicts))
            or not plan.ready or plan.preview_updates or plan.preview_new_clients
            or len(plan.updates) + len(plan.new_clients) > MAX_ROWS):
        raise WorkbookError("Invalid or blocked Excel merge plan.")
    seen = set()
    for update in plan.updates:
        if (type(update) is not Update or type(update.client_id) is not str
                or uuid_key(update.client_id) != update.client_id or update.client_id in seen
                or type(update.fields) is not tuple or not 0 < len(update.fields) <= len(FIELDS)):
            raise WorkbookError("Invalid Excel merge identity or field changes.")
        seen.add(update.client_id)
        changed_fields = set()
        for change in update.fields:
            if (type(change) is not FieldChange or type(change.field) is not str
                    or change.field not in FIELDS or change.field in changed_fields
                    or type(change.expected) is not str or type(change.value) is not str
                    or change.value == change.expected):
                raise WorkbookError("Invalid Excel merge field change.")
            changed_fields.add(change.field)
            _require_canonical_edit(change.field, change.value)
    for values in plan.new_clients:
        if type(values) is not tuple or len(values) != len(FIELDS):
            raise WorkbookError("Invalid Excel merge client fields.")
        for field, value in zip(FIELDS, values, strict=True):
            _require_canonical_edit(field, value)


def _require_canonical_edit(field: str, value: str) -> None:
    if type(value) is str:
        if value == "" and field in CLEARABLE:
            return
        if value:
            try:
                if _edited_value(field, value) == value:
                    return
            except ValueError:
                pass
    raise WorkbookError("Invalid Excel merge field value.")


def validate_merge_duplicates(plan: MergePlan, rows: tuple[SnapshotRow, ...]) -> None:
    if _check_duplicates(_snapshot_index(rows), plan.updates, plan.new_clients):
        raise WorkbookError("Excel merge would create duplicate client records.")


def plan_merge(upload: UploadedWorkbook, baseline: ExportBaseline, current_rows,
               resolutions=()) -> MergePlan:
    """Plan all writes or return a blocked plan with no executable changes.

    The caller must subsequently compare each expected field under its write
    lock, revalidate identities and duplicates, and claim approval once.
    """
    if upload.export_id != baseline.export_id:
        return MergePlan(baseline.export_id, errors=("Workbook export ID does not match.",))
    baseline_ids = _snapshot_index((row for _, row in baseline.rows), MAX_ROWS)
    handles = dict(baseline.rows)
    if len(handles) != len(baseline_ids):
        raise WorkbookError("Invalid server baseline handles.")
    current = _snapshot_index(current_rows)
    errors = []
    decisions = {}
    for resolution in resolutions:
        if resolution.choice not in {"keep_crm", "use_excel"} or resolution.conflict in decisions:
            errors.append("Invalid or duplicated conflict resolution.")
        else:
            decisions[resolution.conflict] = resolution.choice

    updates, new_clients, conflicts = [], [], []
    seen = set()
    for row in upload.rows:
        if row.client_id == "NEW":
            if row.handle or row.clear_fields:
                errors.append(f"Row {row.number}: NEW rows cannot carry a handle or clears.")
                continue
            data = DEFAULT_CLIENT | _row_edits(row, ("",) * len(FIELDS), errors)
            if not data["name"]:
                errors.append(f"Row {row.number}: new client requires a name.")
            new_clients.append(tuple(data[field] for field in FIELDS))
            continue

        original = handles.get(row.handle)
        if original is None or original.client_id != row.client_id or row.client_id in seen:
            errors.append(f"Row {row.number}: invalid or duplicate existing identity.")
            continue
        seen.add(row.client_id)
        latest = current.get(row.client_id)
        if latest is None:
            errors.append(f"Row {row.number}: client record no longer exists.")
            continue
        edits = _row_edits(row, original.values, errors)
        changes = []
        for field, prior, actual in zip(FIELDS, original.values, latest.values, strict=True):
            proposed = edits.get(field, prior)
            if proposed == actual or (proposed == prior and field not in row.clear_fields):
                continue
            if actual != prior:
                conflict = Conflict(baseline.export_id, row.client_id, field, prior, actual, proposed)
                decision = decisions.pop(conflict, None)
                if decision is None:
                    conflicts.append(conflict)
                if decision != "use_excel":
                    continue
            changes.append(FieldChange(field, actual, proposed))
        if changes:
            updates.append(Update(row.client_id, tuple(changes)))

    if decisions:
        errors.append("Conflict resolution is stale or does not match this workbook.")
    errors.extend(_check_duplicates(current, updates, new_clients))
    if conflicts or errors:
        return MergePlan(baseline.export_id, conflicts=tuple(conflicts), errors=tuple(errors),
                         preview_updates=tuple(updates), preview_new_clients=tuple(new_clients))
    return MergePlan(baseline.export_id, tuple(updates), tuple(new_clients))
