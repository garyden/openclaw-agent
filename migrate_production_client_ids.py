"""Inspect or explicitly migrate client UUIDs in the configured Production store."""
import argparse
from dataclasses import asdict, dataclass
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import sys
from xml.parsers import expat

from app_config import read_app_env, validate_production_memory
from backfill_client_ids import _verified_backup
from client_identity import client_id_counts, new_client_id, parse_memory_xml, uuid_key
from crm_storage import (
    LOCK_SUFFIX, ReplacementDurabilityError, memory_write_transaction, sync_directory, write_memory,
)


class MigrationError(RuntimeError):
    """A fixed, safe-to-report migration failure category."""


PUBLIC_ERRORS = frozenset({
    'invalid_arguments', 'invalid_production_target', 'unsafe_production_permissions',
    'ambiguous_xml_offsets', 'unsupported_xml_encoding', 'unsupported_xml_dtd',
    'unsupported_crm_structure', 'post_replacement_uncertain', 'replacement_outcome_uncertain',
    'pre_replacement_failed_original_verified',
})


@dataclass(frozen=True)
class IdentityCounts:
    total: int
    valid: int
    missing: int
    malformed: int
    duplicate: int


def _production_target(explicit: str) -> Path:
    configured = os.environ.get('CRM_MEMORY_PATH', '')
    if read_app_env() != 'production' or not configured or explicit != configured:
        raise MigrationError('invalid_production_target')
    path = Path(explicit)
    if (not path.is_absolute() or str(path) != explicit or path.resolve(strict=True) != path
            or path.name.endswith(LOCK_SUFFIX)):
        raise MigrationError('invalid_production_target')
    validate_production_memory(path, validate_xml=False)
    file_info = path.lstat()
    parent_info = path.parent.lstat()
    if (not stat.S_ISREG(file_info.st_mode) or file_info.st_nlink != 1
            or not stat.S_ISDIR(parent_info.st_mode)
            or file_info.st_uid != os.geteuid() or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(file_info.st_mode) != 0o600
            or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise MigrationError('unsafe_production_permissions')
    return path


def _opening_tag_end(content: bytes, start: int) -> int:
    """Return the insertion position before the closing delimiter of a start tag."""
    if content[start:start + 1] != b'<':
        raise MigrationError('ambiguous_xml_offsets')
    quote = None
    for position in range(start + 1, len(content)):
        byte = content[position]
        if quote is not None:
            if byte == quote:
                quote = None
        elif byte in (ord('"'), ord("'")):
            quote = byte
        elif byte == ord('>'):
            return position - 1 if content[position - 1] == ord('/') else position
        elif byte == ord('<'):
            break
    raise MigrationError('ambiguous_xml_offsets')


def _client_offsets(content: bytes) -> list[tuple[int, str | None]]:
    # Decode strictly before Expat, which otherwise auto-detects other encodings.
    content.decode('utf-8-sig')
    if b'\0' in content:
        raise MigrationError('unsupported_xml_encoding')

    parser = expat.ParserCreate(namespace_separator='\x1f')
    stack = []
    records = []

    def declaration(version, encoding, standalone):
        if version != '1.0' or (encoding and encoding.lower() != 'utf-8'):
            raise MigrationError('unsupported_xml_encoding')

    def reject_dtd(*args):
        raise MigrationError('unsupported_xml_dtd')

    def start(name, attrs):
        stack.append(name)
        if len(stack) == 1 and name != 'memory':
            raise MigrationError('unsupported_crm_structure')
        if stack == ['memory', 'clients', 'client']:
            offset = _opening_tag_end(content, parser.CurrentByteIndex)
            if records and offset <= records[-1][0]:
                raise MigrationError('ambiguous_xml_offsets')
            records.append((offset, attrs.get('id')))

    def end(name):
        stack.pop()

    parser.XmlDeclHandler = declaration
    parser.StartDoctypeDeclHandler = reject_dtd
    parser.EntityDeclHandler = reject_dtd
    parser.ExternalEntityRefHandler = reject_dtd
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(content, True)
    return records


def _inspect(content: bytes):
    offsets = _client_offsets(content)
    clients = parse_memory_xml(BytesIO(content)).getroot().findall('clients/client')
    ids = [client.get('id') for client in clients]
    if ids != [identifier for _, identifier in offsets]:
        raise MigrationError('ambiguous_xml_offsets')
    counts = client_id_counts(clients)
    missing = ids.count(None)
    malformed = sum(identifier is not None and uuid_key(identifier) != identifier for identifier in ids)
    duplicate = sum(counts[identifier] > 1 for identifier in ids
                    if identifier is not None and uuid_key(identifier) == identifier)
    return offsets, IdentityCounts(len(ids), len(ids) - missing - malformed - duplicate,
                                   missing, malformed, duplicate)


def _verified_candidate(original: bytes, offsets: list[tuple[int, str | None]]) -> bytes:
    used_ids = {identifier for _, identifier in offsets if identifier is not None}
    expected_ids = []
    insertions = {}
    chunks = []
    cursor = 0
    for position, identifier in offsets:
        if identifier is None:
            identifier = new_client_id(used_ids)
            used_ids.add(identifier)
            addition = f' id="{identifier}"'.encode('ascii')
            insertions[position] = addition
            chunks.extend((original[cursor:position], addition))
            cursor = position
        expected_ids.append(identifier)
    candidate = b''.join((*chunks, original[cursor:]))

    candidate_offsets, counts = _inspect(candidate)
    if counts.valid != len(expected_ids) or [value for _, value in candidate_offsets] != expected_ids:
        raise MigrationError('candidate_verification_failed')
    recovered = []
    delta = cursor = 0
    for (position, _), (candidate_position, _) in zip(offsets, candidate_offsets, strict=True):
        addition = insertions.get(position, b'')
        start = position + delta
        delta += len(addition)
        if candidate_position != position + delta or candidate[start:candidate_position] != addition:
            raise MigrationError('candidate_verification_failed')
        if addition:
            recovered.append(candidate[cursor:start])
            cursor = candidate_position
    if b''.join((*recovered, candidate[cursor:])) != original:
        raise MigrationError('candidate_verification_failed')
    return candidate


def migrate_client_ids(target: str, *, apply: bool = False) -> IdentityCounts:
    path = _production_target(target)
    if not apply:
        return _inspect(path.read_bytes())[1]

    replaced = False
    try:
        with memory_write_transaction(path):
            counts, replaced = _apply_locked(_production_target(target), target)
    except Exception:
        if replaced:
            raise MigrationError('post_replacement_uncertain') from None
        raise
    return counts


def _apply_locked(path: Path, target: str) -> tuple[IdentityCounts, bool]:
    original = path.read_bytes()
    offsets, counts = _inspect(original)
    if counts.malformed or counts.duplicate or not counts.missing:
        return counts, False

    replaced = False
    try:
        candidate = _verified_candidate(original, offsets)
        _verified_backup(path, original)
        sync_directory(path.parent)
        if _production_target(target) != path or path.read_bytes() != original:
            raise MigrationError('source_changed')
        write_memory(path, candidate, production=True, durable=True)
        replaced = True
        if path.read_bytes() != candidate:
            raise MigrationError('post_replacement_uncertain')
    except ReplacementDurabilityError:
        raise MigrationError('post_replacement_uncertain') from None
    except Exception:
        if replaced:
            raise MigrationError('post_replacement_uncertain') from None
        try:
            unchanged = path.read_bytes() == original
        except Exception:
            raise MigrationError('replacement_outcome_uncertain') from None
        if not unchanged:
            raise MigrationError('replacement_outcome_uncertain') from None
        raise MigrationError('pre_replacement_failed_original_verified') from None
    return IdentityCounts(counts.total, counts.total, 0, 0, 0), True


class MigrationArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise MigrationError('invalid_arguments')


def main(argv=None) -> int:
    try:
        parser = MigrationArgumentParser(description=__doc__)
        parser.add_argument('--target', required=True)
        parser.add_argument('--apply', action='store_true')
        args = parser.parse_args(argv)
        counts = migrate_client_ids(args.target, apply=args.apply)
        print(json.dumps(asdict(counts), sort_keys=True))
        return int(bool(counts.malformed or counts.duplicate))
    except MigrationError as error:
        category = error.args[0] if len(error.args) == 1 and type(error.args[0]) is str else None
        print(category if category in PUBLIC_ERRORS else 'migration_rejected', file=sys.stderr)
    except Exception:
        print('migration_rejected', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
