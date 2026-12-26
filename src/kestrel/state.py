"""Standalone Kestrel state directory, exclusive device lock, and paired device storage."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import time

from .geometry import ScreenGeometry

APPS_CACHE = "apps-cache.json"
APPS_CACHE_S = 7 * 86400
DEVICE_FILE = "device.json"
DEVICES_FILE = "devices.json"
LOCK_FILE = "operation.lock"


def state_root() -> Path:
    root = os.getenv("KESTREL_STATE_DIR") or "~/.local/share/kestrel"
    return Path(root).expanduser()


def data_root() -> Path:
    root = os.getenv("KESTREL_DATA_DIR") or "~/Library/Application Support/Kestrel"
    return Path(root).expanduser()


def ensure_state_root() -> Path:
    root = state_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _atomic_write_json(path: Path, payload: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def device_lock():
    """Hold an exclusive non-blocking lock on the paired phone across local clients.
    Creates the Kestrel state directory and lock file automatically on first use."""
    root = ensure_state_root()
    lock_path = root / LOCK_FILE
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def read_device_record() -> dict | None:
    path = state_root() / DEVICE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("udid"), str) and data["udid"]:
            return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def read_device_records() -> list[dict]:
    """Return all paired device records (default device first, deduplicated by UDID)."""
    records: list[dict] = []
    seen: set[str] = set()
    primary = read_device_record()
    if primary is not None:
        records.append(primary)
        seen.add(primary["udid"])
    path = state_root() / DEVICES_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("devices") if isinstance(data, dict) else data
        if isinstance(items, list):
            for rec in items:
                if isinstance(rec, dict) and isinstance(rec.get("udid"), str) and rec["udid"]:
                    if rec["udid"] not in seen:
                        records.append(rec)
                        seen.add(rec["udid"])
    except (OSError, ValueError, TypeError):
        pass
    return records


def resolve_device_record(selector: str | None = None) -> dict | None:
    """Resolve the default paired device (when selector is None) or match a paired
    device by UDID, family ('ipad'/'iphone'), or case-insensitive device name."""
    if not selector:
        return read_device_record()
    needle = selector.strip().casefold()
    if not needle:
        return read_device_record()
    records = read_device_records()
    if not records:
        raise LookupError("Missing paired iPhone identity. Run `kestrel pair` first.")
    exact = [r for r in records if r["udid"].casefold() == needle]
    if len(exact) == 1:
        return exact[0]
    if needle in ("ipad", "tablet"):
        fam = [
            r
            for r in records
            if str(r.get("product_type", "")).casefold().startswith("ipad")
            or "ipad" in str(r.get("name", "")).casefold()
        ]
        if len(fam) == 1:
            return fam[0]
        if len(fam) > 1:
            raise LookupError(f"Ambiguous paired device selector {selector!r}; specify exact name or UDID.")
    elif needle in ("iphone", "phone"):
        fam = [
            r
            for r in records
            if str(r.get("product_type", "")).casefold().startswith("iphone")
            or "iphone" in str(r.get("name", "")).casefold()
        ]
        if len(fam) == 1:
            return fam[0]
        if len(fam) > 1:
            raise LookupError(f"Ambiguous paired device selector {selector!r}; specify exact name or UDID.")
    named = [r for r in records if needle in str(r.get("name", "")).casefold()]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        raise LookupError(f"Ambiguous paired device selector {selector!r}; specify exact name or UDID.")
    raise LookupError(f"No paired device matched {selector!r}. Pair it with `kestrel pair` first.")


def paired_device(selector: str | None = None) -> str:
    record = resolve_device_record(selector)
    if record:
        return record["udid"]
    raise LookupError("Missing paired iPhone identity. Run `kestrel pair` first.")


def paired_geometry(selector: str | None = None) -> ScreenGeometry | None:
    try:
        record = resolve_device_record(selector)
    except LookupError:
        return None
    if not record or not isinstance(record.get("display"), dict):
        return None
    try:
        return ScreenGeometry.from_dict(record["display"])
    except (KeyError, TypeError, ValueError):
        return None


def _write_device_registry(records: list[dict]) -> Path:
    path = ensure_state_root() / DEVICES_FILE
    _atomic_write_json(path, {"devices": records}, mode=0o600)
    return path


def save_paired_device(
    udid: str,
    *,
    name: str | None = None,
    product_type: str | None = None,
    ios_version: str | None = None,
    display: ScreenGeometry | None = None,
    set_default: bool = True,
) -> Path:
    if not isinstance(udid, str) or not udid.strip():
        raise ValueError("UDID must be a non-empty string")
    clean_udid = udid.strip()
    record = {
        "udid": clean_udid,
        "paired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if name:
        record["name"] = name
    if product_type:
        record["product_type"] = product_type
    if ios_version:
        record["ios_version"] = ios_version
    if display is not None:
        record["display"] = display.to_dict()
    existing = [r for r in read_device_records() if r.get("udid") != clean_udid]
    existing.append(record)
    registry_path = _write_device_registry(existing)
    default_path = ensure_state_root() / DEVICE_FILE
    if set_default or not default_path.exists():
        _atomic_write_json(default_path, record, mode=0o600)
        return default_path
    return registry_path


def clear_paired_device(udid: str | None = None) -> bool:
    path = state_root() / DEVICE_FILE
    registry_path = state_root() / DEVICES_FILE
    if udid is None:
        primary = read_device_record()
        existed = path.exists()
        path.unlink(missing_ok=True)
        if primary and registry_path.exists():
            remaining = [r for r in read_device_records() if r.get("udid") != primary["udid"]]
            if remaining:
                _write_device_registry(remaining)
            else:
                registry_path.unlink(missing_ok=True)
        clear_apps()
        return existed
    records = read_device_records()
    remaining = [r for r in records if r.get("udid") != udid]
    removed = len(remaining) != len(records)
    if remaining:
        _write_device_registry(remaining)
    else:
        registry_path.unlink(missing_ok=True)
    primary = read_device_record()
    if primary and primary.get("udid") == udid:
        if remaining:
            _atomic_write_json(path, remaining[0], mode=0o600)
        else:
            path.unlink(missing_ok=True)
    return removed


def read_apps(udid: str) -> list[tuple[str, str]] | None:
    """Installed app names from an earlier session with this device."""
    try:
        data = json.loads((state_root() / APPS_CACHE).read_text(encoding="utf-8"))
        by_udid = data.get("by_udid")
        if isinstance(by_udid, dict) and udid in by_udid:
            entry = by_udid[udid]
            if isinstance(entry, dict) and 0 <= time.time() - entry.get("saved", 0) < APPS_CACHE_S:
                pairs = [tuple(p) for p in entry["apps"] if isinstance(p, list) and len(p) == 2]
                if pairs:
                    return pairs
        if data.get("udid") == udid and 0 <= time.time() - data.get("saved", 0) < APPS_CACHE_S:
            pairs = [tuple(p) for p in data["apps"] if isinstance(p, list) and len(p) == 2]
            return pairs or None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def write_apps(udid: str, pairs: list[tuple[str, str]]) -> None:
    path = ensure_state_root() / APPS_CACHE
    now = time.time()
    by_udid: dict = {}
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(old, dict):
            if isinstance(old.get("by_udid"), dict):
                by_udid.update(old["by_udid"])
            elif isinstance(old.get("udid"), str) and isinstance(old.get("apps"), list):
                by_udid[old["udid"]] = {"saved": old.get("saved", 0), "apps": old["apps"]}
    except (OSError, ValueError, TypeError):
        pass
    encoded = [list(p) for p in pairs]
    by_udid[udid] = {"saved": now, "apps": encoded}
    try:
        _atomic_write_json(
            path,
            {"udid": udid, "saved": now, "apps": encoded, "by_udid": by_udid},
            mode=0o600,
        )
    except OSError:
        pass


def clear_apps() -> None:
    (state_root() / APPS_CACHE).unlink(missing_ok=True)
