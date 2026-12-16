"""Offline tests for the Production-named migrator using temporary stores only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import stat
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from uuid import UUID

import backfill_client_ids as development
from client_identity import ClientIdentityError
import crm_storage as storage
import migrate_production_client_ids as migration


EXISTING = UUID('550e8400-e29b-41d4-a716-446655440000')
FIRST = UUID('550e8400-e29b-41d4-a716-446655440001')
SECOND = UUID('550e8400-e29b-41d4-a716-446655440002')
ORIGINAL = b'<memory><clients><client><name>Synthetic Client</name></client></clients></memory>'


class ProductionClientIDMigrationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / 'memory.xml'
        self.put(ORIGINAL)
        self.enterContext(patch.dict(os.environ, {
            'APP_ENV': 'production', 'CRM_MEMORY_PATH': str(self.path),
        }, clear=False))

    def put(self, content):
        self.path.write_bytes(content)
        self.path.chmod(0o600)

    def run_cli(self, *args):
        out, error = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(error):
            code = migration.main(list(args))
        return code, out.getvalue(), error.getvalue()

    def apply(self):
        return migration.migrate_client_ids(str(self.path), apply=True)

    def backups(self):
        return list(self.root.glob('.crm-identity-backup-*.xml'))

    def assert_unlocked(self):
        with patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
            with storage.memory_write_transaction(self.path):
                pass

    def test_dry_run_and_noop_do_not_write_xml_or_create_backup(self):
        code, output, error = self.run_cli('--target', str(self.path))
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(json.loads(output), dict(total=1, valid=0, missing=1, malformed=0, duplicate=0))
        self.assertEqual(set(self.root.iterdir()), {self.path})
        for content in (b'<memory/>', f'<memory><clients><client id="{EXISTING}"/></clients></memory>'.encode()):
            self.put(content)
            with patch.object(migration, 'write_memory') as write:
                self.assertEqual(self.apply().missing, 0)
                write.assert_not_called()
            self.assertEqual(self.path.read_bytes(), content)
            self.assertEqual(self.backups(), [])

    def test_cli_requires_exact_production_configuration_and_preserves_development_prohibition(self):
        for env in ({'APP_ENV': 'testing'}, {'APP_ENV': 'development'}, {'APP_ENV': ''},
                    {'CRM_MEMORY_PATH': ''}, {'CRM_MEMORY_PATH': str(self.root / 'other.xml')}):
            with self.subTest(env=env), patch.dict(os.environ, env):
                code, output, error = self.run_cli('--target', str(self.path))
                self.assertEqual((code, output), (1, ''))
                self.assertNotIn(str(self.root), error)
        self.assertEqual(self.run_cli(), (1, '', 'invalid_arguments\n'))
        with self.assertRaisesRegex(ClientIdentityError, 'disabled in Production'):
            development.backfill_client_ids(self.path)
        self.assertEqual(set(self.root.iterdir()), {self.path})

    def test_unsafe_targets_are_rejected_without_artifacts(self):
        alias = self.root / 'alias.xml'
        alias.symlink_to(self.path)
        directory_alias = self.root / 'alias-dir'
        directory_alias.symlink_to(self.root, target_is_directory=True)
        directory = self.root / 'directory.xml'
        directory.mkdir()
        for target in ('memory.xml', str(self.root / 'missing.xml'), str(directory), str(alias),
                       str(directory_alias / self.path.name), f'{self.root}/./memory.xml'):
            with self.subTest(target=target), patch.dict(os.environ, {'CRM_MEMORY_PATH': target}):
                self.assertEqual(self.run_cli('--target', target, '--apply')[0], 1)
        hardlink = self.root / 'hard.xml'
        os.link(self.path, hardlink)
        try:
            self.assertEqual(self.run_cli('--target', str(self.path))[0], 1)
        finally:
            hardlink.unlink()
        checkout_marker = self.root / '.git'
        checkout_marker.mkdir()
        self.assertEqual(self.run_cli('--target', str(self.path))[0], 1)
        checkout_marker.rmdir()
        for path, mode, restored in ((self.path, 0o644, 0o600), (self.root, 0o755, 0o700)):
            path.chmod(mode)
            try:
                self.assertEqual(self.run_cli('--target', str(self.path))[0], 1)
            finally:
                path.chmod(restored)
        with patch.object(migration.os, 'geteuid', return_value=os.geteuid() + 1):
            self.assertEqual(self.run_cli('--target', str(self.path))[0], 1)
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(self.backups(), [])
        self.assertFalse((self.root / 'memory.xml.crm-lock').exists())

    def test_exact_insertions_preserve_bom_crlf_metadata_and_unrelated_nodes(self):
        original = ('\ufeff<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
                    '<!-- before --><?meta before?><memory xmlns:p="urn:test">\r\n'
                    f'<clients><client id="{EXISTING}"><name>Existing</name></client>'
                    '<client label="a>b &amp; c"><name>合成客户</name><?meta within?></client>'
                    '<p:client/><wrapper><client/></wrapper></clients>\r\n'
                    '<clients><client test=\'a>b\' /></clients><other><client/></other>'
                    '</memory><?meta after?><!-- after -->\r\n').encode()
        self.put(original)
        verified = original.replace(b'<client label="a>b &amp; c">',
                                    f'<client label="a>b &amp; c" id="{FIRST}">'.encode())
        verified = verified.replace(b"<client test='a>b' />",
                                    f"<client test='a>b'  id=\"{SECOND}\"/>".encode())
        with patch('client_identity.uuid4', side_effect=[EXISTING, FIRST, FIRST, SECOND]):
            self.assertEqual(self.apply().valid, 3)
        self.assertEqual(self.path.read_bytes(), verified)
        backup, = self.backups()
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(self.apply().valid, 3)
        self.assertEqual(self.backups(), [backup])

    def test_invalid_xml_and_ids_never_replace(self):
        malformed_ids = b'<memory><clients><client id="synthetic-invalid"/></clients></memory>'
        duplicate_ids = f'<memory><clients><client id="{EXISTING}"/><client id="{EXISTING}"/></clients></memory>'.encode()
        for data in (b'<memory>', b'<other/>', b'<memory xmlns="urn:no"/>',
                     b'<?xml version="1.0" encoding="ISO-8859-1"?><memory/>',
                     '<memory/>'.encode('utf-16'), b'<!DOCTYPE memory><memory/>',
                     b'<!DOCTYPE memory [<!ENTITY v "value">]><memory>&v;</memory>',
                     malformed_ids, duplicate_ids):
            with self.subTest(data=data):
                self.put(data)
                for args in ((), ('--apply',)):
                    code, output, error = self.run_cli('--target', str(self.path), *args)
                    self.assertEqual(code, 1)
                    self.assertNotIn('synthetic-invalid', output + error)
                    if data in (malformed_ids, duplicate_ids):
                        self.assertEqual(json.loads(output)['malformed' if data == malformed_ids else 'duplicate'],
                                         1 if data == malformed_ids else 2)
                self.assertEqual(self.path.read_bytes(), data)
                self.assertEqual(self.backups(), [])

    def test_uuid_exhaustion_is_bounded_and_releases_lock(self):
        original = f'<memory><clients><client id="{EXISTING}"/><client/></clients></memory>'.encode()
        self.put(original)
        with patch('client_identity.uuid4', return_value=EXISTING) as generate:
            with self.assertRaisesRegex(migration.MigrationError, 'original_verified'):
                self.apply()
            self.assertEqual(generate.call_count, 32)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.backups(), [])
        self.assert_unlocked()

    def test_waiting_apply_reloads_after_cooperating_writer_and_timeout_changes_nothing(self):
        changed = b'<memory><clients><client/><client/></clients></memory>'
        contended = Event()
        flock = storage.fcntl.flock

        def observe(fd, operation):
            try:
                return flock(fd, operation)
            except BlockingIOError:
                contended.set()
                raise

        with storage.memory_write_transaction(self.path):
            with patch.object(storage, 'LOCK_TIMEOUT_SECONDS', 0):
                self.assertEqual(self.run_cli('--target', str(self.path), '--apply')[0], 1)
            self.assertEqual(self.path.read_bytes(), ORIGINAL)
            self.assertEqual(self.backups(), [])
        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(storage.fcntl, 'flock', side_effect=observe)):
            with storage.memory_write_transaction(self.path):
                worker = pool.submit(self.apply)
                self.assertTrue(contended.wait(3))
                storage.write_memory(self.path, changed, production=True)
            self.assertEqual(worker.result(timeout=8).valid, 2)
        backup, = self.backups()
        self.assertEqual(backup.read_bytes(), changed)

    def test_apply_revalidates_ownership_permissions_and_path_after_locking(self):
        transaction = storage.memory_write_transaction
        @contextmanager
        def change_permissions(path):
            with transaction(path):
                path.chmod(0o644)
                yield

        with patch.object(migration, 'memory_write_transaction', change_permissions):
            with self.assertRaisesRegex(migration.MigrationError, 'unsafe_production_permissions'):
                self.apply()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(self.backups(), [])

    def test_backup_creation_and_readback_failures_leave_original_and_no_backup(self):
        fsync = os.fsync

        def corrupt_backup(fd):
            os.pwrite(fd, b'!', 0)
            fsync(fd)

        failures = (
            patch('backfill_client_ids.tempfile.NamedTemporaryFile', side_effect=OSError('Synthetic create')),
            patch('backfill_client_ids.os.fsync', side_effect=corrupt_backup),
        )
        for failure in failures:
            with (failure, patch.object(storage.os, 'replace') as replace,
                  self.assertRaisesRegex(migration.MigrationError, 'original_verified')):
                self.apply()
            replace.assert_not_called()
            self.assertEqual(self.path.read_bytes(), ORIGINAL)
            self.assertEqual(self.backups(), [])
            self.assert_unlocked()

    def test_each_fsync_failure_has_correct_backup_and_replacement_outcome(self):
        fsync = os.fsync
        replace = os.replace
        for failed_call in range(1, 5):
            with self.subTest(failed_call=failed_call):
                self.put(ORIGINAL)
                for backup in self.backups():
                    backup.unlink()
                calls = 0

                def fail_selected_sync(fd):
                    nonlocal calls
                    calls += 1
                    if calls == failed_call:
                        raise OSError('Synthetic fsync failure')
                    fsync(fd)

                category = 'post_replacement_uncertain' if failed_call == 4 else 'original_verified'
                with (patch.object(storage.os, 'fsync', side_effect=fail_selected_sync),
                      patch.object(storage.os, 'replace', wraps=replace) as replace_file,
                      self.assertRaisesRegex(migration.MigrationError, category)):
                    self.apply()
                self.assertEqual(calls, failed_call)
                self.assertEqual(replace_file.call_count, int(failed_call == 4))
                self.assertEqual([p.read_bytes() for p in self.backups()],
                                 [] if failed_call == 1 else [ORIGINAL])
                if failed_call == 4:
                    self.assertEqual(migration.migrate_client_ids(str(self.path)).valid, 1)
                else:
                    self.assertEqual(self.path.read_bytes(), ORIGINAL)
                self.assertEqual(set(self.root.iterdir()),
                                 {self.path, self.root / 'memory.xml.crm-lock', *self.backups()})
                self.assert_unlocked()

    def test_replacement_failure_retains_verified_backup_and_does_not_retry(self):
        with (patch.object(storage.os, 'replace', side_effect=OSError('Synthetic replacement failure')) as replace,
              self.assertRaisesRegex(migration.MigrationError, 'original_verified')):
            self.apply()
        replace.assert_called_once()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual([p.read_bytes() for p in self.backups()], [ORIGINAL])
        self.assertEqual(set(self.root.iterdir()), {self.path, self.root / 'memory.xml.crm-lock', *self.backups()})
        self.assert_unlocked()

    def test_noncanonical_uuid_and_canonical_alias_collisions_are_rejected(self):
        for alias in (str(EXISTING).upper(), EXISTING.hex, '{' + str(EXISTING) + '}'):
            for include_canonical in (False, True):
                with self.subTest(alias=alias, include_canonical=include_canonical):
                    canonical = f'<client id="{EXISTING}"/>' if include_canonical else ''
                    original = f'<memory><clients>{canonical}<client id="{alias}"/><client/></clients></memory>'.encode()
                    self.put(original)
                    for flags in ((), ('--apply',)):
                        code, output, error = self.run_cli('--target', str(self.path), *flags)
                        self.assertEqual((code, error), (1, ''))
                        counts = json.loads(output)
                        self.assertEqual((counts['valid'], counts['missing'], counts['malformed'],
                                          counts['duplicate']), (0, 1, 1, int(include_canonical)))
                        self.assertNotIn(alias, output)
                        self.assertEqual(self.path.read_bytes(), original)
                    self.assertEqual(self.backups(), [])
                    self.assert_unlocked()

    def test_candidate_byte_verification_failure_precedes_backup_and_replacement(self):
        inspect = migration._inspect

        def corrupt_candidate_offset(data):
            offsets, counts = inspect(data)
            if data != ORIGINAL:
                offsets = [(position + 1, identifier) for position, identifier in offsets]
            return offsets, counts

        with (patch.object(migration, '_inspect', side_effect=corrupt_candidate_offset),
              patch.object(migration, '_verified_backup') as backup,
              patch.object(storage.os, 'replace') as replace):
            self.assertEqual(self.run_cli('--target', str(self.path), '--apply'),
                             (1, '', 'pre_replacement_failed_original_verified\n'))
        backup.assert_not_called()
        replace.assert_not_called()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(self.backups(), [])
        self.assert_unlocked()

    def test_unexpected_errors_are_sanitized_at_preflight_and_mutation_boundaries(self):
        private = f'Synthetic private client {self.path} {EXISTING}'
        for error in (TypeError(private), migration.MigrationError(private)):
            with patch.object(migration, '_inspect', side_effect=error):
                self.assertEqual(self.run_cli('--target', str(self.path)), (1, '', 'migration_rejected\n'))
        with patch.object(migration, '_verified_backup', side_effect=TypeError(private)):
            self.assertEqual(self.run_cli('--target', str(self.path), '--apply'),
                             (1, '', 'pre_replacement_failed_original_verified\n'))

        read = Path.read_bytes
        reads = 0

        def fail_verification(path):
            nonlocal reads
            if path == self.path:
                reads += 1
                if reads > 1:
                    raise TypeError(private)
            return read(path)

        with (patch.object(migration, '_verified_backup', side_effect=TypeError(private)),
              patch.object(Path, 'read_bytes', fail_verification)):
            self.assertEqual(self.run_cli('--target', str(self.path), '--apply'),
                             (1, '', 'replacement_outcome_uncertain\n'))
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(self.backups(), [])
        self.assert_unlocked()

    def test_replacement_that_completes_then_raises_is_uncertain_and_not_retried(self):
        real_replace = os.replace

        def replace_then_fail(source, target):
            real_replace(source, target)
            raise TypeError(f'Synthetic private error {target}')

        with patch.object(storage.os, 'replace', side_effect=replace_then_fail) as replace:
            self.assertEqual(self.run_cli('--target', str(self.path), '--apply'),
                             (1, '', 'replacement_outcome_uncertain\n'))
        replace.assert_called_once()
        self.assertEqual(migration.migrate_client_ids(str(self.path)).valid, 1)
        self.assertEqual([path.read_bytes() for path in self.backups()], [ORIGINAL])
        self.assert_unlocked()

    def test_unexpected_lock_exit_error_after_verified_replace_is_uncertain(self):
        transaction = storage.memory_write_transaction

        @contextmanager
        def fail_after_unlock(path):
            with transaction(path):
                yield
            raise TypeError(f'Synthetic private error {path}')

        with patch.object(migration, 'memory_write_transaction', fail_after_unlock):
            self.assertEqual(self.run_cli('--target', str(self.path), '--apply'),
                             (1, '', 'post_replacement_uncertain\n'))
        self.assertEqual(migration.migrate_client_ids(str(self.path)).valid, 1)
        self.assertEqual([path.read_bytes() for path in self.backups()], [ORIGINAL])
        self.assert_unlocked()

    def test_post_write_verification_failure_does_not_restore_or_retry(self):
        original_read = Path.read_bytes
        replace = os.replace
        replaced = False

        def record_replace(source, target):
            nonlocal replaced
            replace(source, target)
            replaced = True

        def fail_reread(path):
            if path == self.path and replaced:
                return b'Synthetic unexpected readback'
            return original_read(path)

        with (patch.object(Path, 'read_bytes', fail_reread),
              patch.object(storage.os, 'replace', side_effect=record_replace) as replace_file,
              self.assertRaisesRegex(migration.MigrationError, 'post_replacement_uncertain')):
            self.apply()
        replace_file.assert_called_once()
        self.assertEqual(migration.migrate_client_ids(str(self.path)).valid, 1)
        self.assertEqual([p.read_bytes() for p in self.backups()], [ORIGINAL])
        self.assert_unlocked()
