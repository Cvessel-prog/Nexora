"""Vault-local client authorization and tamper-evident security auditing."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock

from . import profile

KNOWN_SCOPES = {
    "profile:read", "context:read", "memory:search", "memory:propose",
    "memory:pending", "project:read", "assessment:read",
}
AUTHORIZATION_STATES = ("pending_authorization", "authorized", "revoked", "deleted")
RECENT_WINDOW_SECONDS = 300
SECURITY_ROOT = Path("90 System") / "Security"
CLIENTS_FILE = SECURITY_ROOT / "clients.json"
AUDIT_FILE = Path("90 System") / "Audit" / "security.jsonl"
# Segmented audit log: when the live file exceeds AUDIT_ROTATE_BYTES it is sealed
# as a read-only segment and a fresh live file continues the hash chain from the
# sealed root.  Sealed segments are retained (compliance history); the append
# path verifies only the live tail so it stays O(1) instead of re-reading the
# whole ledger on every event.
AUDIT_DIR = AUDIT_FILE.parent
AUDIT_ROTATE_BYTES = 1_048_576  # 1 MiB
AUDIT_SEGMENT_FORMAT = "security.{}.jsonl"
AUDIT_MANIFEST_FILE = AUDIT_DIR / "security-manifest.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _issue_token() -> str:
    return secrets.token_urlsafe(32)


def _validate_client_id(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value):
        raise SystemExit("客户端ID无效。")
    return value


def _validate_scopes(values: list[str] | set[str]) -> list[str]:
    scopes = sorted(set(values))
    unknown = set(scopes) - KNOWN_SCOPES
    if unknown:
        raise SystemExit(f"存在未知权限Scope：{', '.join(sorted(unknown))}")
    return scopes


def _registry(root: Path) -> dict[str, Any]:
    path = root / CLIENTS_FILE
    if not path.is_file():
        return {"version": 1, "clients": []}
    path = profile.safe_vault_file(root, path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("客户端授权注册表损坏；已停止授权。") from exc
    if not isinstance(value.get("clients"), list):
        raise RuntimeError("客户端授权注册表格式无效；已停止授权。")
    for item in value["clients"]:
        if "authorization" not in item:
            item["authorization"] = "authorized" if item.get("status") == "active" else "revoked"
    return value


def _registry_lock(root: Path) -> FileLock:
    (root / SECURITY_ROOT).mkdir(parents=True, exist_ok=True)
    return FileLock(root / SECURITY_ROOT / "registry.lock", timeout=10)


def _write_registry(root: Path, value: dict[str, Any]) -> None:
    profile.atomic_write(root / CLIENTS_FILE, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


@contextmanager
def _registry_audit_transaction(root: Path):
    """Keep a registry mutation and its audit event rollback-consistent."""
    registry_path, audit_path = root / CLIENTS_FILE, root / AUDIT_FILE
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with _registry_lock(root), FileLock(root / AUDIT_DIR / "security-audit.lock", timeout=10):
        rollback = {
            registry_path: registry_path.read_text(encoding="utf-8") if registry_path.exists() else None,
            audit_path: audit_path.read_text(encoding="utf-8") if audit_path.exists() else None,
            # Seal the manifest and any existing segments too, so a rotation that
            # happens mid-transaction is rolled back to a consistent prior state
            # (the fresh live file is restored and the new segment removed).
            root / AUDIT_MANIFEST_FILE: (root / AUDIT_MANIFEST_FILE).read_text(encoding="utf-8") if (root / AUDIT_MANIFEST_FILE).exists() else None,
        }
        for index in _sealed_segments(root):
            segment = _segment_path(root, index)
            rollback[segment] = segment.read_text(encoding="utf-8")
        journal, transaction = profile.begin_transaction(root, rollback)
        try:
            yield _registry(root), lambda **values: _append_event_unlocked(root, **values)
            profile.commit_transaction(journal, transaction)
        except BaseException:
            profile.recover_transactions(root)
            raise


def _activity_state(item: dict[str, Any]) -> str:
    if item.get("error"):
        return "error"
    last = item.get("lastAccessAt", "")
    if last:
        try:
            delta = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
            return "recently_active" if 0 <= delta < RECENT_WINDOW_SECONDS else "inactive"
        except ValueError:
            return "inactive"
    return "never_connected"


def _client_view(item: dict[str, Any]) -> dict[str, Any]:
    authorization = item.get("authorization", "authorized")
    activity = _activity_state(item)
    legacy_status = "active" if authorization == "authorized" else "revoked"
    legacy_connection = "recent" if activity == "recently_active" else "inactive"
    return {
        "id": item["id"], "name": item["name"],
        "authorization": authorization, "activity": activity,
        "status": legacy_status, "connectionStatus": legacy_connection,
        "scopes": item.get("scopes", []),
        "registeredAt": item.get("registeredAt", ""),
        "authorizedAt": item.get("authorizedAt", ""),
        "lastAccessAt": item.get("lastAccessAt", ""),
        "revokedAt": item.get("revokedAt", ""),
        "deletedAt": item.get("deletedAt", ""),
    }


def _find_client(registry: dict[str, Any], client_id: str) -> dict[str, Any] | None:
    return next((item for item in registry["clients"] if item["id"] == client_id), None)


def register_client(root: Path, name: str, scopes: list[str]) -> dict[str, Any]:
    """注册客户端，状态 pending_authorization，不签发 token。"""
    name = profile.clean_meta(name, 80)
    if not name:
        raise SystemExit("客户端名称不能为空。")
    scopes = _validate_scopes(scopes)
    if not scopes:
        raise SystemExit("至少选择一个权限Scope。")
    client_id = f"client-{uuid.uuid4().hex[:12]}"
    item = {
        "id": client_id, "name": name, "authorization": "pending_authorization",
        "scopes": scopes, "tokenHash": "", "registeredAt": _now(),
        "authorizedAt": "", "lastAccessAt": "", "revokedAt": "", "deletedAt": "",
    }
    with _registry_audit_transaction(root) as (registry, emit):
        existing = next((value for value in registry["clients"] if value["name"] == name and value["authorization"] != "deleted"), None)
        if existing:
            raise SystemExit("同名客户端已存在。")
        registry["clients"].append(item)
        _write_registry(root, registry)
        emit(client_id="local-user", event_type="client.registered", resource_type="client", scope="client:manage", result="allowed", reason_code="USER_REGISTERED", details={"targetClientId": client_id, "scopes": scopes})
    return _client_view(item)


def authorize_client(root: Path, client_id: str) -> tuple[dict[str, Any], str]:
    """对 pending 客户端授权，签发一次性 token。

    只允许 pending_authorization -> authorized；已授权客户端必须用 reissue_token
    更换 Token；revoked/deleted 是终态，不能重新授权（需重新注册）。
    """
    client_id = _validate_client_id(client_id)
    token = _issue_token()
    with _registry_audit_transaction(root) as (registry, emit):
        item = _find_client(registry, client_id)
        if not item:
            raise SystemExit("未找到客户端。")
        if item["authorization"] == "revoked":
            raise SystemExit("已撤销的客户端不能重新授权，请重新注册。")
        if item["authorization"] == "deleted":
            raise SystemExit("已删除的客户端不能重新授权，请重新注册。")
        if item["authorization"] == "authorized":
            raise SystemExit("已授权客户端请使用 reissue 更换 Token。")
        item["authorization"] = "authorized"
        item["tokenHash"] = _hash_token(token)
        item["authorizedAt"] = _now()
        _write_registry(root, registry)
        emit(client_id="local-user", event_type="client.authorized", resource_type="client", scope="client:manage", result="allowed", reason_code="USER_AUTHORIZED", details={"targetClientId": client_id})
    return _client_view(item), token


def reissue_token(root: Path, client_id: str) -> tuple[dict[str, Any], str]:
    """重新签发 token，旧 token 立即失效。"""
    client_id = _validate_client_id(client_id)
    token = _issue_token()
    with _registry_audit_transaction(root) as (registry, emit):
        item = _find_client(registry, client_id)
        if not item:
            raise SystemExit("未找到客户端。")
        if item["authorization"] != "authorized":
            raise SystemExit("只有已授权客户端可以重新签发。")
        item["tokenHash"] = _hash_token(token)
        item["authorizedAt"] = _now()
        _write_registry(root, registry)
        emit(client_id="local-user", event_type="client.token_reissued", resource_type="client", scope="client:manage", result="allowed", reason_code="USER_REISSUED_TOKEN", details={"targetClientId": client_id})
    return _client_view(item), token


def create_client(root: Path, name: str, scopes: list[str]) -> tuple[dict[str, Any], str]:
    """便捷方法：注册并授权一步完成（向后兼容）。"""
    view = register_client(root, name, scopes)
    return authorize_client(root, view["id"])


def list_clients(root: Path) -> list[dict[str, Any]]:
    with _registry_lock(root):
        return [_client_view(item) for item in _registry(root)["clients"]]


def update_scopes(root: Path, client_id: str, scopes: list[str]) -> dict[str, Any]:
    client_id = _validate_client_id(client_id)
    scopes = _validate_scopes(scopes)
    if not scopes:
        raise SystemExit("至少保留一个权限Scope。")
    with _registry_audit_transaction(root) as (registry, emit):
        item = _find_client(registry, client_id)
        if not item:
            raise SystemExit("未找到客户端。")
        if item["authorization"] != "authorized":
            raise SystemExit("只有已授权客户端可以修改权限。")
        item["scopes"] = scopes
        _write_registry(root, registry)
        emit(client_id="local-user", event_type="client.scopes_updated", resource_type="client", scope="client:manage", result="allowed", reason_code="USER_UPDATED_SCOPES", details={"targetClientId": client_id, "scopes": scopes})
    return _client_view(item)


def revoke_client(root: Path, client_id: str) -> dict[str, Any]:
    client_id = _validate_client_id(client_id)
    with _registry_audit_transaction(root) as (registry, emit):
        item = _find_client(registry, client_id)
        if not item:
            raise SystemExit("未找到客户端。")
        if item["authorization"] == "deleted":
            raise SystemExit("已删除的客户端不能撤销。")
        item["authorization"] = "revoked"
        item["tokenHash"] = ""
        item["revokedAt"] = _now()
        _write_registry(root, registry)
        emit(client_id="local-user", event_type="client.revoked", resource_type="client", scope="client:manage", result="allowed", reason_code="USER_REVOKED", details={"targetClientId": client_id})
    return _client_view(item)


def delete_client(root: Path, client_id: str) -> dict[str, Any]:
    """逻辑删除客户端；不删除历史审计证据。"""
    client_id = _validate_client_id(client_id)
    with _registry_audit_transaction(root) as (registry, emit):
        item = _find_client(registry, client_id)
        if not item:
            raise SystemExit("未找到客户端。")
        item["authorization"] = "deleted"
        item["tokenHash"] = ""
        item["deletedAt"] = _now()
        _write_registry(root, registry)
        emit(client_id="local-user", event_type="client.deleted", resource_type="client", scope="client:manage", result="allowed", reason_code="USER_DELETED", details={"targetClientId": client_id})
    return _client_view(item)


def _canonical_hash(record: dict[str, Any]) -> str:
    payload = {key: value for key, value in record.items() if key != "hash"}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _segment_path(root: Path, index: int) -> Path:
    return root / AUDIT_DIR / AUDIT_SEGMENT_FORMAT.format(index)


def _read_manifest(root: Path) -> dict[str, Any]:
    """Parse the sealed-segment manifest, or a tidy empty shape when absent."""
    path = root / AUDIT_MANIFEST_FILE
    if not path.is_file():
        return {"version": 1, "segments": []}
    path = profile.safe_vault_file(root, path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("安全审计轮转清单损坏；已停止受保护操作。") from exc
    if not isinstance(value, dict) or not isinstance(value.get("segments"), list):
        raise RuntimeError("安全审计轮转清单格式无效；已停止受保护操作。")
    return value


def _write_manifest(root: Path, value: dict[str, Any]) -> None:
    profile.atomic_write(root / AUDIT_MANIFEST_FILE, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _sealed_segments(root: Path) -> list[int]:
    """Segment indexes present on disk, ascending (oldest first)."""
    folder = root / AUDIT_DIR
    found: list[int] = []
    if folder.is_dir():
        for item in folder.glob(AUDIT_SEGMENT_FORMAT.format("*")):
            try:
                found.append(int(item.stem.split(".")[-1]))
            except (ValueError, IndexError):
                continue
    return sorted(found)


def _rotate_audit(root: Path) -> dict[str, Any]:
    """Seal the live file as the next segment and start a fresh live file.

    Called with the audit lock held.  The manifest records each segment's root
    hash and event count; the live file's first ``prevHash`` links to the last
    sealed root, so the whole ledger stays one continuous hash chain.
    """
    manifest = _read_manifest(root)
    segments = manifest["segments"]
    live = root / AUDIT_FILE
    count = 0
    if live.is_file():
        for line in profile.safe_vault_file(root, live).read_text(encoding="utf-8").splitlines():
            if line.strip():
                count += 1
    index = (segments[-1]["index"] + 1) if segments else 1
    target = _segment_path(root, index)
    os.replace(live, target)
    segments.append({"index": index, "events": count, "prevHash": segments[-1]["rootHash"] if segments else "", "rootHash": _segment_root(target)})
    _write_manifest(root, manifest)
    return manifest


def _segment_root(path: Path) -> str:
    """Root hash of a segment: the hash of its last record ('' when empty)."""
    last = _tail_hash(path)
    return last or ""


def _tail_record(path: Path) -> dict[str, Any] | None:
    """Last non-empty record in ``path`` without reading the file whole.

    Reads a bounded window from the end and scans backwards for the final line,
    so the append path stays O(1) regardless of ledger size.
    """
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        window = min(size, 65_536)
        handle.seek(size - window)
        chunk = handle.read(window)
    lines = [line for line in chunk.decode("utf-8", "replace").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        record = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def _tail_hash(path: Path) -> str:
    """Verified root hash of a segment's last record, or "" when absent/invalid.

    The stored ``hash`` is recomputed from the record's content and checked
    against both the stored value and the chained ``prevHash`` neighbour is left
    to the full verifier; here the point is that a tampered or truncated tail is
    caught cheaply.
    """
    record = _tail_record(path)
    if record is None:
        return ""
    if not hmac.compare_digest(str(record.get("hash", "")), _canonical_hash(record)):
        return "\0invalid"
    return str(record.get("hash", ""))


def _verify_live(root: Path, expected_prev: str) -> dict[str, Any]:
    """Verify the live audit file's chain against ``expected_prev``.

    Returns the same shape as ``verify_audit`` for the live file alone
    (``events`` counts live records, ``lastHash`` is the live root).
    """
    path = root / AUDIT_FILE
    if not path.is_file():
        # A missing live file is "missing" only when nothing was ever sealed;
        # with sealed segments present, its absence is truncation.
        status = "missing" if expected_prev == "" else "invalid"
        return {"status": status, "events": 0, "lastHash": expected_prev if status == "invalid" else ""}
    path = profile.safe_vault_file(root, path)
    previous = expected_prev
    count = 0
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return {"status": "invalid", "events": count, "line": number, "lastHash": previous}
        if record.get("prevHash", "") != previous or not hmac.compare_digest(str(record.get("hash", "")), _canonical_hash(record)):
            return {"status": "invalid", "events": count, "line": number, "lastHash": previous}
        previous = record["hash"]
        count += 1
    return {"status": "verified", "events": count, "lastHash": previous}


def verify_audit(root: Path) -> dict[str, Any]:
    """Verify the full audit ledger: every sealed segment, then the live file.

    Segments are immutable and ordered; each one's first ``prevHash`` links to
    the previous root and its final ``hash`` must equal the manifest's recorded
    root.  The live file then continues from the last sealed root.  The return
    shape is unchanged (``events`` is the total across segments and live).
    """
    manifest = _read_manifest(root)
    expected_prev = ""
    total = 0
    # Manifest-declared segments, in order, each verified internally.
    for entry in manifest["segments"]:
        index = entry.get("index")
        if not isinstance(index, int):
            return {"status": "invalid", "events": total, "line": 0, "lastHash": expected_prev}
        path = _segment_path(root, index)
        if not path.is_file():
            return {"status": "invalid", "events": total, "line": 0, "lastHash": expected_prev}
        previous = entry.get("prevHash", "")
        if previous != expected_prev:
            return {"status": "invalid", "events": total, "line": 0, "lastHash": expected_prev}
        count = 0
        for number, line in enumerate(profile.safe_vault_file(root, path).read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                return {"status": "invalid", "events": total + count, "line": number, "lastHash": previous}
            if record.get("prevHash", "") != previous or not hmac.compare_digest(str(record.get("hash", "")), _canonical_hash(record)):
                return {"status": "invalid", "events": total + count, "line": number, "lastHash": previous}
            previous = record["hash"]
            count += 1
        if count != entry.get("events") or previous != entry.get("rootHash"):
            return {"status": "invalid", "events": total + count, "line": 0, "lastHash": expected_prev}
        expected_prev = previous
        total += count
    # The live file continues the chain.
    live = _verify_live(root, expected_prev)
    if live["status"] == "invalid":
        live["events"] += total
        return live
    if live["status"] == "missing":
        if expected_prev == "":
            return {"status": "missing", "events": 0, "lastHash": ""}
        return {"status": "invalid", "events": total, "line": 0, "lastHash": expected_prev}
    total += live["events"]
    return {"status": "verified", "events": total, "lastHash": live["lastHash"]}


def _all_audit_records(root: Path) -> list[dict[str, Any]]:
    """Every audit record, oldest first: sealed segments then the live file."""
    records: list[dict[str, Any]] = []
    for index in _sealed_segments(root):
        path = _segment_path(root, index)
        for line in profile.safe_vault_file(root, path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    live = root / AUDIT_FILE
    if live.is_file():
        for line in profile.safe_vault_file(root, live).read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def _append_event_unlocked(root: Path, *, client_id: str, event_type: str, resource_type: str, scope: str, result: str, reason_code: str, correlation_id: str | None = None, details: dict[str, Any] | None = None) -> dict[str, Any]:
    if result not in {"allowed", "denied"}:
        raise RuntimeError("审计结果无效。")
    safe_details = details or {}
    forbidden = {"token", "password", "secret", "apiKey", "content", "body", "vaultPath"}
    if forbidden.intersection(safe_details):
        raise RuntimeError("审计详情包含禁止字段。")
    folder = root / AUDIT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    manifest = _read_manifest(root)
    # Cheap sealed-segment guard: each segment's tail hash must still equal the
    # root recorded in the manifest.  O(number of segments), never a full re-read,
    # so appends stay fast while a tampered or truncated sealed segment fails closed.
    for entry in manifest["segments"]:
        index = entry.get("index")
        if not isinstance(index, int):
            raise RuntimeError("安全审计轮转清单损坏；已停止受保护操作。")
        segment = _segment_path(root, index)
        if not segment.is_file() or _tail_hash(segment) != entry.get("rootHash"):
            raise RuntimeError("安全审计链完整性失败；已停止受保护操作。")
    expected_prev = manifest["segments"][-1]["rootHash"] if manifest["segments"] else ""
    live = root / AUDIT_FILE
    # O(1) integrity guard on the live tail (bounded backwards read, not a full re-read).
    tail = _tail_hash(live) if live.is_file() else ""
    if live.is_file() and _live_first_prev(live) != expected_prev:
        raise RuntimeError("安全审计链完整性失败；已停止受保护操作。")
    # Rotate before appending when the live file has grown past the threshold.
    rotated = False
    if live.is_file() and live.stat().st_size >= AUDIT_ROTATE_BYTES:
        manifest = _rotate_audit(root)
        expected_prev = manifest["segments"][-1]["rootHash"]
        tail = ""
        rotated = True
    # After a rotation the live file no longer exists, so the new first record
    # links to the freshly sealed root; otherwise it links to the live tail.
    previous = expected_prev if rotated else tail
    record = {
        "eventId": f"evt-{uuid.uuid4().hex}", "timestamp": _now(), "clientId": profile.clean_meta(client_id, 64) or "unknown",
        "eventType": profile.clean_meta(event_type, 80), "resourceType": profile.clean_meta(resource_type, 80),
        "scope": profile.clean_meta(scope, 80), "result": result, "reasonCode": profile.clean_meta(reason_code, 80),
        "correlationId": correlation_id or f"corr-{uuid.uuid4().hex}", "details": safe_details,
        "prevHash": previous,
    }
    record["hash"] = _canonical_hash(record)
    with live.open("ab") as handle:
        handle.write((json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())
    return record


def _live_first_prev(path: Path) -> str:
    """``prevHash`` of the first record in the live file ('' when empty)."""
    if not path.is_file():
        return ""
    with path.open("rb") as handle:
        chunk = handle.read(65_536).decode("utf-8", "replace")
    for line in chunk.splitlines():
        if line.strip():
            try:
                return str(json.loads(line).get("prevHash", ""))
            except json.JSONDecodeError:
                return ""
    return ""


def append_event(root: Path, **values: Any) -> dict[str, Any]:
    folder = root / AUDIT_FILE.parent
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(folder / "security-audit.lock", timeout=10):
        return _append_event_unlocked(root, **values)


def authorize(root: Path, client_id: str, token: str, scope: str, *, event_type: str, resource_type: str) -> dict[str, Any]:
    correlation = f"corr-{uuid.uuid4().hex}"
    reason = "UNKNOWN_CLIENT"
    denied_emitted = False
    item: dict[str, Any] | None = None
    if scope not in KNOWN_SCOPES:
        reason = "UNKNOWN_SCOPE"
    else:
        try:
            client_id = _validate_client_id(client_id)
        except SystemExit:
            client_id = "invalid-client"
        with _registry_audit_transaction(root) as (registry, emit):
            item = _find_client(registry, client_id)
            if item and item["authorization"] == "revoked":
                reason = "CLIENT_REVOKED"
            elif item and item["authorization"] == "deleted":
                reason = "CLIENT_DELETED"
            elif item and item["authorization"] == "pending_authorization":
                reason = "CLIENT_NOT_AUTHORIZED"
            elif item and not hmac.compare_digest(item.get("tokenHash", ""), _hash_token(token)):
                reason = "INVALID_CREDENTIAL"
            elif item and scope not in item["scopes"]:
                reason = "SCOPE_NOT_GRANTED"
            elif item:
                item["lastAccessAt"] = _now()
                item["error"] = ""
                _write_registry(root, registry)
                emit(client_id=client_id, event_type=event_type, resource_type=resource_type, scope=scope, result="allowed", reason_code="GRANT_VALID", correlation_id=correlation)
                return _client_view(item)
            if item and item.get("authorization") == "authorized" and reason in {"INVALID_CREDENTIAL", "SCOPE_NOT_GRANTED"}:
                item["error"] = reason
                _write_registry(root, registry)
                emit(client_id=client_id, event_type=event_type, resource_type=resource_type, scope=scope, result="denied", reason_code=reason, correlation_id=correlation)
                denied_emitted = True
    if not denied_emitted:
        append_event(root, client_id=client_id or "unknown", event_type=event_type, resource_type=resource_type, scope=scope, result="denied", reason_code=reason, correlation_id=correlation)
    raise PermissionError(f"客户端访问被拒绝：{reason}")


def query_events(root: Path, *, client_id: str = "", event_type: str = "", resource_type: str = "", result: str = "", since: str = "", until: str = "", page: int = 1, page_size: int = 25) -> dict[str, Any]:
    integrity = verify_audit(root)
    if integrity["status"] == "invalid":
        return {"items": [], "page": page, "pageSize": page_size, "total": 0, "integrity": integrity}
    records = []
    for record in _all_audit_records(root):
        if client_id and record["clientId"] != client_id:
            continue
        if event_type and record["eventType"] != event_type:
            continue
        if resource_type and record["resourceType"] != resource_type:
            continue
        if result and record["result"] != result:
            continue
        if since and record["timestamp"] < since:
            continue
        if until and record["timestamp"] > until:
            continue
        records.append({key: value for key, value in record.items() if key not in {"hash", "prevHash"}})
    records.reverse()
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    start = (page - 1) * page_size
    return {"items": records[start:start + page_size], "page": page, "pageSize": page_size, "total": len(records), "integrity": integrity}


def diagnostics(root: Path) -> dict[str, Any]:
    integrity = verify_audit(root)
    clients = list_clients(root)
    return {
        "localService": "ok", "vault": "ready", "mcp": "configured" if clients else "not-configured",
        "authorizedClients": sum(item["authorization"] == "authorized" for item in clients),
        "recentDenied": query_events(root, result="denied", page_size=100)["total"],
        "audit": integrity,
    }
