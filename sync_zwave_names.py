#!/usr/bin/env python3
"""
Sync Home Assistant Z-Wave device names + areas into Z-Wave JS UI nodes.json.

What it does:
- Connects to Home Assistant WebSocket API
- Reads device registry + area registry + entity registry
- Considers only explicit Z-Wave JS devices/entities
- Creates a mandatory backup of current nodes.json before any write
- Updates the current nodes.json in place (non-destructive merge)
- Only modifies "name" and "loc" fields for matched nodes
- Preserves all other nodes and all other fields
- Restarts the container only if the merged content changed

Requirements:
- Python 3
- websocket-client: pip install websocket-client
- Docker CLI available on the host
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import websocket  # pip install websocket-client
except ImportError:
    print("Missing dependency: websocket-client")
    print("Install with: python3 -m pip install websocket-client")
    sys.exit(1)


# ---- Configuration via environment variables ----
HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
ZWAVE_CONTAINER = os.environ.get("ZWAVE_CONTAINER", "zwave-js-ui")
VERIFY_SSL = os.environ.get("VERIFY_SSL", "true").lower() in {"1", "true", "yes"}
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() in {"1", "true", "yes"}
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", "/opt/zwave-name-sync/backup"))
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "10"))

if not HA_TOKEN:
    print("HA_TOKEN is not set.")
    sys.exit(2)


def ws_url_from_base(base_url: str) -> str:
    if base_url.startswith("https://"):
        return "wss://" + base_url[len("https://"):] + "/api/websocket"
    if base_url.startswith("http://"):
        return "ws://" + base_url[len("http://"):] + "/api/websocket"
    raise ValueError("HA_URL must start with http:// or https://")


def ws_recv_json(ws: websocket.WebSocket) -> Dict[str, Any]:
    return json.loads(ws.recv())


def ws_send_json(ws: websocket.WebSocket, payload: Dict[str, Any]) -> None:
    ws.send(json.dumps(payload))


def ha_ws_call(ws: websocket.WebSocket, msg_id: int, msg_type: str) -> Any:
    ws_send_json(ws, {"id": msg_id, "type": msg_type})
    while True:
        response = ws_recv_json(ws)
        if response.get("id") == msg_id:
            if not response.get("success", False):
                raise RuntimeError(f"HA WS call failed for {msg_type}: {response}")
            return response.get("result")


def connect_home_assistant(base_url: str, token: str, verify_ssl: bool = True) -> websocket.WebSocket:
    url = ws_url_from_base(base_url)

    sslopt = {}
    if url.startswith("wss://") and not verify_ssl:
        sslopt = {"cert_reqs": ssl.CERT_NONE}

    ws = websocket.create_connection(url, sslopt=sslopt, timeout=20)

    hello = ws_recv_json(ws)
    if hello.get("type") != "auth_required":
        raise RuntimeError(f"Unexpected HA WS hello: {hello}")

    ws_send_json(ws, {"type": "auth", "access_token": token})
    auth_reply = ws_recv_json(ws)
    if auth_reply.get("type") != "auth_ok":
        raise RuntimeError(f"Authentication failed: {auth_reply}")

    return ws


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def docker_exec_cat(container: str, path: str) -> bytes:
    proc = subprocess.run(
        ["docker", "exec", container, "sh", "-lc", f"cat {path} 2>/dev/null || true"],
        capture_output=True,
        check=True,
    )
    return proc.stdout


def docker_cp_to_container(local_path: Path, container: str, remote_path: str) -> None:
    subprocess.run(
        ["docker", "cp", str(local_path), f"{container}:{remote_path}"],
        check=True,
    )


def docker_restart(container: str) -> None:
    subprocess.run(["docker", "restart", container], check=True)


def ensure_backup_dir_exists(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise RuntimeError(f"Unable to create backup directory '{path}': {exc}") from exc

    if not path.exists() or not path.is_dir():
        raise RuntimeError(f"Backup directory is invalid: {path}")


def create_mandatory_backup(current_content: bytes, backup_dir: Path) -> Path:
    """
    Create a mandatory backup of the current nodes.json.
    If backup fails, the script must stop.
    """
    if not current_content:
        raise RuntimeError(
            "Current nodes.json is empty or missing in the container. "
            "Refusing to continue because backup cannot be created."
        )

    ensure_backup_dir_exists(backup_dir)

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    content_hash = sha256_bytes(current_content)[:12]
    backup_path = backup_dir / f"nodes-{timestamp}-{content_hash}.json"

    try:
        backup_path.write_bytes(current_content)
    except Exception as exc:
        raise RuntimeError(f"Failed to write backup file '{backup_path}': {exc}") from exc

    if not backup_path.exists():
        raise RuntimeError(f"Backup file was not created: {backup_path}")

    written = backup_path.read_bytes()
    if written != current_content:
        raise RuntimeError(f"Backup file content verification failed for '{backup_path}'")

    return backup_path


def rotate_backups(backup_dir: Path, keep: int) -> None:
    """
    Keep only the newest 'keep' backup files matching nodes-*.json.
    Never fails the main sync logic: rotation is best-effort.
    """
    if keep < 1:
        print(f"Warning: invalid BACKUP_KEEP={keep}, skipping rotation.")
        return

    backups = sorted(
        backup_dir.glob("nodes-*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

    to_delete = backups[keep:]

    if not to_delete:
        return

    deleted = 0
    for path in to_delete:
        try:
            path.unlink()
            deleted += 1
        except Exception as exc:
            print(f"Warning: failed to delete old backup '{path}': {exc}")

    print(f"Backup rotation complete: kept {min(len(backups), keep)}, deleted {deleted}.")


def load_current_nodes_json(raw: bytes) -> Dict[str, Any]:
    if not raw:
        raise RuntimeError("Current nodes.json is empty or missing in the container.")

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Current nodes.json is not valid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise RuntimeError("Current nodes.json root must be a JSON object.")

    if not data:
        raise RuntimeError("Current nodes.json is an empty JSON object.")

    return data


def extract_existing_node_ids(current_data: Dict[str, Any]) -> Tuple[str, Set[str]]:
    if len(current_data) != 1:
        raise RuntimeError(
            f"Expected exactly one home_id in nodes.json, got {len(current_data)}: {list(current_data.keys())}"
        )

    home_id = next(iter(current_data.keys()))
    home_nodes = current_data[home_id]

    if not isinstance(home_nodes, dict):
        raise RuntimeError(f"nodes.json home_id '{home_id}' does not contain an object")

    node_ids = {str(k) for k in home_nodes.keys()}
    return home_id, node_ids


def extract_node_id_from_zwave_identifier(value: str) -> Optional[str]:
    """
    Trusted zwave_js identifier formats observed in HA:
      3888336522-25
      3888336522-25-271:771:4096

    Extract the 2nd numeric block = node id.
    """
    if not isinstance(value, str):
        return None

    m = re.fullmatch(r"\d+-(\d+)(?:-.+)?", value)
    if m:
        return m.group(1)

    return None


def extract_node_id_from_zwave_unique_id(unique_id: str) -> Optional[str]:
    """
    Trusted zwave_js unique_id formats observed in HA:
      3888336522.25.node_status
      3888336522.25.ping
      3888336522.25-38-1-currentValue
      3888336522.25.statistics_rssi

    Extract the number immediately after the first dot.
    """
    if not isinstance(unique_id, str):
        return None

    m = re.fullmatch(r"\d+\.(\d+)(?:[.-].+)?", unique_id)
    if m:
        return m.group(1)

    return None


def extract_node_ids_from_device_identifiers(identifiers: Any) -> Set[str]:
    results: Set[str] = set()

    if not identifiers:
        return results

    iterable = identifiers.items() if isinstance(identifiers, dict) else identifiers

    for item in iterable:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue

        domain, value = item[0], item[1]
        if domain != "zwave_js":
            continue

        node_id = extract_node_id_from_zwave_identifier(value)
        if node_id:
            results.add(node_id)

    return results


def extract_node_ids_from_zwave_entities(linked_entities: List[Dict[str, Any]]) -> Set[str]:
    results: Set[str] = set()

    for entity in linked_entities:
        if entity.get("platform") != "zwave_js":
            continue

        unique_id = entity.get("unique_id")
        node_id = extract_node_id_from_zwave_unique_id(unique_id)
        if node_id:
            results.add(node_id)

    return results


def build_device_entities_map(entities: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    by_device: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for entity in entities:
        device_id = entity.get("device_id")
        if device_id:
            by_device[device_id].append(entity)
    return by_device


def is_explicit_zwave_device(device: Dict[str, Any], linked_entities: List[Dict[str, Any]]) -> bool:
    """
    A device is considered Z-Wave only if:
    - it has an explicit zwave_js identifier, OR
    - it has at least one entity with platform == 'zwave_js'
    """
    identifiers = device.get("identifiers") or []
    if extract_node_ids_from_device_identifiers(identifiers):
        return True

    for entity in linked_entities:
        if entity.get("platform") == "zwave_js":
            return True

    return False


def resolve_device_node_id_strict(
    device: Dict[str, Any],
    linked_entities: List[Dict[str, Any]],
    valid_node_ids: Set[str],
) -> Tuple[Optional[str], str]:
    """
    Strict resolution:
    - device must be explicit zwave_js
    - use trusted identifier patterns
    - fallback to trusted zwave_js entity unique_id patterns
    - must resolve to exactly one node id
    """
    if not is_explicit_zwave_device(device, linked_entities):
        return None, "not_zwave"

    identifier_candidates = extract_node_ids_from_device_identifiers(device.get("identifiers") or [])
    identifier_candidates &= valid_node_ids

    if len(identifier_candidates) == 1:
        return next(iter(identifier_candidates)), "identifier"

    if len(identifier_candidates) > 1:
        return None, f"ambiguous_identifier:{sorted(identifier_candidates)}"

    entity_candidates = extract_node_ids_from_zwave_entities(linked_entities)
    entity_candidates &= valid_node_ids

    if len(entity_candidates) == 1:
        return next(iter(entity_candidates)), "entity_unique_id"

    if len(entity_candidates) > 1:
        return None, f"ambiguous_entity:{sorted(entity_candidates)}"

    return None, "no_explicit_node_id"


def build_ha_export(
    devices: List[Dict[str, Any]],
    areas: List[Dict[str, Any]],
    entities: List[Dict[str, Any]],
    valid_node_ids: Set[str],
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, Any]]:
    area_by_id = {a["area_id"]: a.get("name", "") for a in areas}
    entities_by_device = build_device_entities_map(entities)

    export: Dict[str, Dict[str, str]] = {}

    stats: Dict[str, Any] = {
        "matched_devices": [],
        "unmatched_zwave_devices": [],
        "ambiguous_zwave_devices": [],
        "non_zwave_devices_ignored": [],
    }

    for device in devices:
        device_id = device.get("id")
        device_name = (device.get("name_by_user") or device.get("name") or "").strip() or "<unnamed>"
        linked_entities = entities_by_device.get(device_id, [])

        if not is_explicit_zwave_device(device, linked_entities):
            stats["non_zwave_devices_ignored"].append(
                {"device_name": device_name, "device_id": device_id}
            )
            continue

        node_id, source = resolve_device_node_id_strict(device, linked_entities, valid_node_ids)

        if node_id is None:
            if source.startswith("ambiguous_"):
                stats["ambiguous_zwave_devices"].append(
                    {
                        "device_name": device_name,
                        "device_id": device_id,
                        "details": source,
                    }
                )
            else:
                stats["unmatched_zwave_devices"].append(
                    {
                        "device_name": device_name,
                        "device_id": device_id,
                        "details": source,
                    }
                )
            continue

        name = (device.get("name_by_user") or device.get("name") or "").strip()
        loc = area_by_id.get(device.get("area_id"), "").strip()

        payload: Dict[str, str] = {}
        if name:
            payload["name"] = name
        if loc:
            payload["loc"] = loc

        if payload:
            export[str(node_id)] = payload
            stats["matched_devices"].append(
                {
                    "device_name": device_name,
                    "device_id": device_id,
                    "node_id": str(node_id),
                    "source": source,
                }
            )

    return export, stats


def merge_nodes_json(current_data: Dict[str, Any], ha_export: Dict[str, Dict[str, str]]) -> Tuple[Dict[str, Any], int]:
    merged = json.loads(json.dumps(current_data))  # deep copy
    updated_count = 0

    for home_id, home_nodes in merged.items():
        if not isinstance(home_nodes, dict):
            continue

        for node_id, payload in ha_export.items():
            if node_id not in home_nodes:
                continue

            node_entry = home_nodes.get(node_id)
            if not isinstance(node_entry, dict):
                continue

            changed = False

            new_name = payload.get("name")
            if new_name and node_entry.get("name") != new_name:
                node_entry["name"] = new_name
                changed = True

            new_loc = payload.get("loc")
            if new_loc and node_entry.get("loc") != new_loc:
                node_entry["loc"] = new_loc
                changed = True

            if changed:
                updated_count += 1

    return merged, updated_count


def print_debug_summary(
    home_id: str,
    valid_node_ids: Set[str],
    ha_export: Dict[str, Dict[str, str]],
    stats: Dict[str, Any],
) -> None:
    matched_devices = stats["matched_devices"]
    unmatched_zwave_devices = stats["unmatched_zwave_devices"]
    ambiguous_zwave_devices = stats["ambiguous_zwave_devices"]
    non_zwave_devices_ignored = stats["non_zwave_devices_ignored"]

    matched_node_ids = sorted(ha_export.keys(), key=lambda x: int(x))

    print(f"nodes.json home_id: {home_id}")
    print(f"Existing nodes in nodes.json: {len(valid_node_ids)}")
    print(f"Matched Z-Wave devices: {len(matched_devices)}")
    print(f"Matched unique node ids: {len(matched_node_ids)}")
    print(f"Unmatched Z-Wave devices: {len(unmatched_zwave_devices)}")
    print(f"Ambiguous Z-Wave devices: {len(ambiguous_zwave_devices)}")
    print(f"Ignored non-Z-Wave devices: {len(non_zwave_devices_ignored)}")
    print(f"Matched node ids: {matched_node_ids}")

    if unmatched_zwave_devices:
        print("Unmatched Z-Wave devices:")
        for item in unmatched_zwave_devices[:20]:
            print(f"  - {item['device_name']} ({item['device_id']}) -> {item['details']}")

    if ambiguous_zwave_devices:
        print("Ambiguous Z-Wave devices:")
        for item in ambiguous_zwave_devices[:20]:
            print(f"  - {item['device_name']} ({item['device_id']}) -> {item['details']}")


def main() -> None:
    ws = connect_home_assistant(HA_URL, HA_TOKEN, VERIFY_SSL)
    try:
        devices = ha_ws_call(ws, 1, "config/device_registry/list")
        areas = ha_ws_call(ws, 2, "config/area_registry/list")
        entities = ha_ws_call(ws, 3, "config/entity_registry/list")
    finally:
        ws.close()

    remote_nodes_path = "/usr/src/app/store/nodes.json"
    current_raw = docker_exec_cat(ZWAVE_CONTAINER, remote_nodes_path)
    current_hash = sha256_bytes(current_raw) if current_raw else None

    print(f"Current nodes.json sha256: {current_hash}")
    print(f"Backup directory: {BACKUP_DIR}")

    backup_path = create_mandatory_backup(current_raw, BACKUP_DIR)
    print(f"Backup created successfully: {backup_path}")

    rotate_backups(BACKUP_DIR, BACKUP_KEEP)

    current_data = load_current_nodes_json(current_raw)
    home_id, valid_node_ids = extract_existing_node_ids(current_data)

    ha_export, stats = build_ha_export(devices, areas, entities, valid_node_ids)

    print_debug_summary(home_id, valid_node_ids, ha_export, stats)

    merged_data, updated_count = merge_nodes_json(current_data, ha_export)

    rendered = (json.dumps(merged_data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    new_hash = sha256_bytes(rendered)

    print(f"Merged nodes updated: {updated_count}")
    print(f"New nodes.json sha256: {new_hash}")

    if current_hash == new_hash:
        print("No change detected after merge. Nothing to do.")
        return

    with tempfile.NamedTemporaryFile("wb", delete=False) as tmp:
        tmp.write(rendered)
        tmp_path = Path(tmp.name)

    print(f"Writing merged nodes.json from {tmp_path}")

    if DRY_RUN:
        print("DRY_RUN is enabled. Not copying or restarting.")
        print(rendered.decode("utf-8"))
        tmp_path.unlink(missing_ok=True)
        return

    try:
        docker_cp_to_container(tmp_path, ZWAVE_CONTAINER, remote_nodes_path)
        print("Merged nodes.json copied into container.")
        docker_restart(ZWAVE_CONTAINER)
        print("Container restarted.")
    finally:
        tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
