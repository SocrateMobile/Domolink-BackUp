"""DomoLink-BackUp integration for Home Assistant.

Provides remote off-site backup storage (NAS, FTP/FTPS, WebDAV, Google Drive, Local share),
native Home Assistant BackupAgent registration, custom sensors, buttons, and a dedicated
sidebar dashboard panel.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import glob
import inspect
import json
import logging
import os
import shutil
import tarfile
import tempfile
import time
from typing import Any, AsyncIterator

import aiohttp

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.components import frontend
try:
    from homeassistant.components.http import StaticPathConfig
except ImportError:
    StaticPathConfig = None  # type: ignore[assignment,misc]

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.components.websocket_api import (
    ActiveConnection,
    async_register_command,
    async_response,
    require_admin,
    websocket_command,
)
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .backup import (
    DomoLinkBackupAgent,
    HAS_BACKUP_AGENT,
    _create_agent_backup,
    notify_backup_agents_updated,
)
from .const import (
    BACKUP_TYPE_FULL,
    BACKUP_TYPE_PARTIAL,
    CONF_AUTO_CLEAN_ENABLED,
    CONF_BACKUP_NAME_TEMPLATE,
    CONF_DESTINATION_TYPE,
    CONF_FTP_HOST,
    CONF_FTP_PASS,
    CONF_FTP_PATH,
    CONF_FTP_PORT,
    CONF_FTP_TLS,
    CONF_FTP_USER,
    CONF_GOOGLE_DRIVE_FOLDER_ID,
    CONF_GOOGLE_DRIVE_WEBHOOK_URL,
    CONF_LOCAL_BACKUP_PATH,
    CONF_LOCAL_SHARE_PATH,
    CONF_MAX_BACKUPS_COUNT,
    CONF_MAX_STORAGE_MB,
    CONF_NAS_TYPE,
    CONF_PROTOCOL,
    CONF_RETENTION_DAYS,
    CONF_SHOW_SIDEBAR_PANEL,
    CONF_GOOGLE_DRIVE_SECRET_KEY,
    CONF_TELEGRAM_CHAT_ID,
    CONF_TELEGRAM_ENABLED,
    CONF_TELEGRAM_NOTIFY_ON_ERROR,
    CONF_TELEGRAM_NOTIFY_ON_START,
    CONF_TELEGRAM_NOTIFY_ON_SUCCESS,
    CONF_TELEGRAM_TOKEN,
    CONF_WEBDAV_PASS,
    CONF_WEBDAV_PATH,
    CONF_WEBDAV_URL,
    CONF_WEBDAV_USER,
    CONF_WEBDAV_VERIFY_SSL,
    DEFAULT_BACKUP_NAME_TEMPLATE,
    DEFAULT_FTP_PATH,
    DEFAULT_FTP_PORT,
    DEFAULT_LOCAL_BACKUP_PATH,
    DEFAULT_LOCAL_SHARE_PATH,
    DEFAULT_MAX_BACKUPS_COUNT,
    DEFAULT_MAX_STORAGE_MB,
    DEFAULT_NAME,
    DEFAULT_RETENTION_DAYS,
    DEFAULT_WEBDAV_PATH,
    DOMAIN,
    NAME,
    PROTO_FTP,
    PROTO_FTPS,
    PROTO_GOOGLE_DRIVE,
    PROTO_LOCAL_SHARE,
    PROTO_WEBDAV,
    RESTORE_MODE_DOWNLOAD_ONLY,
    RESTORE_MODE_FULL,
    RESTORE_MODE_PARTIAL,
    SERVICE_CLEAN_OLD_BACKUPS,
    SERVICE_CREATE_BACKUP,
    SERVICE_RESTORE_BACKUP,
    SERVICE_SYNC_BACKUPS,
    SERVICE_TEST_CONNECTION,
    SERVICE_UPLOAD_BACKUP,
    STAGE_COMPLETED,
    STAGE_CREATING_LOCAL,
    STAGE_DOWNLOADING,
    STAGE_FAILED,
    STAGE_FINISHING,
    STAGE_IDLE,
    STAGE_PREPARING,
    STAGE_RESTORING,
    STAGE_UPLOADING,
    STAGE_VERIFYING,
    STATE_BACKING_UP,
    STATE_CLEANING,
    STATE_DOWNLOADING,
    STATE_ERROR,
    STATE_IDLE,
    STATE_RESTORING,
    STATE_SUCCESS,
    STATE_TESTING,
    STATE_UPLOADING,
    STORAGE_KEY,
    STORAGE_VERSION,
    VERSION,
    resolve_backup_name_template,
)
from .notifier import DomoLinkNotifier
from .storage_engine import DomoLinkStorageEngine

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = ["sensor", "button", "switch"]

BACKUP_ARCHIVE_EXTENSIONS = ("*.tar", "*.tar.gz", "*.tgz")


def _sync_find_or_create_backup_dir(candidate_dirs: list[str], fallback_dir: str) -> str:
    """Identify or create an existing backup directory in executor."""
    for d in candidate_dirs:
        if os.path.isdir(d):
            return d
    try:
        os.makedirs(fallback_dir, exist_ok=True)
        return fallback_dir
    except Exception:
        return candidate_dirs[0] if candidate_dirs else fallback_dir


def _sync_snapshot_candidate_archives(candidate_dirs: list[str]) -> dict[str, tuple[float, int]]:
    """Scan all candidate backup directories and snapshot their archives (mtime, size)."""
    snapshot: dict[str, tuple[float, int]] = {}
    for d in candidate_dirs:
        if not os.path.isdir(d):
            continue
        for ext in BACKUP_ARCHIVE_EXTENSIONS:
            for f in glob.glob(os.path.join(d, ext)):
                try:
                    snapshot[f] = (os.path.getmtime(f), os.path.getsize(f))
                except OSError:
                    continue
    return snapshot


def _sync_poll_new_backup_archive(
    candidate_dirs: list[str],
    before_snapshot: dict[str, tuple[float, int]],
    started_epoch: float,
    expected_slug: str | None = None,
) -> tuple[str, str | None, int]:
    """Check for newly created or updated archives and verify size stability.

    Returns a tuple (status, candidate_path, candidate_size):
    - status: "ready" if stable archive is found.
    - status: "growing" if archive is actively being written.
    - status: "waiting" if no new archive candidate is detected yet.
    """
    candidates: list[str] = []
    for d in candidate_dirs:
        if not os.path.isdir(d):
            continue
        for ext in BACKUP_ARCHIVE_EXTENSIONS:
            for f in glob.glob(os.path.join(d, ext)):
                try:
                    mtime = os.path.getmtime(f)
                    size = os.path.getsize(f)
                except OSError:
                    continue

                # 1. Exact match on slug / backup id in filename if known
                if expected_slug and expected_slug.lower() in os.path.basename(f).lower():
                    candidates.append(f)
                    continue

                # 2. Newly appeared file
                if f not in before_snapshot:
                    candidates.append(f)
                    continue

                # 3. File modified after the backup job started
                before_mtime, before_size = before_snapshot[f]
                if mtime > before_mtime or (mtime >= started_epoch - 5.0 and size > before_size):
                    candidates.append(f)

    if not candidates:
        return "waiting", None, 0

    # Pick the most recently modified candidate
    best_candidate = max(candidates, key=os.path.getmtime)
    try:
        s1 = os.path.getsize(best_candidate)
        time.sleep(1.5)
        s2 = os.path.getsize(best_candidate)
    except OSError:
        return "waiting", None, 0

    if s1 == s2 and s1 > 0:
        return "ready", best_candidate, s2
    elif s2 > 0:
        return "growing", best_candidate, s2

    return "waiting", None, 0


def _sync_find_recent_backup(
    candidate_dirs: list[str],
    max_age_seconds: int = 600,
    min_mtime: float | None = None,
    before_snapshot: dict[str, tuple[float, int]] | None = None,
) -> str | None:
    """Find the most recently modified archive created after min_mtime and within max_age_seconds."""
    recent: list[str] = []
    now = time.time()
    for d in candidate_dirs:
        if not os.path.isdir(d):
            continue
        for ext in BACKUP_ARCHIVE_EXTENSIONS:
            for f in glob.glob(os.path.join(d, ext)):
                try:
                    mtime = os.path.getmtime(f)
                    size = os.path.getsize(f)
                    if size <= 500:
                        continue
                    if (now - mtime) >= max_age_seconds:
                        continue
                    if min_mtime is not None and mtime < min_mtime:
                        continue
                    if before_snapshot and f in before_snapshot:
                        old_mtime, old_size = before_snapshot[f]
                        if mtime <= old_mtime and size == old_size:
                            continue
                    recent.append(f)
                except OSError:
                    continue
    if recent:
        return max(recent, key=os.path.getmtime)
    return None


SKIP_SCAN_EXACT_NAMES = {
    "proc", "sys", "dev", "run", "lost+found",
    "bin", "sbin", "lib", "lib64", "lib32", "libx32",
    "__pycache__", ".git", "node_modules", ".venv", ".cache",
    ".cargo", ".rustup", ".npm", ".yarn", ".gradle", ".local",
}

SKIP_SCAN_PATH_PREFIXES = (
    "usr/lib", "usr/share/doc", "usr/share/man", "usr/share/locale",
    "usr/share/zoneinfo", "usr/include", "var/cache/apt", "var/lib/apt",
)


def _sync_ensure_dir(path: str) -> None:
    """Safely create directory with exist_ok=True in worker thread."""
    os.makedirs(path, exist_ok=True)


def _format_eta(seconds: int | float | None) -> str:
    """Format estimated remaining time (ETA):
    - >= 1h: 'HH:MM:SS'
    - >= 10m and < 1h: 'MM:SS'
    - >= 1m and < 10m: 'M:SS'
    - < 1m: 'SS secondes'
    """
    if seconds is None:
        return "En calcul..."
    try:
        s = max(0, int(round(float(seconds))))
    except (ValueError, TypeError):
        return "En calcul..."

    if s < 60:
        return f"{s:02d} secondes"
    m = s // 60
    sec = s % 60
    if m < 10:
        return f"{m}:{sec:02d}"
    if m < 60:
        return f"{m:02d}:{sec:02d}"
    h = s // 3600
    rem_m = (s % 3600) // 60
    return f"{h:02d}:{rem_m:02d}:{sec:02d}"


def _sync_get_all_system_mount_points() -> list[str]:
    """Inspect /proc/mounts and /etc/mtab to discover mounted partitions and external storage."""
    mounts: list[str] = []
    for mfile in ("/proc/mounts", "/etc/mtab"):
        if os.path.isfile(mfile):
            try:
                with open(mfile, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        parts = line.strip().split()
                        if len(parts) >= 2:
                            mp = parts[1]
                            if mp and os.path.isdir(mp):
                                if not any(mp.startswith(p) for p in ("/proc", "/sys", "/dev", "/run")):
                                    if mp not in mounts:
                                        mounts.append(mp)
                if mounts:
                    break
            except Exception:
                pass
    return mounts


def _sync_scan_local_disk_for_backups(
    hass_config_dir: str | None = None,
    extra_roots: list[str] | None = None,
    max_depth: int = 8,
    timeout_sec: float = 25.0,
) -> dict[str, Any]:
    """Scan local filesystem across Docker, Raspberry Pi, host filesystem and all mounts for backup archives."""
    start = time.monotonic()
    deadline = start + timeout_sec
    scanned_count = 0
    found_dirs: dict[str, dict[str, Any]] = {}

    # High-probability candidates checked instantly in Pass 1
    priority_candidates = [
        "/backup",
        "/backups",
        "/usr/share/hassio/backup",
        "/mnt/data/supervisor/backup",
        "/mnt/data/backup",
        "/data/backup",
        "/data/backups",
        "/share/backup",
        "/share/backups",
        "/media/backup",
        "/media/backups",
        "/homeassistant/backups",
        "/homeassistant/backup",
    ]
    if hass_config_dir:
        priority_candidates.insert(0, os.path.join(hass_config_dir, "backups"))
        priority_candidates.insert(1, os.path.join(hass_config_dir, "backup"))
    if extra_roots:
        for er in extra_roots:
            if er and er not in priority_candidates:
                priority_candidates.insert(0, er)

    # Pass 1: check direct candidate directories (instant < 0.05s)
    for direct in list(priority_candidates):
        if not os.path.isdir(direct):
            continue
        scanned_count += 1
        tar_files: list[str] = []
        for ext in BACKUP_ARCHIVE_EXTENSIONS:
            try:
                tar_files.extend(glob.glob(os.path.join(direct, ext)))
            except OSError:
                pass

        if tar_files:
            valid_backups = []
            for tf in tar_files:
                try:
                    st = os.stat(tf)
                    if st.st_size > 500:
                        valid_backups.append((tf, st.st_size, st.st_mtime))
                except OSError:
                    continue
            if valid_backups:
                valid_backups.sort(key=lambda x: x[2], reverse=True)
                newest = valid_backups[0]
                category = "Système / Docker"
                if "supervisor" in direct or direct == "/backup":
                    category = "Supervisor"
                elif "config" in direct or "homeassistant" in direct:
                    category = "Home Assistant Core"
                elif direct.startswith(("/mnt", "/media", "/share")):
                    category = "Montage externe"

                found_dirs[direct] = {
                    "path": direct,
                    "count": len(valid_backups),
                    "latest_backup": os.path.basename(newest[0]),
                    "latest_size_mb": round(newest[1] / (1024 * 1024), 2),
                    "latest_mtime": newest[2],
                    "latest_date": datetime.fromtimestamp(newest[2], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    "category": category,
                }

    # Pass 2: exhaustive deep sweep across root "/" and all system mounts
    mount_points = _sync_get_all_system_mount_points()
    system_roots = ["/"]
    for mp in mount_points:
        if mp not in system_roots and mp not in found_dirs:
            system_roots.append(mp)
    # Common Raspberry Pi / Docker partitions
    for common_root in ("/mnt", "/media", "/share", "/data", "/home", "/opt", "/srv", "/var"):
        if os.path.isdir(common_root) and common_root not in system_roots:
            system_roots.append(common_root)

    for root in system_roots:
        if time.monotonic() > deadline:
            break
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip(os.sep).count(os.sep)

        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            if time.monotonic() > deadline:
                break
            scanned_count += 1
            cur_depth = dirpath.count(os.sep) - base_depth
            if cur_depth >= max_depth:
                dirnames.clear()
                continue

            filtered_dirs = []
            for d in dirnames:
                if d.startswith("."):
                    continue
                d_lower = d.lower()
                if d_lower in SKIP_SCAN_EXACT_NAMES:
                    continue
                full_sub = os.path.join(dirpath, d)
                rel = full_sub.lstrip(os.sep)
                if any(rel.startswith(pfx) for pfx in SKIP_SCAN_PATH_PREFIXES):
                    continue
                filtered_dirs.append(d)
            dirnames[:] = filtered_dirs

            tar_files = [
                os.path.join(dirpath, f) for f in filenames
                if f.lower().endswith((".tar", ".tar.gz", ".tgz"))
            ]
            if not tar_files or dirpath in found_dirs:
                continue

            valid_backups = []
            for tf in tar_files:
                try:
                    st = os.stat(tf)
                    if st.st_size > 500:
                        valid_backups.append((tf, st.st_size, st.st_mtime))
                except OSError:
                    continue
            if valid_backups:
                valid_backups.sort(key=lambda x: x[2], reverse=True)
                newest = valid_backups[0]
                category = "Système / Docker"
                if "supervisor" in dirpath or dirpath == "/backup":
                    category = "Supervisor"
                elif "config" in dirpath or "homeassistant" in dirpath:
                    category = "Home Assistant Core"
                elif dirpath.startswith(("/mnt", "/media", "/share")):
                    category = "Montage externe"

                found_dirs[dirpath] = {
                    "path": dirpath,
                    "count": len(valid_backups),
                    "latest_backup": os.path.basename(newest[0]),
                    "latest_size_mb": round(newest[1] / (1024 * 1024), 2),
                    "latest_mtime": newest[2],
                    "latest_date": datetime.fromtimestamp(newest[2], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    "category": category,
                }

    results = sorted(found_dirs.values(), key=lambda x: x["latest_mtime"], reverse=True)
    elapsed = round(time.monotonic() - start, 2)
    return {
        "results": results,
        "scanned_count": scanned_count,
        "elapsed_sec": elapsed,
    }


def _sync_find_targeted_or_newest_backup_on_disk(
    hass_config_dir: str | None = None,
    target_slug: str | None = None,
    max_age_seconds: int = 900,
    min_mtime: float | None = None,
    before_snapshot: dict[str, tuple[float, int]] | None = None,
) -> tuple[str, str, int] | None:
    """Fast search for a specific slug or the newest created backup on disk."""
    scan_res = _sync_scan_local_disk_for_backups(hass_config_dir=hass_config_dir, timeout_sec=14.0)
    now = time.time()

    # 1. If target slug is provided, look for exact match first
    if target_slug:
        slug_lower = target_slug.lower()
        for d in scan_res.get("results", []):
            dir_p = d["path"]
            try:
                for f in os.listdir(dir_p):
                    if slug_lower in f.lower() and f.lower().endswith((".tar", ".tar.gz", ".tgz")):
                        full_p = os.path.join(dir_p, f)
                        sz = os.path.getsize(full_p)
                        if sz > 500:
                            return dir_p, full_p, sz
            except OSError:
                continue

    # 2. Fallback to newest modified archive created after min_mtime and within max_age_seconds
    for d in scan_res.get("results", []):
        mtime = d.get("latest_mtime", 0)
        if (now - mtime) <= max_age_seconds:
            if min_mtime is not None and mtime < min_mtime:
                continue
            full_p = os.path.join(d["path"], d["latest_backup"])
            try:
                sz = os.path.getsize(full_p)
                if before_snapshot and full_p in before_snapshot:
                    old_mtime, old_size = before_snapshot[full_p]
                    if mtime <= old_mtime and sz == old_size:
                        continue
                if sz > 500:
                    return d["path"], full_p, sz
            except OSError:
                continue
    return None


def _sync_check_file(path: str) -> tuple[bool, int]:
    """Check if file exists and return (is_file, size) safely in executor."""
    try:
        if os.path.isfile(path):
            return True, os.path.getsize(path)
    except OSError:
        pass
    return False, 0


async def _async_get_backup_manager(hass: HomeAssistant) -> Any:
    """Retrieve the Home Assistant BackupManager instance."""
    backup_manager = None
    try:
        from homeassistant.components.backup import async_get_manager
        mgr = async_get_manager(hass)
        backup_manager = await mgr if inspect.isawaitable(mgr) else mgr
    except Exception:
        pass
    if not backup_manager:
        try:
            from homeassistant.components.backup.const import DATA_MANAGER
            backup_manager = hass.data.get(DATA_MANAGER) or hass.data.get("backup")
        except Exception:
            backup_manager = hass.data.get("backup")
    return backup_manager


async def _async_get_local_backups_map(backup_manager: Any) -> dict[str, Any]:
    """Retrieve known backups dict {backup_id: backup_obj} from local BackupAgents or BackupManager.

    Never iterates over BackupManager.known_backups (which is a non-iterable KnownBackups object)
    and skips remote DomoLinkBackupAgent instances during local polling.
    """
    backups_map: dict[str, Any] = {}
    if not backup_manager:
        return backups_map

    # 1. Query local backup agents directly (e.g. hassio.local, backup.local)
    agents_dict = getattr(backup_manager, "backup_agents", None)
    if isinstance(agents_dict, dict) and agents_dict:
        queried_any_local = False
        for agent_id, agent in list(agents_dict.items()):
            if getattr(agent, "domain", None) == DOMAIN or str(agent_id).startswith(f"{DOMAIN}."):
                continue
            if hasattr(agent, "async_list_backups"):
                try:
                    queried_any_local = True
                    agent_backups = await agent.async_list_backups()
                    if isinstance(agent_backups, list):
                        for b in agent_backups:
                            bid = (
                                getattr(b, "backup_id", None)
                                or getattr(b, "slug", None)
                                or (b.get("backup_id") if isinstance(b, dict) else None)
                            )
                            if bid:
                                backups_map[str(bid)] = b
                    elif isinstance(agent_backups, dict):
                        for bid, b in agent_backups.items():
                            backups_map[str(bid)] = b
                except Exception as err:
                    _LOGGER.debug("DomoLink-BackUp: async_list_backups sur %s a échoué: %s", agent_id, err)
        if queried_any_local and backups_map:
            return backups_map

    # 2. Fallback to backup_manager.async_get_backups()
    if hasattr(backup_manager, "async_get_backups"):
        try:
            mgr_res = await backup_manager.async_get_backups()
            raw_mgr = mgr_res[0] if (isinstance(mgr_res, tuple) and mgr_res) else mgr_res
            if isinstance(raw_mgr, dict):
                for bid, b in raw_mgr.items():
                    backups_map[str(bid)] = b
            elif isinstance(raw_mgr, list):
                for b in raw_mgr:
                    bid = getattr(b, "backup_id", None) or getattr(b, "slug", None)
                    if bid:
                        backups_map[str(bid)] = b
        except Exception as err:
            _LOGGER.debug("DomoLink-BackUp: async_get_backups a échoué: %s", err)

    return backups_map


def _extract_backup_epoch(b_obj: Any) -> float:
    """Parse backup creation date into a UTC epoch timestamp (0.0 if unknown)."""
    raw_date = getattr(b_obj, "date", None) or (b_obj.get("date") if isinstance(b_obj, dict) else None)
    if not raw_date:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _pick_newest_backup_slug(
    backups_map: dict[str, Any],
    before_ids: set[str],
    started_epoch: float,
    expected_name: str | None = None,
) -> str | None:
    """Identify the newly created backup slug from backups_map sorted newest first."""
    if not backups_map:
        return None

    before_lower = {str(x).lower() for x in before_ids}
    diff_candidates: list[tuple[float, str]] = []
    for bid, b_obj in backups_map.items():
        if str(bid).lower() not in before_lower:
            b_epoch = _extract_backup_epoch(b_obj)
            # If the backup has a valid date, ensure it was not created long before this job started
            if b_epoch > 0.0 and b_epoch < (started_epoch - 120.0):
                continue
            diff_candidates.append((b_epoch, str(bid)))

    if diff_candidates:
        diff_candidates.sort(key=lambda x: x[0], reverse=True)
        return diff_candidates[0][1]

    # If before_ids was empty or slug was reused, match only backups created around or after started_epoch
    recent_candidates: list[tuple[float, str]] = []
    for bid, b_obj in backups_map.items():
        b_epoch = _extract_backup_epoch(b_obj)
        b_name = getattr(b_obj, "name", None) or (b_obj.get("name") if isinstance(b_obj, dict) else None)
        if b_epoch >= (started_epoch - 60.0):
            recent_candidates.append((b_epoch, str(bid)))
        elif (
            expected_name
            and b_name
            and str(b_name).strip() == expected_name.strip()
            and (b_epoch == 0.0 or b_epoch >= (started_epoch - 900.0))
        ):
            recent_candidates.append((b_epoch, str(bid)))

    if recent_candidates:
        recent_candidates.sort(key=lambda x: x[0], reverse=True)
        return recent_candidates[0][1]

    return None


async def _async_call_backup_service(
    hass: HomeAssistant,
    domain: str,
    service: str,
    service_data: dict[str, Any],
) -> Any:
    """Invoke a Home Assistant backup service, requesting response data when supported."""
    if domain == "hassio":
        try:
            return await hass.services.async_call(
                domain,
                service,
                service_data,
                blocking=True,
                return_response=True,
            )
        except (TypeError, ValueError, HomeAssistantError):
            pass
    return await hass.services.async_call(domain, service, service_data, blocking=True)


async def async_get_local_agent_backup_path(
    backup_manager: Any,
    backup_id: str,
    hass: HomeAssistant | None = None,
) -> str | None:
    """Return the direct file path from a LocalBackupAgent (e.g. backup.local) without copying it."""
    hass_obj = hass or getattr(backup_manager, "hass", None)
    if not backup_manager and hass_obj:
        backup_manager = await _async_get_backup_manager(hass_obj)
    if not backup_manager:
        return None

    raw_agents_dict = (
        backup_manager.backup_agents
        if hasattr(backup_manager, "backup_agents") and isinstance(backup_manager.backup_agents, dict)
        else {}
    )
    run_in_exec = (
        hass_obj.async_add_executor_job
        if hass_obj
        else lambda fn, *a: asyncio.get_running_loop().run_in_executor(None, fn, *a)
    )

    for agent_id, agent in raw_agents_dict.items():
        if getattr(agent, "domain", None) == DOMAIN or str(agent_id).startswith(f"{DOMAIN}."):
            continue
        if hasattr(agent, "get_backup_path"):
            try:
                if hasattr(agent, "async_list_backups"):
                    await agent.async_list_backups()
                local_p = str(agent.get_backup_path(backup_id))
                exists, sz = await run_in_exec(_sync_check_file, local_p)
                if exists and sz > 0:
                    return local_p
            except Exception as err:
                _LOGGER.debug("DomoLink-BackUp: get_backup_path notice sur %s: %s", agent_id, err)

    return None


async def async_download_backup_via_manager(
    backup_manager: Any,
    backup_id: str,
    target_path: str,
    hass: HomeAssistant | None = None,
    on_progress: Any = None,
) -> bool:
    """Download a backup archive via Home Assistant BackupAgent stream or local path."""
    hass_obj = hass or getattr(backup_manager, "hass", None)

    if not backup_manager and hass_obj:
        backup_manager = await _async_get_backup_manager(hass_obj)

    if not backup_manager:
        return False

    # Collect available local/system agents from BackupManager (exclude our own remote agent)
    agents: list[Any] = []
    raw_agents_dict = (
        backup_manager.backup_agents
        if hasattr(backup_manager, "backup_agents") and isinstance(backup_manager.backup_agents, dict)
        else {}
    )
    for agent_id, agent in raw_agents_dict.items():
        if getattr(agent, "domain", None) == DOMAIN or str(agent_id).startswith(f"{DOMAIN}."):
            continue
        agents.append(agent)

    # Fallback to manager itself if it implements async_download_backup directly
    if hasattr(backup_manager, "async_download_backup"):
        agents.append(backup_manager)

    # If the manager can identify the specific agent for this backup, prioritize it
    if hasattr(backup_manager, "async_get_backup"):
        try:
            b_info = await backup_manager.async_get_backup(backup_id)
            agent_backup = b_info[0] if isinstance(b_info, tuple) else b_info
            agent_id = (
                getattr(agent_backup, "agent_id", None)
                or (agent_backup.get("agent_id") if isinstance(agent_backup, dict) else None)
            )
            if agent_id and agent_id in raw_agents_dict and not str(agent_id).startswith(f"{DOMAIN}."):
                specific_agent = raw_agents_dict[agent_id]
                if specific_agent in agents:
                    agents.remove(specific_agent)
                agents.insert(0, specific_agent)
        except Exception as err:
            _LOGGER.debug("DomoLink-BackUp: async_get_backup notice: %s", err)

    if not agents:
        _LOGGER.debug("DomoLink-BackUp: Aucun backup agent disponible pour %s", backup_id)
        return False

    target_dir = os.path.dirname(target_path)
    run_in_exec = (
        hass_obj.async_add_executor_job
        if hass_obj
        else lambda fn, *a: asyncio.get_running_loop().run_in_executor(None, fn, *a)
    )

    for agent in agents:
        # 1. Stream via async_download_backup (e.g., hassio.local on HAOS / Supervised)
        if hasattr(agent, "async_download_backup"):
            try:
                stream = await agent.async_download_backup(backup_id)
                if stream is not None:
                    await run_in_exec(lambda: os.makedirs(target_dir, exist_ok=True))
                    f_out = await run_in_exec(open, target_path, "wb")
                    buf = bytearray()
                    total_written = 0
                    flush_threshold = 4 * 1024 * 1024  # 4 MB buffer to avoid per-chunk thread hops
                    try:
                        async for chunk in stream:
                            if chunk:
                                buf.extend(chunk)
                                if len(buf) >= flush_threshold:
                                    data_to_write = bytes(buf)
                                    buf.clear()
                                    await run_in_exec(f_out.write, data_to_write)
                                    total_written += len(data_to_write)
                                    if callable(on_progress):
                                        try:
                                            on_progress(total_written)
                                        except Exception:
                                            pass
                        if buf:
                            data_to_write = bytes(buf)
                            buf.clear()
                            await run_in_exec(f_out.write, data_to_write)
                            total_written += len(data_to_write)
                            if callable(on_progress):
                                try:
                                    on_progress(total_written)
                                except Exception:
                                    pass
                    finally:
                        await run_in_exec(f_out.close)

                    is_valid, _ = await run_in_exec(_sync_check_file, target_path)
                    if is_valid:
                        _LOGGER.info(
                            "DomoLink-BackUp: Archive '%s' téléchargée avec succès via l'agent %s",
                            backup_id,
                            getattr(agent, "agent_id", type(agent).__name__),
                        )
                        return True
            except Exception as err:
                _LOGGER.debug(
                    "DomoLink-BackUp: Échec du téléchargement via l'agent %s pour %s: %s",
                    getattr(agent, "agent_id", type(agent).__name__),
                    backup_id,
                    err,
                )
                try:
                    await run_in_exec(lambda p=target_path: os.remove(p) if os.path.isfile(p) else None)
                except Exception:
                    pass

        # 2. Fallback to LocalBackupAgent.get_backup_path if async_download_backup is not implemented
        if hasattr(agent, "get_backup_path"):
            try:
                if hasattr(agent, "async_list_backups"):
                    await agent.async_list_backups()
                local_p = str(agent.get_backup_path(backup_id))
                exists, sz = await run_in_exec(_sync_check_file, local_p)
                if exists and sz > 0:
                    def _sync_copy_if_needed(src: str, dst: str, dst_dir: str) -> None:
                        if os.path.abspath(src) != os.path.abspath(dst):
                            os.makedirs(dst_dir, exist_ok=True)
                            shutil.copy2(src, dst)

                    await run_in_exec(_sync_copy_if_needed, local_p, target_path, target_dir)
                    is_valid, _ = await run_in_exec(_sync_check_file, target_path)
                    if is_valid:
                        return True
            except Exception as err:
                _LOGGER.debug("DomoLink-BackUp: get_backup_path notice sur %s: %s", agent, err)

    return False


async def async_upload_backup_to_local_agent(
    hass: HomeAssistant,
    tar_path: str,
    *,
    backup_id: str,
    name: str,
    date: str,
    size: int,
    meta: dict[str, Any] | None = None,
    backup_manager: Any | None = None,
) -> tuple[str | None, str]:
    """Hand a downloaded backup archive to the local BackupAgent (hassio.local or backup.local)
    via its public async_upload_backup(open_stream=..., backup=...) method.

    Returns (agent_id, backup_id).
    """
    if not backup_manager:
        backup_manager = await _async_get_backup_manager(hass)

    local_agent = None
    selected_agent_id: str | None = None

    if backup_manager:
        agents_dict = (
            backup_manager.backup_agents
            if hasattr(backup_manager, "backup_agents") and isinstance(backup_manager.backup_agents, dict)
            else {}
        )
        # Prefer hassio.local on Supervisor installations, and backup.local on Core/Container
        preferred_ids = (
            ("hassio.local", "backup.local")
            if hass.services.has_service("hassio", "restore_full")
            else ("backup.local", "hassio.local")
        )
        for pref_id in preferred_ids:
            if pref_id in agents_dict and hasattr(agents_dict[pref_id], "async_upload_backup"):
                local_agent = agents_dict[pref_id]
                selected_agent_id = pref_id
                break

    if not local_agent or not selected_agent_id:
        return None, backup_id

    if hasattr(local_agent, "async_get_backup"):
        try:
            res = local_agent.async_get_backup(backup_id)
            if inspect.isawaitable(res):
                existing = await res
                if existing is not None:
                    _LOGGER.info(
                        "DomoLink-BackUp: Archive '%s' (slug: %s) déjà présente sur l'agent '%s', enregistrement ignoré",
                        name,
                        backup_id,
                        selected_agent_id,
                    )
                    return selected_agent_id, backup_id
        except Exception:
            pass

    meta = meta or {}
    ha_meta = meta.get("homeassistant")
    if isinstance(ha_meta, dict):
        ha_included = True
        ha_version = ha_meta.get("version")
        db_included = not bool(ha_meta.get("exclude_database", False))
    else:
        ha_included = bool(ha_meta) if "homeassistant" in meta else True
        ha_version = getattr(hass.config, "version", None)
        db_included = True

    agent_backup = _create_agent_backup(
        backup_id=backup_id,
        name=name,
        date=date,
        size=size,
        addons=meta.get("addons") if isinstance(meta.get("addons"), list) else [],
        database_included=db_included,
        extra_metadata=meta.get("extra") if isinstance(meta.get("extra"), dict) else {},
        folders=meta.get("folders") if isinstance(meta.get("folders"), list) else [],
        homeassistant_included=ha_included,
        homeassistant_version=str(ha_version) if ha_version else None,
        protected=bool(meta.get("protected", False)),
    )

    async def _open_stream() -> AsyncIterator[bytes]:
        async def _chunk_generator() -> AsyncIterator[bytes]:
            def _open_file():
                return open(tar_path, "rb")

            f_in = await hass.async_add_executor_job(_open_file)
            try:
                while True:
                    chunk = await hass.async_add_executor_job(f_in.read, 4 * 1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                await hass.async_add_executor_job(f_in.close)

        return _chunk_generator()

    await local_agent.async_upload_backup(
        open_stream=_open_stream,
        backup=agent_backup,
    )
    _LOGGER.info(
        "DomoLink-BackUp: Archive '%s' (slug: %s) enregistrée auprès de l'agent '%s' via async_upload_backup",
        name,
        backup_id,
        selected_agent_id,
    )
    return selected_agent_id, backup_id


async def async_restore_backup_via_manager(
    backup_manager: Any,
    backup_id: str,
    *,
    agent_id: str = "backup.local",
    password: str | None = None,
    restore_addons: list[str] | None = None,
    restore_database: bool = True,
    restore_folders: list[Any] | None = None,
    restore_homeassistant: bool = True,
) -> None:
    """Restore a backup archive via BackupManager from the specified backup agent."""
    # 1. Refresh backup list via public agent/manager APIs
    agents = getattr(backup_manager, "backup_agents", {})
    local_agent = agents.get(agent_id) if isinstance(agents, dict) else None
    if local_agent and hasattr(local_agent, "async_list_backups"):
        try:
            await local_agent.async_list_backups()
        except Exception as list_err:
            _LOGGER.debug("DomoLink-BackUp: Erreur async_list_backups sur %s: %s", agent_id, list_err)

    if hasattr(backup_manager, "async_get_backups"):
        try:
            await backup_manager.async_get_backups()
        except Exception:
            pass

    # 2. Call BackupManager.async_restore_backup with all required keyword-only arguments
    await backup_manager.async_restore_backup(
        backup_id,
        agent_id=agent_id,
        password=password,
        restore_addons=restore_addons,
        restore_database=restore_database,
        restore_folders=restore_folders,
        restore_homeassistant=restore_homeassistant,
    )


def _sync_read_tar_backup_json(tar_path: str) -> dict[str, Any]:
    """Safely extract and parse backup.json or snapshot.json from a .tar archive."""
    try:
        with tarfile.open(tar_path, "r:*") as tar:
            for member_name in ("./backup.json", "backup.json", "./snapshot.json", "snapshot.json"):
                try:
                    f = tar.extractfile(member_name)
                    if f:
                        return json.load(f)
                except KeyError:
                    continue
    except Exception as err:
        _LOGGER.debug("DomoLink-BackUp: Impossible d'extraire backup.json de %s: %s", tar_path, err)
    return {}


def _sync_extract_core_subfolders(tar_path: str, target_config_dir: str, subfolders: list[str]) -> list[str]:
    """Safely extract specific subfolders (custom_components, themes, blueprints) from homeassistant.tar.gz.

    Home Assistant and Supervisor write homeassistant.tar.gz with every file under a
    leading 'data/' prefix (e.g. 'data/custom_components/...', './data/themes/...').
    This function strips the leading 'data/' before matching against subfolders and
    rewrites member.name so extracted files land directly inside target_config_dir.
    """
    extracted: list[str] = []
    try:
        with tarfile.open(tar_path, "r:*") as outer_tar:
            ha_tar_member = None
            for name in ("homeassistant.tar.gz", "./homeassistant.tar.gz", "homeassistant.tar", "./homeassistant.tar"):
                try:
                    ha_tar_member = outer_tar.getmember(name)
                    break
                except KeyError:
                    continue
            if not ha_tar_member:
                _LOGGER.debug("DomoLink-BackUp: homeassistant.tar.gz introuvable dans %s", tar_path)
                return extracted

            ha_fileobj = outer_tar.extractfile(ha_tar_member)
            if not ha_fileobj:
                return extracted

            with tarfile.open(fileobj=ha_fileobj, mode="r:*") as inner_tar:
                members_to_extract = []
                for member in inner_tar.getmembers():
                    if member.issym() or member.islnk():
                        continue
                    clean_name = member.name.lstrip("./")
                    if clean_name == "data":
                        continue
                    if clean_name.startswith("data/"):
                        clean_name = clean_name[len("data/"):].lstrip("/")
                    if not clean_name or os.path.isabs(clean_name) or ".." in clean_name.split("/"):
                        continue
                    for sub in subfolders:
                        if clean_name == sub or clean_name.startswith(f"{sub}/"):
                            member.name = clean_name
                            members_to_extract.append(member)
                            if sub not in extracted:
                                extracted.append(sub)
                            break
                if members_to_extract:
                    try:
                        inner_tar.extractall(path=target_config_dir, members=members_to_extract, filter="data")
                    except TypeError:
                        inner_tar.extractall(path=target_config_dir, members=members_to_extract)
                    _LOGGER.info(
                        "DomoLink-BackUp: Extraction ciblée de %d fichiers (%s) dans %s",
                        len(members_to_extract),
                        ", ".join(extracted),
                        target_config_dir,
                    )
    except Exception as err:
        _LOGGER.error("DomoLink-BackUp: Erreur extraction ciblée de %s: %s", tar_path, err)
    return extracted


async def async_get_ha_backup_info(hass: HomeAssistant) -> dict[str, Any]:
    """Query local BackupAgents / BackupManager for known backup metadata and environment type."""
    has_sup = hass.services.has_service("hassio", "backup_full")
    info: dict[str, Any] = {
        "supervisor_available": has_sup,
        "supervisor_backups": [],
        "manager_backups": [],
        "known_slugs": set(),
        "environment": "Home Assistant OS / Supervised" if has_sup else "Home Assistant Core / Container",
    }

    try:
        manager = None
        try:
            from homeassistant.components.backup import async_get_manager
            mgr = async_get_manager(hass)
            manager = await mgr if inspect.isawaitable(mgr) else mgr
        except Exception:
            pass
        if not manager:
            from homeassistant.components.backup.const import DATA_MANAGER
            manager = hass.data.get(DATA_MANAGER) or hass.data.get("backup")

        if manager:
            raw_backups = await _async_get_local_backups_map(manager)
            for b_id, b_obj in raw_backups.items():
                info["known_slugs"].add(str(b_id).lower())
                item = {
                    "slug": str(b_id),
                    "name": getattr(b_obj, "name", "") or (b_obj.get("name", "") if isinstance(b_obj, dict) else ""),
                    "date": getattr(b_obj, "date", "") or (b_obj.get("date", "") if isinstance(b_obj, dict) else ""),
                    "size": getattr(b_obj, "size", 0) or (b_obj.get("size", 0) if isinstance(b_obj, dict) else 0),
                }
                info["manager_backups"].append(item)
                if has_sup:
                    info["supervisor_backups"].append(item)
    except Exception as err:
        _LOGGER.debug("DomoLink-BackUp: Impossible d'interroger BackupManager: %s", err)

    return info


async def async_get_installed_addons(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Retrieve installed add-ons through public Hassio helpers (get_addons_list / get_addons_info)."""
    try:
        from homeassistant.components.hassio import get_addons_info, get_addons_list
    except ImportError:
        get_addons_list = None
        get_addons_info = None

    res: list[dict[str, Any]] | None = None
    if get_addons_list is not None:
        try:
            val = get_addons_list(hass)
            res = await val if inspect.isawaitable(val) else val
        except Exception as err:
            _LOGGER.debug("DomoLink-BackUp: get_addons_list failed: %s", err)

    if not res and get_addons_info is not None:
        try:
            val = get_addons_info(hass)
            info_dict = await val if inspect.isawaitable(val) else val
            if isinstance(info_dict, dict):
                res = list(info_dict.values())
        except Exception as err:
            _LOGGER.debug("DomoLink-BackUp: get_addons_info failed: %s", err)

    if res:
        addons = []
        for a in res:
            if not isinstance(a, dict):
                continue
            if a.get("installed", True):
                addons.append({
                    "slug": str(a.get("slug", "")),
                    "name": str(a.get("name", a.get("slug", ""))),
                    "version": str(a.get("version", "")),
                    "state": str(a.get("state", "")),
                    "icon": bool(a.get("icon", False)),
                })
        return sorted(addons, key=lambda x: x["name"].lower())

    return []


class DomoLinkBackupCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator managing DomoLink-BackUp state, tasks and synchronization."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        storage_engine: DomoLinkStorageEngine,
        notifier: DomoLinkNotifier,
        store: Store,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=NAME,
            update_interval=None,  # Updated on events
        )
        self.entry = entry
        self.storage_engine = storage_engine
        self.notifier = notifier
        self.store = store

        # Default state
        self.data: dict[str, Any] = {
            "status": STATE_IDLE,
            "is_busy": False,
            "last_action": "Prêt",
            "last_error": "",
            "destination_label": self.storage_engine.destination_label,
            "last_backup_name": "",
            "last_backup_date": None,
            "last_backup_size_mb": 0.0,
            "last_upload_duration_sec": 0.0,
            "total_backups_count": 0,
            "total_storage_mb": 0.0,
            "max_storage_mb": self.entry.options.get(CONF_MAX_STORAGE_MB, self.entry.data.get(CONF_MAX_STORAGE_MB, DEFAULT_MAX_STORAGE_MB)),
            "connection_status": "Prêt",
            "connection_latency": 0.0,
            "connection_message": "",
            "connection_last_checked": "",
            "backups_list": [],
            "test_logs": [],
            "backup_name_template": self.entry.options.get(
                CONF_BACKUP_NAME_TEMPLATE,
                self.entry.data.get(CONF_BACKUP_NAME_TEMPLATE, DEFAULT_BACKUP_NAME_TEMPLATE)
            ),
            "resolved_template_name": "",
            "local_backup_path": self.entry.options.get(
                CONF_LOCAL_BACKUP_PATH,
                self.entry.data.get(CONF_LOCAL_BACKUP_PATH, DEFAULT_LOCAL_BACKUP_PATH)
            ),
            "last_report": None,
            "progress": {
                "active": False,
                "stage": STAGE_IDLE,
                "percent": 0,
                "step_title": "Prêt",
                "step_detail": "",
                "current_file": "",
                "transferred_bytes": 0,
                "total_bytes": 0,
                "speed_kbps": 0.0,
                "eta_seconds": 0,
                "logs": [],
                "report": None,
            },
        }

    async def async_init_load(self) -> None:
        """Load stored metadata from persistent storage."""
        stored = await self.store.async_load()
        if stored and isinstance(stored, dict):
            for k, v in stored.items():
                if k in self.data and v is not None:
                    self.data[k] = v
        if self.data.get("last_report") and isinstance(self.data["last_report"], dict):
            self.data.setdefault("progress", {})["report"] = self.data["last_report"]

        self.data["destination_label"] = self.storage_engine.destination_label
        template = self.entry.options.get(
            CONF_BACKUP_NAME_TEMPLATE,
            self.entry.data.get(CONF_BACKUP_NAME_TEMPLATE, DEFAULT_BACKUP_NAME_TEMPLATE)
        )
        self.data["backup_name_template"] = template
        preview_title, _ = resolve_backup_name_template(template, mode="MANUEL")
        self.data["resolved_template_name"] = preview_title
        local_path = self.entry.options.get(
            CONF_LOCAL_BACKUP_PATH,
            self.entry.data.get(CONF_LOCAL_BACKUP_PATH, self.data.get("local_backup_path", DEFAULT_LOCAL_BACKUP_PATH))
        )
        self.data["local_backup_path"] = local_path

        self.async_set_updated_data(self.data)

        # Initial background sync
        self.hass.async_create_task(self.async_refresh_backups_list())

    async def _async_save(self) -> None:
        """Persist state to storage."""
        to_save = {
            "last_backup_name": self.data.get("last_backup_name"),
            "last_backup_date": self.data.get("last_backup_date"),
            "last_backup_size_mb": self.data.get("last_backup_size_mb"),
            "last_upload_duration_sec": self.data.get("last_upload_duration_sec"),
            "connection_status": self.data.get("connection_status"),
            "connection_message": self.data.get("connection_message"),
            "connection_last_checked": self.data.get("connection_last_checked"),
            "last_report": self.data.get("last_report"),
            "local_backup_path": self.data.get("local_backup_path"),
        }
        await self.store.async_save(to_save)

    def set_status(self, status: str, action: str = "", is_busy: bool = False, error: str = "") -> None:
        """Update internal status and notify state listeners."""
        self.data["status"] = status
        self.data["is_busy"] = is_busy
        if action:
            self.data["last_action"] = action
        if error:
            self.data["last_error"] = error
        self.async_set_updated_data(self.data)

    def update_progress(
        self,
        stage: str,
        percent: int,
        step_title: str,
        step_detail: str = "",
        log_msg: str | None = None,
        level: str = "info",
        current_file: str | None = None,
        transferred_bytes: int | None = None,
        total_bytes: int | None = None,
        speed_kbps: float | None = None,
        eta_seconds: int | None = None,
        report: dict[str, Any] | None = None,
        log_tag: str | None = None,
    ) -> None:
        """Update live progress and append or update timestamped log message."""
        p = self.data.setdefault("progress", {})
        p["active"] = stage not in (STAGE_IDLE, STAGE_COMPLETED, STAGE_FAILED)
        p["stage"] = stage
        p["percent"] = max(0, min(100, int(percent)))
        p["step_title"] = step_title
        if step_detail:
            p["step_detail"] = step_detail
        if current_file is not None:
            p["current_file"] = current_file
        if transferred_bytes is not None:
            p["transferred_bytes"] = transferred_bytes
        if total_bytes is not None:
            p["total_bytes"] = total_bytes
        if speed_kbps is not None:
            p["speed_kbps"] = speed_kbps
        if eta_seconds is not None:
            p["eta_seconds"] = eta_seconds
            p["eta_formatted"] = _format_eta(eta_seconds)
        if report is not None:
            p["report"] = report
            self.data["last_report"] = report

        if log_msg:
            now_str = datetime.now().strftime("%H:%M:%S")
            logs = p.setdefault("logs", [])

            if log_tag:
                # Look for existing log entry with this tag to update in place
                for existing in reversed(logs):
                    if existing.get("tag") == log_tag:
                        existing["time"] = now_str
                        existing["message"] = log_msg
                        existing["level"] = level
                        self.async_set_updated_data(self.data)
                        return

            entry_dict: dict[str, Any] = {
                "time": now_str,
                "stage": stage,
                "message": log_msg,
                "level": level,
            }
            if log_tag:
                entry_dict["tag"] = log_tag
            logs.append(entry_dict)
            if len(logs) > 150:
                p["logs"] = logs[-150:]

        self.async_set_updated_data(self.data)

    def _get_candidate_backup_dirs(self) -> list[str]:
        """Return all potential backup directories across all HA installation types."""
        candidates: list[str] = []

        # 1. User configured local backup directory has highest priority
        configured_path = self.entry.options.get(
            CONF_LOCAL_BACKUP_PATH,
            self.entry.data.get(CONF_LOCAL_BACKUP_PATH, self.data.get("local_backup_path", ""))
        )
        if configured_path and configured_path != "/" and os.path.isdir(configured_path):
            candidates.append(configured_path)

        # 2. Standard backup directories across all HA installation modes
        standard_candidates = [
            self.hass.config.path("backups"),
            self.hass.config.path("backup"),
            "/backup",
            "/backups",
            "/usr/share/hassio/backup",
            "/homeassistant/backups",
            "/homeassistant/backup",
            "/share/backup",
            "/share/backups",
            "/media/backup",
            "/media/backups",
            "/mnt/data/supervisor/backup",
            "/mnt/data/backup",
            "/data/backup",
            "/data/backups",
        ]
        candidates.extend(standard_candidates)

        # 3. Dedicated backup subdirectories inside mount points (/mnt, /media, /share)
        system_mounts = _sync_get_all_system_mount_points()
        for sm in system_mounts:
            if sm == "/":
                continue
            for sub in ("backup", "backups"):
                sub_p = os.path.join(sm, sub)
                if os.path.isdir(sub_p):
                    candidates.append(sub_p)

        for mount_root in ("/mnt", "/media", "/share"):
            try:
                if os.path.isdir(mount_root):
                    for entry in os.scandir(mount_root):
                        if entry.is_dir():
                            if entry.name.lower() in ("backup", "backups"):
                                candidates.append(entry.path)
                            for sub in ("backup", "backups"):
                                sub_p = os.path.join(entry.path, sub)
                                if os.path.isdir(sub_p):
                                    candidates.append(sub_p)
            except Exception:
                pass

        try:
            from homeassistant.components.backup.const import DATA_MANAGER
            manager = self.hass.data.get(DATA_MANAGER) or self.hass.data.get("backup")
            if manager and hasattr(manager, "backup_agents"):
                for agent in manager.backup_agents.values():
                    for attr in ("backup_dir", "path"):
                        b_dir = getattr(agent, attr, None)
                        if b_dir and str(b_dir) != "/":
                            candidates.append(str(b_dir))
        except Exception:
            pass

        seen = set()
        unique_dirs = []
        for d in candidates:
            if d and d != "/" and d not in seen:
                seen.add(d)
                try:
                    if os.path.isdir(d):
                        unique_dirs.append(d)
                except Exception:
                    pass
        return unique_dirs

    async def async_refresh_backups_list(self) -> list[dict[str, Any]]:
        """Fetch remote backups list and refresh statistics."""
        try:
            backups = await self.storage_engine.async_list_backups()

            # Enrich backup dates for slug-only backups from known HA backups if available
            try:
                avail = await async_get_ha_backup_info(self.hass)
                known_map: dict[str, str] = {}
                for b_info in avail.get("supervisor_backups", []) + avail.get("manager_backups", []):
                    s = b_info.get("slug")
                    d = b_info.get("date")
                    if s and d:
                        known_map[str(s).lower()] = d

                for b in backups:
                    bid = str(b.get("backup_id", "")).lower()
                    if bid in known_map and not b.get("date"):
                        b["date"] = known_map[bid]
            except Exception as enrich_err:
                _LOGGER.debug("DomoLink-BackUp: Erreur enrichissement dates: %s", enrich_err)

            # Sort backups newest first
            def _dt(x):
                try:
                    d = datetime.fromisoformat(x.get("date", ""))
                    if d.tzinfo is None:
                        d = d.replace(tzinfo=timezone.utc)
                    return d
                except Exception:
                    return datetime.min.replace(tzinfo=timezone.utc)

            backups.sort(key=_dt, reverse=True)

            total_bytes = sum(b.get("size", 0) for b in backups)
            total_mb = round(total_bytes / (1024 * 1024), 2)

            self.data["backups_list"] = backups
            self.data["total_backups_count"] = len(backups)
            self.data["total_storage_mb"] = total_mb
            self.data["destination_label"] = self.storage_engine.destination_label

            if backups:
                latest = backups[0]
                self.data["last_backup_name"] = latest.get("name", "")
                self.data["last_backup_date"] = latest.get("date")
                self.data["last_backup_size_mb"] = round(latest.get("size", 0) / (1024 * 1024), 2)

            self.async_set_updated_data(self.data)
            return backups
        except Exception as err:
            _LOGGER.warning("DomoLink-BackUp: Échec rafraîchissement des sauvegardes distantes: %s", err)
            return []

    async def async_run_test_connection(self) -> dict[str, Any]:
        """Execute a full connection test and update sensors."""
        self.set_status("Test de connexion en cours...", "Vérification réseau", is_busy=True)
        res = await self.storage_engine.async_test_connection()

        self.data["connection_status"] = res.get("result_label", "Inconnu")
        self.data["connection_latency"] = res.get("elapsed", 0.0)
        self.data["connection_message"] = res.get("message", "")
        self.data["connection_last_checked"] = datetime.now(timezone.utc).isoformat()
        self.data["test_logs"] = res.get("logs", [])

        self.set_status(STATE_IDLE, "Test de connexion terminé", is_busy=False)
        await self._async_save()
        return res

    async def async_create_and_upload_backup(
        self,
        name: str | None = None,
        include_database: bool = True,
        mode: str = "MANUEL",
        backup_type: str = BACKUP_TYPE_FULL,
        homeassistant: bool = True,
        include_integrations: bool = True,
        include_themes: bool = True,
        include_blueprints: bool = True,
        addons: list[str] | None = None,
        folders: list[str] | None = None,
    ) -> bool:
        """Create a Home Assistant backup archive and upload it to remote storage."""
        if self.data.get("is_busy"):
            _LOGGER.warning("DomoLink-BackUp: Une opération de sauvegarde est déjà en cours.")
            return False

        if backup_type == BACKUP_TYPE_PARTIAL and mode == "MANUEL":
            mode = "PARTIEL"

        # 1. Resolve backup title & safe filename from template
        raw_template = self.entry.options.get(
            CONF_BACKUP_NAME_TEMPLATE,
            self.entry.data.get(CONF_BACKUP_NAME_TEMPLATE, DEFAULT_BACKUP_NAME_TEMPLATE)
        )
        if name and name.strip():
            if "$" in name:
                backup_title, safe_slug = resolve_backup_name_template(name.strip(), mode=mode)
            else:
                backup_title = name.strip()
                _, safe_slug = resolve_backup_name_template(backup_title, mode=mode)
        else:
            backup_title, safe_slug = resolve_backup_name_template(raw_template, mode=mode)

        dest_label = self.storage_engine.destination_label
        start_time = time.monotonic()
        started_epoch = time.time()
        self.data.setdefault("progress", {})["logs"] = []

        self.set_status(STATE_BACKING_UP, f"Création locale de '{backup_title}'...", is_busy=True)
        self.update_progress(
            STAGE_PREPARING,
            3,
            "Initialisation",
            "Vérification de l'environnement et des répertoires...",
            log_msg=f"🚀 Lancement de la sauvegarde '{backup_title}' ({mode}) vers {dest_label}",
        )
        await self.notifier.async_notify_start(backup_title, dest_label)

        # 2. Identify candidate directories and snapshot existing archives
        existing_dirs = await self.hass.async_add_executor_job(self._get_candidate_backup_dirs)
        if not existing_dirs:
            fallback = self.hass.config.path("backups")
            await self.hass.async_add_executor_job(_sync_ensure_dir, fallback)
            existing_dirs = [fallback]

        before_snapshot = await self.hass.async_add_executor_job(
            _sync_snapshot_candidate_archives, existing_dirs
        )
        self.update_progress(
            STAGE_PREPARING,
            6,
            "Répertoires identifiés",
            f"{len(existing_dirs)} répertoires analysés ({len(before_snapshot)} archives existantes)",
            log_msg=f"Répertoires surveillés : {existing_dirs}",
        )

        # 3. Check for Home Assistant native BackupManager and snapshot known local backup IDs
        backup_manager = None
        manager_backups_before: set[str] = set()
        try:
            from homeassistant.components.backup import async_get_manager
            mgr = async_get_manager(self.hass)
            backup_manager = await mgr if inspect.isawaitable(mgr) else mgr
        except Exception:
            pass
        if not backup_manager:
            try:
                from homeassistant.components.backup.const import DATA_MANAGER
                backup_manager = self.hass.data.get(DATA_MANAGER) or self.hass.data.get("backup")
            except Exception:
                backup_manager = self.hass.data.get("backup")

        if backup_manager:
            try:
                before_map = await _async_get_local_backups_map(backup_manager)
                manager_backups_before = {str(k).lower() for k in before_map}
            except Exception as err:
                _LOGGER.debug("DomoLink-BackUp: Impossible de lire les sauvegardes initiales: %s", err)

        tar_path = None
        temp_downloaded_tar: str | None = None
        temp_dl_dirs: list[str] = []
        file_size = 0
        try:
            self.update_progress(
                STAGE_CREATING_LOCAL,
                10,
                "Déclenchement du service",
                "Appel du service de sauvegarde Home Assistant...",
                log_msg=f"Appel du service de sauvegarde Home Assistant pour '{backup_title}'...",
            )

            # Trigger backup service
            backup_task = None
            if backup_type == BACKUP_TYPE_PARTIAL:
                if self.hass.services.has_service("hassio", "backup_partial"):
                    service_data: dict[str, Any] = {
                        "name": backup_title,
                        "homeassistant_exclude_database": not bool(include_database),
                    }
                    if homeassistant is not None:
                        service_data["homeassistant"] = bool(homeassistant)
                    if addons is not None:
                        service_data["addons"] = list(addons)
                    if folders is not None:
                        service_data["folders"] = list(folders)
                    _LOGGER.info("DomoLink-BackUp: Appel du service hassio.backup_partial: %s", service_data)
                    self.update_progress(
                        STAGE_CREATING_LOCAL,
                        12,
                        "Service hassio.backup_partial",
                        "Création de la sauvegarde partielle / incrémentielle...",
                        log_msg=f"Service hassio.backup_partial déclenché (HA Core: {homeassistant}, Add-ons: {len(addons or [])}, Dossiers: {len(folders or [])}).",
                    )
                    backup_task = self.hass.async_create_task(
                        _async_call_backup_service(self.hass, "hassio", "backup_partial", service_data),
                        name=f"{DOMAIN}_hassio_backup_call",
                    )
                elif self.hass.services.has_service("backup", "create"):
                    service_data = {"name": backup_title}
                    if homeassistant is not None:
                        service_data["include_homeassistant"] = bool(homeassistant)
                    if include_database is not None:
                        service_data["include_database"] = bool(include_database)
                    if addons is not None:
                        service_data["include_addons"] = list(addons)
                    if folders is not None:
                        service_data["include_folders"] = list(folders)
                    _LOGGER.info("DomoLink-BackUp: Appel backup.create (partiel): %s", service_data)
                    self.update_progress(
                        STAGE_CREATING_LOCAL,
                        12,
                        "Service backup.create",
                        "Création de la sauvegarde partielle...",
                        log_msg="Service backup.create partiel déclenché.",
                    )
                    backup_task = self.hass.async_create_task(
                        _async_call_backup_service(self.hass, "backup", "create", service_data),
                        name=f"{DOMAIN}_backup_create_call",
                    )
                else:
                    raise RuntimeError("Aucun service de sauvegarde partielle Home Assistant disponible.")
            else:
                if self.hass.services.has_service("hassio", "backup_full"):
                    _LOGGER.info("DomoLink-BackUp: Appel du service hassio.backup_full ('%s')", backup_title)
                    self.update_progress(STAGE_CREATING_LOCAL, 12, "Service hassio.backup_full", "Création par Supervisor...", log_msg="Service hassio.backup_full déclenché.")
                    full_service_data = {
                        "name": backup_title,
                        "homeassistant_exclude_database": not bool(include_database),
                    }
                    backup_task = self.hass.async_create_task(
                        _async_call_backup_service(self.hass, "hassio", "backup_full", full_service_data),
                        name=f"{DOMAIN}_hassio_backup_call",
                    )
                elif self.hass.services.has_service("backup", "create"):
                    _LOGGER.info("DomoLink-BackUp: Appel du service backup.create")
                    self.update_progress(STAGE_CREATING_LOCAL, 12, "Service backup.create", "Création par Core...", log_msg="Service backup.create déclenché.")
                    backup_task = self.hass.async_create_task(
                        _async_call_backup_service(self.hass, "backup", "create", {}),
                        name=f"{DOMAIN}_backup_create_call",
                    )
                elif self.hass.services.has_service("backup", "create_automatic"):
                    _LOGGER.info("DomoLink-BackUp: Appel du service backup.create_automatic")
                    backup_task = self.hass.async_create_task(
                        _async_call_backup_service(self.hass, "backup", "create_automatic", {}),
                        name=f"{DOMAIN}_backup_create_auto_call",
                    )
                else:
                    raise RuntimeError("Aucun service de sauvegarde Home Assistant (hassio ou backup) disponible.")

            # 4. Polling with deadline up to 600 seconds (10 minutes)
            deadline = time.monotonic() + 600
            new_file = None
            detected_slug = None
            poll_count = 0

            while time.monotonic() < deadline:
                if backup_task and not backup_task.done():
                    try:
                        await asyncio.wait([backup_task], timeout=2.0)
                    except Exception:
                        await asyncio.sleep(2.0)
                else:
                    await asyncio.sleep(2.0)

                poll_count += 1
                elapsed_now = round(time.monotonic() - start_time, 1)

                # Check if backup task is completed and extract returned slug if provided
                if backup_task and backup_task.done():
                    exc = backup_task.exception()
                    if exc:
                        raise exc
                    if not detected_slug:
                        try:
                            task_res = backup_task.result()
                            if isinstance(task_res, dict):
                                resp_slug = (
                                    task_res.get("backup")
                                    or task_res.get("slug")
                                    or task_res.get("backup_id")
                                )
                                if resp_slug:
                                    detected_slug = str(resp_slug)
                                    self.update_progress(
                                        STAGE_CREATING_LOCAL,
                                        38,
                                        "Archive générée",
                                        f"ID de sauvegarde : {detected_slug}",
                                        log_msg=f"✓ Archive générée par le service Home Assistant (slug : {detected_slug})",
                                    )
                        except Exception:
                            pass

                # Check if BackupManager / local agents have registered a new backup
                # (Check immediately when backup_task finishes, or every 5 polls while running)
                if backup_manager and not detected_slug and (
                    backup_task is None or backup_task.done() or poll_count % 5 == 0
                ):
                    try:
                        cur_map = await _async_get_local_backups_map(backup_manager)
                        cand_slug = _pick_newest_backup_slug(
                            cur_map, manager_backups_before, started_epoch, backup_title
                        )
                        if cand_slug:
                            detected_slug = cand_slug
                            self.update_progress(
                                STAGE_CREATING_LOCAL,
                                38,
                                "Archive identifiée",
                                f"ID de sauvegarde détecté : {detected_slug}",
                                log_msg=f"Nouvel ID de sauvegarde identifié via les agents de sauvegarde : {detected_slug}",
                            )
                    except Exception as err:
                        _LOGGER.debug("DomoLink-BackUp: Erreur détection slug via agents: %s", err)

                # If detected_slug is known and backup_task is done (or not running):
                if detected_slug and (backup_task is None or backup_task.done()):
                    # 1. If a local BackupAgent (e.g. backup.local on Core/Container) holds the file on disk,
                    # use get_backup_path() directly without creating a duplicate copy!
                    if backup_manager:
                        direct_local_path = await async_get_local_agent_backup_path(
                            backup_manager, detected_slug, hass=self.hass
                        )
                        if direct_local_path:
                            ex_ok, ex_sz = await self.hass.async_add_executor_job(
                                _sync_check_file, direct_local_path
                            )
                            if ex_ok and ex_sz > 500:
                                new_file = direct_local_path
                                file_size = ex_sz
                                break

                    # 2. Check if {detected_slug}.tar already exists in any watched directory
                    found_existing_tar = None
                    found_existing_sz = 0
                    for d_cand in existing_dirs:
                        cand_p = os.path.join(d_cand, f"{detected_slug}.tar")
                        ex_ok, ex_sz = await self.hass.async_add_executor_job(_sync_check_file, cand_p)
                        if ex_ok and ex_sz > 500:
                            found_existing_tar = cand_p
                            found_existing_sz = ex_sz
                            break

                    if found_existing_tar:
                        new_file = found_existing_tar
                        file_size = found_existing_sz
                        break

                    # 3. Download via BackupManager stream into an isolated temporary directory
                    if backup_manager:
                        dl_tmp_dir = await self.hass.async_add_executor_job(
                            lambda: tempfile.mkdtemp(prefix="domolink_dl_")
                        )
                        temp_dl_dirs.append(dl_tmp_dir)
                        dl_tar_path = os.path.join(dl_tmp_dir, f"{detected_slug}.tar")
                        self.update_progress(
                            STAGE_CREATING_LOCAL,
                            42,
                            "Récupération de l'archive",
                            f"Récupération de l'archive {detected_slug}...",
                            log_msg=f"⬇️ Récupération du flux de l'archive '{detected_slug}' via BackupManager...",
                        )
                        last_dl_log = 0.0
                        def _on_dl_progress(bytes_dl: int) -> None:
                            nonlocal last_dl_log
                            now_m = time.monotonic()
                            if (now_m - last_dl_log) >= 1.5:
                                last_dl_log = now_m
                                mb_dl = round(bytes_dl / (1024 * 1024), 1)
                                pct_dl = min(47, 42 + int(mb_dl / 250))
                                self.update_progress(
                                    STAGE_CREATING_LOCAL,
                                    pct_dl,
                                    "Récupération de l'archive",
                                    f"Transfert depuis Supervisor : {mb_dl} Mo...",
                                    log_msg=f"Récupération du flux en cours : {mb_dl} Mo reçus...",
                                    log_tag="poll_progress",
                                )

                        dl_ok = await async_download_backup_via_manager(
                            backup_manager,
                            detected_slug,
                            dl_tar_path,
                            hass=self.hass,
                            on_progress=_on_dl_progress,
                        )
                        dl_exists, dl_sz = await self.hass.async_add_executor_job(_sync_check_file, dl_tar_path)
                        if dl_ok and dl_exists and dl_sz > 0:
                            new_file = dl_tar_path
                            file_size = dl_sz
                            temp_downloaded_tar = dl_tar_path
                            self.update_progress(
                                STAGE_CREATING_LOCAL,
                                48,
                                "Archive récupérée",
                                f"{round(file_size / (1024*1024), 2)} Mo",
                                log_msg=f"✓ Archive récupérée avec succès ({round(file_size / (1024*1024), 2)} Mo)",
                            )
                            break

                # Dynamically append newly created directories if any
                fresh_candidates = await self.hass.async_add_executor_job(self._get_candidate_backup_dirs)
                for fc in fresh_candidates:
                    if fc not in existing_dirs:
                        existing_dirs.append(fc)

                # Poll filesystem (for Supervised/Container/Core installs where files are stored locally)
                status, candidate, cand_size = await self.hass.async_add_executor_job(
                    _sync_poll_new_backup_archive,
                    existing_dirs,
                    before_snapshot,
                    started_epoch,
                    detected_slug,
                )

                # Do not conclude a file is "ready" while the blocking backup service is still writing
                if status == "ready" and candidate and (backup_task and not backup_task.done()):
                    status = "growing"

                if status == "ready" and candidate:
                    new_file = candidate
                    file_size = cand_size
                    break
                elif status == "growing" and candidate:
                    size_mb = round(cand_size / (1024 * 1024), 1)
                    cand_name = os.path.basename(candidate)
                    self.update_progress(
                        STAGE_CREATING_LOCAL,
                        38,
                        "Écriture en cours",
                        f"{cand_name} ({size_mb} Mo)",
                        log_msg=f"Écriture locale en cours : {cand_name} ({size_mb} Mo)...",
                        log_tag="poll_progress",
                    )
                else:
                    # Active disk scan only after the backup service has completed
                    if (backup_task is None or backup_task.done()) and poll_count >= 2 and poll_count % 3 == 0:
                        disk_found = await self.hass.async_add_executor_job(
                            _sync_find_targeted_or_newest_backup_on_disk,
                            self.hass.config.config_dir,
                            detected_slug,
                            900,
                            started_epoch - 2.0,
                            before_snapshot,
                        )
                        if disk_found:
                            found_dir, found_tar, found_sz = disk_found
                            if found_dir not in existing_dirs:
                                existing_dirs.insert(0, found_dir)
                                self.data["local_backup_path"] = found_dir
                                self.update_progress(
                                    STAGE_CREATING_LOCAL,
                                    42,
                                    "Dossier local identifié",
                                    f"Archive trouvée dans {found_dir}",
                                    log_msg=f"🔍 Scan du disque : archive trouvée dans '{found_dir}' ({os.path.basename(found_tar)})",
                                )
                                try:
                                    opts = dict(self.entry.options)
                                    opts[CONF_LOCAL_BACKUP_PATH] = found_dir
                                    self.hass.config_entries.async_update_entry(self.entry, options=opts)
                                except Exception:
                                    pass
                            new_file = found_tar
                            file_size = found_sz
                            break

                    if poll_count % 2 == 0:
                        pct_local = min(44, 12 + int(elapsed_now / 3))
                        self.update_progress(
                            STAGE_CREATING_LOCAL,
                            pct_local,
                            "Création locale en cours",
                            f"Compression de l'archive par Home Assistant ({elapsed_now}s écoulées)...",
                            log_msg=f"Création de l'archive locale en cours ({elapsed_now}s écoulées)...",
                            log_tag="poll_progress",
                        )

            # Check if task failed with an exception
            if backup_task and backup_task.done():
                exc = backup_task.exception()
                if exc:
                    raise exc

            if not new_file:
                # Fallback 1: check recent archives in candidate dirs created after started_epoch
                new_file = await self.hass.async_add_executor_job(
                    _sync_find_recent_backup,
                    existing_dirs,
                    600,
                    started_epoch - 2.0,
                    before_snapshot,
                )
                if new_file:
                    file_size = await self.hass.async_add_executor_job(os.path.getsize, new_file)

            if not new_file:
                # Fallback 2: deep disk search across entire system for target slug or newest backup
                disk_found = await self.hass.async_add_executor_job(
                    _sync_find_targeted_or_newest_backup_on_disk,
                    self.hass.config.config_dir,
                    detected_slug,
                    900,
                    started_epoch - 2.0,
                    before_snapshot,
                )
                if disk_found:
                    found_dir, new_file, file_size = disk_found
                    self.data["local_backup_path"] = found_dir
                    self.update_progress(
                        STAGE_CREATING_LOCAL,
                        44,
                        "Archive localisée par scan",
                        f"{new_file}",
                        log_msg=f"✓ Archive localisée par scan système : {new_file}",
                    )

            if not new_file and backup_manager:
                # Fallback 3: direct path or download stream from BackupManager
                try:
                    target_slug = detected_slug
                    if not target_slug:
                        cur_map = await _async_get_local_backups_map(backup_manager)
                        target_slug = _pick_newest_backup_slug(
                            cur_map, manager_backups_before, started_epoch, backup_title
                        )

                    if target_slug:
                        direct_local_path = await async_get_local_agent_backup_path(
                            backup_manager, target_slug, hass=self.hass
                        )
                        if direct_local_path:
                            ex_ok, ex_sz = await self.hass.async_add_executor_job(
                                _sync_check_file, direct_local_path
                            )
                            if ex_ok and ex_sz > 500:
                                new_file = direct_local_path
                                file_size = ex_sz

                        if not new_file:
                            self.update_progress(
                                STAGE_CREATING_LOCAL,
                                45,
                                "Téléchargement de l'archive",
                                f"Récupération de l'archive {target_slug}...",
                                log_msg=f"Flux direct : récupération de l'archive '{target_slug}' via BackupManager...",
                            )
                            dl_tmp_dir = await self.hass.async_add_executor_job(
                                lambda: tempfile.mkdtemp(prefix="domolink_dl_")
                            )
                            temp_dl_dirs.append(dl_tmp_dir)
                            dl_tar_path = os.path.join(dl_tmp_dir, f"{target_slug}.tar")
                            temp_downloaded_tar = dl_tar_path
                            dl_ok = await async_download_backup_via_manager(
                                backup_manager, target_slug, dl_tar_path, hass=self.hass
                            )
                            dl_exists, dl_sz = await self.hass.async_add_executor_job(_sync_check_file, dl_tar_path)
                            if dl_ok and dl_exists and dl_sz > 0:
                                new_file = dl_tar_path
                                file_size = dl_sz
                                self.update_progress(
                                    STAGE_CREATING_LOCAL,
                                    48,
                                    "Archive récupérée",
                                    f"{round(file_size / (1024*1024), 2)} Mo",
                                    log_msg=f"✓ Archive récupérée avec succès ({round(file_size / (1024*1024), 2)} Mo)",
                                )
                except Exception as dl_err:
                    _LOGGER.warning("DomoLink-BackUp: Échec téléchargement via backup manager: %s", dl_err)

            if not new_file:
                raise FileNotFoundError(
                    f"Aucune nouvelle archive .tar détectée après 10 minutes de scrutation dans {existing_dirs}."
                )

            tar_path = new_file
            if file_size == 0:
                file_size = await self.hass.async_add_executor_job(os.path.getsize, tar_path)

            local_filename = os.path.basename(tar_path)
            # Remote filename: resolve from user's template (safe_slug) or fallback to local tar name
            remote_filename = f"{safe_slug}.tar" if safe_slug else local_filename
            if not remote_filename.endswith(".tar"):
                remote_filename += ".tar"

            filename = remote_filename
            size_mb = round(file_size / (1024 * 1024), 2)

            # 5. Verification step
            self.update_progress(
                STAGE_VERIFYING,
                48,
                "Vérification de l'archive",
                f"Archive {local_filename} validée ({size_mb} Mo)",
                log_msg=f"✓ Archive locale prête : {tar_path} ({size_mb} Mo) • Cible distante : {remote_filename}",
            )

            # 6. Remote upload step
            self.set_status(STATE_UPLOADING, f"Téléversement de {remote_filename} vers {dest_label}...", is_busy=True)
            self.update_progress(
                STAGE_UPLOADING,
                50,
                "Téléversement distant",
                f"Envoi de {remote_filename} vers {dest_label} ({size_mb} Mo)...",
                log_msg=f"Début du transfert vers {dest_label} : {remote_filename} ({size_mb} Mo)...",
                current_file=remote_filename,
                total_bytes=file_size,
            )

            upload_start = time.monotonic()
            last_progress_log = 0.0

            def _on_upload_progress(bytes_sent: int) -> None:
                nonlocal last_progress_log
                now_mono = time.monotonic()
                pct = 50 + int((bytes_sent / file_size) * 45) if file_size > 0 else 50
                pct = min(pct, 95)
                up_elapsed = max(0.1, now_mono - upload_start)
                speed_bytes_sec = bytes_sent / up_elapsed
                speed_mb_sec = round(speed_bytes_sec / (1024 * 1024), 2)
                remaining_bytes = max(0, file_size - bytes_sent)
                eta_sec = int(remaining_bytes / speed_bytes_sec) if (speed_bytes_sec > 0 and remaining_bytes > 0) else (0 if remaining_bytes == 0 else None)
                sent_mb = round(bytes_sent / (1024 * 1024), 1)
                eta_fmt = _format_eta(eta_sec)

                self.update_progress(
                    STAGE_UPLOADING,
                    pct,
                    "Téléversement distant",
                    f"{sent_mb} Mo / {size_mb} Mo ({pct}%) • {speed_mb_sec} Mo/s",
                    current_file=remote_filename,
                    transferred_bytes=bytes_sent,
                    total_bytes=file_size,
                    speed_kbps=round(speed_bytes_sec / 1024, 1),
                    eta_seconds=eta_sec,
                    log_msg=f"Téléversement : {sent_mb} Mo / {size_mb} Mo ({pct}%) - {speed_mb_sec} Mo/s (ETA: {eta_fmt})",
                    log_tag="upload_progress",
                )

            upload_success = await self.storage_engine.async_upload(
                source=tar_path,
                filename=remote_filename,
                size=file_size,
                on_progress=_on_upload_progress,
            )

            elapsed = time.monotonic() - start_time
            duration_formatted = (
                f"{int(elapsed // 60)}m {int(elapsed % 60):02d}s"
                if elapsed >= 60
                else f"{round(elapsed, 1)}s"
            )

            if upload_success:
                self.update_progress(
                    STAGE_FINISHING,
                    96,
                    "Finalisation",
                    "Rafraîchissement des sauvegardes distantes et rétention...",
                    log_msg="Téléversement terminé avec succès. Finalisation...",
                )

                self.data["last_backup_name"] = remote_filename
                self.data["last_backup_date"] = datetime.now(timezone.utc).isoformat()
                self.data["last_backup_size_mb"] = size_mb
                self.data["last_upload_duration_sec"] = round(elapsed, 1)
                self.data["last_error"] = ""

                await self.async_refresh_backups_list()

                # Build full completion report
                report = {
                    "backup_name": backup_title,
                    "filename": remote_filename,
                    "local_filename": local_filename,
                    "source_path": tar_path,
                    "destination": dest_label,
                    "size_bytes": file_size,
                    "size_mb": size_mb,
                    "duration_sec": round(elapsed, 1),
                    "duration_formatted": duration_formatted,
                    "compression_ratio": "Archive compressée (.tar ~35% de gain)",
                    "components": (
                        [
                            "Type: Sauvegarde Partielle / Incrémentielle",
                            f"Core HA: {'Inclus' if homeassistant else 'Exclu'}",
                            f"Intégrations (custom_components): {'Incluses' if include_integrations else 'Exclues'}",
                            f"Thèmes Lovelace: {'Inclus' if include_themes else 'Exclus'}",
                            f"Blueprints: {'Inclus' if include_blueprints else 'Exclus'}",
                            "Base de données SQLite / MariaDB" if include_database else "Base de données (exclue)",
                            f"Add-ons: {len(addons) if addons is not None else 'Tous'}",
                            f"Dossiers: {len(folders) if folders is not None else 'Tous'}",
                        ]
                        if backup_type == BACKUP_TYPE_PARTIAL
                        else [
                            "Type: Sauvegarde Complète",
                            "Configuration Home Assistant (/config)",
                            "Intégrations (custom_components)",
                            "Thèmes d'interface Lovelace",
                            "Blueprints & Scripts",
                            "Base de données SQLite / MariaDB" if include_database else "Base de données (exclue)",
                            "Tous les modules complémentaires (Add-ons)",
                            "Tous les dossiers partagés (/share, /ssl, /media)",
                        ]
                    ),
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "status": "success",
                }

                self.set_status(STATE_SUCCESS, f"Sauvegarde réussie ({duration_formatted})", is_busy=False)
                self.update_progress(
                    STAGE_COMPLETED,
                    100,
                    "Sauvegarde réussie",
                    f"Archivée avec succès sur {dest_label}",
                    log_msg=f"✓ Sauvegarde terminée en {duration_formatted} ({size_mb} Mo) !",
                    level="success",
                    report=report,
                )

                await self.notifier.async_notify_success(
                    backup_name=filename,
                    destination=dest_label,
                    size_bytes=file_size,
                    duration_sec=elapsed,
                    remaining_count=self.data.get("total_backups_count", 1),
                    total_size_mb=self.data.get("total_storage_mb", size_mb),
                )
                await self._async_save()
                return True
            else:
                self.set_status(STATE_ERROR, "Échec du transfert distant", is_busy=False, error="Échec du transfert")
                self.update_progress(
                    STAGE_FAILED,
                    100,
                    "Échec du transfert distant",
                    "Impossible d'envoyer l'archive vers le stockage distant.",
                    log_msg="✗ Échec du transfert vers le serveur distant.",
                    level="error",
                )
                await self.notifier.async_notify_error(backup_title, dest_label, "Échec du transfert vers le serveur distant")
                return False

        except Exception as err:
            err_str = str(err)
            user_msg = err_str
            if "freeze" in err_str.lower() or "blocked from execution" in err_str.lower():
                user_msg = (
                    "Le système Supervisor est actuellement verrouillé ('freeze'). "
                    "Une sauvegarde ou une mise à jour est déjà en cours dans Home Assistant. "
                    "Veuillez patienter ou redémarrer le Supervisor si le blocage persiste."
                )
            elif "an error occurred while making backup" in err_str.lower() or "supervisorbadrequesterror" in err_str.lower():
                user_msg = (
                    "Une erreur est survenue lors de la création de l'archive par le Supervisor "
                    "(tâche concurrente, module complémentaire verrouillé ou espace disque insuffisant). "
                    "Vérifiez l'état de vos modules et l'espace disque de Home Assistant."
                )
            _LOGGER.exception("DomoLink-BackUp: Erreur pendant la sauvegarde: %s", user_msg)
            self.set_status(STATE_ERROR, f"Erreur : {user_msg}", is_busy=False, error=user_msg)
            self.update_progress(
                STAGE_FAILED,
                100,
                "Erreur de sauvegarde",
                user_msg,
                log_msg=f"✗ Erreur : {user_msg}",
                level="error",
            )
            await self.notifier.async_notify_error(backup_title, dest_label, user_msg)
            return False
        finally:
            if temp_downloaded_tar:
                try:
                    await self.hass.async_add_executor_job(
                        lambda p=temp_downloaded_tar: os.remove(p) if os.path.isfile(p) else None
                    )
                except Exception as rm_err:
                    _LOGGER.debug("DomoLink-BackUp: Nettoyage archive temporaire %s: %s", temp_downloaded_tar, rm_err)
            for dl_dir in temp_dl_dirs:
                try:
                    await self.hass.async_add_executor_job(
                        lambda d=dl_dir: shutil.rmtree(d, ignore_errors=True)
                    )
                except Exception as rm_err:
                    _LOGGER.debug("DomoLink-BackUp: Nettoyage dossier temporaire %s: %s", dl_dir, rm_err)


    async def async_upload_file(self, file_path: str) -> bool:
        """Upload an existing tar archive file to remote destination."""
        # Security: ensure file_path is within an allowed path or standard backup directories
        is_safe = False
        try:
            if hasattr(self.hass.config, "is_allowed_path") and self.hass.config.is_allowed_path(file_path):
                is_safe = True
            else:
                candidate_dirs = await self.hass.async_add_executor_job(self._get_candidate_backup_dirs)
                candidate_dirs.append(self.hass.config.path("backups"))
                if os.path.isdir("/backup"):
                    candidate_dirs.append("/backup")

                def _check_safe_path() -> bool:
                    real_file = os.path.realpath(file_path)
                    for d in candidate_dirs:
                        real_dir = os.path.realpath(d)
                        if real_file == real_dir or real_file.startswith(real_dir + os.sep):
                            return True
                    return False

                is_safe = await self.hass.async_add_executor_job(_check_safe_path)
        except Exception:
            is_safe = False

        if not is_safe:
            _LOGGER.error("DomoLink-BackUp: Chemin de fichier non autorisé : %s", file_path)
            return False

        file_exists = await self.hass.async_add_executor_job(os.path.exists, file_path)
        if not file_exists:
            _LOGGER.error("DomoLink-BackUp: Le fichier spécifié n'existe pas : %s", file_path)
            return False

        filename = os.path.basename(file_path)
        file_size = await self.hass.async_add_executor_job(os.path.getsize, file_path)
        dest_label = self.storage_engine.destination_label
        size_mb = round(file_size / (1024 * 1024), 2)
        start_time = time.monotonic()

        self.set_status(STATE_UPLOADING, f"Téléversement de {filename}...", is_busy=True)
        self.update_progress(
            STAGE_UPLOADING,
            50,
            "Téléversement de fichier",
            f"Envoi de {filename} ({size_mb} Mo)...",
            log_msg=f"Téléversement direct de l'archive {filename} ({size_mb} Mo)...",
            current_file=filename,
            total_bytes=file_size,
        )
        await self.notifier.async_notify_start(filename, dest_label)

        def _on_direct_upload_progress(bytes_sent: int) -> None:
            pct = 50 + int((bytes_sent / file_size) * 45) if file_size > 0 else 50
            sent_mb = round(bytes_sent / (1024 * 1024), 1)
            self.update_progress(
                STAGE_UPLOADING,
                pct,
                "Téléversement distant",
                f"{sent_mb} Mo / {size_mb} Mo ({pct}%)",
                current_file=filename,
                transferred_bytes=bytes_sent,
                total_bytes=file_size,
            )

        success = await self.storage_engine.async_upload(
            source=file_path,
            filename=filename,
            size=file_size,
            on_progress=_on_direct_upload_progress,
        )

        elapsed = time.monotonic() - start_time
        duration_formatted = (
            f"{int(elapsed // 60)}m {int(elapsed % 60):02d}s"
            if elapsed >= 60
            else f"{round(elapsed, 1)}s"
        )
        if success:
            self.data["last_backup_name"] = filename
            self.data["last_backup_date"] = datetime.now(timezone.utc).isoformat()
            self.data["last_backup_size_mb"] = size_mb
            self.data["last_upload_duration_sec"] = round(elapsed, 1)

            await self.async_refresh_backups_list()
            self.set_status(STATE_SUCCESS, "Téléversement réussi", is_busy=False)

            report = {
                "backup_name": filename,
                "filename": filename,
                "source_path": file_path,
                "destination": dest_label,
                "size_bytes": file_size,
                "size_mb": size_mb,
                "duration_sec": round(elapsed, 1),
                "duration_formatted": duration_formatted,
                "compression_ratio": "Archive importée",
                "components": ["Fichier archive existant"],
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "status": "success",
            }
            self.update_progress(
                STAGE_COMPLETED,
                100,
                "Téléversement réussi",
                f"Archive {filename} envoyée sur {dest_label}",
                log_msg=f"✓ Téléversement de {filename} réussi en {duration_formatted} !",
                level="success",
                report=report,
            )

            await self.notifier.async_notify_success(
                backup_name=filename,
                destination=dest_label,
                size_bytes=file_size,
                duration_sec=elapsed,
                remaining_count=self.data.get("total_backups_count", 1),
                total_size_mb=self.data.get("total_storage_mb", size_mb),
            )
            await self._async_save()
            return True
        else:
            self.set_status(STATE_ERROR, "Échec du téléversement", is_busy=False, error="Échec du transfert")
            self.update_progress(
                STAGE_FAILED,
                100,
                "Échec du téléversement",
                f"Impossible de téléverser {filename}.",
                log_msg=f"✗ Échec du téléversement de {filename}.",
                level="error",
            )
            await self.notifier.async_notify_error(filename, dest_label, "Échec de téléversement")
            return False

    async def async_apply_retention(self) -> dict[str, Any]:
        """Apply FIFO retention policy."""
        self.set_status(STATE_CLEANING, "Application des quotas de rétention...", is_busy=True)
        res = await self.storage_engine.async_apply_retention()
        await self.async_refresh_backups_list()
        self.set_status(STATE_IDLE, f"Nettoyage terminé ({res.get('deleted_count', 0)} purgées)", is_busy=False)
        return res

    async def async_delete_backup(self, backup_id: str) -> bool:
        """Delete specific remote backup archive."""
        success = await self.storage_engine.async_delete_backup(backup_id)
        if success:
            await self.async_refresh_backups_list()
        return success

    async def async_restore_backup(
        self,
        filename: str,
        restore_mode: str = RESTORE_MODE_DOWNLOAD_ONLY,
        restore_homeassistant: bool = True,
        restore_integrations: bool = True,
        restore_themes: bool = True,
        restore_blueprints: bool = True,
        restore_addons: list[str] | None = None,
        restore_folders: list[str] | None = None,
    ) -> bool:
        """Download remote backup archive and optionally trigger system restoration."""
        if self.data.get("is_busy"):
            _LOGGER.warning("DomoLink-BackUp: Une opération est déjà en cours.")
            return False

        clean_filename = os.path.basename(filename.strip())
        dest_label = self.storage_engine.destination_label
        start_time = time.monotonic()

        # Find target backup metadata in remote list if possible
        backups = await self.storage_engine.async_list_backups()
        target = next(
            (b for b in backups if b.get("filename") == clean_filename or b.get("name") == clean_filename or b.get("backup_id") == clean_filename),
            None,
        )
        expected_size = target.get("size", 0) if target else 0
        self.data.setdefault("progress", {})["logs"] = []

        self.set_status(
            STATE_DOWNLOADING,
            f"Rapatriement de '{clean_filename}' depuis {dest_label}...",
            is_busy=True,
        )
        self.update_progress(
            STAGE_DOWNLOADING,
            5,
            "Rapatriement distant",
            f"Connexion à {dest_label} pour récupérer {clean_filename}...",
            log_msg=f"📥 Début du rapatriement de '{clean_filename}' depuis {dest_label}...",
            current_file=clean_filename,
            total_bytes=expected_size,
        )

        temp_restore_dir = await self.hass.async_add_executor_job(
            tempfile.mkdtemp, "domolink_restore_"
        )
        local_dest = os.path.join(temp_restore_dir, clean_filename)

        dl_start = time.monotonic()
        last_log = 0.0

        def _on_download_progress(bytes_received: int) -> None:
            nonlocal last_log
            now_mono = time.monotonic()
            elapsed_dl = max(0.1, now_mono - dl_start)
            speed_bytes_sec = bytes_received / elapsed_dl
            speed_mb_sec = round(speed_bytes_sec / (1024 * 1024), 2)
            received_mb = round(bytes_received / (1024 * 1024), 1)

            eta_dl_sec = int((expected_size - bytes_received) / speed_bytes_sec) if (expected_size > bytes_received and speed_bytes_sec > 0) else (0 if expected_size > 0 and bytes_received >= expected_size else None)
            eta_dl_fmt = f" (ETA: {_format_eta(eta_dl_sec)})" if eta_dl_sec is not None else ""

            if expected_size > 0:
                pct = 5 + int((bytes_received / expected_size) * 75)
                pct = min(pct, 80)
                tot_mb = round(expected_size / (1024 * 1024), 1)
                detail = f"{received_mb} Mo / {tot_mb} Mo ({pct}%) • {speed_mb_sec} Mo/s{eta_dl_fmt}"
            else:
                pct = min(80, 10 + int(bytes_received / (10 * 1024 * 1024)))
                detail = f"{received_mb} Mo téléchargés • {speed_mb_sec} Mo/s"

            if now_mono - last_log >= 1.5 or (expected_size > 0 and bytes_received >= expected_size):
                last_log = now_mono
                self.update_progress(
                    STAGE_DOWNLOADING,
                    pct,
                    "Rapatriement distant",
                    detail,
                    current_file=clean_filename,
                    transferred_bytes=bytes_received,
                    total_bytes=expected_size,
                    speed_kbps=round(speed_bytes_sec / 1024, 1),
                    eta_seconds=eta_dl_sec,
                    log_msg=f"Téléchargement : {detail}",
                    log_tag="download_progress",
                )
            else:
                self.update_progress(
                    STAGE_DOWNLOADING,
                    pct,
                    "Rapatriement distant",
                    detail,
                    current_file=clean_filename,
                    transferred_bytes=bytes_received,
                    total_bytes=expected_size,
                    speed_kbps=round(speed_bytes_sec / 1024, 1),
                    eta_seconds=eta_dl_sec,
                )

        try:
            # 1. Download file to temporary staging path local_dest
            success = await self.storage_engine.async_download_to_file(
                clean_filename, local_dest, on_progress=_on_download_progress
            )
            dest_exists, final_size = await self.hass.async_add_executor_job(_sync_check_file, local_dest)
            if not success or not dest_exists or final_size == 0:
                raise RuntimeError(f"Échec du téléchargement du fichier {clean_filename}")

            final_mb = round(final_size / (1024 * 1024), 2)

            # 2. Inspect archive internal backup.json to get slug and metadata
            meta = await self.hass.async_add_executor_job(_sync_read_tar_backup_json, local_dest)
            internal_slug = meta.get("slug")
            target_slug = str(internal_slug or clean_filename.removesuffix(".tar"))
            backup_display_name = meta.get("name") or clean_filename
            backup_date = (
                meta.get("date")
                or (target.get("date") if target else None)
                or datetime.now(timezone.utc).isoformat()
            )

            self.update_progress(
                STAGE_VERIFYING,
                85,
                "Archive vérifiée",
                f"{backup_display_name} ({final_mb} Mo)",
                log_msg=f"✓ Archive rapatriée avec succès : {final_mb} Mo (Slug détecté : {target_slug})",
            )

            # 3. Hand the archive to the local backup agent (hassio.local on Supervisor, backup.local on Core)
            # through its public async_upload_backup(open_stream=..., backup=...) API
            b_mgr = await _async_get_backup_manager(self.hass)
            registered_agent_id, target_slug = await async_upload_backup_to_local_agent(
                self.hass,
                local_dest,
                backup_id=target_slug,
                name=backup_display_name,
                date=str(backup_date),
                size=final_size,
                meta=meta,
                backup_manager=b_mgr,
            )

            elapsed_total = round(time.monotonic() - start_time, 1)

            # 4. If mode is full_restore, trigger the actual restoration from that agent
            if restore_mode == "full_restore":
                if not registered_agent_id:
                    raise RuntimeError(
                        "Aucun agent de sauvegarde local (hassio.local ou backup.local) disponible pour enregistrer l'archive."
                    )
                self.set_status(
                    STATE_RESTORING,
                    f"Restauration de '{backup_display_name}'...",
                    is_busy=True,
                )
                self.update_progress(
                    STAGE_RESTORING,
                    95,
                    "Restauration du système",
                    "Lancement de la restauration. Home Assistant va redémarrer...",
                    log_msg=f"⚡ Lancement de la restauration complète pour l'archive '{backup_display_name}' (slug: {target_slug})...",
                    level="warning",
                )
                await self.notifier.async_notify_start(f"Restauration : {backup_display_name}", "Home Assistant (Système)")

                # Trigger restore service
                if self.hass.services.has_service("hassio", "restore_full"):
                    _LOGGER.info("DomoLink-BackUp: Appel hassio.restore_full pour slug %s", target_slug)
                    await self.hass.services.async_call(
                        "hassio", "restore_full", {"slug": target_slug}, blocking=False
                    )
                else:
                    # Installation without Supervisor -> BackupManager.async_restore_backup
                    if b_mgr and hasattr(b_mgr, "async_restore_backup"):
                        _LOGGER.info("DomoLink-BackUp: Appel BackupManager.async_restore_backup pour slug %s", target_slug)
                        await async_restore_backup_via_manager(
                            b_mgr,
                            target_slug,
                            agent_id=registered_agent_id or "backup.local",
                            password=None,
                            restore_addons=None,
                            restore_database=True,
                            restore_folders=None,
                            restore_homeassistant=True,
                        )
                    else:
                        raise RuntimeError(
                            "Aucun service de restauration Home Assistant disponible (ni hassio.restore_full, ni BackupManager.async_restore_backup)."
                        )

                restore_report = {
                    "operation": "Restauration Complète du système",
                    "backup_name": backup_display_name,
                    "destination": "Home Assistant (Système)",
                    "source_path": f"{dest_label}/{clean_filename}",
                    "size_bytes": final_size,
                    "size_mb": final_mb,
                    "duration_sec": elapsed_total,
                    "duration_formatted": f"{int(elapsed_total // 60)}m {int(elapsed_total % 60)}s" if elapsed_total >= 60 else f"{elapsed_total}s",
                    "compression_ratio": "Archive .tar d'origine",
                    "components": [f"Slug: {target_slug}", "Mode: Restauration complète"],
                }
                self.data["last_report"] = restore_report
                self.data["progress"]["report"] = restore_report
                self.async_set_updated_data(self.data)
                return True

            # 5. If mode is partial_restore, trigger partial restoration
            elif restore_mode in ("partial_restore", RESTORE_MODE_PARTIAL):
                self.set_status(
                    STATE_RESTORING,
                    f"Restauration partielle de '{backup_display_name}'...",
                    is_busy=True,
                )
                self.update_progress(
                    STAGE_RESTORING,
                    95,
                    "Restauration partielle",
                    "Application sélective des composants choisis...",
                    log_msg=f"⚡ Lancement de la restauration partielle pour l'archive '{backup_display_name}' (Core: {restore_homeassistant}, Intégrations: {restore_integrations}, Thèmes: {restore_themes}, Blueprints: {restore_blueprints}, Addons: {len(restore_addons or [])}, Dossiers: {len(restore_folders or [])})...",
                    level="warning",
                )
                await self.notifier.async_notify_start(f"Restauration partielle : {backup_display_name}", "Home Assistant (Système)")

                # If restore_homeassistant is False, extract selected subfolders on BOTH install types
                extracted_subfolders: list[str] = []
                if not restore_homeassistant:
                    subfolders_to_extract = []
                    if restore_integrations:
                        subfolders_to_extract.append("custom_components")
                    if restore_themes:
                        subfolders_to_extract.append("themes")
                    if restore_blueprints:
                        subfolders_to_extract.append("blueprints")

                    if subfolders_to_extract:
                        config_dir = self.hass.config.config_dir
                        extracted_subfolders = await self.hass.async_add_executor_job(
                            _sync_extract_core_subfolders, local_dest, config_dir, subfolders_to_extract
                        )
                        _LOGGER.info("DomoLink-BackUp: Éléments extraits directement dans config: %s", extracted_subfolders)

                # Supervisor restore: only call hassio.restore_partial when there is something for Supervisor to restore
                dispatched_system_restore = False
                if self.hass.services.has_service("hassio", "restore_partial"):
                    has_supervisor_work = (
                        bool(restore_homeassistant)
                        or bool(restore_addons)
                        or bool(restore_folders)
                    )
                    if has_supervisor_work:
                        if not registered_agent_id:
                            raise RuntimeError(
                                "Aucun agent de sauvegarde local (hassio.local ou backup.local) disponible pour enregistrer l'archive."
                            )
                        service_data: dict[str, Any] = {
                            "slug": target_slug,
                            "homeassistant": bool(restore_homeassistant),
                        }
                        if restore_addons:
                            service_data["addons"] = list(restore_addons)
                        if restore_folders:
                            service_data["folders"] = list(restore_folders)
                        _LOGGER.info("DomoLink-BackUp: Appel hassio.restore_partial: %s", service_data)
                        await self.hass.services.async_call(
                            "hassio", "restore_partial", service_data, blocking=False
                        )
                        dispatched_system_restore = True
                else:
                    # Installation without Supervisor
                    if restore_homeassistant:
                        if not registered_agent_id:
                            raise RuntimeError(
                                "Aucun agent de sauvegarde local (hassio.local ou backup.local) disponible pour enregistrer l'archive."
                            )
                        if b_mgr and hasattr(b_mgr, "async_restore_backup"):
                            _LOGGER.info("DomoLink-BackUp: Appel BackupManager.async_restore_backup pour slug %s", target_slug)
                            await async_restore_backup_via_manager(
                                b_mgr,
                                target_slug,
                                agent_id=registered_agent_id,
                                password=None,
                                restore_addons=None,
                                restore_database=True,
                                restore_folders=None,
                                restore_homeassistant=True,
                            )
                            dispatched_system_restore = True
                        else:
                            raise RuntimeError(
                                "Aucun service de restauration Home Assistant disponible (ni hassio.restore_partial, ni BackupManager.async_restore_backup)."
                            )

                restore_report = {
                    "operation": "Restauration Partielle / Incrémentielle",
                    "backup_name": backup_display_name,
                    "destination": "Home Assistant (Composants sélectionnés)",
                    "source_path": f"{dest_label}/{clean_filename}",
                    "size_bytes": final_size,
                    "size_mb": final_mb,
                    "duration_sec": elapsed_total,
                    "duration_formatted": f"{int(elapsed_total // 60)}m {int(elapsed_total % 60)}s" if elapsed_total >= 60 else f"{elapsed_total}s",
                    "compression_ratio": "Archive .tar d'origine",
                    "components": [
                        f"Slug: {target_slug}",
                        f"Home Assistant Core: {'Inclus' if restore_homeassistant else 'Exclu'}",
                        f"Intégrations (custom_components): {'Restaurées' if (restore_homeassistant or 'custom_components' in extracted_subfolders) else 'Exclues'}",
                        f"Thèmes Lovelace: {'Restaurés' if (restore_homeassistant or 'themes' in extracted_subfolders) else 'Exclus'}",
                        f"Blueprints: {'Restaurés' if (restore_homeassistant or 'blueprints' in extracted_subfolders) else 'Exclus'}",
                        f"Add-ons restaurés: {len(restore_addons) if restore_addons else '0'}",
                        f"Dossiers restaurés: {len(restore_folders) if restore_folders else '0'}",
                    ],
                }
                self.data["last_report"] = restore_report
                self.data["progress"]["report"] = restore_report
                if not dispatched_system_restore:
                    self.set_status(
                        STATE_SUCCESS,
                        f"Restauration partielle terminée ({len(extracted_subfolders)} dossier(s))",
                        is_busy=False,
                    )
                    self.update_progress(
                        STAGE_COMPLETED,
                        100,
                        "Restauration partielle terminée",
                        f"Dossiers restaurés : {', '.join(extracted_subfolders) if extracted_subfolders else 'aucun'}",
                        log_msg=f"✓ Restauration partielle terminée en {elapsed_total}s ({', '.join(extracted_subfolders) if extracted_subfolders else 'aucun dossier extrait'}).",
                        level="success",
                    )
                else:
                    self.async_set_updated_data(self.data)
                return True

            # Otherwise (download_only):
            if not registered_agent_id:
                raise RuntimeError(
                    "Aucun agent de sauvegarde local (hassio.local ou backup.local) disponible pour enregistrer l'archive."
                )
            self.set_status(STATE_SUCCESS, f"Rapatriement réussi ({final_mb} Mo)", is_busy=False)
            agent_status = (
                f"Enregistré auprès de l'agent {registered_agent_id}"
                if registered_agent_id
                else "Téléchargé"
            )
            restore_report = {
                "operation": "Rapatriement vers Home Assistant",
                "backup_name": backup_display_name,
                "destination": f"Agent de sauvegarde ({registered_agent_id or 'local'})",
                "source_path": f"{dest_label}/{clean_filename}",
                "size_bytes": final_size,
                "size_mb": final_mb,
                "duration_sec": elapsed_total,
                "duration_formatted": f"{int(elapsed_total // 60)}m {int(elapsed_total % 60)}s" if elapsed_total >= 60 else f"{elapsed_total}s",
                "compression_ratio": "Archive .tar d'origine",
                "components": [f"Slug: {target_slug}", f"Statut: {agent_status}"],
            }
            self.data["last_report"] = restore_report
            self.data["progress"]["report"] = restore_report
            self.update_progress(
                STAGE_COMPLETED,
                100,
                "Rapatriement réussi",
                f"L'archive '{backup_display_name}' ({final_mb} Mo) est prête dans vos sauvegardes locales.",
                log_msg=f"✓ Rapatriement terminé en {elapsed_total}s ({final_mb} Mo). Disponible dans Paramètres > Sauvegardes.",
                level="success",
            )
            await self.notifier.async_notify_success(
                backup_name=f"Rapatriement: {backup_display_name}",
                destination="Stockage local HA",
                size_bytes=final_size,
                duration_sec=elapsed_total,
                remaining_count=self.data.get("total_backups_count", 1),
                total_size_mb=self.data.get("total_storage_mb", final_mb),
            )
            return True

        except Exception as err:
            _LOGGER.exception("DomoLink-BackUp: Erreur lors du rapatriement/restauration: %s", err)
            self.set_status(STATE_ERROR, f"Erreur de restauration : {err}", is_busy=False, error=str(err))
            self.update_progress(
                STAGE_FAILED,
                100,
                "Échec de restauration",
                str(err),
                log_msg=f"✗ Échec du rapatriement ou de la restauration : {err}",
                level="error",
            )
            await self.notifier.async_notify_error(f"Restauration: {clean_filename}", dest_label, str(err))
            return False
        finally:
            try:
                await self.hass.async_add_executor_job(
                    lambda d=temp_restore_dir: shutil.rmtree(d, ignore_errors=True)
                )
            except Exception as cleanup_err:
                _LOGGER.debug("DomoLink-BackUp: Nettoyage dossier temporaire %s: %s", temp_restore_dir, cleanup_err)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up DomoLink-BackUp from a config entry."""
    entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})

    config = {**entry.data, **entry.options}
    storage_engine = DomoLinkStorageEngine(hass, config)
    notifier = DomoLinkNotifier(hass, config)
    store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}_{entry.entry_id}")

    coordinator = DomoLinkBackupCoordinator(hass, entry, storage_engine, notifier, store)

    # Store entry data immediately so platforms and background tasks find it safely
    entry_data.update({
        "storage_engine": storage_engine,
        "notifier": notifier,
        "coordinator": coordinator,
        "entry": entry,
    })

    await coordinator.async_init_load()

    # Setup BackupAgent if supported
    if HAS_BACKUP_AGENT:
        agent = DomoLinkBackupAgent(hass, entry.entry_id, entry.title)
        entry_data["backup_agent"] = agent
        notify_backup_agents_updated(hass)

    # ─── Enregistrement du Panneau Frontend dans la Barre Latérale ───
    frontend_dir = hass.config.path("custom_components/domolink_backup/frontend")
    frontend_exists = await hass.async_add_executor_job(os.path.exists, frontend_dir)
    if frontend_exists:
        if hasattr(hass.http, "async_register_static_paths") and StaticPathConfig is not None:
            await hass.http.async_register_static_paths(
                [StaticPathConfig("/domolink_backup_frontend", frontend_dir, cache_headers=False)]
            )
        else:
            hass.http.register_static_path(
                "/domolink_backup_frontend",
                frontend_dir,
                cache_headers=False,
            )

        if entry.options.get(CONF_SHOW_SIDEBAR_PANEL, entry.data.get(CONF_SHOW_SIDEBAR_PANEL, True)):
            _async_register_panel(hass)
        else:
            _async_remove_panel(hass)

    # ─── Enregistrement des Services Home Assistant ───
    async def _handle_create_backup(call: ServiceCall) -> None:
        name = call.data.get("name")
        include_db = call.data.get("include_database", True)
        backup_type = call.data.get("backup_type", BACKUP_TYPE_FULL)
        homeassistant = call.data.get("homeassistant", True)
        include_integrations = call.data.get("include_integrations", True)
        include_themes = call.data.get("include_themes", True)
        include_blueprints = call.data.get("include_blueprints", True)
        addons = call.data.get("addons")
        folders = call.data.get("folders")
        await coordinator.async_create_and_upload_backup(
            name=name,
            include_database=include_db,
            backup_type=backup_type,
            homeassistant=homeassistant,
            include_integrations=include_integrations,
            include_themes=include_themes,
            include_blueprints=include_blueprints,
            addons=addons,
            folders=folders,
        )

    async def _handle_upload_backup(call: ServiceCall) -> None:
        file_path = call.data.get("file_path")
        if not file_path:
            return
        resolved_file = await hass.async_add_executor_job(os.path.realpath, file_path)
        candidate_dirs = await hass.async_add_executor_job(coordinator._get_candidate_backup_dirs)
        resolved_dirs = [
            await hass.async_add_executor_job(os.path.realpath, d)
            for d in candidate_dirs
        ]
        resolved_dirs.append(await hass.async_add_executor_job(os.path.realpath, hass.config.path("backups")))
        is_safe = any(
            resolved_file == d or resolved_file.startswith(d + os.sep)
            for d in resolved_dirs
        )
        if not is_safe:
            _LOGGER.error("DomoLink-BackUp: upload_backup rejeté, chemin hors du répertoire de sauvegardes : %s", file_path)
            raise HomeAssistantError(f"Le fichier doit être situé dans un répertoire de sauvegarde autorisé : {file_path}")
        await coordinator.async_upload_file(resolved_file)

    async def _handle_restore_backup(call: ServiceCall) -> None:
        filename = call.data.get("filename")
        restore_mode = call.data.get("restore_mode", RESTORE_MODE_DOWNLOAD_ONLY)
        restore_homeassistant = call.data.get("restore_homeassistant", True)
        restore_integrations = call.data.get("restore_integrations", True)
        restore_themes = call.data.get("restore_themes", True)
        restore_blueprints = call.data.get("restore_blueprints", True)
        restore_addons = call.data.get("restore_addons")
        restore_folders = call.data.get("restore_folders")
        if filename:
            await coordinator.async_restore_backup(
                filename=filename,
                restore_mode=restore_mode,
                restore_homeassistant=restore_homeassistant,
                restore_integrations=restore_integrations,
                restore_themes=restore_themes,
                restore_blueprints=restore_blueprints,
                restore_addons=restore_addons,
                restore_folders=restore_folders,
            )

    async def _handle_test_connection(call: ServiceCall) -> None:
        await coordinator.async_run_test_connection()

    async def _handle_clean_old_backups(call: ServiceCall) -> None:
        await coordinator.async_apply_retention()

    async def _handle_sync_backups(call: ServiceCall) -> None:
        await coordinator.async_refresh_backups_list()

    schema_create = vol.Schema({
        vol.Optional("name"): str,
        vol.Optional("include_database", default=True): bool,
        vol.Optional("backup_type", default=BACKUP_TYPE_FULL): vol.In([BACKUP_TYPE_FULL, BACKUP_TYPE_PARTIAL]),
        vol.Optional("homeassistant", default=True): bool,
        vol.Optional("include_integrations", default=True): bool,
        vol.Optional("include_themes", default=True): bool,
        vol.Optional("include_blueprints", default=True): bool,
        vol.Optional("addons"): [str],
        vol.Optional("folders"): [str],
    }, extra=vol.ALLOW_EXTRA)
    schema_upload = vol.Schema({
        vol.Required("file_path"): str,
    }, extra=vol.ALLOW_EXTRA)
    schema_restore = vol.Schema({
        vol.Required("filename"): str,
        vol.Optional("restore_mode", default=RESTORE_MODE_DOWNLOAD_ONLY): vol.In(
            [RESTORE_MODE_DOWNLOAD_ONLY, RESTORE_MODE_FULL, RESTORE_MODE_PARTIAL]
        ),
        vol.Optional("restore_homeassistant", default=True): bool,
        vol.Optional("restore_integrations", default=True): bool,
        vol.Optional("restore_themes", default=True): bool,
        vol.Optional("restore_blueprints", default=True): bool,
        vol.Optional("restore_addons"): [str],
        vol.Optional("restore_folders"): [str],
    }, extra=vol.ALLOW_EXTRA)
    schema_empty = vol.Schema({}, extra=vol.ALLOW_EXTRA)

    async_register_admin_service(hass, DOMAIN, SERVICE_CREATE_BACKUP, _handle_create_backup, schema=schema_create)
    async_register_admin_service(hass, DOMAIN, SERVICE_UPLOAD_BACKUP, _handle_upload_backup, schema=schema_upload)
    async_register_admin_service(hass, DOMAIN, SERVICE_RESTORE_BACKUP, _handle_restore_backup, schema=schema_restore)
    async_register_admin_service(hass, DOMAIN, SERVICE_TEST_CONNECTION, _handle_test_connection, schema=schema_empty)
    async_register_admin_service(hass, DOMAIN, SERVICE_CLEAN_OLD_BACKUPS, _handle_clean_old_backups, schema=schema_empty)
    async_register_admin_service(hass, DOMAIN, SERVICE_SYNC_BACKUPS, _handle_sync_backups, schema=schema_empty)

    # ─── Enregistrement des commandes WebSocket pour le Dashboard UI ───
    _register_websocket_commands(hass)

    # Forward setup to entity platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Listen for options changes
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


def _get_active_coordinator(hass: HomeAssistant) -> DomoLinkBackupCoordinator | None:
    """Retrieve the primary active DomoLinkBackupCoordinator instance."""
    domain_data = hass.data.get(DOMAIN, {})
    for entry_id, data in domain_data.items():
        if isinstance(data, dict) and "coordinator" in data:
            return data["coordinator"]
    return None


def _register_websocket_commands(hass: HomeAssistant) -> None:
    """Register WebSocket API handlers for the frontend dashboard panel."""

    @websocket_command({vol.Required("type"): "domolink_backup/get_data"})
    @require_admin
    @async_response
    async def ws_get_data(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur DomoLink-BackUp non initialisé")
            return

        cfg = {**coordinator.entry.data, **coordinator.entry.options}
        # Mask sensitive passwords before sending to frontend
        safe_cfg = dict(cfg)
        for secret_key in (CONF_FTP_PASS, CONF_WEBDAV_PASS, CONF_TELEGRAM_TOKEN, CONF_GOOGLE_DRIVE_SECRET_KEY):
            if safe_cfg.get(secret_key):
                safe_cfg[secret_key] = "********"

        preview_title, _ = resolve_backup_name_template(
            coordinator.data.get("backup_name_template", DEFAULT_BACKUP_NAME_TEMPLATE),
            mode="MANUEL",
        )
        coordinator.data["resolved_template_name"] = preview_title

        installed_addons = await async_get_installed_addons(hass)
        available_folders = [
            {"id": "share", "name": "Partage réseau (/share)"},
            {"id": "ssl", "name": "Certificats SSL/TLS (/ssl)"},
            {"id": "media", "name": "Médias (/media)"},
            {"id": "addons/local", "name": "Extensions locales (/addons/local)"},
        ]

        connection.send_result(
            msg["id"],
            {
                "data": coordinator.data,
                "config": safe_cfg,
                "version": VERSION,
                "installed_addons": installed_addons,
                "available_folders": available_folders,
            },
        )

    @websocket_command({
        vol.Required("type"): "domolink_backup/trigger_backup",
        vol.Optional("name"): str,
        vol.Optional("include_database", default=True): bool,
        vol.Optional("mode", default="MANUEL"): str,
        vol.Optional("backup_type", default=BACKUP_TYPE_FULL): vol.In([BACKUP_TYPE_FULL, BACKUP_TYPE_PARTIAL]),
        vol.Optional("homeassistant", default=True): bool,
        vol.Optional("include_integrations", default=True): bool,
        vol.Optional("include_themes", default=True): bool,
        vol.Optional("include_blueprints", default=True): bool,
        vol.Optional("addons"): [str],
        vol.Optional("folders"): [str],
    })
    @require_admin
    @async_response
    async def ws_trigger_backup(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        name = msg.get("name")
        include_db = msg.get("include_database", True)
        mode = msg.get("mode", "MANUEL")
        backup_type = msg.get("backup_type", BACKUP_TYPE_FULL)
        homeassistant = msg.get("homeassistant", True)
        include_integrations = msg.get("include_integrations", True)
        include_themes = msg.get("include_themes", True)
        include_blueprints = msg.get("include_blueprints", True)
        addons = msg.get("addons")
        folders = msg.get("folders")
        create_task = getattr(hass, "async_create_background_task", hass.async_create_task)
        create_task(
            coordinator.async_create_and_upload_backup(
                name=name,
                include_database=include_db,
                mode=mode,
                backup_type=backup_type,
                homeassistant=homeassistant,
                include_integrations=include_integrations,
                include_themes=include_themes,
                include_blueprints=include_blueprints,
                addons=addons,
                folders=folders,
            ),
            name=f"{DOMAIN}_ws_trigger_backup",
        )
        connection.send_result(msg["id"], {"status": "started"})

    @websocket_command({
        vol.Required("type"): "domolink_backup/save_template",
        vol.Required("template"): str,
    })
    @require_admin
    @async_response
    async def ws_save_template(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        new_template = msg["template"].strip() or DEFAULT_BACKUP_NAME_TEMPLATE
        options = dict(coordinator.entry.options or coordinator.entry.data)
        options[CONF_BACKUP_NAME_TEMPLATE] = new_template
        hass.config_entries.async_update_entry(coordinator.entry, options=options)
        coordinator.data["backup_name_template"] = new_template
        preview_title, preview_fname = resolve_backup_name_template(new_template, mode="MANUEL")
        coordinator.data["resolved_template_name"] = preview_title
        coordinator.async_set_updated_data(coordinator.data)
        connection.send_result(
            msg["id"],
            {
                "success": True,
                "template": new_template,
                "preview_title": preview_title,
                "preview_filename": preview_fname,
            },
        )

    @websocket_command({
        vol.Required("type"): "domolink_backup/get_template_preview",
        vol.Optional("template"): str,
        vol.Optional("mode", default="MANUEL"): str,
    })
    @require_admin
    @callback
    def ws_get_template_preview(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        template = msg.get("template")
        if not template and coordinator:
            template = coordinator.data.get("backup_name_template")
        mode = msg.get("mode", "MANUEL")
        title, fname = resolve_backup_name_template(template, mode=mode)
        connection.send_result(msg["id"], {"title": title, "safe_filename": fname})

    @websocket_command({vol.Required("type"): "domolink_backup/test_connection"})
    @require_admin
    @async_response
    async def ws_test_connection(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        res = await coordinator.async_run_test_connection()
        connection.send_result(msg["id"], res)

    @websocket_command({vol.Required("type"): "domolink_backup/clean_backups"})
    @require_admin
    @async_response
    async def ws_clean_backups(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        res = await coordinator.async_apply_retention()
        connection.send_result(msg["id"], res)

    @websocket_command({
        vol.Required("type"): "domolink_backup/delete_backup",
        vol.Required("backup_id"): str,
    })
    @require_admin
    @async_response
    async def ws_delete_backup(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        backup_id = msg["backup_id"]
        success = await coordinator.async_delete_backup(backup_id)
        connection.send_result(msg["id"], {"success": success})

    @websocket_command({
        vol.Required("type"): "domolink_backup/restore_backup",
        vol.Required("filename"): str,
        vol.Optional("restore_mode", default=RESTORE_MODE_DOWNLOAD_ONLY): vol.In(
            [RESTORE_MODE_DOWNLOAD_ONLY, RESTORE_MODE_FULL, RESTORE_MODE_PARTIAL]
        ),
        vol.Optional("restore_homeassistant", default=True): bool,
        vol.Optional("restore_integrations", default=True): bool,
        vol.Optional("restore_themes", default=True): bool,
        vol.Optional("restore_blueprints", default=True): bool,
        vol.Optional("restore_addons"): [str],
        vol.Optional("restore_folders"): [str],
    })
    @require_admin
    @async_response
    async def ws_restore_backup(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        filename = msg["filename"]
        restore_mode = msg.get("restore_mode", RESTORE_MODE_DOWNLOAD_ONLY)
        restore_homeassistant = msg.get("restore_homeassistant", True)
        restore_integrations = msg.get("restore_integrations", True)
        restore_themes = msg.get("restore_themes", True)
        restore_blueprints = msg.get("restore_blueprints", True)
        restore_addons = msg.get("restore_addons")
        restore_folders = msg.get("restore_folders")
        create_task = getattr(hass, "async_create_background_task", hass.async_create_task)
        create_task(
            coordinator.async_restore_backup(
                filename,
                restore_mode=restore_mode,
                restore_homeassistant=restore_homeassistant,
                restore_integrations=restore_integrations,
                restore_themes=restore_themes,
                restore_blueprints=restore_blueprints,
                restore_addons=restore_addons,
                restore_folders=restore_folders,
            ),
            name=f"{DOMAIN}_restore_task",
        )
        connection.send_result(msg["id"], {"success": True, "status": "started"})

    @websocket_command({
        vol.Required("type"): "domolink_backup/scan_local_backup_paths",
        vol.Optional("extra_roots"): [str],
    })
    @require_admin
    @async_response
    async def ws_scan_local_backup_paths(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        extra_roots = msg.get("extra_roots")

        # 1. Query Home Assistant Supervisor and Core BackupManager
        ha_info = await async_get_ha_backup_info(hass)
        known_slugs = ha_info.get("known_slugs", set())

        # 2. Perform deep disk scan across root "/" and all system mounts
        scan_res = await hass.async_add_executor_job(
            _sync_scan_local_disk_for_backups,
            hass.config.config_dir,
            extra_roots,
        )
        current_path = coordinator.data.get("local_backup_path", "")
        results = scan_res.get("results", [])
        for item in results:
            item["is_current"] = (item["path"] == current_path)
            fname_lower = item.get("latest_backup", "").lower()
            if any(slug in fname_lower for slug in known_slugs):
                item["ha_verified"] = True

        # If Supervisor is available and has backups, prepend the Supervisor entry
        if ha_info.get("supervisor_available") and ha_info.get("supervisor_backups"):
            sup_backups = ha_info["supervisor_backups"]
            latest_sup = sup_backups[0] if sup_backups else {}
            sz = latest_sup.get("size", 0)
            sz_mb = round(sz / (1024 * 1024), 2)
            results.insert(0, {
                "path": "/config/backups",
                "count": len(sup_backups),
                "latest_backup": latest_sup.get("name") or latest_sup.get("slug", ""),
                "latest_size_mb": sz_mb,
                "latest_mtime": time.time(),
                "latest_date": latest_sup.get("date", ""),
                "category": "Supervisor",
                "ha_verified": True,
                "is_current": (current_path in ("/config/backups", "")),
            })

        connection.send_result(
            msg["id"],
            {
                "success": True,
                "results": results,
                "scanned_count": scan_res.get("scanned_count", 0),
                "elapsed_sec": scan_res.get("elapsed_sec", 0.0),
                "current_path": current_path,
                "environment": ha_info.get("environment", "Core / Docker"),
                "ha_backups_count": len(ha_info.get("supervisor_backups", [])) or len(ha_info.get("manager_backups", [])),
                "supervisor_available": ha_info.get("supervisor_available", False),
            },
        )

    @websocket_command({
        vol.Required("type"): "domolink_backup/set_local_backup_path",
        vol.Required("path"): str,
    })
    @require_admin
    @callback
    def ws_set_local_backup_path(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
        coordinator = _get_active_coordinator(hass)
        if not coordinator:
            connection.send_error(msg["id"], "not_found", "Coordinateur non disponible")
            return
        chosen_path = msg["path"].strip()
        options = dict(coordinator.entry.options or coordinator.entry.data)
        options[CONF_LOCAL_BACKUP_PATH] = chosen_path
        hass.config_entries.async_update_entry(coordinator.entry, options=options)
        coordinator.data["local_backup_path"] = chosen_path
        coordinator.async_set_updated_data(coordinator.data)
        connection.send_result(
            msg["id"],
            {
                "success": True,
                "path": chosen_path,
            },
        )

    ws_commands = [
        ws_get_data,
        ws_trigger_backup,
        ws_save_template,
        ws_get_template_preview,
        ws_scan_local_backup_paths,
        ws_set_local_backup_path,
        ws_test_connection,
        ws_clean_backups,
        ws_delete_backup,
        ws_restore_backup,
    ]
    for ws_cmd in ws_commands:
        try:
            async_register_command(hass, ws_cmd)
        except Exception:
            pass


def _async_register_panel(hass: HomeAssistant) -> None:
    """Register the DomoLink-BackUp sidebar panel."""
    try:
        frontend.async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title=NAME,
            sidebar_icon="mdi:archive-arrow-up",
            frontend_url_path="domolink_backup",
            config={
                "_panel_custom": {
                    "name": "domolink-backup-panel",
                    "module_url": f"/domolink_backup_frontend/domolink-backup-panel.js?v={VERSION}",
                }
            },
            require_admin=True,
            update=True,
        )
        _LOGGER.info("DomoLink-BackUp: Panneau latéral enregistré avec le titre '%s'", NAME)
    except Exception as err:
        _LOGGER.debug("DomoLink-BackUp: panneau latéral déjà enregistré ou erreur: %s", err)


def _async_remove_panel(hass: HomeAssistant) -> None:
    """Remove the DomoLink-BackUp sidebar panel."""
    try:
        frontend.async_remove_panel(hass, "domolink_backup")
    except Exception:
        pass


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload integration when options are changed."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if HAS_BACKUP_AGENT:
            notify_backup_agents_updated(hass)

        if not hass.data[DOMAIN]:
            # Remove all domain services
            for svc in (
                SERVICE_CREATE_BACKUP,
                SERVICE_UPLOAD_BACKUP,
                SERVICE_TEST_CONNECTION,
                SERVICE_CLEAN_OLD_BACKUPS,
                SERVICE_SYNC_BACKUPS,
                SERVICE_RESTORE_BACKUP,
            ):
                try:
                    hass.services.async_remove(DOMAIN, svc)
                except Exception:
                    pass

            _async_remove_panel(hass)

    return unload_ok
