"""Run the reviewed offline suite; deliberately exclude side-effectful test_fetch.py.

Run with .venv-arm64/bin/python -B run_safe_tests.py.
"""
import os
from contextvars import ContextVar
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
TEMP_ROOT = Path(tempfile.gettempdir()).resolve()
RELATIVE_OPEN = ContextVar('relative_open', default=None)


def safety_guard(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
        raise RuntimeError('Network access is forbidden in the offline suite')
    if event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):
        name = os.fsdecode(args[0])
        relative_open = RELATIVE_OPEN.get()
        if relative_open is not None and name == relative_open[0]:
            path = relative_open[1].resolve()
        else:
            path = Path(name).resolve()
        temporary = path.is_relative_to(TEMP_ROOT) and not path.is_relative_to(ROOT)
        if not temporary and (path.suffix.lower() == '.xml' or path.name.startswith('.env')):
            raise RuntimeError('Production configuration or XML access is forbidden in tests')
        mode, flags = args[1], args[2]
        writing = (isinstance(mode, str) and any(c in mode for c in 'wax+')) or (
            isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        if writing and not temporary:
            raise RuntimeError('Tests may write only temporary files')


def install_safety_guard():
    # CPython's open audit event omits dir_fd. Resolve and check the descriptor
    # before allowing its relative path to be evaluated by the same policy.
    import fcntl

    original_open = os.open

    def guarded_open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is None or os.path.isabs(path):
            return original_open(path, flags, mode, dir_fd=dir_fd)
        if sys.platform == 'darwin':
            raw_directory = fcntl.fcntl(dir_fd, fcntl.F_GETPATH, bytes(1024)).split(b'\0', 1)[0]
        elif sys.platform == 'linux':
            raw_directory = os.readlink(f'/proc/self/fd/{dir_fd}')
        else:
            raise RuntimeError('Cannot verify the directory for a relative test open')
        directory = Path(os.fsdecode(raw_directory))
        if not directory.is_absolute() or not os.path.samestat(directory.stat(), os.fstat(dir_fd)):
            raise RuntimeError('Cannot verify the directory for a relative test open')
        name = os.fsdecode(path)
        context = RELATIVE_OPEN.set((name, directory / name))
        try:
            return original_open(name, flags, mode, dir_fd=dir_fd)
        finally:
            RELATIVE_OPEN.reset(context)

    sys.addaudithook(safety_guard)
    os.open = guarded_open


def main():
    sys.dont_write_bytecode = True
    install_safety_guard()
    # Load the real libraries before older tests try to install import stubs.
    import telegram.ext
    import openai
    names = [
        'test_agent_profile', 'test_bot_client_import', 'test_bot_daily_brief',
        'test_bot_email_draft', 'test_bot_safe_client_actions', 'test_bot_tour',
        'test_bot_voice_parser', 'test_client_importer', 'test_client_manager', 'test_excel_sync',
        'test_client_reference', 'test_crm_storage', 'test_production_client_id_migration',
        'test_daily_brief', 'test_email_generator', 'test_voice_transcription', 'test_chinese_name_matcher',
        'test_email_sender', 'test_tour', 'test_stabilization', 'test_crm_logging', 'test_natural_crm', 'test_followup_queries', 'test_telegram_crm_dispatch', 'test_voice_draft_diagnostics', 'test_environment_isolation',
    ]
    # No credentials inherited from the invoking shell.
    clean_env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR') if k in os.environ}
    clean_env['APP_ENV'] = 'testing'
    with patch.dict(os.environ, clean_env, clear=True):
        suite = unittest.defaultTestLoader.loadTestsFromNames(names)
        result = unittest.TextTestRunner(verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
