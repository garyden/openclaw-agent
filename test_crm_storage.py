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

import crm_storage as storage
from app_config import ConfigurationError
from client_manager import ClientManager
from memory_manager import append_fact, append_property, load_memory, load_properties


class CRMStorageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / 'memory.xml'
        self.lock = self.root / ('memory.xml' + storage.LOCK_SUFFIX)
        self.enterContext(patch.dict(os.environ, {
            'APP_ENV': 'testing', 'CRM_MEMORY_PATH': str(self.path),
        }))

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
        self.assertEqual(root.find('clients/client').attrib, {})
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
