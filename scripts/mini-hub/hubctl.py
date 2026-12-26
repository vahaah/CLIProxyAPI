#!/usr/bin/env python3
"""Private hub management and isolated multi-provider CLI launchers. Never print keys."""

import argparse
from collections import Counter
import contextlib
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
try:
    import tomllib
except ImportError:
    tomllib = None
import urllib.error
import urllib.request
import xml.parsers.expat


USER_DIR = Path.home()
CONFIG = USER_DIR / ".config/cliproxyapi-mini"
STATE = USER_DIR / ".local/share/cliproxyapi-mini"
SYSTEM_LAUNCH_DIR = Path("/Library/LaunchDaemons")
LABEL = "com.vahaah.cliproxyapi-mini"
STAGED_SYSTEM_PLIST_NAME = LABEL + ".system-daemon.plist"
BACKUP_USER_PLIST_NAME = LABEL + ".user-agent.backup.plist"
HANDOFF_LOCK_NAME = ".handoff.lock"
TAILSCALED_DAEMON_LABELS = ("sh.brew.tailscale", "homebrew.mxcl.tailscale", "com.tailscale.tailscaled")
TAILSCALED_SOCKET = "/var/run/tailscaled.socket"
LAUNCHCTL_ABSENT_CODES = (113, 3)
LAUNCHCTL_NO_GUI_DOMAIN_CODE = 112
LOCAL_URL = "http://127.0.0.1:8317"

LOGIN_PROVIDERS = {
    "claude": "--claude-login",
    "codex": "--codex-device-login",
    "kimi": "--kimi-login",
    "kimi-ai": "--kimi-ai-login",
    "xai": "--xai-login",
    "meta": "--meta-login",
    "copilot": "--copilot-login",
    "devin": "--devin-login",
}
WRAPPER_NAMES = (
    "claude-hub",
    "codex-hub",
    "grok-hub",
    "gemini-hub",
    "kimi-hub",
    "opencode-hub",
    "muse-hub",
)
MUSE_SESSION_SUBCOMMANDS = ("exec", "serve", "acp", "resume")
MUSE_NON_SESSION_SUBCOMMANDS = (
    "config",
    "export",
    "trace",
    "model-profile",
    "skills",
    "voice",
    "plugins",
    "sandbox",
    "schema",
    "mxp",
    "attach",
    "session-message",
    "sessions",
    "mcp",
    "auth",
    "login",
    "logout",
    "usage",
    "init",
    "help",
)
CLIENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
AUTH_HEADER_SECRET_RE = re.compile(r"((?:authorization\s*[:=]\s*)?bearer\s+)\S+|(authorization\s*[:=]\s*)\S+", re.IGNORECASE)
NON_CHAT_MODEL_RE = re.compile(r"(^|[-_])(image|video|tts)([-_.]|$)", re.IGNORECASE)
TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
TOML_MCP_SECTION_RE = re.compile(r'^\[mcp_servers\.(?:"([^"]+)"|([A-Za-z0-9_-]+))\]$')
TOML_QUOTED_STRING = r"""(?:"(?:[^"\\\n]|\\[^\n])*"|'[^'\n]*')"""
KIMI_TOML_TOKEN_RE = re.compile(
    r"(?P<table>^[ \t]*\[[^\n]+\][ \t]*(?:#[^\n]*)?$)"
    rf"|(?P<prefix>^[ \t]*(?P<key>base_url|type|default_model)[ \t]*=[ \t]*)(?P<value>{TOML_QUOTED_STRING})(?=[ \t]*(?:#|$))"
    r"|#[^\n]*"
    r'|"""(?:[^"\\]|\\[\s\S]|"{1,2}(?!"))*"{3,5}'
    r"|'''(?:[^']|'{1,2}(?!'))*'{3,5}"
    rf"|{TOML_QUOTED_STRING}",
    re.MULTILINE,
)
KIMI_MODEL_TABLE_RE = re.compile(rf"\[models\.({TOML_QUOTED_STRING}|[A-Za-z0-9_-]+)\][ \t]*(?:#.*)?")
KIMI_MANAGED_MODEL_RE = re.compile(
    r"""[ \t\n]*provider[ \t]*=[ \t]*(?:"cliproxy"|'cliproxy')[ \t]*\n"""
    rf"[ \t]*model[ \t]*=[ \t]*(?P<model>{TOML_QUOTED_STRING})[ \t]*"
    r"(?:\n[ \t]*(?P<context>max_context_size[ \t]*=[ \t]*[0-9]+)[ \t]*)?[ \t\n]*"
)
KIMI_PREFERRED_MODELS = ("kimi-k3.1-pro", "kimi-k3", "kimi-k2.8-code", "kimi-k2.5")


def load(name):
    return json.loads((CONFIG / name).read_text())


def write_private_bytes(path, content, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".mini-hub-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_private_text(path, content, mode=0o600):
    write_private_bytes(path, content.encode(), mode=mode)


def write_private(path, value):
    write_private_text(path, json.dumps(value, indent=2) + "\n")


def toml_key(name):
    return name if TOML_BARE_KEY_RE.match(name) else json.dumps(name)


def load_json_object(path):
    if not path.exists():
        return {}
    raw = path.read_text().strip()
    if not raw:
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def load_mcp_servers():
    for candidate in (CONFIG / "mcp-servers.json", STATE / "mcp-servers.json"):
        if candidate.exists():
            data = load_json_object(candidate)
            servers = data.get("mcpServers", data)
            if isinstance(servers, dict):
                return servers
    return {}


def tailscale_binary():
    for candidate in (
        "/opt/homebrew/bin/tailscale",
        "/usr/local/bin/tailscale",
        shutil.which("tailscale"),
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ):
        if candidate and Path(candidate).exists():
            return candidate
    raise SystemExit("Install Tailscale and sign in on the Mini first.")


def tailscale_command(arguments, system_launch_dir=None):
    command = [tailscale_binary()]
    if has_tailscale_system_daemon(system_launch_dir):
        command.append("--socket=" + TAILSCALED_SOCKET)
    command.extend(arguments)
    return command


def path_exists_strict(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def load_plist_dict(path):
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    data = plistlib.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected dictionary plist: {path}")
    return data


def load_validated_daemon_plist(path, state_dir, label=LABEL):
    data = load_plist_dict(path)
    if data is None:
        return None
    if data.get("Label") != label:
        raise ValueError(f"Conflicting plist label in {path}: expected {label!r}, got {data.get('Label')!r}")
    if data.get("WorkingDirectory") != str(state_dir):
        raise ValueError(
            f"Conflicting or missing WorkingDirectory in {path}: expected {str(state_dir)!r}, got {data.get('WorkingDirectory')!r}"
        )
    return data


def matching_system_daemon_plist(label=LABEL, state_dir=None, system_launch_dir=None):
    resolved_state = STATE if state_dir is None else Path(state_dir)
    sys_dir = SYSTEM_LAUNCH_DIR if system_launch_dir is None else Path(system_launch_dir)
    sys_plist = sys_dir / (label + ".plist")
    data = load_validated_daemon_plist(sys_plist, resolved_state, label=label)
    return sys_plist if data is not None else None


def staged_system_daemon_plist(state_dir=None):
    resolved_state = STATE if state_dir is None else Path(state_dir)
    staged = resolved_state / STAGED_SYSTEM_PLIST_NAME
    data = load_validated_daemon_plist(staged, resolved_state, label=LABEL)
    return staged if data is not None else None


def write_system_plist_bytes(dest, payload):
    dest = Path(dest)
    if os.geteuid() == 0:
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_private_bytes(dest, payload, mode=0o644)
        os.chown(dest, 0, 0)
        return
    fd, temporary = tempfile.mkstemp(prefix=".mini-hub-daemon-", suffix=".plist")
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        subprocess.run(["sudo", "install", "-o", "root", "-g", "wheel", "-m", "0644", temporary, str(dest)], check=True)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def install_staged_system_plist(staged_plist, system_launch_dir=None, label=LABEL):
    sys_dir = SYSTEM_LAUNCH_DIR if system_launch_dir is None else Path(system_launch_dir)
    dest = sys_dir / (label + ".plist")
    write_system_plist_bytes(dest, Path(staged_plist).read_bytes())
    return dest


def has_tailscale_system_daemon(system_launch_dir=None):
    sys_dir = SYSTEM_LAUNCH_DIR if system_launch_dir is None else Path(system_launch_dir)
    return any(path_exists_strict(sys_dir / (name + ".plist")) for name in TAILSCALED_DAEMON_LABELS)


def remove_system_plist(plist_path):
    plist_path = Path(plist_path)
    if not path_exists_strict(plist_path):
        return
    if os.geteuid() == 0:
        plist_path.unlink()
    else:
        subprocess.run(["sudo", "rm", "-f", str(plist_path)], check=True)


def move_file_strict(source, destination, mode=0o600):
    source = Path(source)
    destination = Path(destination)
    try:
        os.replace(source, destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        fd, temporary = tempfile.mkstemp(prefix=".mini-hub-move-", dir=destination.parent)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as stream:
                stream.write(source.read_bytes())
            os.replace(temporary, destination)
            try:
                source.unlink()
            except OSError:
                try:
                    destination.unlink()
                except OSError:
                    pass
                raise
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    destination.chmod(mode)


def park_user_plist(user_plist, backup_plist):
    user_plist = Path(user_plist)
    backup_plist = Path(backup_plist)
    if not path_exists_strict(user_plist):
        return False
    backup_plist.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    move_file_strict(user_plist, backup_plist, mode=0o600)
    return True


def restore_user_plist(user_plist, backup_plist):
    user_plist = Path(user_plist)
    backup_plist = Path(backup_plist)
    if path_exists_strict(backup_plist) and not path_exists_strict(user_plist):
        user_plist.parent.mkdir(parents=True, exist_ok=True)
        move_file_strict(backup_plist, user_plist, mode=0o600)


@contextlib.contextmanager
def handoff_lock(state_dir):
    lock_dir = Path(state_dir)
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = lock_dir / HANDOFF_LOCK_NAME
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"Another Mini hub handoff is already in progress: {lock_path}") from error
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def restore_previous_system_daemon(cause, plist_path, previous_bytes):
    try:
        system_loaded = is_service_loaded("system/" + LABEL, "system")
    except (OSError, subprocess.CalledProcessError) as probe_error:
        raise RuntimeError(
            f"Incomplete rollback: cannot verify absence of system/{LABEL} ({probe_error}) after update error ({cause})"
        ) from cause
    if system_loaded:
        raise RuntimeError(
            f"Incomplete rollback: system/{LABEL} is still loaded after update error ({cause})"
        ) from cause
    try:
        current_bytes = Path(plist_path).read_bytes() if path_exists_strict(plist_path) else None
        if current_bytes != previous_bytes:
            write_system_plist_bytes(plist_path, previous_bytes)
        subprocess.run(launchctl_command(["enable", "system/" + LABEL], "system"), check=True)
        subprocess.run(launchctl_command(["bootstrap", "system", str(plist_path)], "system"), check=True)
    except (OSError, subprocess.CalledProcessError) as restore_error:
        raise RuntimeError(
            f"Incomplete rollback: failed to restore system/{LABEL} ({restore_error}) after update error ({cause})"
        ) from cause


def rollback_system_handoff(
    cause,
    plist_path,
    user_plist,
    backup_plist,
    *,
    existed_before,
    stopped_user,
    remove_plist,
    domain=None,
    disabled_user=False,
    stopped_system=False,
    previous_system_bytes=None,
):
    if existed_before:
        if stopped_system:
            restore_previous_system_daemon(cause, plist_path, previous_system_bytes)
        return
    try:
        system_loaded = is_service_loaded("system/" + LABEL, "system")
    except (OSError, subprocess.CalledProcessError) as probe_error:
        raise RuntimeError(
            f"Incomplete rollback: cannot verify absence of system/{LABEL} ({probe_error}) after handoff error ({cause})"
        ) from cause
    if system_loaded:
        raise RuntimeError(
            f"Incomplete rollback: system/{LABEL} is still loaded after handoff error ({cause})"
        ) from cause
    if remove_plist:
        try:
            remove_system_plist(plist_path)
        except (OSError, subprocess.CalledProcessError) as rollback_error:
            raise RuntimeError(
                f"Incomplete rollback: failed to remove {plist_path} ({rollback_error}) after launchd error ({cause})"
            ) from cause
    try:
        still_present = path_exists_strict(plist_path)
    except OSError as check_error:
        raise RuntimeError(
            f"Incomplete rollback: cannot verify absence of {plist_path} ({check_error}) after handoff error ({cause})"
        ) from cause
    if still_present:
        if remove_plist:
            raise RuntimeError(
                f"Incomplete rollback: {plist_path} still exists after removal following launchd error ({cause})"
            ) from cause
        return
    try:
        restore_user_plist(user_plist, backup_plist)
    except OSError as restore_error:
        raise RuntimeError(
            f"Incomplete rollback: failed to restore {user_plist} ({restore_error}) after handoff error ({cause})"
        ) from cause
    if disabled_user:
        try:
            enable_user_agent(LABEL, domain=domain)
        except (OSError, subprocess.CalledProcessError) as enable_error:
            raise RuntimeError(
                f"Incomplete rollback: failed to re-enable {user_service_target(LABEL, domain=domain)} ({enable_error}) after handoff error ({cause})"
            ) from cause
    if stopped_user:
        try:
            if not path_exists_strict(user_plist):
                raise FileNotFoundError(str(user_plist))
            reload_user_agent(user_plist, domain=domain)
        except (OSError, subprocess.CalledProcessError) as reload_error:
            raise RuntimeError(
                f"Incomplete rollback: failed to reload {user_plist} ({reload_error}) after handoff error ({cause})"
            ) from cause


def service_target(label=LABEL, state_dir=None, system_launch_dir=None, user_launch_dir=None, uid=None):
    usr_dir = (USER_DIR / "Library/LaunchAgents") if user_launch_dir is None else Path(user_launch_dir)
    usr_plist = usr_dir / (label + ".plist")
    resolved_uid = os.getuid() if uid is None else uid
    if path_exists_strict(usr_plist):
        return "gui/" + str(resolved_uid), usr_plist
    sys_plist = matching_system_daemon_plist(label=label, state_dir=state_dir, system_launch_dir=system_launch_dir)
    if sys_plist is not None:
        return "system", sys_plist
    return "gui/" + str(resolved_uid), usr_plist


def launchctl_command(arguments, domain):
    prefix = ["sudo", "launchctl"] if (domain == "system" and os.geteuid() != 0) else ["launchctl"]
    return [*prefix, *arguments]


def is_service_loaded(target, domain):
    command = launchctl_command(["print", target], domain)
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode == 0:
        return True
    if result.returncode in LAUNCHCTL_ABSENT_CODES:
        return False
    if result.returncode == LAUNCHCTL_NO_GUI_DOMAIN_CODE and domain.startswith("gui/") and target.startswith("gui/"):
        return False
    raise subprocess.CalledProcessError(result.returncode, command)


def user_service_target(label, domain=None):
    if domain and domain.startswith("gui/"):
        resolved_uid = domain.split("/", 1)[1]
    else:
        resolved_uid = str(os.getuid())
    return "user/" + resolved_uid + "/" + label


def disable_user_agent(label, domain=None):
    subprocess.run(["launchctl", "disable", user_service_target(label, domain=domain)], check=True)


def enable_user_agent(label, domain=None):
    subprocess.run(["launchctl", "enable", user_service_target(label, domain=domain)], check=True)


def stop_user_agent(label, domain=None):
    resolved_domain = ("gui/" + str(os.getuid())) if domain is None else domain
    target = resolved_domain + "/" + label
    if is_service_loaded(target, resolved_domain):
        subprocess.run(["launchctl", "bootout", target], check=True)
        return True
    return False


def reload_user_agent(user_plist, domain=None):
    resolved_domain = ("gui/" + str(os.getuid())) if domain is None else domain
    subprocess.run(["launchctl", "bootstrap", resolved_domain, str(user_plist)], check=True)


def cleanup_legacy_tailscale_agent(user_launch_dir=None, domain=None):
    if not has_tailscale_system_daemon():
        return
    ts_label = LABEL + ".tailscale"
    usr_dir = (USER_DIR / "Library/LaunchAgents") if user_launch_dir is None else Path(user_launch_dir)
    stop_user_agent(ts_label, domain=domain)
    ts_plist = usr_dir / (ts_label + ".plist")
    if path_exists_strict(ts_plist):
        ts_plist.unlink()


def request_with_headers(path, key, base=LOCAL_URL, payload=None, method=None, extra_headers=None):
    headers = {"Authorization": "Bearer " + key}
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base.rstrip("/") + path, headers=headers, data=data, method=method)
    # Ignore any ambient outbound proxy for this private hub endpoint.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=15) as response:
        return json.load(response), response.headers


def request(path, key, base=LOCAL_URL, payload=None, method=None):
    body, _ = request_with_headers(path, key, base=base, payload=payload, method=method)
    return body


def enable_websockets(credentials):
    accounts = request("/v8/management/credentials", credentials["management_key"])
    count = 0
    for account in accounts.get("files", []):
        if (account.get("provider") or account.get("type")) != "codex":
            continue
        request("/v8/management/credentials/fields", credentials["management_key"],
                payload={"name": account["name"], "websockets": True}, method="PATCH")
        count += 1
    print(f"Upstream WebSockets enabled for {count} Codex account(s).")


def parse_remaining_seconds(value):
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            return 0
        return math.ceil(value)
    return 0


def format_duration_seconds(seconds):
    total = parse_remaining_seconds(seconds)
    if total >= 86400:
        days, rem = divmod(total, 86400)
        hours, rem = divmod(rem, 3600)
        if hours:
            return f"{days}d{hours}h"
        minutes = rem // 60
        if minutes:
            return f"{days}d{minutes}m"
        return f"{days}d"
    if total >= 3600:
        hours, rem = divmod(total, 3600)
        minutes = rem // 60
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    if total >= 60:
        minutes, secs = divmod(total, 60)
        return f"{minutes}m{secs}s" if secs else f"{minutes}m"
    return f"{total}s"


def account_display_name(account):
    for field in ("name", "label", "id", "auth_index"):
        value = str(account.get(field) or "").strip()
        if value:
            return value
    return "unknown"


def dedupe_account_cooldowns(entries):
    has_credential_quota = any(
        str(entry.get("scope") or "").strip().lower() == "credential"
        and str(entry.get("reason") or "").strip().lower() == "credential_quota"
        for entry in entries
    )
    if not has_credential_quota:
        return list(entries)
    return [
        entry for entry in entries
        if not (
            str(entry.get("scope") or "").strip().lower() == "model"
            and str(entry.get("reason") or "").strip().lower() == "credential_quota"
        )
    ]


def format_account_cooldowns(files):
    lines = []
    accounts = [item for item in (files or []) if isinstance(item, dict)]
    accounts.sort(key=lambda item: (
        str(item.get("provider") or item.get("type") or "unknown").strip().lower(),
        account_display_name(item).lower(),
        str(item.get("auth_index") or "").strip().lower(),
    ))
    for account in accounts:
        raw_cooldowns = account.get("cooldowns") or []
        if not isinstance(raw_cooldowns, list):
            continue
        active = [
            entry for entry in raw_cooldowns
            if isinstance(entry, dict) and parse_remaining_seconds(entry.get("remaining_seconds")) > 0
        ]
        if not active:
            continue
        deduped = dedupe_account_cooldowns(active)
        deduped.sort(key=lambda entry: (
            0 if str(entry.get("scope") or "").strip().lower() == "credential" else 1,
            str(entry.get("model_key") or "").strip().lower(),
            str(entry.get("reason") or "").strip().lower(),
        ))
        provider = str(account.get("provider") or account.get("type") or "unknown").strip().lower() or "unknown"
        name = account_display_name(account)
        for entry in deduped:
            scope = str(entry.get("scope") or "").strip().lower()
            model_key = str(entry.get("model_key") or "").strip()
            reason = str(entry.get("reason") or "").strip() or "unknown"
            remaining = format_duration_seconds(entry.get("remaining_seconds"))
            retry_at = entry.get("retry_at")
            retry_text = retry_at.strip() if isinstance(retry_at, str) and retry_at.strip() else ""
            details = [reason, f"{remaining} remaining"]
            if retry_text:
                details.append(f"until {retry_text}")
            target_label = f"{provider} {name}"
            if model_key and scope != "credential":
                target_label += f" [{model_key}]"
            lines.append(f"Cooldown: {target_label} ({', '.join(details)})")
    return lines


def active_codex_quota_cooldowns(account):
    if not isinstance(account, dict):
        return []
    provider = str(account.get("provider") or account.get("type") or "").strip().lower()
    if provider != "codex":
        return []
    if account.get("disabled") or str(account.get("status") or "").strip().lower() == "disabled":
        return []
    if not str(account.get("auth_index") or "").strip():
        return []
    cooldowns = account.get("cooldowns") or []
    if not isinstance(cooldowns, list):
        return []
    return [
        entry for entry in cooldowns
        if isinstance(entry, dict)
        and str(entry.get("reason") or "").strip().lower() in ("credential_quota", "quota")
        and parse_remaining_seconds(entry.get("remaining_seconds")) > 0
    ]


def select_codex_reset_targets(files, target=None):
    eligible = [
        account for account in (files or [])
        if isinstance(account, dict) and active_codex_quota_cooldowns(account)
    ]
    eligible.sort(key=lambda account: (
        str(account.get("name") or "").strip().lower(),
        str(account.get("id") or "").strip().lower(),
        str(account.get("auth_index") or "").strip().lower(),
    ))
    if target is None:
        return eligible
    needle = target.strip().lower()
    if not needle:
        raise SystemExit(f"No active quota-cooled Codex account matched {target!r}.")
    matched = []
    for account in eligible:
        exact_values = {
            str(account.get(field) or "").strip().lower()
            for field in ("name", "id", "email", "label", "auth_index")
        }
        exact_values.discard("")
        if needle in exact_values:
            matched.append(account)
    if not matched:
        matched = [
            account for account in eligible
            if any(
                needle in str(account.get(field) or "").strip().lower()
                for field in ("name", "id", "email", "label")
            )
        ]
    if not matched:
        raise SystemExit(f"No active quota-cooled Codex account matched {target!r}.")
    if len(matched) > 1:
        candidates = ", ".join(
            f"{account_display_name(account)} (auth_index={str(account.get('auth_index') or '').strip()})"
            for account in matched
        )
        raise SystemExit(
            f"Ambiguous target {target!r} matched {len(matched)} active quota-cooled Codex accounts: {candidates}"
        )
    return matched


def summarize_codex_quota_cooldowns(cooldowns):
    parts = []
    for entry in dedupe_account_cooldowns(cooldowns):
        scope = str(entry.get("scope") or "").strip().lower()
        model_key = str(entry.get("model_key") or "").strip()
        reason = str(entry.get("reason") or "").strip() or "quota"
        remaining = format_duration_seconds(entry.get("remaining_seconds"))
        detail = f"{reason} {remaining} remaining"
        if model_key and scope != "credential":
            detail = f"{model_key}: {detail}"
        parts.append(detail)
    return ", ".join(parts)


def sanitize_error_message(error, credentials):
    if isinstance(error, urllib.error.HTTPError):
        message = f"HTTP {error.code} {error.reason}".strip()
    elif isinstance(error, urllib.error.URLError):
        message = f"URL error: {error.reason}"
    else:
        message = str(error) or type(error).__name__
    message = AUTH_HEADER_SECRET_RE.sub(
        lambda match: (match.group(1) or match.group(2)) + "[REDACTED]",
        message,
    )
    secret_values = []
    if isinstance(credentials, dict):
        for key in ("management_key", "api_key"):
            value = credentials.get(key)
            if isinstance(value, str) and value:
                secret_values.append(value)
        client_keys = credentials.get("client_keys")
        if isinstance(client_keys, dict):
            for value in client_keys.values():
                if isinstance(value, str) and value:
                    secret_values.append(value)
    for secret in sorted(set(secret_values), key=len, reverse=True):
        message = message.replace(secret, "[REDACTED]")
    return message


def reset_codex_cooldowns(credentials, target=None, dry_run=False):
    try:
        accounts = request("/v8/management/credentials", credentials["management_key"])
    except Exception as error:
        if isinstance(error, urllib.error.HTTPError):
            with contextlib.suppress(Exception):
                error.close()
        raise SystemExit(f"Failed to list credentials: {sanitize_error_message(error, credentials)}")
    files = accounts.get("files") or [] if isinstance(accounts, dict) else []
    targets = select_codex_reset_targets(files, target=target)
    if not targets:
        print("No active Codex quota cooldowns to reset.")
        return 0
    if dry_run:
        for account in targets:
            name = account_display_name(account)
            auth_index = str(account.get("auth_index") or "").strip()
            summary = summarize_codex_quota_cooldowns(active_codex_quota_cooldowns(account))
            print(f"[dry-run] Would reset Codex cooldown: {name} (auth_index={auth_index}; {summary})")
        return 0
    succeeded = []
    failed = []
    for account in targets:
        name = account_display_name(account)
        auth_index = str(account.get("auth_index") or "").strip()
        try:
            response = request(
                "/v8/management/routing/cooldown/reset",
                credentials["management_key"],
                payload={"auth_index": auth_index},
                method="POST",
            )
        except Exception as error:
            if isinstance(error, urllib.error.HTTPError):
                with contextlib.suppress(Exception):
                    error.close()
            reason = sanitize_error_message(error, credentials)
            failed.append((name, auth_index, reason))
            print(f"Failed to reset Codex cooldown: {name} (auth_index={auth_index}): {reason}", file=sys.stderr)
            continue
        models = response.get("models") if isinstance(response, dict) and isinstance(response.get("models"), list) else []
        succeeded.append((name, auth_index, models))
        if models:
            print(f"Reset Codex cooldown: {name} (auth_index={auth_index}, models={len(models)})")
        else:
            print(f"Reset Codex cooldown: {name} (auth_index={auth_index})")
    if failed:
        print(f"Reset summary: {len(succeeded)} succeeded, {len(failed)} failed.", file=sys.stderr)
        raise SystemExit(1)
    print(f"Reset Codex cooldowns for {len(succeeded)} account(s).")
    return len(succeeded)


def resolve_executable(name):
    executable = shutil.which(name)
    if executable:
        return executable
    candidates = [
        USER_DIR / ".local/bin" / name,
        Path("/opt/homebrew/bin") / name,
        Path("/usr/local/bin") / name,
    ]
    if name == "grok":
        candidates.insert(0, USER_DIR / ".grok/bin/grok")
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise SystemExit(f"Install {name} on this machine first.")


def agy_settings_path():
    return USER_DIR / ".gemini/antigravity-cli/settings.json"


def build_generic_env(client, base_env=None):
    environment = dict(os.environ if base_env is None else base_env)
    base = client["base_url"].rstrip("/")
    api_key = client["api_key"]
    environment["CLIPROXY_BASE_URL"] = base
    environment["CLIPROXY_API_KEY"] = api_key
    environment["OPENAI_BASE_URL"] = base + "/v1"
    environment["OPENAI_API_KEY"] = api_key
    environment["ANTHROPIC_BASE_URL"] = base
    environment["ANTHROPIC_AUTH_TOKEN"] = api_key
    environment.pop("ANTHROPIC_API_KEY", None)
    environment["GOOGLE_GEMINI_BASE_URL"] = base
    environment["GEMINI_API_KEY"] = api_key
    environment.pop("GOOGLE_API_KEY", None)
    environment.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
    environment["XAI_API_KEY"] = api_key
    environment["XAI_API_BASE_URL"] = base + "/v1"
    environment["GROK_XAI_API_BASE_URL"] = base + "/v1"
    environment["GROK_MODELS_BASE_URL"] = base + "/v1"
    environment["KIMI_BASE_URL"] = base + "/v1"
    environment["KIMI_API_KEY"] = api_key
    environment["META_API_BASE_URL"] = base + "/v1"
    environment["META_API_KEY"] = api_key
    environment["MODEL_API_KEY"] = api_key
    return environment


def build_client_env(name, client, base_env=None):
    environment = dict(os.environ if base_env is None else base_env)
    base = client["base_url"].rstrip("/")
    api_key = client["api_key"]
    if name == "claude":
        environment["CLAUDE_CONFIG_DIR"] = str(USER_DIR / ".claude-hub")
        environment["ANTHROPIC_BASE_URL"] = base
        environment["ANTHROPIC_AUTH_TOKEN"] = api_key
        environment.pop("ANTHROPIC_API_KEY", None)
    elif name == "codex":
        environment["CODEX_HOME"] = str(USER_DIR / ".codex-hub")
        environment["CLIPROXY_API_KEY"] = api_key
    elif name == "grok":
        grok_home = USER_DIR / ".grok-hub"
        grok_home.mkdir(mode=0o700, exist_ok=True)
        environment["GROK_HOME"] = str(grok_home)
        environment["XAI_API_KEY"] = api_key
        environment["XAI_API_BASE_URL"] = base + "/v1"
        environment["GROK_XAI_API_BASE_URL"] = base + "/v1"
        environment["GROK_MODELS_BASE_URL"] = base + "/v1"
        environment.setdefault("GROK_DEFAULT_MODEL", "grok-4.7")
        for conflict in ("GROK_AUTH", "GROK_AUTH_PATH", "GROK_DEPLOYMENT_KEY", "GROK_CODE_XAI_API_KEY"):
            environment.pop(conflict, None)
    elif name == "gemini":
        gemini_home = USER_DIR / ".gemini-hub"
        (gemini_home / ".gemini").mkdir(parents=True, mode=0o700, exist_ok=True)
        gemini_home.chmod(0o700)
        environment["GEMINI_CLI_HOME"] = str(gemini_home)
        environment["GOOGLE_GEMINI_BASE_URL"] = base
        environment["GEMINI_API_KEY"] = api_key
        environment.pop("GOOGLE_API_KEY", None)
        environment.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
    elif name == "kimi":
        kimi_home = USER_DIR / ".kimi-hub"
        kimi_home.mkdir(mode=0o700, exist_ok=True)
        environment["KIMI_CODE_HOME"] = str(kimi_home)
        environment["KIMI_SHARE_DIR"] = str(kimi_home)
        environment["KIMI_API_KEY"] = api_key
        environment["KIMI_BASE_URL"] = base + "/v1"
    elif name == "opencode":
        opencode_home = USER_DIR / ".opencode-hub"
        opencode_home.mkdir(mode=0o700, exist_ok=True)
        environment["OPENCODE_CONFIG_DIR"] = str(opencode_home)
        environment["OPENCODE_CONFIG"] = str(opencode_home / "opencode.json")
        environment["CLIPROXY_API_KEY"] = api_key
    elif name == "muse":
        environment["META_API_KEY"] = api_key
    else:
        raise ValueError(f"unsupported client launcher: {name}")
    return environment


def build_muse_args(client, arguments):
    args = list(arguments)
    if any("endpoint_transport.base_url" in arg for arg in args):
        return args
    base = client["base_url"].rstrip("/")
    endpoint_args = [
        "-c",
        "endpoint_transport.base_url=" + json.dumps(base + "/v1"),
        "-c",
        'endpoint_transport.auth="bearer"',
    ]
    if not args:
        return endpoint_args
    first = args[0]
    if first in ("-h", "--help", "-V", "--version") or first in MUSE_NON_SESSION_SUBCOMMANDS:
        return args
    if first in MUSE_SESSION_SUBCOMMANDS:
        if len(args) >= 2 and args[1] in ("-h", "--help"):
            return args
        return [first, *endpoint_args, *args[1:]]
    return [*endpoint_args, *args]


def launch_client(name, arguments):
    client = load("client.json")
    executable = resolve_executable(name)
    environment = build_client_env(name, client)
    if name == "muse":
        arguments = build_muse_args(client, arguments)
    os.execve(executable, [executable, *arguments], environment)


def classify_opencode_provider(model_id, owned_by):
    owner = (owned_by or "").strip().lower()
    lower = model_id.lower()
    if owner == "anthropic" or lower.startswith("claude-"):
        return ("cliproxy-claude", "@ai-sdk/anthropic", "Mini hub (Claude)", "/v1")
    if owner in ("google", "vertex") or lower.startswith("gemini-"):
        return ("cliproxy-gemini", "@ai-sdk/google", "Mini hub (Gemini / Vertex)", "/v1beta")
    if owner == "openai" or lower.startswith(("gpt-", "o1", "o3", "o4", "codex-")):
        return ("cliproxy-codex", "@ai-sdk/openai", "Mini hub (Codex)", "/v1")
    if owner == "xai" or lower.startswith("grok-"):
        return ("cliproxy-xai", "@ai-sdk/openai", "Mini hub (xAI / Grok)", "/v1")
    if owner in ("moonshot", "kimi", "kimi-ai") or lower.startswith("kimi-"):
        return ("cliproxy-kimi", "@ai-sdk/openai-compatible", "Mini hub (Kimi)", "/v1")
    if owner == "meta" or lower.startswith("muse-"):
        return ("cliproxy-meta", "@ai-sdk/openai", "Mini hub (Meta / Muse)", "/v1")
    if owner == "copilot" or lower.startswith("copilot/"):
        return ("cliproxy-copilot", "@ai-sdk/openai-compatible", "Mini hub (Copilot)", "/v1")
    if owner == "devin" or lower.startswith("devin/"):
        return ("cliproxy-devin", "@ai-sdk/openai-compatible", "Mini hub (Devin)", "/v1")
    slug = re.sub(r"[^a-z0-9-]+", "-", owner).strip("-") or "other"
    label = owner or "Other"
    return (f"cliproxy-{slug}", "@ai-sdk/openai-compatible", f"Mini hub ({label})", "/v1")


def is_chat_model(model_id):
    return not NON_CHAT_MODEL_RE.search(model_id)


def build_opencode_providers(base_url, models_data):
    base = base_url.rstrip("/")
    providers = {}
    for entry in sorted(models_data, key=lambda item: item.get("id", "")):
        model_id = (entry.get("id") or "").strip()
        if not model_id or not is_chat_model(model_id):
            continue
        key, npm, display_name, suffix = classify_opencode_provider(model_id, entry.get("owned_by", ""))
        provider = providers.setdefault(key, {
            "npm": npm,
            "name": display_name,
            "options": {
                "baseURL": base + suffix,
                "apiKey": "{env:CLIPROXY_API_KEY}",
            },
            "models": {},
        })
        provider["models"][model_id] = {"name": model_id}
    return providers


def update_codex_base_url(path, target_base_url):
    if not path.exists():
        return False
    original = path.read_text()
    lines = original.splitlines(keepends=True)
    in_cliproxy = False
    changed = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_cliproxy = stripped == "[model_providers.cliproxy]"
            continue
        if in_cliproxy and re.match(r"^base_url\s*=", stripped):
            ending = "\n" if line.endswith("\n") else ""
            replacement = "base_url = " + json.dumps(target_base_url) + ending
            if line != replacement:
                lines[index] = replacement
                changed = True
            break
    if changed:
        write_private_text(path, "".join(lines))
    return changed


def kimi_default_model(models):
    return next((model for model in KIMI_PREFERRED_MODELS if model in models), models[0])


def render_kimi_provider(base_url):
    return "\n".join([
        "[providers.cliproxy]",
        'type = "openai"',
        "base_url = " + json.dumps(base_url.rstrip("/") + "/v1"),
        'api_key_env = "KIMI_API_KEY"',
    ])


def render_kimi_model(model_id):
    return "\n".join([
        f"[models.{json.dumps(model_id)}]",
        'provider = "cliproxy"',
        "model = " + json.dumps(model_id),
        "max_context_size = 262144",
    ])


def render_kimi_config(base_url, model_ids):
    preamble = "# Isolated CLIProxyAPI client; credentials come from kimi-hub.\n"
    preamble += "default_model = " + json.dumps(kimi_default_model(model_ids))
    return "\n\n".join([preamble, render_kimi_provider(base_url), *map(render_kimi_model, model_ids)]) + "\n"


def kimi_toml_string(token):
    if token.startswith('"'):
        try:
            return json.loads(token)
        except json.JSONDecodeError:
            return token
    if token.startswith("'"):
        return token[1:-1]
    return token


def merge_kimi_config(path, base_url, model_ids):
    if not model_ids:
        return False
    if not path.exists():
        write_private_text(path, render_kimi_config(base_url, model_ids))
        return True
    original = path.read_text()
    target_url = base_url.rstrip("/") + "/v1"
    live_models = set(model_ids)
    headers = [match for match in KIMI_TOML_TOKEN_RE.finditer(original) if match["table"]]
    preamble = original[:headers[0].start()] if headers else original

    has_provider = False
    existing_models = set()
    pruned_models = set()
    kept_tables = []

    def update_provider(token):
        if token["key"] == "base_url":
            return token["prefix"] + json.dumps(target_url)
        if token["key"] == "type" and kimi_toml_string(token["value"]) == "openai_legacy":
            return token["prefix"] + '"openai"'
        return token[0]

    for index, table in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(original)
        header = table[0]
        body = original[table.end():end]
        if header.partition("#")[0].strip() == "[providers.cliproxy]":
            has_provider = True
            body = KIMI_TOML_TOKEN_RE.sub(update_provider, body)
        else:
            model = KIMI_MODEL_TABLE_RE.fullmatch(header.strip())
            if model:
                model_name = kimi_toml_string(model[1])
                managed = KIMI_MANAGED_MODEL_RE.fullmatch(body)
                if managed and kimi_toml_string(managed["model"]) == model_name:
                    if model_name not in live_models:
                        pruned_models.add(model_name)
                        continue
                    if not managed["context"]:
                        body = body.rstrip() + "\nmax_context_size = 262144\n\n"
                existing_models.add(model_name)
        kept_tables.append(header + body)

    def update_default(token):
        if token["key"] == "default_model" and kimi_toml_string(token["value"]) in pruned_models:
            return token["prefix"] + json.dumps(kimi_default_model(model_ids))
        return token[0]

    additions = []
    if not has_provider:
        additions.append(render_kimi_provider(base_url))
    additions.extend(render_kimi_model(model) for model in model_ids if model not in existing_models)
    text = KIMI_TOML_TOKEN_RE.sub(update_default, preamble) + "".join(kept_tables)
    if additions:
        if text and not text.endswith("\n"):
            text += "\n"
        if text and not text.endswith("\n\n"):
            text += "\n"
        text += "\n\n".join(additions) + "\n"
    if text == original:
        return False
    write_private_text(path, text)
    return True


def read_toml_mcp_transports(path):
    """Read only transport fields (url / command+args) for [mcp_servers.*]; never read env/secrets."""
    path = Path(path)
    if not path.exists():
        return {}
    text = path.read_text()
    transports = {}
    if tomllib is not None:
        try:
            parsed = tomllib.loads(text)
        except Exception:
            parsed = {}
        mcp_table = parsed.get("mcp_servers")
        if isinstance(mcp_table, dict):
            for name, entry in mcp_table.items():
                if not isinstance(entry, dict):
                    continue
                if isinstance(entry.get("command"), str) and entry["command"]:
                    spec = {"command": entry["command"]}
                    if isinstance(entry.get("args"), list):
                        spec["args"] = [str(item) for item in entry["args"]]
                    transports[name] = spec
                elif isinstance(entry.get("url"), str) and entry["url"]:
                    transports[name] = {"url": entry["url"]}
        return transports
    current = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            match = TOML_MCP_SECTION_RE.match(stripped)
            current = (match.group(1) or match.group(2)) if match else None
            continue
        if current is None:
            continue
        for key in ("command", "args", "url"):
            m = re.match(rf"^{key}\s*=\s*(.+)$", stripped)
            if not m:
                continue
            try:
                value = json.loads(m.group(1).strip())
            except Exception:
                continue
            entry = transports.setdefault(current, {})
            if key == "args" and isinstance(value, list):
                entry["args"] = [str(item) for item in value]
            elif key in ("command", "url") and isinstance(value, str) and value:
                entry[key] = value
    return {
        name: ({"command": e["command"], **({"args": e["args"]} if e.get("args") else {})} if e.get("command") else {"url": e["url"]})
        for name, e in transports.items()
        if e.get("command") or e.get("url")
    }


def resolve_codex_mcp_servers(servers, native_codex_path):
    """Align transport with ~/.codex/config.toml so trusting $HOME never mixes url and command."""
    native = read_toml_mcp_transports(native_codex_path)
    if not native:
        return servers
    resolved = {}
    for name, spec in servers.items():
        if not isinstance(spec, dict) or name not in native:
            resolved[name] = spec
            continue
        native_spec = native[name]
        if bool(native_spec.get("command")) != bool(spec.get("command")) or bool(native_spec.get("url")) != bool(spec.get("url")):
            resolved[name] = native_spec
        else:
            resolved[name] = spec
    return resolved


def reconcile_codex_mcp_conflicts(codex_hub_path, native_codex_path):
    """Fix existing [mcp_servers.*] entries in ~/.codex-hub/config.toml whose transport conflicts with ~/.codex/config.toml."""
    codex_hub_path = Path(codex_hub_path)
    if not codex_hub_path.exists():
        return 0
    native = read_toml_mcp_transports(native_codex_path)
    if not native:
        return 0
    lines = codex_hub_path.read_text().splitlines(keepends=True)
    sections = []
    current_header = None
    current_body = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            sections.append((current_header, current_body))
            current_header = line
            current_body = []
        else:
            current_body.append(line)
    sections.append((current_header, current_body))

    reconciled = 0
    out_lines = []
    for header, body in sections:
        if header is None:
            out_lines.extend(body)
            continue
        match = TOML_MCP_SECTION_RE.match(header.strip())
        name = (match.group(1) or match.group(2)) if match else None
        if not name or name not in native:
            out_lines.append(header)
            out_lines.extend(body)
            continue
        native_spec = native[name]
        has_url = any(re.match(r"^url\s*=", b.strip()) for b in body)
        has_cmd = any(re.match(r"^command\s*=", b.strip()) for b in body)
        want_cmd = bool(native_spec.get("command"))
        want_url = bool(native_spec.get("url"))
        if (want_cmd and has_url) or (want_url and has_cmd):
            filtered = [
                b for b in body
                if not re.match(r"^(url|command|args)\s*=", b.strip())
            ]
            replacement = []
            if want_cmd:
                replacement.append("command = " + json.dumps(native_spec["command"]) + "\n")
                if native_spec.get("args"):
                    replacement.append("args = " + json.dumps(list(native_spec["args"])) + "\n")
            else:
                replacement.append("url = " + json.dumps(native_spec["url"]) + "\n")
            out_lines.append(header)
            out_lines.extend(replacement)
            out_lines.extend(filtered)
            reconciled += 1
        else:
            out_lines.append(header)
            out_lines.extend(body)
    if reconciled:
        write_private_text(codex_hub_path, "".join(out_lines))
    return reconciled


def merge_toml_mcp_servers(path, servers, include_enabled=False, header=None):
    existing_text = path.read_text() if path.exists() else ""
    existing_names = set()
    for line in existing_text.splitlines():
        match = TOML_MCP_SECTION_RE.match(line.strip())
        if match:
            existing_names.add(match.group(1) or match.group(2))
    additions = []
    for name in sorted(servers):
        if name in existing_names:
            continue
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        lines = [f"[mcp_servers.{toml_key(name)}]"]
        if spec.get("url"):
            lines.append("url = " + json.dumps(spec["url"]))
        elif spec.get("command"):
            lines.append("command = " + json.dumps(spec["command"]))
            if spec.get("args"):
                lines.append("args = " + json.dumps(list(spec["args"])))
        else:
            continue
        if include_enabled:
            lines.append("enabled = true")
        additions.append("\n".join(lines))
    if not additions:
        return 0
    prefix = existing_text
    if not prefix and header:
        prefix = header.rstrip("\n") + "\n"
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    if prefix:
        prefix += "\n"
    write_private_text(path, prefix + "\n\n".join(additions) + "\n")
    return len(additions)


def merge_json_mcp_servers(path, servers, root_key, format_entry, skip_names=(), defaults=None):
    existing = load_json_object(path)
    changed = False
    if defaults:
        for key, value in defaults.items():
            if key not in existing:
                existing[key] = value
                changed = True
    target = existing.get(root_key)
    if not isinstance(target, dict):
        target = {}
        existing[root_key] = target
    skip = set(skip_names)
    added = 0
    for name in sorted(servers):
        if name in target or name in skip:
            continue
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        entry = format_entry(spec)
        if entry is not None:
            target[name] = entry
            added += 1
    if added or changed or not path.exists():
        write_private(path, existing)
    return added


def format_claude_mcp_entry(spec):
    if spec.get("url"):
        return {"type": "http", "url": spec["url"]}
    if spec.get("command"):
        return {"type": "stdio", "command": spec["command"], "args": list(spec.get("args", []))}
    return None


def format_gemini_mcp_entry(spec):
    if spec.get("url"):
        return {"httpUrl": spec["url"]}
    if spec.get("command"):
        entry = {"command": spec["command"]}
        if spec.get("args"):
            entry["args"] = list(spec["args"])
        return entry
    return None


def format_agy_mcp_entry(spec):
    if spec.get("url"):
        return {"serverUrl": spec["url"]}
    if spec.get("command"):
        entry = {"command": spec["command"]}
        if spec.get("args"):
            entry["args"] = list(spec["args"])
        return entry
    return None


def format_kimi_mcp_entry(spec):
    if spec.get("url"):
        return {"url": spec["url"]}
    if spec.get("command"):
        entry = {"command": spec["command"]}
        if spec.get("args"):
            entry["args"] = list(spec["args"])
        return entry
    return None


def format_opencode_mcp_entry(spec):
    if spec.get("url"):
        return {"type": "remote", "url": spec["url"], "enabled": True}
    if spec.get("command"):
        return {"type": "local", "command": [spec["command"], *spec.get("args", [])], "enabled": True}
    return None


def format_muse_mcp_entry(spec):
    if spec.get("url"):
        return {"type": "streamable-http", "url": spec["url"]}
    if spec.get("command"):
        return {"type": "stdio", "command": spec["command"], "args": list(spec.get("args", []))}
    return None


def claude_enabled_plugin_names():
    settings = load_json_object(USER_DIR / ".claude-hub/settings.json")
    return {
        plugin_id.split("@", 1)[0]
        for plugin_id, enabled in (settings.get("enabledPlugins") or {}).items()
        if enabled
    }


def sync_mcp_servers(servers):
    if not servers:
        return {}
    counts = {}
    counts["claude-hub"] = merge_json_mcp_servers(
        USER_DIR / ".claude-hub/.claude.json",
        servers,
        "mcpServers",
        format_claude_mcp_entry,
        skip_names=claude_enabled_plugin_names(),
    )
    native_codex_cfg = USER_DIR / ".codex/config.toml"
    codex_hub_cfg = USER_DIR / ".codex-hub/config.toml"
    codex_reconciled = reconcile_codex_mcp_conflicts(codex_hub_cfg, native_codex_cfg)
    codex_servers = resolve_codex_mcp_servers(servers, native_codex_cfg)
    counts["codex-hub"] = codex_reconciled + merge_toml_mcp_servers(
        codex_hub_cfg,
        codex_servers,
        include_enabled=False,
    )
    counts["grok-hub"] = merge_toml_mcp_servers(
        USER_DIR / ".grok-hub/config.toml",
        servers,
        include_enabled=True,
        header="# Isolated CLIProxyAPI client; credentials come from grok-hub.",
    )
    counts["gemini-hub"] = merge_json_mcp_servers(
        USER_DIR / ".gemini-hub/.gemini/settings.json",
        servers,
        "mcpServers",
        format_gemini_mcp_entry,
    )
    counts["kimi-hub"] = merge_json_mcp_servers(
        USER_DIR / ".kimi-hub/mcp.json",
        servers,
        "mcpServers",
        format_kimi_mcp_entry,
    )
    counts["opencode-hub"] = merge_json_mcp_servers(
        USER_DIR / ".opencode-hub/opencode.json",
        servers,
        "mcp",
        format_opencode_mcp_entry,
    )
    counts["agy"] = merge_json_mcp_servers(
        USER_DIR / ".gemini/config/mcp_config.json",
        servers,
        "mcpServers",
        format_agy_mcp_entry,
    )
    counts["muse"] = merge_json_mcp_servers(
        USER_DIR / ".config/muse/settings.json",
        servers,
        "mcpServers",
        format_muse_mcp_entry,
        defaults={"schema_version": 1},
    )
    return counts


def sync_clients(client):
    models_resp = request("/v1/models", client["api_key"], client["base_url"])
    models_data = [
        entry for entry in models_resp.get("data", [])
        if (entry.get("owned_by") or "").strip().lower() != "antigravity"
    ]
    base = client["base_url"].rstrip("/")

    # OpenCode: refresh all cliproxy-* providers while preserving custom non-hub providers.
    opencode_path = USER_DIR / ".opencode-hub/opencode.json"
    existing = load_json_object(opencode_path)
    preserved = {
        k: v for k, v in existing.get("provider", {}).items()
        if not k.startswith("cliproxy-")
    }
    generated = build_opencode_providers(base, models_data)
    preserved.update(generated)
    existing["$schema"] = existing.get("$schema", "https://opencode.ai/config.json")
    existing["provider"] = preserved
    write_private(opencode_path, existing)

    # Kimi: non-destructively extend all live hub chat models and keep cliproxy config in sync.
    kimi_models = sorted({
        entry["id"] for entry in models_data
        if entry.get("id") and is_chat_model(entry["id"])
    })
    kimi_updated = merge_kimi_config(USER_DIR / ".kimi-hub/config.toml", base, kimi_models)

    # Gemini: ensure API-key auth mode file exists while preserving mcpServers/settings.
    gemini_settings_path = USER_DIR / ".gemini-hub/.gemini/settings.json"
    gemini_settings = load_json_object(gemini_settings_path)
    security = gemini_settings.setdefault("security", {})
    auth = security.setdefault("auth", {})
    if auth.get("selectedType") != "gemini-api-key" or not gemini_settings_path.exists():
        auth["selectedType"] = "gemini-api-key"
        write_private(gemini_settings_path, gemini_settings)

    # Codex: keep base_url in sync with client.json without touching user sections.
    codex_updated = update_codex_base_url(USER_DIR / ".codex-hub/config.toml", base + "/v1")

    grok_cache = USER_DIR / ".grok-hub/models_cache.json"
    grok_cache_cleared = False
    if grok_cache.exists():
        grok_cache.unlink()
        grok_cache_cleared = True

    # Sync default MCP servers non-destructively across all client CLIs (including Antigravity).
    mcp_servers = load_mcp_servers()
    mcp_counts = sync_mcp_servers(mcp_servers)

    total_opencode_models = sum(len(p["models"]) for p in generated.values())
    print(f"Synced OpenCode ({len(generated)} provider groups, {total_opencode_models} models): {opencode_path}")
    if kimi_updated:
        print(f"Synced Kimi ({len(kimi_models)} models): {USER_DIR / '.kimi-hub/config.toml'}")
    if codex_updated:
        print(f"Updated Codex base_url: {USER_DIR / '.codex-hub/config.toml'}")
    if grok_cache_cleared:
        print(f"Cleared Grok model cache: {grok_cache}")
    if mcp_servers:
        added_summary = ", ".join(f"{name}=+{count}" for name, count in sorted(mcp_counts.items()) if count)
        if added_summary:
            print(f"Synced default MCP servers ({len(mcp_servers)} configured): {added_summary}")
        else:
            print(f"Default MCP servers already synced ({len(mcp_servers)} configured across all clients)")


def set_agy_mode(mode):
    path = agy_settings_path()
    settings = load_json_object(path)
    if mode == "status":
        current = "hub (modelProvider=gemini)" if settings.get("modelProvider") == "gemini" else "account (Google sign-in)"
        print(f"Antigravity CLI mode: {current}")
        print(f"Settings: {path}")
        return
    if mode == "account":
        if "modelProvider" in settings:
            settings.pop("modelProvider", None)
            write_private(path, settings)
        print(f"Antigravity CLI set to Google account sign-in: {path}")


def validate_client_name(name):
    if not CLIENT_NAME_RE.match(name):
        raise SystemExit("Client name must be 1-64 characters of letters, digits, '.', '_', or '-'.")
    return name


def update_hub_api_keys(credentials, transform):
    current, headers = request_with_headers("/v8/management/config/access/api-keys", credentials["management_key"])
    existing = list(current) if isinstance(current, list) else []
    updated = transform(existing)
    if updated == existing:
        return updated
    etag = headers.get("ETag")
    extra = {"If-Match": etag} if etag else None
    request_with_headers(
        "/v8/management/config/access/api-keys",
        credentials["management_key"],
        payload=updated,
        method="PUT",
        extra_headers=extra,
    )
    return updated


def ensure_named_client_key(credentials, name):
    validate_client_name(name)
    client_keys = dict(credentials.get("client_keys") or {})
    key = client_keys.get(name) or secrets.token_urlsafe(48)

    def add_key(existing):
        result = []
        for item in [credentials["api_key"], *existing, key]:
            if item and item not in result:
                result.append(item)
        return result

    update_hub_api_keys(credentials, add_key)
    client_keys[name] = key
    credentials["client_keys"] = client_keys
    write_private(CONFIG / "secrets.json", credentials)
    return key


def revoke_named_client_key(credentials, name):
    validate_client_name(name)
    client_keys = dict(credentials.get("client_keys") or {})
    if name not in client_keys:
        raise SystemExit(f"Unknown client name: {name}")
    target_key = client_keys[name]
    if target_key == credentials.get("api_key"):
        raise SystemExit("Refusing to revoke the primary hub API key.")

    def remove_key(existing):
        result = [item for item in existing if item != target_key]
        if not result and credentials.get("api_key"):
            result.append(credentials["api_key"])
        return result

    update_hub_api_keys(credentials, remove_key)
    client_keys.pop(name, None)
    credentials["client_keys"] = client_keys
    write_private(CONFIG / "secrets.json", credentials)
    print(f"Revoked client key for {name}.")


def list_named_clients(credentials):
    client_keys = credentials.get("client_keys") or {}
    if not client_keys:
        print("Named clients: none (use `hubctl export-client <dir> --name <machine>` to issue per-machine keys)")
        return
    active = set(request("/v8/management/config/access/api-keys", credentials["management_key"]) or [])
    for name in sorted(client_keys):
        state = "active" if client_keys[name] in active else "inactive"
        print(f"Client: {name} ({state})")


def list_default_mcp():
    servers = load_mcp_servers()
    if not servers:
        print("Default MCP servers: none")
        return
    for name in sorted(servers):
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        if spec.get("url"):
            print(f"{name}: http {spec['url']}")
        elif spec.get("command"):
            cmd = " ".join([spec["command"], *spec.get("args", [])])
            print(f"{name}: stdio {cmd}")


def main():
    invoked = Path(sys.argv[0]).name
    if invoked in WRAPPER_NAMES:
        launch_client(invoked.removesuffix("-hub"), sys.argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for command in ("status", "serve", "restart", "start", "stop", "copy-api-key", "copy-management-key", "enable-websockets", "sync-clients", "clients", "mcp"):
        sub.add_parser(command)

    agy_cmd = sub.add_parser("agy-mode", help="inspect or restore Antigravity CLI native Google sign-in")
    agy_cmd.add_argument("mode", nargs="?", choices=("status", "account"), default="status")

    models_cmd = sub.add_parser("models")
    models_cmd.add_argument("--provider", help="filter models by owner or ID prefix (e.g. claude, codex, gemini, grok, kimi, meta)")
    models_cmd.add_argument("--summary", action="store_true", help="show model counts grouped by provider owner")

    login = sub.add_parser("login")
    login.add_argument("provider", choices=tuple(LOGIN_PROVIDERS))
    login.add_argument("--browser", action="store_true", help="use browser OAuth instead of device flow (Codex)")
    login.add_argument("--no-browser", action="store_true", help="print the OAuth URL instead of opening a browser")
    login.add_argument("--oauth-callback-port", type=int, default=0, help="override local OAuth callback port")
    login.add_argument("--login-proxy", default="", help="proxy URL used for OAuth login and saved to the credential")

    vertex = sub.add_parser("import-vertex")
    vertex.add_argument("key_file", type=Path, help="Google Cloud service account JSON path")
    vertex.add_argument("--prefix", default="", help="optional model prefix for the imported Vertex credential")

    export = sub.add_parser("export-client")
    export.add_argument("directory", type=Path)
    export.add_argument("--name", help="issue or reuse a dedicated access key for this machine")

    revoke = sub.add_parser("revoke-client")
    revoke.add_argument("name", help="named client to revoke from access.api-keys")

    reset_cd = sub.add_parser("reset-cooldown", help="clear active Codex quota cooldowns via management API")
    reset_cd.add_argument("target", nargs="?", help="optional Codex account name, id, email, label, or auth_index")
    reset_cd.add_argument("--dry-run", action="store_true", help="show matching cooled Codex accounts without resetting")

    run_cmd = sub.add_parser("run", help="run any command with hub environment variables for all providers")
    run_cmd.add_argument("command", nargs=argparse.REMAINDER, help="command and arguments to run")

    args = parser.parse_args()

    if args.action == "mcp":
        list_default_mcp()
        return

    if args.action == "agy-mode":
        set_agy_mode(args.mode)
        return

    if args.action == "models":
        client = load("client.json")
        models = request("/v1/models", client["api_key"], client["base_url"]).get("data", [])
        if args.provider:
            needle = args.provider.strip().lower()
            aliases = {
                "claude": ("anthropic", "claude-"),
                "codex": ("openai", "gpt-", "codex-"),
                "openai": ("openai", "gpt-", "codex-"),
                "gemini": ("google", "vertex", "gemini-"),
                "xai": ("xai", "grok-"),
                "grok": ("xai", "grok-"),
                "kimi": ("moonshot", "kimi", "kimi-ai", "kimi-"),
                "kimi-ai": ("moonshot", "kimi", "kimi-ai", "kimi-"),
                "meta": ("meta", "muse-"),
                "muse": ("meta", "muse-"),
            }
            terms = aliases.get(needle, (needle,))
            models = [
                item for item in models
                if (item.get("owned_by") or "").strip().lower() in terms
                or any((item.get("id") or "").lower().startswith(term) for term in terms)
            ]
        if args.summary:
            counts = Counter((item.get("owned_by") or "unknown").strip().lower() for item in models)
            for owner, count in sorted(counts.items()):
                print(f"{owner}: {count}")
            return
        for model in sorted(models, key=lambda item: item.get("id", "")):
            print(model["id"])
        return

    if args.action == "sync-clients":
        sync_clients(load("client.json"))
        return

    if args.action == "run":
        command = list(args.command)
        if command and command[0] == "--":
            command = command[1:]
        if not command:
            parser.error("hubctl run requires a command")
        client = load("client.json")
        executable = shutil.which(command[0]) or (command[0] if os.path.sep in command[0] and os.access(command[0], os.X_OK) else None)
        if not executable:
            raise SystemExit(f"Command not found: {command[0]}")
        environment = build_generic_env(client)
        os.execve(executable, [executable, *command[1:]], environment)

    credentials = load("secrets.json") if (CONFIG / "secrets.json").exists() else {}

    if args.action == "status":
        client = load("client.json")
        models = request("/v1/models", client["api_key"], client["base_url"]).get("data", [])
        print("Endpoint:", client["base_url"])
        if client.get("client_name"):
            print("Client:", client["client_name"])
        print("Models:", len(models))
        owner_counts = Counter((item.get("owned_by") or "unknown").strip().lower() for item in models)
        if owner_counts:
            summary = ", ".join(f"{owner}={count}" for owner, count in sorted(owner_counts.items()))
            print("Model providers:", summary)
        if credentials:
            accounts = request("/v8/management/credentials", credentials["management_key"])
            files = accounts.get("files") or [] if isinstance(accounts, dict) else []
            counts = Counter((item.get("provider") or item.get("type") or "unknown", "disabled" if item.get("disabled") else "enabled") for item in files)
            for (provider, state), count in sorted(counts.items()):
                print(f"Accounts: {provider} {state}={count}")
            if not counts:
                print("Accounts: none; run hubctl login <provider>")
            for line in format_account_cooldowns(files):
                print(line)
            named = credentials.get("client_keys") or {}
            if named:
                print("Named clients:", ", ".join(sorted(named)))
            if credentials.get("remote_url"):
                print("Private remote endpoint:", credentials["remote_url"])
        return

    if not credentials:
        parser.error("this command runs on the Mini hub")

    if args.action == "login":
        # Fresh OAuth grants avoid sharing refresh tokens with the normal CLIs.
        if args.browser and args.provider != "codex":
            parser.error("--browser is only supported for codex")
        flag = "--codex-login" if (args.provider == "codex" and args.browser) else LOGIN_PROVIDERS[args.provider]
        os.chdir(STATE)
        binary = str(STATE / "bin/cli-proxy-api")
        command = [binary, "--config", str(CONFIG / "config.yaml"), flag]
        if args.no_browser:
            command.append("--no-browser")
        if args.oauth_callback_port > 0:
            command.extend(["--oauth-callback-port", str(args.oauth_callback_port)])
        if args.login_proxy:
            command.extend(["--login-proxy", args.login_proxy])
        subprocess.run(command, check=True)
        if args.provider == "codex":
            enable_websockets(credentials)
    elif args.action == "import-vertex":
        key_file = args.key_file.expanduser().resolve()
        if not key_file.is_file():
            raise SystemExit(f"Service account file not found: {key_file}")
        os.chdir(STATE)
        binary = str(STATE / "bin/cli-proxy-api")
        command = [binary, "--config", str(CONFIG / "config.yaml"), "--vertex-import", str(key_file)]
        if args.prefix:
            command.extend(["--vertex-import-prefix", args.prefix])
        subprocess.run(command, check=True)
    elif args.action == "enable-websockets":
        enable_websockets(credentials)
    elif args.action == "reset-cooldown":
        reset_codex_cooldowns(credentials, target=args.target, dry_run=args.dry_run)
    elif args.action == "clients":
        list_named_clients(credentials)
    elif args.action == "revoke-client":
        revoke_named_client_key(credentials, args.name)
    elif args.action.startswith("copy-"):
        key = "api_key" if args.action == "copy-api-key" else "management_key"
        if not shutil.which("pbcopy"):
            raise SystemExit("Clipboard commands require macOS.")
        subprocess.run(["pbcopy"], input=credentials[key].encode(), check=True)
        print("Copied to clipboard.")
    elif args.action in ("start", "stop", "restart"):
        with handoff_lock(STATE):
            domain, plist_path = service_target()
            if args.action == "restart":
                subprocess.run(launchctl_command(["kickstart", "-k", domain + "/" + LABEL], domain), check=True)
            elif args.action == "stop":
                subprocess.run(launchctl_command(["bootout", domain + "/" + LABEL], domain), check=True)
            else:
                staged_daemon = staged_system_daemon_plist()
                prepared_daemon = matching_system_daemon_plist()
                backup_plist = STATE / BACKUP_USER_PLIST_NAME
                if domain != "system" and (staged_daemon is not None or prepared_daemon is not None):
                    existed_before = prepared_daemon is not None
                    target_daemon = prepared_daemon if prepared_daemon is not None else (SYSTEM_LAUNCH_DIR / (LABEL + ".plist"))
                    previous_system_bytes = target_daemon.read_bytes() if existed_before else None
                    stopped_system = False
                    disable_user_agent(LABEL, domain=domain)
                    disabled_user = True
                    stopped_user = False
                    gui_target = domain + "/" + LABEL
                    gui_state = "absent"
                    try:
                        stopped_user = stop_user_agent(LABEL, domain=domain)
                        if stopped_user:
                            gui_state = "unknown"
                            if is_service_loaded(gui_target, domain):
                                gui_state = "active"
                                raise RuntimeError(f"GUI service {gui_target} remained active before park")
                            gui_state = "absent"
                        park_user_plist(plist_path, backup_plist)
                        gui_state = "unknown"
                        if is_service_loaded(gui_target, domain):
                            gui_state = "active"
                            raise RuntimeError(f"GUI service {gui_target} became active before system write")
                        gui_state = "absent"
                        if staged_daemon is not None:
                            if existed_before and load_plist_dict(target_daemon) != load_plist_dict(staged_daemon) and is_service_loaded("system/" + LABEL, "system"):
                                subprocess.run(launchctl_command(["bootout", "system/" + LABEL], "system"), check=True)
                                stopped_system = True
                                if is_service_loaded("system/" + LABEL, "system"):
                                    stopped_system = False
                                    raise RuntimeError(f"System service system/{LABEL} remained active before staged update")
                            prepared_daemon = install_staged_system_plist(staged_daemon)
                    except (OSError, RuntimeError, subprocess.CalledProcessError) as write_error:
                        rollback_system_handoff(
                            write_error,
                            target_daemon,
                            plist_path,
                            backup_plist,
                            existed_before=existed_before,
                            stopped_user=stopped_user and gui_state == "absent",
                            remove_plist=False,
                            domain=domain,
                            disabled_user=disabled_user,
                            stopped_system=stopped_system,
                            previous_system_bytes=previous_system_bytes,
                        )
                        raise
                    prepared_daemon = target_daemon
                    try:
                        subprocess.run(launchctl_command(["enable", "system/" + LABEL], "system"), check=True)
                        if is_service_loaded("system/" + LABEL, "system"):
                            subprocess.run(launchctl_command(["kickstart", "-k", "system/" + LABEL], "system"), check=True)
                        else:
                            subprocess.run(launchctl_command(["bootstrap", "system", str(prepared_daemon)], "system"), check=True)
                    except (OSError, subprocess.CalledProcessError) as start_error:
                        rollback_system_handoff(
                            start_error,
                            prepared_daemon,
                            plist_path,
                            backup_plist,
                            existed_before=existed_before,
                            stopped_user=stopped_user,
                            remove_plist=True,
                            domain=domain,
                            disabled_user=disabled_user,
                            stopped_system=stopped_system,
                            previous_system_bytes=previous_system_bytes,
                        )
                        raise
                    if path_exists_strict(backup_plist):
                        backup_plist.unlink()
                    if staged_daemon is not None and path_exists_strict(staged_daemon):
                        staged_daemon.unlink()
                    cleanup_legacy_tailscale_agent(user_launch_dir=plist_path.parent, domain=domain)
                elif domain == "system":
                    gui_domain = "gui/" + str(os.getuid())
                    gui_target = gui_domain + "/" + LABEL
                    disable_user_agent(LABEL, domain=gui_domain)
                    if stop_user_agent(LABEL, domain=gui_domain) and is_service_loaded(gui_target, gui_domain):
                        raise RuntimeError(f"GUI service {gui_target} remained active before system start")
                    previous_system_bytes = plist_path.read_bytes()
                    stopped_system = False
                    system_loaded = is_service_loaded("system/" + LABEL, "system")
                    try:
                        if staged_daemon is not None and load_plist_dict(plist_path) != load_plist_dict(staged_daemon):
                            if system_loaded:
                                subprocess.run(launchctl_command(["bootout", "system/" + LABEL], "system"), check=True)
                                stopped_system = True
                                if is_service_loaded("system/" + LABEL, "system"):
                                    stopped_system = False
                                    raise RuntimeError(f"System service system/{LABEL} remained active before staged update")
                                system_loaded = False
                            install_staged_system_plist(staged_daemon)
                        if not system_loaded:
                            subprocess.run(launchctl_command(["enable", "system/" + LABEL], "system"), check=True)
                            subprocess.run(launchctl_command(["bootstrap", "system", str(plist_path)], "system"), check=True)
                    except (OSError, RuntimeError, subprocess.CalledProcessError) as update_error:
                        if stopped_system:
                            restore_previous_system_daemon(update_error, plist_path, previous_system_bytes)
                        raise
                    if path_exists_strict(backup_plist):
                        backup_plist.unlink()
                    if staged_daemon is not None and path_exists_strict(staged_daemon):
                        staged_daemon.unlink()
                    cleanup_legacy_tailscale_agent()
                else:
                    enable_user_agent(LABEL, domain=domain)
                    subprocess.run(launchctl_command(["bootstrap", domain, str(plist_path)], domain), check=True)
    elif args.action == "serve":
        state = json.loads(subprocess.check_output(tailscale_command(["status", "--json"])))
        if state.get("BackendState") != "Running":
            raise SystemExit("Sign in to Tailscale on the Mini first.")
        subprocess.run(tailscale_command(["serve", "--bg", "--https=8317", LOCAL_URL]), check=True)
        hostname = state["Self"]["DNSName"].rstrip(".")
        credentials["remote_url"] = "https://" + hostname + ":8317"
        write_private(CONFIG / "secrets.json", credentials)
        print("Private remote endpoint:", credentials["remote_url"])
    elif args.action == "export-client":
        if not credentials.get("remote_url"):
            raise SystemExit("Run hubctl serve first.")
        destination = args.directory.expanduser().resolve()
        if destination.exists():
            raise SystemExit(f"Destination already exists: {destination}")
        if args.name:
            api_key = ensure_named_client_key(credentials, args.name)
            payload = {"base_url": credentials["remote_url"], "api_key": api_key, "client_name": args.name}
        else:
            payload = {"base_url": credentials["remote_url"], "api_key": credentials["api_key"]}
        destination.mkdir(mode=0o700, parents=True, exist_ok=False)
        for name in ("install.py", "hubctl.py"):
            shutil.copy2(STATE / name, destination / name)
            (destination / name).chmod(0o700)
        for mcp_source in (CONFIG / "mcp-servers.json", STATE / "mcp-servers.json"):
            if mcp_source.exists():
                shutil.copy2(mcp_source, destination / "mcp-servers.json")
                (destination / "mcp-servers.json").chmod(0o600)
                break
        write_private(destination / "client.json", payload)
        print("Private client bundle:", destination)
        if args.name:
            print("Dedicated client key registered for:", args.name)
        print("On your other machine: python3 install.py --client && hubctl sync-clients")
        print("Contains the access key; keep this bundle private.")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (
        OSError,
        ValueError,
        RuntimeError,
        plistlib.InvalidFileException,
        xml.parsers.expat.ExpatError,
        urllib.error.URLError,
        subprocess.CalledProcessError,
    ) as error:
        # HTTPError.__str__ contains only the status, never request headers.
        print("hubctl:", error, file=sys.stderr)
        raise SystemExit(1)
