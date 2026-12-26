"""Transport-independent claim for a process-local client lookup request."""
from dataclasses import dataclass


@dataclass(frozen=True, repr=False)
class PendingClientLookup:
    token: str
    choices: tuple[tuple[str, str], ...]
    expires_at: float
    armed: bool = False
    preview_message_id: int | None = None


def claim_lookup(requests, key, token, choice, *, now, preview_message_id=None):
    """Validate and consume synchronously. None as choice means cancellation."""
    request = requests.get(key)
    if (request is None or request.token != token or request.expires_at <= now
            or (choice is not None and not request.armed)
            or (preview_message_id is not None
                and (not request.armed or request.preview_message_id != preview_message_id))):
        return "unavailable", None
    if choice is not None and choice not in range(1, len(request.choices) + 1):
        return "invalid_choice", None
    del requests[key]
    return "claimed", request
