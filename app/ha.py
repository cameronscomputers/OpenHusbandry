"""Home Assistant client + Fernet token encryption (M6).

Token security (PLAN.md §3): the long-lived token is Fernet-encrypted at
rest. The Fernet key is generated on first use and stored in the data
volume (0600), so a volume backup keeps decryptable tokens and a
SECRET_KEY rotation (which only signs session cookies) never invalidates
a stored token.

All functions are synchronous: the poller job runs in an APScheduler
BackgroundScheduler thread, and the settings routes are plain ``def``
endpoints (FastAPI runs those in a worker threadpool, so blocking calls
do not stall the event loop).
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken  # noqa: F401 (InvalidToken re-exported for callers)

from .config import get_settings

logger = logging.getLogger("keeper.ha")

KEY_FILENAME = "ha_encryption.key"
REQUEST_TIMEOUT = 10.0


class HAError(Exception):
    """A Home Assistant call failed, with a message safe to show in the UI."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


_fernet_lock = threading.Lock()


def _fernet() -> Fernet:
    """Load the volume-stored Fernet key, generating it on first use (0600)."""
    path = Path(get_settings().data_dir) / KEY_FILENAME
    with _fernet_lock:
        if path.exists():
            return Fernet(path.read_bytes().strip())
        key = Fernet.generate_key()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(key)
        path.chmod(0o600)
        return Fernet(key)


def encrypt_token(plain: str) -> bytes:
    """Fernet-encrypt a plaintext token for storage in ha_settings."""
    return _fernet().encrypt(plain.encode("utf-8"))


def decrypt_token(ciphertext: bytes) -> str:
    """Decrypt a stored token. Raises ``InvalidToken`` if the key changed."""
    return _fernet().decrypt(ciphertext).decode("utf-8")


def _client(base_url: str, token: str) -> httpx.Client:
    return httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {token}"},
        timeout=REQUEST_TIMEOUT,
    )


def _raise_for_status(resp: httpx.Response) -> Any:
    """Parse a HA response; raise HAError on 401/4xx/5xx with a clear message."""
    try:
        data = resp.json()
    except ValueError:
        data = {"message": resp.text[:200]}
    if resp.status_code == 401:
        raise HAError("HA rejected the token (401 Unauthorized).", 401)
    if resp.status_code >= 400:
        detail = data.get("message") if isinstance(data, dict) else None
        raise HAError(
            f"HA returned HTTP {resp.status_code}" + (f": {detail}" if detail else ""),
            resp.status_code,
        )
    return data


def ha_info(base_url: str, token: str) -> dict:
    """GET /api/ — validates the token and reports the HA version.

    Newer HA releases include the version in the root response; older ones
    only say "API running", so ``version`` may be None (token is still
    valid if the call succeeds).
    """
    with _client(base_url, token) as client:
        data = _raise_for_status(client.get("/api/"))
    version = None
    if isinstance(data, dict):
        result = data.get("result")
        if isinstance(result, dict):
            version = result.get("version")
        if not version:
            version = data.get("version")
    return {"version": version}


def ha_states(base_url: str, token: str) -> list[dict]:
    """GET /api/states — every entity in one bulk call."""
    with _client(base_url, token) as client:
        data = _raise_for_status(client.get("/api/states"))
    if not isinstance(data, list):
        raise HAError("Unexpected /api/states response (expected a list).")
    return data


def ha_history_period(
    base_url: str,
    token: str,
    start_time: str,
    entity_id: str,
    end_time: str | None = None,
) -> list[dict]:
    """GET /api/history/period/<start> — one entity's history for a window.

    ``start_time``/``end_time`` are ISO-8601 UTC strings (HA's REST format).
    ``minimal_state_types`` skips attribute-only updates so the payload stays
    small enough to fetch one entity per request. HA only honors the *first*
    ``filter_entity_id`` param, so the caller issues one request per entity.

    Returns the flat list of state entries (each with ``entity_id``,
    ``state``, ``attributes``, ``last_changed``, ``last_updated``; newer HA
    versions omit the legacy ``started_at`` key). Empty list when the
    entity has no states in the window.
    """
    if not isinstance(entity_id, str) or not entity_id:
        raise HAError("ha_history_period requires a non-empty entity_id.")
    params: dict[str, Any] = {
        "minimal_state_types": "true",
        "filter_entity_id": entity_id,
    }
    if end_time:
        params["end_time"] = end_time
    with _client(base_url, token) as client:
        data = _raise_for_status(client.get(f"/api/history/period/{start_time}", params=params))
    if not isinstance(data, list):
        raise HAError("Unexpected /api/history/period response (expected a list).")
    # HA wraps the result in a list of groups (one per entity); with a
    # single filter_entity_id that's exactly one group — a flat list of
    # state entries in started_at order. Flatten defensively.
    entries: list[dict] = []
    for group in data:
        if not isinstance(group, list):
            continue
        entries.extend(group)
    return entries


def ha_notify_services(base_url: str, token: str) -> list[str]:
    """GET /api/services → sorted full service ids in the notify domain.

    HA has returned two shapes for this endpoint: a ``{domain: {service: ...}}``
    mapping (old) and a list of ``{"domain": ..., "services": {...}}`` objects
    (newer releases). Both are handled.
    """
    with _client(base_url, token) as client:
        data = _raise_for_status(client.get("/api/services"))
    services: dict = {}
    if isinstance(data, dict):
        raw = data.get("notify")
        if isinstance(raw, dict):
            services = raw
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and entry.get("domain") == "notify":
                raw = entry.get("services")
                if isinstance(raw, dict):
                    services = raw
                break
    return sorted(f"notify.{name}" for name in services)


def ha_notify_push(
    base_url: str,
    token: str,
    service: str,
    title: str,
    message: str,
    tag: str,
) -> None:
    """POST a notify.* service call.

    ``tag`` is the dedupe key: HA mobile-app notifications replace in place
    when the tag matches, so a recurring alert updates the existing
    notification instead of stacking a new one each poll.
    """
    domain, _, name = service.partition(".")
    if not domain or not name:
        raise HAError(f"Not a valid service id: {service!r}")
    payload = {"title": title, "message": message, "data": {"tag": tag}}
    with _client(base_url, token) as client:
        # HA 2026.x removed the "/call" suffix from the service-call endpoint
        # (POST /api/services/{domain}/{service}); a 404 there means an older
        # HA that still expects the legacy path, so fall back to it. A missing
        # service itself is a 400 on both, so the retry is only for the route.
        resp = client.post(f"/api/services/{domain}/{name}", json=payload)
        if resp.status_code == 404:
            resp = client.post(f"/api/services/{domain}/{name}/call", json=payload)
    _raise_for_status(resp)


def sensor_entities(states: list[dict]) -> list[dict]:
    """Project /api/states down to the entity-browser's safe surface.

    Only ``sensor.*`` entities, and only ``entity_id``/``friendly_name``/
    ``state``/``unit_of_measurement`` — no attributes, no config, no
    scenes (PLAN.md §3: the entity browser never exposes anything else).
    """
    out: list[dict] = []
    for entity in states:
        if not isinstance(entity, dict):
            continue
        entity_id = entity.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
            continue
        attributes = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
        state = entity.get("state", "")
        out.append(
            {
                "entity_id": entity_id,
                "friendly_name": attributes.get("friendly_name") or entity_id,
                "state": state if isinstance(state, str) else str(state),
                "unit": attributes.get("unit_of_measurement"),
            }
        )
    return out


def sensor_sort_key(mapping) -> tuple[int, str]:
    """Stable display order for an enclosure's sensors.

    Temperature first, then the thermostat (a ``temperature``-kind mapping
    displayed as "Thermostat" — or a dedicated ``thermostat`` kind), then
    humidity; anything else sorts last. Ties break alphabetically by
    entity_id so the order never jitters between renders.
    """
    name = (mapping.display_name or "").strip().lower()
    if mapping.kind == "humidity":
        rank = 2
    elif mapping.kind == "thermostat" or name == "thermostat":
        rank = 1
    elif mapping.kind == "temperature":
        rank = 0
    else:
        rank = 3
    return (rank, mapping.entity_id or "")
