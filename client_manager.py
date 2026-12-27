from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
import os
import re
import xml.etree.ElementTree as ET
from difflib import get_close_matches
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from app_config import excel_sync_environment, read_app_env, resolve_memory_path, validate_production_memory
from client_identity import (
    ClientIdentity, ClientIdentityError, client_id_counts, identity_for, new_client_id,
    parse_memory_xml, uuid_key,
)
from crm_storage import create_memory_file, memory_write_transaction, write_memory

if TYPE_CHECKING:
    from excel_sync import MergePlan, SnapshotRow

VALID_STATUSES = {
    "new_lead",
    "active",
    "touring",
    "offer_submitted",
    "closed",
    "paused",
}


# Exact aliases only: mixed, negated, or uncertain statuses must be clarified.
STATUS_ALIASES = {
    '新线索': 'new_lead', '新線索': 'new_lead', '新客户': 'new_lead', '新客戶': 'new_lead',
    'lead': 'new_lead',
    '活跃': 'active', '活躍': 'active', '跟进中': 'active', '跟進中': 'active',
    '正在跟进': 'active', '正在跟進': 'active', 'actively following up': 'active',
    '看房中': 'touring', '看房': 'touring', '正在看房': 'touring',
    '带看中': 'touring', '帶看中': 'touring', 'viewing': 'touring', 'viewing homes': 'touring',
    '已报价': 'offer_submitted', '已報價': 'offer_submitted',
    '已出价': 'offer_submitted', '已出價': 'offer_submitted',
    '已提交报价': 'offer_submitted', '已提交報價': 'offer_submitted',
    'submitted offer': 'offer_submitted',
    '已成交': 'closed', '成交': 'closed', 'deal closed': 'closed',
    '暂停': 'paused', '暫停': 'paused', '已暂停': 'paused', '已暫停': 'paused',
    '暂缓': 'paused', '暫緩': 'paused', 'on hold': 'paused',
}


def normalize_client_status(status: Any) -> Optional[str]:
    """Return a canonical status or None; never infer intent from substrings."""
    if not isinstance(status, str):
        return None
    key = ' '.join(re.sub(r'[_-]+', ' ', status.casefold()).split())
    canonical = key.replace(' ', '_')
    if canonical in VALID_STATUSES:
        return canonical
    return STATUS_ALIASES.get(key)


CLIENT_FIELDS = [
    "name",
    "email",
    "phone",
    "address",
    "budget",
    "areas",
    "requirements",
    "status",
    "notes",
    "birthday",
    "last_contact",
    "next_followup",
]

DEFAULT_CLIENT = {
    "name": "",
    "email": "",
    "phone": "",
    "address": "",
    "budget": "",
    "areas": "",
    "requirements": "",
    "status": "new_lead",
    "notes": "",
    "birthday": "",
    "last_contact": "",
    "next_followup": "",
}

FIELD_ALIASES = {
    "name": "name",
    "client": "name",
    "client_name": "name",

    "email": "email",
    "mail": "email",

    "phone": "phone",
    "mobile": "phone",
    "tel": "phone",

    "address": "address",

    "budget": "budget",
    "price_range": "budget",
    "max_budget": "budget",

    "areas": "areas",
    "area": "areas",
    "locations": "areas",
    "location": "areas",
    "towns": "areas",

    "requirements": "requirements",
    "requirement": "requirements",
    "needs": "requirements",
    "criteria": "requirements",

    "status": "status",
    "stage": "status",

    "notes": "notes",
    "note": "notes",
    "comments": "notes",

    "birthday": "birthday",
    "birthdate": "birthday",

    "last_contact": "last_contact",
    "lastcontact": "last_contact",

    "next_followup": "next_followup",
    "nextfollowup": "next_followup",
    "followup": "next_followup",
    "next_follow_up": "next_followup",
}


class ExcelSyncError(RuntimeError):
    """The Excel batch was rejected before replacement."""


class ExcelSyncOutcomeUncertain(ExcelSyncError):
    """Replacement may have occurred. Inspect the store before any new plan."""


class ClientManager:
    """
    Simple XML-based CRM manager for MVP use.

    Features:
    - CRUD client storage
    - XML persistence
    - simple validation
    - easy text parsing for Telegram-style input
    """

    def __init__(self, xml_path: str | Path | None = None) -> None:
        self._production = read_app_env() == 'production'
        self.xml_path = str(resolve_memory_path(explicit_path=xml_path))
        if not self._production:
            self._ensure_memory_file()

    # ============================================================
    # Public structured API
    # ============================================================

    def add_client(
        self,
        name: str,
        email: str = "",
        phone: str = "",
        address: str = "",
        budget: str = "",
        areas: str = "",
        requirements: str = "",
        status: str = "new_lead",
        notes: str = "",
        birthday: str = "",
        last_contact: str = "",
        next_followup: str = "",
    ) -> Dict[str, Any]:
        name = name.strip()
        if not name:
            raise ValueError("Client name is required.")

        status = self._normalize_status(status)

        with memory_write_transaction(Path(self.xml_path)):
            root = self._load_root()
            clients_node = self._get_or_create_clients_node(root)

            if self._find_client_element(clients_node, name) is not None:
                raise ValueError(f"Client '{name}' already exists.")

            client_data = {
                "name": name,
                "email": email.strip(),
                "phone": phone.strip(),
                "address": address.strip(),
                "budget": budget.strip(),
                "areas": areas.strip(),
                "requirements": requirements.strip(),
                "status": status,
                "notes": notes.strip(),
                "birthday": birthday.strip(),
                "last_contact": last_contact.strip(),
                "next_followup": next_followup.strip(),
            }

            client_id = new_client_id(client_id_counts(root.findall("clients/client")))
            client_el = ET.SubElement(clients_node, "client", id=client_id)
            self._write_client_fields(client_el, client_data)
            self._save_root(root)

            return client_data

    def get_client(self, name: str) -> Optional[Dict[str, Any]]:
        name = name.strip()
        if not name:
            return None

        root = self._load_root()
        clients_node = self._get_or_create_clients_node(root)
        client_el = self._find_unique_client_element(clients_node, name)

        if client_el is None:
            return None

        return self._element_to_client_dict(client_el)

    def suggest_client_name(self, name: str) -> Optional[str]:
        target = self._normalize_name(name)
        if not target:
            return None

        clients = self.list_clients()
        normalized_to_display = {
            self._normalize_name(client.get("name", "")): client.get("name", "").strip()
            for client in clients
            if client.get("name", "").strip()
        }

        matches = get_close_matches(
            target,
            list(normalized_to_display.keys()),
            n=1,
            cutoff=0.8,
        )
        if not matches:
            return None

        return normalized_to_display[matches[0]]

    def list_clients(self) -> List[Dict[str, Any]]:
        root = self._load_root()
        clients_node = self._get_or_create_clients_node(root)

        clients = [
            self._element_to_client_dict(client_el)
            for client_el in clients_node.findall("client")
        ]

        return sorted(clients, key=lambda x: x.get("name", "").lower())

    def update_client(self, name: str, **fields: Any) -> Dict[str, Any]:
        target_name = name.strip()
        if not target_name:
            raise ValueError("Client name is required.")

        if not fields:
            raise ValueError("No update fields provided.")

        with memory_write_transaction(Path(self.xml_path)):
            root = self._load_root()
            clients_node = self._get_or_create_clients_node(root)
            client_el = self._find_unique_client_element(clients_node, target_name)

            if client_el is None:
                raise ValueError(f"Client '{target_name}' not found.")

            normalized_fields = self._normalize_input_fields(fields)

            for key in normalized_fields:
                if key not in CLIENT_FIELDS:
                    raise ValueError(f"Invalid client field: '{key}'")

            new_name = str(normalized_fields.get("name", target_name)).strip()
            if not new_name:
                raise ValueError("Client name cannot be empty.")

            if self._normalize_name(new_name) != self._normalize_name(target_name):
                existing = self._find_client_element(clients_node, new_name)
                if existing is not None:
                    raise ValueError(f"Client '{new_name}' already exists.")

            if "status" in normalized_fields:
                normalized_fields["status"] = self._normalize_status(str(normalized_fields["status"]))

            current_data = self._element_to_client_dict(client_el)

            for key, value in normalized_fields.items():
                current_data[key] = "" if value is None else str(value).strip()

            self._write_client_fields(client_el, current_data)
            self._save_root(root)

            return current_data

    def delete_client(self, name: str) -> bool:
        target_name = name.strip()
        if not target_name:
            return False

        with memory_write_transaction(Path(self.xml_path)):
            root = self._load_root()
            clients_node = self._get_or_create_clients_node(root)
            client_el = self._find_unique_client_element(clients_node, target_name)

            if client_el is None:
                return False

            clients_node.remove(client_el)
            self._save_root(root)
            return True

    def add_clients_batch(self, clients: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Validate all clients, then persist the complete batch in one atomic save."""
        with memory_write_transaction(Path(self.xml_path)):
            root = self._load_root()
            clients_node = self._get_or_create_clients_node(root)
            prepared = []
            batch_names = set()

            for raw_client in clients:
                data = DEFAULT_CLIENT.copy()
                data.update(self._normalize_input_fields(raw_client))
                data["name"] = data["name"].strip()
                if not data["name"]:
                    raise ValueError("Client name is required.")
                data["status"] = self._normalize_status(data["status"] or "new_lead")

                name_key = self._normalize_name(data["name"])
                if name_key in batch_names or self._find_client_element(clients_node, data["name"]) is not None:
                    raise ValueError(f"Client '{data['name']}' already exists.")
                batch_names.add(name_key)
                prepared.append(data)

            used_ids = set(client_id_counts(root.findall("clients/client")))
            for data in prepared:
                client_id = new_client_id(used_ids)
                used_ids.add(client_id)
                client_el = ET.SubElement(clients_node, "client", id=client_id)
                self._write_client_fields(client_el, data)

            if prepared:
                self._save_root(root)
            return prepared

    def _require_excel_sync_environment(self) -> None:
        environment = excel_sync_environment()
        if environment is None or self._production != (environment == "production"):
            raise ExcelSyncError("Excel synchronization is unavailable in this environment.")
        if self._production:
            configured = Path(os.getenv("CRM_MEMORY_PATH", "").strip())
            if not configured.is_absolute() or configured.resolve() != Path(self.xml_path):
                raise ExcelSyncError("The configured CRM store has changed. Restart before using Excel synchronization.")

    def _excel_sync_snapshot(self, root):
        from excel_sync import SnapshotRow

        if root.tag != "memory":
            raise ExcelSyncError("Invalid CRM XML root for Excel synchronization.")
        records = root.findall("clients/client")
        counts = client_id_counts(records)
        by_id = {}
        rows = []
        for record in records:
            client_id = record.get("id")
            if not client_id or uuid_key(client_id) != client_id or counts[client_id] != 1:
                raise ExcelSyncError("Excel synchronization requires valid, unique client UUIDs.")
            fields = {}
            for node in record:
                if node.tag in CLIENT_FIELDS:
                    if node.tag in fields or len(node):
                        raise ExcelSyncError("Excel synchronization found an ambiguous client field.")
                    fields[node.tag] = node.text or ""
            by_id[client_id] = record
            rows.append(SnapshotRow(client_id, tuple(fields.get(field, "") for field in CLIENT_FIELDS)))
        return by_id, tuple(rows)

    def _serialize_excel_sync(self, root: ET.Element) -> bytes:
        original = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        # Literal CRs in element text and tails would be normalized by the XML
        # parser. Character references preserve the existing parsed values.
        content = original.replace(b"\r", b"&#13;") + b"\n"
        round_trip = parse_memory_xml(BytesIO(content)).getroot()
        if ET.tostring(round_trip, encoding="utf-8", xml_declaration=True) != original:
            raise ExcelSyncError("Excel synchronization XML would change on re-read.")
        return content

    def read_excel_sync_snapshot(self) -> tuple[SnapshotRow, ...]:
        """Read canonical UUIDs and exact field text from a single XML snapshot."""
        try:
            self._require_excel_sync_environment()
            return self._excel_sync_snapshot(self._load_root())[1]
        except ExcelSyncError:
            raise
        except Exception:
            raise ExcelSyncError("Could not read the Excel synchronization snapshot.") from None

    def apply_excel_merge_plan(self, plan: MergePlan, *, may_apply: Callable[[], bool]) -> tuple[int, int]:
        """Apply an approved plan once per call. Return updated and added counts."""
        from excel_sync import WorkbookError, validate_merge_duplicates, validate_merge_plan

        replacement_possible = False

        def before_replace():
            nonlocal replacement_possible
            if may_apply() is not True:
                raise ExcelSyncError("Excel synchronization authorization was revoked.")
            self._require_excel_sync_environment()
            replacement_possible = True

        try:
            self._require_excel_sync_environment()
            validate_merge_plan(plan)
            if not callable(may_apply):
                raise ExcelSyncError("Excel synchronization requires an authorization check.")
            if not plan.updates and not plan.new_clients:
                return 0, 0
            path = Path(self.xml_path)
            with memory_write_transaction(path):
                root = self._load_root()
                records, snapshot = self._excel_sync_snapshot(root)
                for update in plan.updates:
                    record = records.get(update.client_id)
                    if record is None:
                        raise ExcelSyncError("Excel synchronization target is missing.")
                    for change in update.fields:
                        if (record.findtext(change.field) or "") != change.expected:
                            raise ExcelSyncError("Excel synchronization target has changed.")
                validate_merge_duplicates(plan, snapshot)

                for update in plan.updates:
                    record = records[update.client_id]
                    for change in update.fields:
                        node = record.find(change.field)
                        if node is None:
                            node = ET.SubElement(record, change.field)
                        node.text = change.value
                if plan.new_clients:
                    parent = self._get_or_create_clients_node(root)
                    used_ids = set(records)
                    for values in plan.new_clients:
                        client_id = new_client_id(used_ids)
                        used_ids.add(client_id)
                        record = ET.SubElement(parent, "client", id=client_id)
                        self._write_client_fields(record, dict(zip(CLIENT_FIELDS, values, strict=True)))
                content = self._serialize_excel_sync(root)
                write_memory(path, content, production=self._production, durable=True, before_replace=before_replace)
            return len(plan.updates), len(plan.new_clients)
        except Exception as error:
            if replacement_possible:
                raise ExcelSyncOutcomeUncertain(
                    "Excel synchronization replacement may have occurred. Verify the CRM before retrying."
                ) from None
            if isinstance(error, ExcelSyncError):
                raise
            if isinstance(error, WorkbookError):
                raise ExcelSyncError(str(error)) from None
            if isinstance(error, TimeoutError):
                raise ExcelSyncError("Excel synchronization lock timed out.") from None
            raise ExcelSyncError("Excel synchronization failed before replacement.") from None

    def resolve_client_identity(self, name: str) -> ClientIdentity | None:
        """Internal lookup by exact normalized name, without prefix fallback."""
        target = self._normalize_name(name)
        if not target:
            return None
        root = self._load_root()
        matches = [(parent, client) for parent in root.findall("clients")
                   for client in parent.findall("client")
                   if self._normalize_name(client.findtext("name")) == target]
        if len(matches) > 1:
            raise ClientIdentityError("Client name is ambiguous")
        return self._identity_from_match(root, matches)

    def get_client_identity(self, client_id: str) -> ClientIdentity | None:
        """Internal lookup by canonical UUIDv4 only, without name fallback."""
        root = self._load_root()
        return self._identity_from_match(root, self._match_client_id(root, client_id))

    def read_voice_lookup(self, name: str, *, include_candidates: bool = False) -> tuple[dict | None, list[dict]]:
        """Read an exact report and optionally name/identity rows from one XML snapshot."""
        records = self._load_root().findall("clients/client")
        key = self._normalize_name(name)
        matching = [record for record in records
                    if self._normalize_name(record.findtext("name")) == key]
        report = None
        if len(matching) == 1 and (matching[0].findtext("name") or "").strip() == name:
            report = self._element_to_client_dict(matching[0])
            if not include_candidates:
                return report, []

        counts = client_id_counts(records)
        candidates = []
        for record in records:
            client_id = record.get("id")
            valid = client_id is not None and uuid_key(client_id) == client_id and counts[client_id] == 1
            candidates.append({"name": (record.findtext("name") or "").strip(),
                               "client_id": client_id if valid else None})
        return report, candidates

    def read_selected_client(self, client_id: str, display_name: str) -> dict | None:
        """Read a selected report by unique canonical UUID and reviewed name only."""
        matches = self._match_client_id(self._load_root(), client_id)
        if len(matches) != 1:
            return None
        _, record = matches[0]
        if record.get("id") != client_id or (record.findtext("name") or "").strip() != display_name:
            return None
        return self._element_to_client_dict(record)

    def _match_client_id(self, root, client_id):
        if not client_id or uuid_key(client_id) != client_id:
            raise ClientIdentityError("Invalid client ID")
        return [(parent, client) for parent in root.findall("clients")
                for client in parent.findall("client") if uuid_key(client.get("id")) == client_id]

    def _identity_from_match(self, root, matches) -> ClientIdentity | None:
        if not matches:
            return None
        parent, client = matches[0]
        return identity_for(client, client_id_counts(root.findall("clients/client")),
                            ancestors=(root, parent))

    def delete_client_if_unchanged(
        self, client_id: str, expected_fingerprint: str, *, may_delete: Callable[[], bool],
    ) -> bool:
        """Validate and remove the exact approved client under the shared write lock."""
        with memory_write_transaction(Path(self.xml_path)):
            root = self._load_root()
            matches = self._match_client_id(root, client_id)
            identity = self._identity_from_match(root, matches)
            if identity is None or identity.fingerprint != expected_fingerprint:
                return False
            parent, client = matches[0]
            if not may_delete():
                return False
            parent.remove(client)
            self._save_root(root)
            return True

    def format_client_report(self, client: Dict[str, Any], lang: str = "en") -> str:
        if not client:
            return "Client not found."

        if (lang or "en").lower() == "zh":
            return self._format_client_report_zh(client)

        return self._format_client_report_en(client)

    # ============================================================
    # Easy input API
    # ============================================================

    def parse_client_text(self, text: str) -> Dict[str, str]:
        """
        Parse easy client input text into a clean field dict.

        Supported formats:

        1) Multi-line:
            name: John Smith
            phone: 1234567890
            email: john@example.com

        2) One-line:
            name=John Smith; phone=1234567890; email=john@example.com
        """
        if not text or not text.strip():
            raise ValueError("Input text is empty.")

        raw = text.strip()

        if "\n" in raw:
            pairs = self._parse_multiline_pairs(raw)
        else:
            pairs = self._parse_singleline_pairs(raw)

        if not pairs:
            raise ValueError("Could not parse any valid client fields.")

        normalized = self._normalize_input_fields(pairs)

        if "status" in normalized and normalized["status"]:
            normalized["status"] = self._normalize_status(normalized["status"])

        return normalized

    def add_client_from_text(self, text: str) -> Dict[str, Any]:
        parsed = self.parse_client_text(text)

        name = parsed.get("name", "").strip()
        if not name:
            raise ValueError("Client name is required. Please include 'name:' or 'name='.")

        client_data = DEFAULT_CLIENT.copy()
        client_data.update(parsed)

        return self.add_client(
            name=client_data["name"],
            email=client_data["email"],
            phone=client_data["phone"],
            address=client_data["address"],
            budget=client_data["budget"],
            areas=client_data["areas"],
            requirements=client_data["requirements"],
            status=client_data["status"],
            notes=client_data["notes"],
            birthday=client_data["birthday"],
            last_contact=client_data["last_contact"],
            next_followup=client_data["next_followup"],
        )

    def update_client_from_text(self, name: str, text: str) -> Dict[str, Any]:
        parsed = self.parse_client_text(text)

        if not parsed:
            raise ValueError("No valid fields found to update.")

        return self.update_client(name, **parsed)

    # ============================================================
    # Internal helpers
    # ============================================================

    def _ensure_memory_file(self) -> None:
        path = Path(self.xml_path)
        with memory_write_transaction(path, create_parent=True):
            if not path.exists() and create_memory_file(path):
                return

            try:
                tree = parse_memory_xml(self.xml_path)
                root = tree.getroot()

                changed = False
                for section in ("properties", "towns", "clients"):
                    if root.find(section) is None:
                        ET.SubElement(root, section)
                        changed = True

                if changed:
                    self._save_tree(tree)

            except ET.ParseError as exc:
                raise ValueError(f"Invalid XML file: {self.xml_path}") from exc

    def _load_root(self) -> ET.Element:
        if self._production:
            validate_production_memory(Path(self.xml_path))
        return parse_memory_xml(self.xml_path).getroot()

    def _save_root(self, root: ET.Element) -> None:
        tree = ET.ElementTree(root)
        self._save_tree(tree)

    def _save_tree(self, tree: ET.ElementTree) -> None:
        write_memory(Path(self.xml_path), self._serialize_root(tree.getroot()),
                     production=self._production)

    def _serialize_root(self, root: ET.Element) -> bytes:
        self._indent_xml(root)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"

    def _get_or_create_clients_node(self, root: ET.Element) -> ET.Element:
        clients_node = root.find("clients")
        if clients_node is None:
            clients_node = ET.SubElement(root, "clients")
        return clients_node

    def _find_client_element(self, clients_node: ET.Element, name: str) -> Optional[ET.Element]:
        target = self._normalize_name(name)
        for client_el in clients_node.findall("client"):
            name_el = client_el.find("name")
            if name_el is not None and self._normalize_name(name_el.text or "") == target:
                return client_el
        return None

    def _find_unique_client_element(self, clients_node: ET.Element, name: str) -> Optional[ET.Element]:
        exact = self._find_client_element(clients_node, name)
        if exact is not None:
            return exact

        target = self._normalize_name(name)
        if not target:
            return None

        matches = []
        for client_el in clients_node.findall("client"):
            name_el = client_el.find("name")
            candidate = self._normalize_name(name_el.text or "") if name_el is not None else ""
            if candidate.startswith(target + " "):
                matches.append(client_el)

        if len(matches) == 1:
            return matches[0]

        return None

    def _normalize_name(self, name: str) -> str:
        return " ".join((name or "").strip().lower().split())

    def _element_to_client_dict(self, client_el: ET.Element) -> Dict[str, Any]:
        data = DEFAULT_CLIENT.copy()
        for field in CLIENT_FIELDS:
            field_el = client_el.find(field)
            data[field] = (field_el.text or "").strip() if field_el is not None else data[field]

        data["status"] = data["status"] or "new_lead"
        return data

    def _write_client_fields(self, client_el: ET.Element, data: Dict[str, Any]) -> None:
        for field in CLIENT_FIELDS:
            field_el = client_el.find(field)
            if field_el is None:
                field_el = ET.SubElement(client_el, field)

            value = data.get(field, DEFAULT_CLIENT[field])
            field_el.text = "" if value is None else str(value).strip()

    def _normalize_status(self, status: str) -> str:
        normalized = normalize_client_status(status)
        if normalized not in VALID_STATUSES:
            raise ValueError(
                f"Invalid status '{status}'. Valid statuses: {', '.join(sorted(VALID_STATUSES))}"
            )
        return normalized

    def _normalize_input_fields(self, fields: Dict[str, Any]) -> Dict[str, str]:
        normalized: Dict[str, str] = {}

        for raw_key, raw_value in fields.items():
            key = self._canonical_field_name(str(raw_key))
            if not key:
                continue

            value = "" if raw_value is None else str(raw_value).strip()
            normalized[key] = value

        return normalized

    def _canonical_field_name(self, key: str) -> Optional[str]:
        clean_key = key.strip().lower()
        clean_key = clean_key.replace(" ", "_")
        clean_key = clean_key.replace("-", "_")

        return FIELD_ALIASES.get(clean_key)

    def _parse_multiline_pairs(self, text: str) -> Dict[str, str]:
        result: Dict[str, str] = {}

        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue

            if ":" in line:
                key, value = line.split(":", 1)
            elif "=" in line:
                key, value = line.split("=", 1)
            else:
                continue

            key = key.strip()
            value = value.strip()

            if key:
                result[key] = value

        return result

    def _parse_singleline_pairs(self, text: str) -> Dict[str, str]:
        """
        Parse one-line format like:
        name=John Smith; phone=123; email=a@b.com

        Also accepts commas as separators when fields are clearly key=value or key:value.
        """
        result: Dict[str, str] = {}

        parts = re.split(r"[;\n|]+", text)
        if len(parts) == 1:
            parts = re.split(r",(?=\s*[A-Za-z_][A-Za-z0-9_\- ]*\s*[:=])", text)

        for part in parts:
            part = part.strip()
            if not part:
                continue

            if ":" in part:
                key, value = part.split(":", 1)
            elif "=" in part:
                key, value = part.split("=", 1)
            else:
                continue

            key = key.strip()
            value = value.strip()

            if key:
                result[key] = value

        return result

    def _format_client_report_en(self, client: Dict[str, Any]) -> str:
        lines = [
            f"Client: {client.get('name', '')}",
            f"Status: {client.get('status', '')}",
            f"Email: {client.get('email', '') or '-'}",
            f"Phone: {client.get('phone', '') or '-'}",
            f"Address: {client.get('address', '') or '-'}",
            f"Budget: {client.get('budget', '') or '-'}",
            f"Areas: {client.get('areas', '') or '-'}",
            f"Requirements: {client.get('requirements', '') or '-'}",
            f"Birthday: {client.get('birthday', '') or '-'}",
            f"Last Contact: {client.get('last_contact', '') or '-'}",
            f"Next Follow-up: {client.get('next_followup', '') or '-'}",
            f"Notes: {client.get('notes', '') or '-'}",
        ]
        return "\n".join(lines)

    def _format_client_report_zh(self, client: Dict[str, Any]) -> str:
        status_map = {
            "new_lead": "新线索",
            "active": "活跃跟进",
            "touring": "带看中",
            "offer_submitted": "已提交报价",
            "closed": "已成交",
            "paused": "暂停",
        }

        lines = [
            f"客户: {client.get('name', '')}",
            f"状态: {status_map.get(client.get('status', ''), client.get('status', ''))}",
            f"邮箱: {client.get('email', '') or '-'}",
            f"电话: {client.get('phone', '') or '-'}",
            f"地址: {client.get('address', '') or '-'}",
            f"预算: {client.get('budget', '') or '-'}",
            f"区域: {client.get('areas', '') or '-'}",
            f"需求: {client.get('requirements', '') or '-'}",
            f"生日: {client.get('birthday', '') or '-'}",
            f"上次联系: {client.get('last_contact', '') or '-'}",
            f"下次跟进: {client.get('next_followup', '') or '-'}",
            f"备注: {client.get('notes', '') or '-'}",
        ]
        return "\n".join(lines)

    def _indent_xml(self, elem: ET.Element, level: int = 0) -> None:
        indent = "\n" + ("    " * level)
        child_indent = "\n" + ("    " * (level + 1))

        if len(elem):
            if not elem.text or not elem.text.strip():
                elem.text = child_indent
            for child in elem:
                self._indent_xml(child, level + 1)
            if not elem.tail or not elem.tail.strip():
                elem.tail = indent
        else:
            if level and (not elem.tail or not elem.tail.strip()):
                elem.tail = indent
