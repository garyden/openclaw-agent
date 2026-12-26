"""Synthetic workbooks for the read-only round-trip codec and planner."""
from dataclasses import FrozenInstanceError
from datetime import datetime
from io import BytesIO
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import load_workbook

import excel_sync as sync


def record(client_id=None, **fields):
    return sync.SnapshotRow(client_id or str(uuid4()), tuple(
        fields.get(field, sync.DEFAULT_CLIENT[field]) for field in sync.FIELDS
    ))


def edit(data, changes):
    workbook = load_workbook(BytesIO(data))
    try:
        for (sheet, cell), value in changes.items():
            workbook[sheet][cell] = value
        result = BytesIO()
        workbook.save(result)
        return result.getvalue()
    finally:
        workbook.close()


def archive_edit(data, replacements):
    output = BytesIO()
    with ZipFile(BytesIO(data)) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            target.writestr(name, replacements.get(name, source.read(name)))
        for name in replacements.keys() - set(source.namelist()):
            target.writestr(name, replacements[name])
    return output.getvalue()


class ExcelSyncTest(unittest.TestCase):
    def setUp(self):
        self.original = record(name="Synthetic Client", email="old@example.test",
                               phone="0123", notes="=HYPERLINK(\"https://example.invalid\")",
                               birthday="legacy month/day")
        self.data, self.baseline = sync.export_workbook([self.original])

    def plan(self, changes, current=None, resolutions=()):
        upload = sync.read_workbook(edit(self.data, {("Clients", key): value for key, value in changes.items()}))
        return sync.plan_merge(upload, self.baseline, [self.original] if current is None else current, resolutions)

    def test_literal_round_trip_and_untouched_legacy_values(self):
        upload = sync.read_workbook(self.data)
        self.assertEqual(tuple(value or "" for value in upload.rows[0].values), self.original.values)
        self.assertEqual(upload.rows[0].values[sync.FIELDS.index("notes")], self.original.values[sync.FIELDS.index("notes")])
        plan = sync.plan_merge(upload, self.baseline, [self.original])
        self.assertTrue(plan.ready)
        self.assertEqual(plan.updates, ())
        changed = self.plan({"E2": "new@example.test"})
        self.assertEqual(changed.updates[0].fields,
                         (sync.FieldChange("email", "old@example.test", "new@example.test"),))
        with self.assertRaises(FrozenInstanceError):
            changed.updates[0].client_id = "changed"

    def test_three_way_preserve_current_apply_converge_and_missing_rows(self):
        latest = record(self.original.client_id, name="Renamed in CRM", email="old@example.test",
                        notes="Unrelated CRM edit", phone="0123")
        data = {"E2": "new@example.test", "F2": None}
        plan = self.plan(data, [latest])
        self.assertEqual(plan.updates[0].fields,
                         (sync.FieldChange("email", "old@example.test", "new@example.test"),))
        converged = record(self.original.client_id, name="Renamed in CRM", email="new@example.test")
        self.assertEqual(self.plan(data, [converged]).updates, ())
        missing = sync.UploadedWorkbook(self.baseline.export_id, ())
        self.assertTrue(sync.plan_merge(missing, self.baseline, [latest]).ready)
        self.assertEqual(sync.plan_merge(missing, self.baseline, [latest]).updates, ())

    def test_conflicts_require_bound_current_values_and_explicit_decisions(self):
        latest = record(self.original.client_id, name="Synthetic Client", email="crm@example.test")
        changes = {"E2": "excel@example.test"}
        blocked = self.plan(changes, [latest])
        self.assertFalse(blocked.ready)
        self.assertEqual(blocked.updates, ())
        conflict, = blocked.conflicts
        keep = self.plan(changes, [latest], [sync.Resolution(conflict, "keep_crm")])
        self.assertTrue(keep.ready)
        self.assertEqual(keep.updates, ())
        use_excel = sync.Resolution(conflict, "use_excel")
        self.assertEqual(self.plan(changes, [latest], [use_excel]).updates[0].fields,
                         (sync.FieldChange("email", "crm@example.test", "excel@example.test"),))
        later = record(self.original.client_id, name="Synthetic Client", email="later@example.test")
        self.assertFalse(self.plan(changes, [later], [use_excel]).ready)
        self.assertFalse(self.plan(changes, [latest], [use_excel, use_excel]).ready)

    def test_blank_clear_new_rows_and_dates(self):
        self.assertEqual(self.plan({"E2": None}).updates, ())
        cleared = self.plan({"C2": "email", "E2": None})
        self.assertEqual(cleared.updates[0].fields, (sync.FieldChange("email", "old@example.test", ""),))
        self.assertFalse(self.plan({"C2": "email"}).ready)
        plan = self.plan({"A3": "NEW", "D3": "Synthetic New", "N3": datetime(2026, 1, 2)})
        self.assertTrue(plan.ready)
        self.assertEqual(dict(zip(sync.FIELDS, plan.new_clients[0]))["last_contact"], "2026-01-02")
        for value in ("01/02/2026", "2026-02-30", datetime(2026, 1, 2, 10), 12345):
            with self.subTest(value=value):
                self.assertFalse(self.plan({"N2": value}).ready)
        with self.assertRaises(sync.WorkbookError):
            self.plan({"C2": "name"})

    def test_explicit_clear_of_originally_blank_field_is_a_conflict_if_crm_changed(self):
        original = record(name="Synthetic Client")
        data, baseline = sync.export_workbook((original,))
        upload = sync.read_workbook(edit(data, {("Clients", "C2"): "email"}))
        current = record(original.client_id, name="Synthetic Client", email="added@example.test")
        blocked = sync.plan_merge(upload, baseline, (current,))
        conflict, = blocked.conflicts
        self.assertEqual((conflict.original, conflict.current, conflict.proposed), ("", "added@example.test", ""))
        self.assertFalse(blocked.ready)
        self.assertFalse(blocked.updates)
        kept = sync.plan_merge(upload, baseline, (current,), (sync.Resolution(conflict, "keep_crm"),))
        self.assertTrue(kept.ready)
        self.assertFalse(kept.updates)
        cleared = sync.plan_merge(upload, baseline, (current,), (sync.Resolution(conflict, "use_excel"),))
        self.assertEqual(cleared.updates[0].fields, (sync.FieldChange("email", "added@example.test", ""),))
        blank = sync.plan_merge(upload, baseline, (original,))
        self.assertTrue(blank.ready)
        self.assertFalse(blank.updates)

    def test_planner_canonicalizes_edited_line_endings_and_preserves_originals(self):
        original = record(name="Synthetic Client", notes="Old\r\nline\rtext")
        data, baseline = sync.export_workbook((original,))
        unchanged = sync.read_workbook(edit(data, {("Clients", "L2"): "Old\nline\ntext"}))
        plan = sync.plan_merge(unchanged, baseline, (original,))
        self.assertTrue(plan.ready)
        self.assertFalse(plan.updates)

        edited = sync.read_workbook(edit(data, {("Clients", "L2"): "New\r\nline\rtext"}))
        plan = sync.plan_merge(edited, baseline, (original,))
        self.assertEqual(plan.updates[0].fields,
                         (sync.FieldChange("notes", "Old\r\nline\rtext", "New\nline\ntext"),))

    def test_bad_identity_duplicate_or_edited_value_blocks_entire_plan(self):
        for changes in (
            {"A2": str(uuid4())}, {"B2": "different"}, {"A2": "NEW"},
            {"A3": self.original.client_id, "B3": self.baseline.rows[0][0]},
            {"A3": "NEW", "D3": " synthetic  client "},
            {"A3": "NEW", "D3": "Synthetic Other", "F3": "01-23"},
            {"A3": "NEW", "D3": "Synthetic Other", "E3": "OLD@example.test"},
            {"D3": "Synthetic Other"}, {"E2": "invalid"}, {"K2": "invalid"},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(self.plan(changes).ready)
        self.assertFalse(self.plan({"E2": "new@example.test"}, []).ready)
        with self.assertRaises(sync.WorkbookError):
            sync.plan_merge(sync.read_workbook(self.data), self.baseline, [self.original, self.original])

    def test_export_reference_and_metadata_tampering(self):
        unknown = sync.read_workbook(edit(self.data, {("Sync", "B1"): "Z" * 24}))
        self.assertFalse(sync.plan_merge(unknown, self.baseline, [self.original]).ready)
        for changes in ({("Sync", "A1"): "unknown"}, {("Sync", "A2"): "fake baseline"},
                        {("Clients", "C1"): "original_email"}, {("Clients", "P2"): "extra"}):
            with self.subTest(changes=changes), self.assertRaises(sync.WorkbookError):
                sync.read_workbook(edit(self.data, changes))

    def test_row_reordering_is_safe_and_uuid_swap_with_fixed_handles_is_rejected(self):
        other = record(name="Synthetic Other")
        data, baseline = sync.export_workbook((self.original, other))
        original_upload = sync.read_workbook(data)
        reordered = sync.UploadedWorkbook(original_upload.export_id, original_upload.rows[::-1])
        plan = sync.plan_merge(reordered, baseline, (self.original, other))
        self.assertTrue(plan.ready)
        self.assertFalse(plan.updates)
        changed = edit(data, {("Clients", "A2"): other.client_id, ("Clients", "A3"): self.original.client_id})
        plan = sync.plan_merge(sync.read_workbook(changed), baseline, (self.original, other))
        self.assertFalse(plan.ready)
        self.assertFalse(plan.updates)

    def test_unsafe_workbook_content_and_limits(self):
        malicious = (
            edit(self.data, {("Clients", "E2"): "=1+1"}),
            edit(self.data, {("Clients", "L2"): "#DIV/0!"}),
            edit(self.data, {("Clients", "D502"): "outside row bounds"}),
            edit(self.data, {("Clients", "L2"): "x" * (sync.MAX_CELL_LENGTH + 1)}),
            archive_edit(self.data, {"../unsafe.xml": b"<xml/>"}),
            archive_edit(self.data, {"xl/vbaProject.bin": b"synthetic"}),
            archive_edit(self.data, {"xl/styles.xml": b'<!DOCTYPE a [<!ENTITY x "x">]><a>&x;</a>'}),
            archive_edit(self.data, {"_rels/.rels": b'<Relationships><Relationship Target="https://example.invalid" TargetMode="External"/></Relationships>'}),
        )
        for data in malicious:
            with self.assertRaises(sync.WorkbookError):
                sync.read_workbook(data)
        with patch.object(sync, "MAX_BYTES", 16), self.assertRaises(sync.WorkbookError):
            sync.read_workbook(self.data)
        with patch.object(sync, "MAX_EXPANDED_BYTES", 32), self.assertRaises(sync.WorkbookError):
            sync.read_workbook(self.data)

    def test_misplaced_rows_cells_and_invalid_coordinates_rejected_before_openpyxl(self):
        part = "xl/worksheets/sheet2.xml"
        with ZipFile(BytesIO(self.data)) as archive:
            worksheet = archive.read(part)
        malformed = (
            worksheet.replace(b"</worksheet>", b'<row r="502"><c r="D502" t="inlineStr"><is><t>Synthetic</t></is></c></row></worksheet>'),
            worksheet.replace(b"</worksheet>", b'<row r="3"/></worksheet>'),
            worksheet.replace(b"</worksheet>", b'<c r="D3"/></worksheet>'),
            worksheet.replace(b"</sheetData>", b'</sheetData><sheetData/>'),
            worksheet.replace(b'<row r="2">', b'<row r="2.0">'),
            worksheet.replace(b'r="D2"', b'r="D3"'),
            worksheet.replace(b'r="E2"', b'r="D2"'),
            worksheet.replace(b'<row r="2">', b'<row r="2"><notCell r="A2"/>'),
        )
        with patch.object(sync, "load_workbook") as loader:
            for index, xml in enumerate(malformed):
                with self.subTest(index=index), self.assertRaises(sync.WorkbookError):
                    sync.read_workbook(archive_edit(self.data, {part: xml}))
            loader.assert_not_called()

    def test_validate_resolved_sheet_targets_and_manifest_before_loading(self):
        rels = "xl/_rels/workbook.xml.rels"
        types = "[Content_Types].xml"
        sheet1, sheet2 = "xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"
        with ZipFile(BytesIO(self.data)) as archive:
            links, manifest = archive.read(rels), archive.read(types)
            first, second = archive.read(sheet1), archive.read(sheet2)
        swapped_links = links.replace(b"/xl/worksheets/sheet1.xml", b"worksheets/placeholder.xml")
        swapped_links = swapped_links.replace(b"/xl/worksheets/sheet2.xml", b"worksheets/sheet1.xml")
        swapped_links = swapped_links.replace(b"worksheets/placeholder.xml", b"worksheets/sheet2.xml")
        swapped = archive_edit(self.data, {rels: swapped_links, sheet1: second, sheet2: first})
        self.assertEqual(sync.read_workbook(swapped), sync.read_workbook(self.data))

        for changes in (
            {rels: swapped_links},  # Roles and bounds follow the targets, not their filenames.
            {rels: links.replace(b"/xl/worksheets/sheet2.xml", b"/xl/styles.xml")},
            {rels: links.replace(b"/xl/worksheets/sheet2.xml", b"/xl/worksheets/sheet1.xml")},
            {rels: links.replace(b"/xl/worksheets/sheet2.xml", b"xl/worksheets/sheet2.xml")},
            {types: manifest.replace(b'PartName="/xl/workbook.xml"', b'PartName="/xl/styles.xml"')},
        ):
            with patch.object(sync, "load_workbook") as loader, self.assertRaises(sync.WorkbookError):
                sync.read_workbook(archive_edit(self.data, changes))
            loader.assert_not_called()
