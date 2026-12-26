"""Offline tests for the shared XML writer lock."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from uuid import UUID

import backfill_client_ids as maintenance
import crm_storage as storage
from app_config import ConfigurationError, validate_production_memory
from client_identity import ClientIdentityError, record_fingerprint
from client_manager import ClientManager, ExcelSyncError, ExcelSyncOutcomeUncertain
from excel_sync import FIELDS, FieldChange, MergePlan, Update, export_workbook, plan_merge, read_workbook
from memory_manager import append_fact, append_property, load_memory, load_properties


class CRMStorageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / 'memory'
        self.root.mkdir()
        self.path = self.root / 'memory.xml'
        self.lock = self.root / ('memory.xml' + storage.LOCK_SUFFIX)
        self.enterContext(patch.dict(os.environ, {
            'APP_ENV': 'testing', 'CRM_MEMORY_PATH': str(self.path),
        }))

    def backfill(self, path, *, apply=False):
        with patch('app_config.BASE_DIR', self.root.parent):
            return maintenance.backfill_client_ids(path, apply=apply)

    def excel_batch(self, crm, *, additions=(), fields=()):
        snapshot = crm.read_excel_sync_snapshot()
        data, baseline = export_workbook(snapshot)
        noop = plan_merge(read_workbook(data), baseline, snapshot)
        self.assertTrue(noop.ready)
        self.assertEqual(noop.updates, ())
        updates = (Update(snapshot[0].client_id, tuple(fields)),) if fields else ()
        new_clients = tuple(tuple(name if field == 'name' else 'new_lead' if field == 'status' else ''
                                  for field in FIELDS) for name in additions)
        return MergePlan(baseline.export_id, updates, new_clients)

    def test_excel_sync_snapshot_and_atomic_batch_preserve_unrelated_xml(self):
        crm = ClientManager()
        crm.add_client('Synthetic A', notes='Original', phone='0123')
        crm.add_client('Synthetic B', notes='Preserve')
        root = ET.parse(self.path).getroot()
        first = root.find('clients/client')
        first.set('legacy', 'keep')
        ET.SubElement(first, 'custom').text = ' Preserve inner whitespace '
        first.find('phone').text = ' 0123 '
        first.find('notes').set('format', 'legacy')
        ET.SubElement(root, 'other').text = ' Preserve section '
        root.append(ET.Comment('preserve comment'))
        self.path.write_bytes(ET.tostring(root))
        with patch.object(crm, '_load_root', wraps=crm._load_root) as load:
            snapshot = crm.read_excel_sync_snapshot()
            load.assert_called_once()
        self.assertEqual(snapshot[0].values[FIELDS.index('phone')], ' 0123 ')
        plan = self.excel_batch(crm, additions=('Synthetic C', 'Synthetic D'),
                                fields=(FieldChange('notes', 'Original', 'Reviewed'),))
        replace = storage.os.replace
        sequence = []

        def authorize():
            sequence.append('authorization')
            return True

        def replace_once(*args):
            sequence.append('replacement')
            return replace(*args)

        with patch.object(storage.os, 'replace', side_effect=replace_once) as replacement:
            self.assertEqual(crm.apply_excel_merge_plan(plan, may_apply=authorize), (1, 2))
            replacement.assert_called_once()
        self.assertEqual(sequence, ['authorization', 'replacement'])
        rows = crm.read_excel_sync_snapshot()
        self.assertEqual(len({row.client_id for row in rows}), 4)
        self.assertEqual(rows[1], snapshot[1])
        self.assertEqual(rows[0].client_id, snapshot[0].client_id)
        after = ET.parse(self.path).getroot()
        first = after.find('clients/client')
        self.assertEqual(first.get('legacy'), 'keep')
        self.assertEqual(first.findtext('custom'), ' Preserve inner whitespace ')
        self.assertEqual(first.findtext('phone'), ' 0123 ')
        self.assertEqual(first.find('notes').get('format'), 'legacy')
        self.assertEqual(first.findtext('notes'), 'Reviewed')
        self.assertEqual(after.findtext('other'), ' Preserve section ')
        self.assertIn(b'<!--preserve comment-->', self.path.read_bytes())

    def test_excel_sync_reloads_after_contending_writer_and_preserves_unedited_fields(self):
        for field in ('notes', 'phone'):
            with self.subTest(field=field):
                path = self.root / f'excel-{field}.xml'
                writer, sync = ClientManager(path), ClientManager(path)
                writer.add_client('Synthetic Client', notes='Original', phone='0123')
                plan = self.excel_batch(sync, additions=('Synthetic Addition',),
                                        fields=(FieldChange('notes', 'Original', 'Reviewed'),))

                def apply():
                    if field == 'notes':
                        with self.assertRaisesRegex(ExcelSyncError, 'target has changed'):
                            sync.apply_excel_merge_plan(plan, may_apply=lambda: True)
                    else:
                        self.assertEqual(sync.apply_excel_merge_plan(plan, may_apply=lambda: True), (1, 1))

                value = 'Concurrent note' if field == 'notes' else '0456'
                self.run_contending_writers(lambda: writer.update_client('Synthetic Client', **{field: value}),
                                            apply, writer, '_load_root')
                current = sync.get_client('Synthetic Client')
                self.assertEqual(current[field], value)
                self.assertEqual(len(sync.list_clients()), 1 if field == 'notes' else 2)
                if field == 'phone':
                    self.assertEqual(current['notes'], 'Reviewed')

    def test_excel_sync_rejects_invalid_plans_and_allows_empty_plan_without_lock(self):
        crm = ClientManager()
        crm.add_client('Synthetic Client')
        plan = self.excel_batch(crm)
        client_id = crm.read_excel_sync_snapshot()[0].client_id
        before = self.path.read_bytes()
        with patch('client_manager.memory_write_transaction') as lock:
            self.assertEqual(crm.apply_excel_merge_plan(plan, may_apply=lambda: True), (0, 0))
            for invalid in (MergePlan(plan.export_id, errors=('blocked',)),
                            MergePlan(plan.export_id, new_clients=[plan.new_clients]),
                            MergePlan(plan.export_id, new_clients=(('invalid',),)),
                            MergePlan(plan.export_id, updates=(
                                Update(client_id, (FieldChange('notes', '', '\uffff'),)),)),
                            MergePlan(plan.export_id, updates=(
                                Update(client_id, (FieldChange('last_contact', '', '2026-02-30'),)),)),
                            MergePlan(plan.export_id, updates=(Update('invalid', (FieldChange('name', 'a', 'b'),)),))):
                with self.subTest(plan_type=type(invalid)), self.assertRaises(ExcelSyncError):
                    crm.apply_excel_merge_plan(invalid, may_apply=lambda: True)
            lock.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_excel_sync_does_not_update_a_recreated_name(self):
        crm = ClientManager()
        crm.add_client('Synthetic Client')
        plan = self.excel_batch(crm, additions=('Unapproved Partial Addition',),
                                fields=(FieldChange('notes', '', 'Reviewed'),))
        crm.delete_client('Synthetic Client')
        crm.add_client('Synthetic Client')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ExcelSyncError, 'target is missing'):
            crm.apply_excel_merge_plan(plan, may_apply=lambda: True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_excel_sync_rejects_invalid_root_and_ambiguous_known_fields(self):
        crm = ClientManager()
        crm.add_client('Synthetic Client')
        crm.add_client('Unrelated Client')
        plan = self.excel_batch(crm, fields=(FieldChange('notes', '', 'Reviewed'),))
        original = self.path.read_bytes()
        for malformed in ('root', 'duplicate', 'nested'):
            with self.subTest(malformed=malformed):
                root = ET.fromstring(original)
                unrelated = root.findall('clients/client')[1]
                if malformed == 'root':
                    root.tag = 'not-memory'
                elif malformed == 'duplicate':
                    ET.SubElement(unrelated, 'email').text = 'duplicate@example.test'
                else:
                    ET.SubElement(unrelated.find('notes'), 'nested').text = 'Ambiguous field value'
                content = ET.tostring(root)
                self.path.write_bytes(content)
                match = 'ambiguous client field' if malformed != 'root' else 'snapshot'
                with self.assertRaisesRegex(ExcelSyncError, match):
                    crm.read_excel_sync_snapshot()
                with patch.object(storage.os, 'replace') as replace, self.assertRaises(ExcelSyncError):
                    crm.apply_excel_merge_plan(plan, may_apply=lambda: True)
                replace.assert_not_called()
                self.assertEqual(self.path.read_bytes(), content)

    def test_excel_sync_round_trip_preserves_carriage_returns_outside_edited_fields(self):
        crm = ClientManager()
        crm.add_client('Synthetic Client', notes='Previous', requirements='Line-marker-end')
        root = ET.parse(self.path).getroot()
        row = root.find('clients/client')
        row.set('custom', 'A\rB')
        custom = ET.SubElement(row, 'custom')
        custom.text = 'custom-marker-text'
        custom.tail = 'custom-marker-tail'
        content = ET.tostring(root).replace(b'-marker-', b'&#13;\n')
        self.path.write_bytes(content)
        plan = self.excel_batch(crm, fields=(FieldChange('notes', 'Previous', 'Edited\nvalue'),))

        self.assertEqual(crm.apply_excel_merge_plan(plan, may_apply=lambda: True), (1, 0))
        persisted = ET.parse(self.path).find('clients/client')
        self.assertEqual(persisted.findtext('notes'), 'Edited\nvalue')
        self.assertEqual(persisted.findtext('requirements'), 'Line\r\nend')
        self.assertEqual(persisted.get('custom'), 'A\rB')
        self.assertEqual(persisted.findtext('custom'), 'custom\r\ntext')
        self.assertEqual(persisted.find('custom').tail, 'custom\r\ntail')

    def test_excel_sync_rejects_duplicates_revocation_and_invalid_uuid_without_replacement(self):
        crm = ClientManager()
        crm.add_client('Synthetic Client', phone='0123')
        reviewed = self.excel_batch(crm, additions=('Synthetic Addition',),
                                    fields=(FieldChange('notes', '', 'Reviewed'),))
        crm.add_client('Synthetic Addition')
        before = self.path.read_bytes()
        with patch.object(storage.os, 'replace') as replace:
            with self.assertRaisesRegex(ExcelSyncError, 'duplicate client'):
                crm.apply_excel_merge_plan(reviewed, may_apply=lambda: True)
            plan = self.excel_batch(crm, additions=('Another Client',),
                                    fields=(FieldChange('notes', '', 'Reviewed'),))
            with self.assertRaisesRegex(ExcelSyncError, 'authorization was revoked'):
                crm.apply_excel_merge_plan(plan, may_apply=lambda: False)
            replace.assert_not_called()
            self.assertEqual(self.path.read_bytes(), before)

        root = ET.parse(self.path).getroot()
        first, second = root.findall('clients/client')
        second.set('id', first.get('id').upper())
        invalid = ET.tostring(root)
        self.path.write_bytes(invalid)
        with self.assertRaisesRegex(ExcelSyncError, 'valid, unique'):
            crm.read_excel_sync_snapshot()
        with self.assertRaisesRegex(ExcelSyncError, 'valid, unique'):
            crm.apply_excel_merge_plan(plan, may_apply=lambda: True)
        self.assertEqual(self.path.read_bytes(), invalid)

    def test_excel_sync_uuid_retry_exhaustion_aborts_whole_batch(self):
        crm = ClientManager()
        crm.add_client('Synthetic Client')
        plan = self.excel_batch(crm, additions=('Synthetic A', 'Synthetic B'),
                                fields=(FieldChange('notes', '', 'Reviewed'),))
        before = self.path.read_bytes()
        existing = UUID(crm.read_excel_sync_snapshot()[0].client_id)
        allocated = UUID('00000000-0000-4000-8000-000000000001')
        with patch('client_identity.uuid4', side_effect=[existing, allocated] + [allocated] * 32) as generate:
            with self.assertRaises(ExcelSyncError):
                crm.apply_excel_merge_plan(plan, may_apply=lambda: True)
            self.assertEqual(generate.call_count, 34)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(crm.apply_excel_merge_plan(plan, may_apply=lambda: True), (1, 2))

    def test_excel_sync_classifies_failures_without_retry_or_restore(self):
        crm = ClientManager()
        crm.add_client('Synthetic Client')
        plan = self.excel_batch(crm, additions=('Synthetic Addition',))
        before = self.path.read_bytes()
        with storage.memory_write_transaction(self.path), patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
            with self.assertRaisesRegex(ExcelSyncError, 'lock timed out'):
                crm.apply_excel_merge_plan(plan, may_apply=lambda: True)
        with patch.object(storage.os, 'fsync', side_effect=OSError('private synthetic failure')):
            with self.assertRaisesRegex(ExcelSyncError, 'before replacement'):
                crm.apply_excel_merge_plan(plan, may_apply=lambda: True)
        self.assertEqual(self.path.read_bytes(), before)
        replace = storage.os.replace

        def replace_then_fail(*args):
            replace(*args)
            raise OSError('private synthetic failure')

        with patch.object(storage.os, 'replace', side_effect=replace_then_fail) as replacement:
            with self.assertRaisesRegex(ExcelSyncOutcomeUncertain, 'may have occurred'):
                crm.apply_excel_merge_plan(plan, may_apply=lambda: True)
            replacement.assert_called_once()
        self.assertEqual(len(crm.read_excel_sync_snapshot()), 2)
        with storage.memory_write_transaction(self.path):
            self.assertEqual(len(crm.list_clients()), 2)

    def run_contending_writers(self, first, second, pause_target, pause_name):
        """Pause the first writer after its first load until the second hits the lock."""
        paused = Event()
        contended = Event()
        load = getattr(pause_target, pause_name)
        flock = storage.fcntl.flock

        def pause(*args):
            result = load(*args)
            paused.set()
            self.assertTrue(contended.wait(3), 'Second writer did not reach a held lock')
            return result

        def observe(fd, operation):
            try:
                return flock(fd, operation)
            except BlockingIOError:
                contended.set()
                raise

        with (patch.object(pause_target, pause_name, side_effect=pause),
              patch.object(storage.fcntl, 'flock', side_effect=observe),
              ThreadPoolExecutor(max_workers=2) as pool):
            a = pool.submit(first)
            self.assertTrue(paused.wait(3), 'First writer did not reach the paused operation')
            b = pool.submit(second)
            a.result(timeout=8)
            b.result(timeout=8)

    def test_concurrent_client_additions_keep_both_records(self):
        a, b = ClientManager(), ClientManager()
        self.run_contending_writers(lambda: a.add_client('Synthetic A'),
                                    lambda: b.add_client('Synthetic B'), a, '_load_root')
        self.assertEqual([c['name'] for c in a.list_clients()], ['Synthetic A', 'Synthetic B'])

    def test_conditional_delete_reloads_after_a_cooperating_writer_commits(self):
        writer, deleter = ClientManager(), ClientManager()
        writer.add_client('Synthetic Client')
        approved = deleter.resolve_client_identity('Synthetic Client')

        def delete_stale_snapshot():
            self.assertFalse(deleter.delete_client_if_unchanged(
                approved.client_id, approved.fingerprint, may_delete=lambda: True))

        self.run_contending_writers(
            lambda: writer.update_client('Synthetic Client', notes='Changed under lock'),
            delete_stale_snapshot, writer, '_load_root',
        )
        self.assertEqual(deleter.get_client('Synthetic Client')['notes'], 'Changed under lock')

    def test_conditional_delete_failure_releases_lock_and_success_preserves_other_xml(self):
        crm = ClientManager()
        crm.add_client('Synthetic Target')
        other = crm.add_client('Synthetic Other', notes='Must survive')
        append_fact('Synthetic fact')
        approved = crm.resolve_client_identity('Synthetic Target')
        other_identity = crm.resolve_client_identity('Synthetic Other')
        original = self.path.read_bytes()
        with patch.object(storage.os, 'replace', side_effect=OSError('Synthetic replacement failure')):
            with self.assertRaises(OSError):
                crm.delete_client_if_unchanged(approved.client_id, approved.fingerprint,
                                               may_delete=lambda: True)
        self.assertEqual(self.path.read_bytes(), original)
        with patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
            self.assertTrue(crm.delete_client_if_unchanged(
                approved.client_id, approved.fingerprint, may_delete=lambda: True))
        self.assertEqual(crm.list_clients(), [other])
        self.assertEqual(crm.resolve_client_identity('Synthetic Other'), other_identity)
        self.assertEqual(ET.parse(self.path).findtext('facts/fact'), 'Synthetic fact')

    def test_single_and_batch_creation_share_uuid_collision_checks(self):
        crm = ClientManager()
        other = ClientManager()
        ids = [UUID(f'00000000-0000-4000-8000-{number:012}') for number in range(1, 4)]
        with patch('client_identity.uuid4', side_effect=[ids[0], ids[0], ids[1], ids[1], ids[2]]):
            self.run_contending_writers(
                lambda: crm.add_client('Synthetic A'),
                lambda: other.add_clients_batch([{'name': 'Synthetic B', 'id': str(ids[0])},
                                                {'name': 'Synthetic C'}]),
                crm, '_load_root',
            )
        clients = ET.parse(self.path).findall('clients/client')
        self.assertEqual([c.get('id') for c in clients], [str(identifier) for identifier in ids])
        self.assertTrue(all('id' not in client for client in crm.list_clients()))

    def test_identity_survives_rename_and_recreation_gets_a_new_id(self):
        crm = ClientManager()
        self.assertNotIn('id', crm.add_client('Synthetic Client'))
        first = crm.resolve_client_identity(' synthetic  CLIENT ')
        self.assertEqual(UUID(first.client_id).version, 4)
        self.assertEqual(str(UUID(first.client_id)), first.client_id)
        self.assertIsNone(crm.resolve_client_identity('Synthetic'))
        updated = crm.update_client('Synthetic Client', client_name='Renamed Client', id='ignored')
        self.assertNotIn('id', updated)
        renamed = crm.get_client_identity(first.client_id)
        self.assertEqual(renamed.client_id, first.client_id)
        self.assertNotEqual(renamed.fingerprint, first.fingerprint)
        crm.delete_client('Renamed Client')
        crm.add_client('Renamed Client')
        self.assertIsNone(crm.get_client_identity(first.client_id))
        self.assertNotEqual(crm.resolve_client_identity('Renamed Client').client_id, first.client_id)

    def test_legacy_and_ambiguous_identity_fails_closed_without_mutating(self):
        identifier = '550e8400-e29b-41d4-a716-446655440000'
        self.path.write_text(f'''<memory><properties/><towns/><clients>
          <client><name>Legacy Client</name></client>
          <client id="malformed"><name>Invalid Client</name></client>
          <client id="{identifier}"><name>Duplicate Client</name></client>
          <client id="{identifier.upper()}"><name>Alias Client</name></client>
          <client><name>A Client</name></client>
          <client><name>a  client</name></client>
        </clients></memory>''')
        before = self.path.read_bytes()
        crm = ClientManager()
        self.assertEqual(crm.get_client('Legacy Client')['name'], 'Legacy Client')
        for name in ('Legacy Client', 'Invalid Client', 'Duplicate Client', 'Alias Client', 'A Client'):
            with self.subTest(name=name), self.assertRaises(ClientIdentityError):
                crm.resolve_client_identity(name)
        for key in (identifier, 'Legacy Client'):
            with self.assertRaises(ClientIdentityError):
                crm.get_client_identity(key)
        self.assertEqual(self.path.read_bytes(), before)
        crm.update_client('Legacy Client', notes='Updated synthetic notes')
        self.assertIsNone(ET.parse(self.path).find('clients/client').get('id'))

    def test_fingerprint_includes_persisted_data_and_ignores_indentation(self):
        source = '<client id="example" custom="x"><name>Example</name><status>active</status><notes> note </notes><email>a@example.com</email><extra>value</extra></client>'
        first = record_fingerprint(ET.fromstring(source))
        indented = ET.fromstring(source)
        ET.indent(indented)
        self.assertEqual(record_fingerprint(indented), first)
        for old, new in (('example"', 'new-id"'), ('custom="x"', 'custom="y"'),
                         ('Example', 'Other'), ('active', 'paused'), (' note ', 'note'),
                         ('a@example.com', 'b@example.com'), ('value', 'changed')):
            with self.subTest(field=old):
                self.assertNotEqual(record_fingerprint(ET.fromstring(source.replace(old, new))), first)

    def test_backfill_dry_run_backup_apply_and_concurrent_creation(self):
        identifier = '550e8400-e29b-41d4-a716-446655440000'
        self.path.write_text(f'''<memory keep="root"><properties/><towns/><clients>
          <client id="{identifier}"><name>Existing Client</name></client>
          <client keep="client"><name>Legacy Client</name><extra keep="field">Value</extra></client>
        </clients><history keep="history"/></memory>''')
        original = self.path.read_bytes()
        report = self.backfill(self.path)
        self.assertEqual((report.total, report.valid, report.missing, report.assigned), (2, 1, 1, 0))
        self.assertEqual(set(self.root.iterdir()), {self.path})
        self.assertEqual(self.path.read_bytes(), original)
        crm = ClientManager()
        self.run_contending_writers(lambda: self.backfill(self.path, apply=True),
                                    lambda: crm.add_client('Concurrent Client'),
                                    maintenance, '_verified_backup')
        backups = list(self.root.glob('.crm-identity-backup-*.xml'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertEqual(crm.resolve_client_identity('Existing Client').client_id, identifier)
        self.assertEqual(len({crm.resolve_client_identity(c['name']).client_id for c in crm.list_clients()}), 3)
        root = ET.parse(self.path).getroot()
        self.assertEqual(root.get('keep'), 'root')
        self.assertEqual(root.find('clients/client/extra').get('keep'), 'field')
        self.assertEqual(root.find('history').get('keep'), 'history')
        after = self.path.read_bytes()
        self.assertEqual(self.backfill(self.path, apply=True).assigned, 0)
        self.assertEqual(self.path.read_bytes(), after)
        self.assertEqual(list(self.root.glob('.crm-identity-backup-*.xml')), backups)

    def test_maintenance_rejects_production_eligible_paths_and_aliases_in_both_modes(self):
        external_dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        external = external_dir / 'external.xml'
        original = b'<memory><clients><client><name>Synthetic Client</name></client></clients></memory>'
        external.write_bytes(original)
        alias = self.root / 'external-alias.xml'
        alias.symlink_to(external)
        directory_alias = self.root / 'external-directory'
        directory_alias.symlink_to(external_dir, target_is_directory=True)
        hardlink = self.root / 'external-hardlink.xml'
        with patch('app_config.BASE_DIR', self.root.parent):
            validate_production_memory(external)
        os.link(external, hardlink)
        for mode in ('development', 'testing'):
            for path in (external, alias, directory_alias / external.name, hardlink):
                for apply in (False, True):
                    with (self.subTest(mode=mode, path=path.name, apply=apply),
                          patch.dict(os.environ, {'APP_ENV': mode}),
                          patch.object(maintenance, '_inspect') as inspect,
                          self.assertRaises(ConfigurationError)):
                        self.backfill(path, apply=apply)
                    inspect.assert_not_called()
        self.assertEqual(external.read_bytes(), original)
        self.assertFalse(list(self.root.parent.rglob('*.crm-lock')))
        self.assertFalse(list(self.root.parent.rglob('.crm-identity-backup-*.xml')))
        self.assertEqual(set(external_dir.iterdir()), {external})

    def test_failed_backup_verification_removes_artifact_without_persisting(self):
        self.path.write_text('<memory><clients><client><name>Synthetic Client</name></client></clients></memory>')
        original = self.path.read_bytes()
        fsync = os.fsync

        def corrupt_backup(fd):
            self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o600)
            os.pwrite(fd, b'!', 0)
            fsync(fd)

        with (patch.object(maintenance.os, 'fsync', side_effect=corrupt_backup),
              patch.object(maintenance, 'write_memory') as persist):
            with self.assertRaisesRegex(ClientIdentityError, 'Backup verification failed'):
                self.backfill(self.path, apply=True)
            persist.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(list(self.root.glob('.crm-identity-backup-*.xml')))
        self.assertEqual(self.backfill(self.path, apply=True).assigned, 1)

    def test_uuid_collision_exhaustion_releases_lock_without_partial_writes(self):
        existing = UUID('550e8400-e29b-41d4-a716-446655440000')
        candidate = UUID('550e8400-e29b-41d4-a716-446655440001')
        self.path.write_text(f'<memory><properties/><towns/><clients>'
                             f'<client id="{existing}"><name>Existing</name></client>'
                             '<client><name>Legacy</name></client></clients></memory>')
        crm = ClientManager()
        original = self.path.read_bytes()
        cases = (
            (lambda: crm.add_client('Single'), [existing] * 32),
            (lambda: crm.add_clients_batch([{'name': 'Batch A'}, {'name': 'Batch B'}]),
             [candidate] * 33),
            (lambda: self.backfill(self.path, apply=True), [existing] * 32),
        )
        for operation, values in cases:
            with (patch('client_identity.uuid4', side_effect=values) as generate,
                  self.assertRaisesRegex(ClientIdentityError, 'Could not allocate a unique client ID')):
                operation()
            self.assertEqual(generate.call_count, len(values))
            self.assertEqual(self.path.read_bytes(), original)
            self.assertFalse(list(self.root.glob('.crm-identity-backup-*.xml')))
            with patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
                with storage.memory_write_transaction(self.path):
                    pass
        crm.add_client('Single')
        crm.add_clients_batch([{'name': 'Batch A'}, {'name': 'Batch B'}])
        self.assertEqual(self.backfill(self.path, apply=True).assigned, 1)

    def test_fingerprint_preserves_nested_whitespace_and_persisted_nodes(self):
        identifier = '550e8400-e29b-41d4-a716-446655440000'
        body = '<name>Synthetic</name><notes> <b>A</b> <b>B</b> </notes><extra> </extra><!--old--><?crm old?>'

        def fingerprint(body, attributes='custom="1"', inherited=''):
            self.path.write_text(f'<memory {inherited}><properties/><towns/><clients>'
                                 f'<client id="{identifier}" {attributes}>{body}</client></clients></memory>')
            return ClientManager().get_client_identity(identifier).fingerprint

        first = fingerprint(body, 'custom="1" second="2"')
        self.assertEqual(first, fingerprint(body, 'second="2" custom="1"'))
        first = fingerprint(body)
        for old, new in (('</b> <b>', '</b><b>'), ('<extra> </extra>', '<extra/>'),
                         ('<!--old-->', '<!--new-->'), ('<?crm old?>', '<?crm new?>')):
            self.assertNotEqual(first, fingerprint(body.replace(old, new)))
        for inherited in ('', 'xml:space="preserve"'):
            attributes = 'xml:space="preserve"' if not inherited else 'custom="1"'
            self.assertNotEqual(fingerprint(body, attributes, inherited),
                                fingerprint('\n  ' + body, attributes, inherited))

    def test_backfill_rejects_bad_ids_and_production_before_writes(self):
        identifier = '550e8400-e29b-41d4-a716-446655440000'
        self.path.write_text(f'''<memory><clients>
          <client id="{identifier}"/><client id="{identifier}"/><client id=""/><client/>
        </clients></memory>''')
        original = self.path.read_bytes()
        report = self.backfill(self.path)
        self.assertEqual((report.total, report.valid, report.missing, report.malformed, report.duplicate),
                         (4, 0, 1, 1, 2))
        with self.assertRaisesRegex(ClientIdentityError, 'malformed or duplicate'):
            self.backfill(self.path, apply=True)
        with (patch.dict(os.environ, {'APP_ENV': 'production'}),
              patch.object(maintenance, 'resolve_memory_path') as resolve):
            for apply in (False, True):
                with self.assertRaisesRegex(ClientIdentityError, 'disabled in Production'):
                    self.backfill(self.path, apply=apply)
            resolve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(list(self.root.glob('.crm-identity-backup-*.xml')))
        with patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
            with storage.memory_write_transaction(self.path):
                pass

    def test_backfill_replace_failure_keeps_backup_and_releases_lock(self):
        self.path.write_text('<memory><clients><client><name>Synthetic Client</name></client></clients></memory>')
        original = self.path.read_bytes()
        with (patch.object(maintenance, '_verified_backup', side_effect=OSError('Synthetic backup failure')),
              patch.object(maintenance, 'write_memory') as persist):
            with self.assertRaises(OSError):
                self.backfill(self.path, apply=True)
            persist.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)
        with patch.object(storage.os, 'replace', side_effect=OSError('Synthetic failure')):
            with self.assertRaises(OSError):
                self.backfill(self.path, apply=True)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual([p.read_bytes() for p in self.root.glob('.crm-identity-backup-*.xml')], [original])
        with patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
            with storage.memory_write_transaction(self.path):
                pass

    def test_concurrent_duplicate_client_is_rejected_after_first_commit(self):
        a, b = ClientManager(), ClientManager()

        def duplicate():
            with self.assertRaisesRegex(ValueError, 'already exists'):
                b.add_client(' synthetic   CLIENT ')

        self.run_contending_writers(lambda: a.add_client('Synthetic Client'),
                                    duplicate, a, '_load_root')
        root = ET.parse(self.path).getroot()
        self.assertEqual(root.tag, 'memory')
        self.assertEqual([node.text for node in root.findall('clients/client/name')], ['Synthetic Client'])

    def test_concurrent_client_and_legacy_property_writes_keep_both_changes(self):
        crm = ClientManager()
        self.run_contending_writers(lambda: crm.add_client('Synthetic Client'),
                                    lambda: append_property('Synthetic Address', '1', '1', '1', 'Synthetic Town'),
                                    crm, '_load_root')
        self.assertEqual(crm.list_clients()[0]['name'], 'Synthetic Client')
        self.assertEqual(load_properties()[0]['address'], 'synthetic address')

    def test_cross_process_legacy_writer_waits_for_client_commit(self):
        crm = ClientManager()
        # The child installs the same audit hook before loading any application code.
        script = """
from run_safe_tests import install_safety_guard
install_safety_guard()
import crm_storage
from memory_manager import append_fact

flock = crm_storage.fcntl.flock
reported = False
def report_contention(fd, operation):
    global reported
    try:
        return flock(fd, operation)
    except BlockingIOError:
        if not reported:
            print('contended', flush=True)
            reported = True
        raise

crm_storage.fcntl.flock = report_contention
append_fact('Synthetic child fact')
"""
        load = crm._load_root
        child = None

        def pause():
            nonlocal child
            root = load()
            alias = self.root / 'alias.xml'
            alias.symlink_to(self.path)
            env = {key: os.environ[key] for key in ('PATH', 'HOME', 'TMPDIR') if key in os.environ}
            env.update(APP_ENV='testing', CRM_MEMORY_PATH=str(alias))
            child = subprocess.Popen([sys.executable, '-B', '-c', script], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertTrue(select.select([child.stdout], [], [], 4)[0], 'Child did not report contention')
            self.assertEqual(child.stdout.readline().strip(), 'contended')
            return root

        try:
            with patch.object(crm, '_load_root', side_effect=pause):
                crm.add_client('Synthetic parent client')
            _, error = child.communicate(timeout=8)
            self.assertEqual(child.returncode, 0, error)
        finally:
            if child is not None:
                if child.poll() is None:
                    child.kill()
                child.communicate()
        self.assertEqual(crm.list_clients()[0]['name'], 'Synthetic parent client')
        self.assertIn('<fact>Synthetic child fact</fact>', load_memory())
        self.assertFalse((self.root / ('alias.xml' + storage.LOCK_SUFFIX)).exists())

    def test_initializer_and_first_legacy_write_serialize_without_nested_acquisition(self):
        import memory_manager

        self.run_contending_writers(lambda: append_fact('Synthetic first fact'),
                                    lambda: ClientManager().add_client('Synthetic first client'),
                                    memory_manager, '_read_memory')
        root = ET.parse(self.path).getroot()
        self.assertEqual(root.tag, 'memory')
        self.assertEqual(root.findtext('facts/fact'), 'Synthetic first fact')
        self.assertEqual(root.findtext('clients/client/name'), 'Synthetic first client')
        self.assertEqual(set(root.find('clients/client').attrib), {'id'})
        self.assertEqual(len(root.findall('clients')), 1)

    def test_lock_timeout_does_not_load_xml_and_lock_survives(self):
        crm = ClientManager()
        inode = self.lock.stat().st_ino
        with (storage.memory_write_transaction(self.path),
              patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0.1),
              patch.object(storage, 'monotonic', side_effect=[10, 10, 10.05, 10.05, 10.11]),
              patch.object(storage, 'sleep') as wait,
              patch.object(crm, '_load_root') as load):
            with self.assertRaisesRegex(TimeoutError, 'CRM storage lock'):
                crm.add_client('Synthetic blocked client')
            load.assert_not_called()
            wait.assert_called()
        crm.add_client('Synthetic unblocked client')
        self.assertEqual(self.lock.stat().st_ino, inode)
        self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o600)

    def test_exceptions_and_replace_failure_release_lock_and_preserve_xml(self):
        crm = ClientManager()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'Synthetic failure'):
            with storage.memory_write_transaction(self.path):
                raise ValueError('Synthetic failure')
        with patch.object(storage.os, 'replace', side_effect=OSError('Synthetic replace failure')):
            with self.assertRaisesRegex(OSError, 'Synthetic replace failure'):
                crm.add_client('Synthetic failed client')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(self.root.iterdir()), {self.path, self.lock})
        crm.add_client('Synthetic retry client')
        self.assertEqual(len(crm.list_clients()), 1)

    def test_production_writers_reject_invalid_xml_under_the_lock(self):
        with patch.dict(os.environ, {'APP_ENV': 'production'}):
            for invalid in (b'<memory>', b'<other/>'):
                with self.subTest(xml=invalid):
                    self.path.write_bytes(b'<memory/>')
                    crm = ClientManager()
                    self.path.write_bytes(invalid)
                    inode = self.path.stat().st_ino
                    for mutate in (lambda: crm.add_client('Synthetic Client'),
                                   lambda: append_fact('Synthetic fact')):
                        with (patch.object(storage.os, 'replace') as replace,
                              patch('client_manager.create_memory_file') as create_client,
                              patch('memory_manager.create_memory_file') as create_legacy):
                            with self.assertRaises(ConfigurationError):
                                mutate()
                            replace.assert_not_called()
                            create_client.assert_not_called()
                            create_legacy.assert_not_called()
                        self.assertEqual(self.path.read_bytes(), invalid)
                        self.assertEqual(self.path.stat().st_ino, inode)
                        with patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
                            with storage.memory_write_transaction(self.path):
                                pass

    def test_offline_guard_checks_relative_opens_against_directory_descriptor(self):
        script = """
import os
from run_safe_tests import ROOT, install_safety_guard

install_safety_guard()
directory_fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
try:
    try:
        # No create flag, so an audit regression cannot leave a checkout file.
        fd = os.open('synthetic-offline-rejected.crm-lock', os.O_WRONLY, dir_fd=directory_fd)
    except RuntimeError as error:
        assert str(error) == 'Tests may write only temporary files'
    else:
        os.close(fd)
        raise AssertionError('Relative write open escaped the audit guard')
finally:
    os.close(directory_fd)
"""
        env = {key: os.environ[key] for key in ('PATH', 'HOME', 'TMPDIR') if key in os.environ}
        result = subprocess.run([sys.executable, '-B', '-c', script], env=env,
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unsafe_lock_paths_fail_closed_without_touching_other_files(self):
        victim = self.root / 'synthetic-target'
        victim.write_text('Synthetic contents')
        for kind in ('symlink', 'hard link', 'fifo', 'nonempty', 'permissive'):
            with self.subTest(kind=kind):
                if kind == 'symlink':
                    self.lock.symlink_to(victim)
                elif kind == 'hard link':
                    os.link(victim, self.lock)
                elif kind == 'fifo':
                    os.mkfifo(self.lock, 0o600)
                else:
                    self.lock.write_text('Synthetic lock contents' if kind == 'nonempty' else '')
                    self.lock.chmod(0o600 if kind == 'nonempty' else 0o644)
                try:
                    with self.assertRaisesRegex(RuntimeError, 'CRM storage lock'):
                        ClientManager()
                    self.assertFalse(self.path.exists())
                    self.assertEqual(victim.read_text(), 'Synthetic contents')
                    if kind == 'nonempty':
                        self.assertEqual(self.lock.read_text(), 'Synthetic lock contents')
                finally:
                    self.lock.unlink()

    def test_unsupported_platform_fails_closed(self):
        with patch.object(storage, 'fcntl', None):
            with self.assertRaisesRegex(RuntimeError, 'requires POSIX'):
                ClientManager()
        self.assertFalse(self.path.exists())
        self.assertFalse(self.lock.exists())
