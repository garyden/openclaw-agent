"""Internal identities and snapshots for persisted client XML."""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from uuid import UUID, uuid4
import xml.etree.ElementTree as ET


@dataclass(frozen=True, repr=False)
class ClientIdentity:
    client_id: str
    fingerprint: str
    display_name: str


class ClientIdentityError(ValueError):
    """A sanitized failure to establish a unique client identity."""


def uuid_key(value: str | None) -> str | None:
    """Recognize UUIDv4 aliases for collision checks, even if they are noncanonical."""
    if value is None:
        return None
    try:
        identifier = UUID(value)
    except ValueError:
        return None
    return str(identifier) if identifier.version == 4 else None


def client_id_counts(clients):
    return Counter(key for client in clients if (key := uuid_key(client.get('id'))) is not None)


def new_client_id(used_ids) -> str:
    # Bound retries so a failing or mocked UUID generator cannot hold the lock forever.
    for _ in range(32):
        candidate = str(uuid4())
        if candidate not in used_ids:
            return candidate
    raise ClientIdentityError('Could not allocate a unique client ID')


def record_fingerprint(client: ET.Element, *, preserve_space=False) -> str:
    def snapshot(element, preserve_space):
        space = element.get('{http://www.w3.org/XML/1998/namespace}space')
        if space is not None:
            preserve_space = space != 'default'
        text = element.text or ''
        children = list(element)
        # Only the client container has a known element-only content model.
        # Nested fields may use whitespace between elements as data.
        indentation = (element is client and children and not preserve_space and not text.strip()
                       and all(not (child.tail or '').strip() for child in children))
        tag = ('element', element.tag) if isinstance(element.tag, str) else ('node', element.tag.__name__)
        return (tag, sorted(element.attrib.items()), '' if indentation else text,
                [(snapshot(child, preserve_space), '' if indentation else child.tail or '')
                 for child in children])

    payload = json.dumps(snapshot(client, preserve_space), ensure_ascii=True, separators=(',', ':'))
    return sha256(payload.encode('ascii')).hexdigest()


def identity_for(client, counts, *, ancestors=()) -> ClientIdentity:
    client_id = client.get('id')
    if client_id is None or uuid_key(client_id) != client_id or counts[client_id] != 1:
        raise ClientIdentityError('Client does not have a valid unique ID')
    preserve_space = False
    for ancestor in ancestors:
        space = ancestor.get('{http://www.w3.org/XML/1998/namespace}space')
        if space is not None:
            preserve_space = space != 'default'
    return ClientIdentity(client_id, record_fingerprint(client, preserve_space=preserve_space),
                          (client.findtext('name') or '').strip())


def parse_memory_xml(source) -> ET.ElementTree:
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    tree = ET.parse(source, parser=parser)
    if tree.getroot().tag != 'memory':
        raise ClientIdentityError('Invalid CRM XML root')
    return tree
