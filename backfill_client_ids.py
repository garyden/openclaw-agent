"""Inspect or explicitly backfill client UUIDs on a non-Production CRM store."""
import argparse
from dataclasses import asdict, dataclass
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET

from app_config import read_app_env, resolve_memory_path
from client_identity import ClientIdentityError, client_id_counts, new_client_id, parse_memory_xml, uuid_key
from crm_storage import memory_write_transaction, write_memory


@dataclass
class BackfillReport:
    total: int = 0
    valid: int = 0
    missing: int = 0
    malformed: int = 0
    duplicate: int = 0
    assigned: int = 0


def _verified_backup(path: Path, original: bytes) -> None:
    backup_path = None
    try:
        with tempfile.NamedTemporaryFile('w+b', prefix='.crm-identity-backup-', suffix='.xml',
                                         dir=path.parent, delete=False) as backup:
            backup_path = Path(backup.name)
            backup.write(original)
            backup.flush()
            os.fsync(backup.fileno())
            backup.seek(0)
            if backup.read() != original:
                raise ClientIdentityError('Backup verification failed')
    except BaseException:
        if backup_path is not None:
            backup_path.unlink(missing_ok=True)
        raise


def backfill_client_ids(path: str | Path, *, apply: bool = False) -> BackfillReport:
    app_env = read_app_env()
    if app_env == 'production':
        raise ClientIdentityError('Client ID maintenance is disabled in Production')
    # The general Testing resolver permits external temporary stores, which
    # could also qualify as Production. Require the checkout boundary here.
    target = resolve_memory_path({'APP_ENV': 'development'}, explicit_path=path)
    if app_env == 'testing' and not target.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise ClientIdentityError('Testing client ID maintenance requires a temporary checkout store')
    if not target.is_file():
        raise ClientIdentityError('Client ID maintenance requires an existing store')

    # Dry-run only reads the current atomically published document. Apply always
    # repeats inspection and verifies a backup while holding the writer lock.
    if apply:
        with memory_write_transaction(target):
            return _inspect(target, apply=True)
    return _inspect(target, apply=False)


def _inspect(path: Path, *, apply: bool) -> BackfillReport:
    original = path.read_bytes()
    tree = parse_memory_xml(BytesIO(original))
    clients = tree.getroot().findall('clients/client')
    counts = client_id_counts(clients)
    report = BackfillReport(total=len(clients))
    missing = []
    for client in clients:
        identifier = client.get('id')
        if identifier is None:
            report.missing += 1
            missing.append(client)
        elif uuid_key(identifier) != identifier:
            report.malformed += 1
        elif counts[identifier] > 1:
            report.duplicate += 1
        else:
            report.valid += 1

    if not apply:
        return report
    if report.malformed or report.duplicate:
        raise ClientIdentityError('Backfill refused because the store contains malformed or duplicate client IDs')
    if not missing:
        return report

    used_ids = set(counts)
    for client in missing:
        identifier = new_client_id(used_ids)
        used_ids.add(identifier)
        client.set('id', identifier)
    content = ET.tostring(tree.getroot(), encoding='utf-8', xml_declaration=True) + b'\n'
    _verified_backup(path, original)
    write_memory(path, content)
    report.assigned = len(missing)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path, help='Existing non-Production CRM XML store')
    parser.add_argument('--apply', action='store_true', help='Back up the store and assign missing IDs')
    args = parser.parse_args(argv)
    try:
        report = backfill_client_ids(args.path, apply=args.apply)
    except ClientIdentityError as exc:
        print(str(exc))
        return 1
    except (OSError, RuntimeError, ValueError, ET.ParseError):
        print('Client ID maintenance failed. Verify the store and its permissions.')
        return 1
    print(json.dumps(asdict(report), sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
