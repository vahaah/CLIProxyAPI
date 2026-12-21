#!/usr/bin/env python3
"""Install the native Mini hub, helper updates, or an exported client without sudo."""

import argparse
import contextlib
from datetime import datetime, timezone
import errno
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import plistlib
import pwd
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
import urllib.request


HERE = Path(__file__).resolve().parent
USER_DIR = Path.home()
CONFIG = USER_DIR / ".config/cliproxyapi-mini"
STATE = USER_DIR / ".local/share/cliproxyapi-mini"
COMMANDS = USER_DIR / ".local/bin"
SYSTEM_LAUNCH_DIR = Path("/Library/LaunchDaemons")
LABEL = "com.vahaah.cliproxyapi-mini"
STAGED_SYSTEM_PLIST_NAME = LABEL + ".system-daemon.plist"
BACKUP_USER_PLIST_NAME = LABEL + ".user-agent.backup.plist"
HANDOFF_LOCK_NAME = ".handoff.lock"
TAILSCALED_DAEMON_LABELS = ("sh.brew.tailscale", "homebrew.mxcl.tailscale", "com.tailscale.tailscaled")
LAUNCHCTL_ABSENT_CODES = (113, 3)
LAUNCHCTL_NO_GUI_DOMAIN_CODE = 112
PANEL_URL = "https://github.com/router-for-me/Cli-Proxy-API-Management-Center/releases/download/v1.29.6/management.html"
PANEL_SHA256 = "d3fdd62f5d33c3fd78fd0d40d14661671789381e67be424bb6280f6b1cc9521f"
CLIENT_COMMANDS = (
    "hubctl",
    "claude-hub",
    "codex-hub",
    "grok-hub",
    "gemini-hub",
    "kimi-hub",
    "opencode-hub",
    "muse-hub",
)
OBSOLETE_CLIENT_COMMANDS = (
    "agy-hub",
)
DEFAULT_KIMI_MODELS = (
    "kimi-k3.1-pro",
    "kimi-k3.1-pro-highspeed",
    "kimi-k3",
    "kimi-k2.8-code",
    "kimi-k2.5",
)
TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
TOML_MCP_SECTION_RE = re.compile(r'^\[mcp_servers\.(?:"([^"]+)"|([A-Za-z0-9_-]+))\]$')


def private_write_bytes(path, content, mode=0o600):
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


def private_write(path, content, mode=0o600):
    private_write_bytes(path, content.encode(), mode=mode)


def json_write(path, value):
    private_write(path, json.dumps(value, indent=2) + "\n")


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
    for candidate in (CONFIG / "mcp-servers.json", STATE / "mcp-servers.json", HERE / "mcp-servers.json"):
        if candidate.exists():
            data = load_json_object(candidate)
            servers = data.get("mcpServers", data)
            if isinstance(servers, dict):
                return servers
    return {}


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


def render_toml_mcp_blocks(servers, include_enabled=False):
    blocks = []
    for name in sorted(servers):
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
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_opencode_mcp(servers):
    result = {}
    for name in sorted(servers):
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        if spec.get("url"):
            result[name] = {"type": "remote", "url": spec["url"], "enabled": True}
        elif spec.get("command"):
            result[name] = {"type": "local", "command": [spec["command"], *spec.get("args", [])], "enabled": True}
    return result


def render_gemini_mcp(servers):
    result = {}
    for name in sorted(servers):
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        if spec.get("url"):
            result[name] = {"httpUrl": spec["url"]}
        elif spec.get("command"):
            entry = {"command": spec["command"]}
            if spec.get("args"):
                entry["args"] = list(spec["args"])
            result[name] = entry
    return result


def render_kimi_mcp(servers):
    result = {}
    for name in sorted(servers):
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        if spec.get("url"):
            result[name] = {"url": spec["url"]}
        elif spec.get("command"):
            entry = {"command": spec["command"]}
            if spec.get("args"):
                entry["args"] = list(spec["args"])
            result[name] = entry
    return result


def render_claude_mcp(servers, claude_settings=None):
    enabled_plugins = set()
    if isinstance(claude_settings, dict):
        for plugin_id, enabled in (claude_settings.get("enabledPlugins") or {}).items():
            if enabled:
                enabled_plugins.add(plugin_id.split("@", 1)[0])
    result = {}
    for name in sorted(servers):
        if name in enabled_plugins:
            continue
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        if spec.get("url"):
            result[name] = {"type": "http", "url": spec["url"]}
        elif spec.get("command"):
            entry = {"type": "stdio", "command": spec["command"], "args": list(spec.get("args", []))}
            result[name] = entry
    return result


def render_muse_mcp(servers):
    result = {}
    for name in sorted(servers):
        spec = servers[name]
        if not isinstance(spec, dict):
            continue
        if spec.get("url"):
            result[name] = {"type": "streamable-http", "url": spec["url"]}
        elif spec.get("command"):
            result[name] = {"type": "stdio", "command": spec["command"], "args": list(spec.get("args", []))}
    return result


def render_kimi_config(base_url, models=DEFAULT_KIMI_MODELS):
    model_list = list(models) if models else list(DEFAULT_KIMI_MODELS)
    lines = [
        "# Isolated CLIProxyAPI client; credentials come from kimi-hub.",
        "default_model = " + json.dumps(model_list[0]),
        "",
        "[providers.cliproxy]",
        'type = "openai"',
        "base_url = " + json.dumps(base_url.rstrip("/") + "/v1"),
        'api_key_env = "KIMI_API_KEY"',
    ]
    for model_id in model_list:
        lines.extend([
            "",
            f"[models.{json.dumps(model_id)}]",
            'provider = "cliproxy"',
            "model = " + json.dumps(model_id),
            "max_context_size = 262144",
        ])
    lines.append("")
    return "\n".join(lines)


def default_opencode_config(base_url, mcp_servers=None):
    base = base_url.rstrip("/")
    config = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "cliproxy-claude": {
                "npm": "@ai-sdk/anthropic",
                "name": "Mini hub (Claude)",
                "options": {
                    "baseURL": base + "/v1",
                    "apiKey": "{env:CLIPROXY_API_KEY}",
                },
                "models": {
                    "claude-opus-5-5": {"name": "Claude Opus 5.5"},
                    "claude-sonnet-5-5": {"name": "Claude Sonnet 5.5"},
                    "claude-haiku-5-5": {"name": "Claude Haiku 5.5"},
                },
            },
            "cliproxy-codex": {
                "npm": "@ai-sdk/openai",
                "name": "Mini hub (Codex)",
                "options": {
                    "baseURL": base + "/v1",
                    "apiKey": "{env:CLIPROXY_API_KEY}",
                },
                "models": {
                    "gpt-6-astra": {"name": "GPT-6 Astra"},
                    "gpt-6.1-sol": {"name": "GPT-6.1 Sol"},
                    "gpt-6-luna": {"name": "GPT-6 Luna"},
                },
            },
            "cliproxy-xai": {
                "npm": "@ai-sdk/openai",
                "name": "Mini hub (xAI / Grok)",
                "options": {
                    "baseURL": base + "/v1",
                    "apiKey": "{env:CLIPROXY_API_KEY}",
                },
                "models": {
                    "grok-4.7": {"name": "Grok 4.7"},
                    "grok-4.7-build-fast": {"name": "Grok 4.7 Build Fast"},
                },
            },
            "cliproxy-kimi": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Mini hub (Kimi)",
                "options": {
                    "baseURL": base + "/v1",
                    "apiKey": "{env:CLIPROXY_API_KEY}",
                },
                "models": {
                    "kimi-k3.1-pro": {"name": "Kimi K3.1 Pro"},
                    "kimi-k3": {"name": "Kimi K3"},
                },
            },
            "cliproxy-meta": {
                "npm": "@ai-sdk/openai",
                "name": "Mini hub (Meta / Muse)",
                "options": {
                    "baseURL": base + "/v1",
                    "apiKey": "{env:CLIPROXY_API_KEY}",
                },
                "models": {
                    "muse-wonder-full-1.0": {"name": "Muse Wonder Full 1.0"},
                    "muse-spark-1.3": {"name": "Muse Spark 1.3"},
                },
            },
        },
    }
    if mcp_servers:
        config["mcp"] = render_opencode_mcp(mcp_servers)
    return config


def install_clients(client):
    json_write(CONFIG / "client.json", client)
    base_url = client["base_url"].rstrip("/")
    mcp_servers = load_mcp_servers()
    # Isolate preferences and history; authentication is injected by the wrapper.
    claude_dir = USER_DIR / ".claude-hub"
    claude_dir.mkdir(mode=0o700, exist_ok=True)
    claude_settings_path = claude_dir / "settings.json"
    if not claude_settings_path.exists():
        claude_settings = load_json_object(USER_DIR / ".claude/settings.json")
        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
            claude_settings.get("env", {}).pop(key, None)
        json_write(claude_settings_path, claude_settings)
    else:
        claude_settings = load_json_object(claude_settings_path)
    claude_mcp_path = claude_dir / ".claude.json"
    if mcp_servers and not claude_mcp_path.exists():
        claude_mcp = render_claude_mcp(mcp_servers, claude_settings)
        if claude_mcp:
            json_write(claude_mcp_path, {"mcpServers": claude_mcp})
    codex_dir = USER_DIR / ".codex-hub"
    codex_dir.mkdir(mode=0o700, exist_ok=True)
    codex_settings = codex_dir / "config.toml"
    if not codex_settings.exists():
        codex_text = "\n".join([
            "# Isolated CLIProxyAPI client; credentials come from codex-hub.",
            'model_provider = "cliproxy"',
            "",
            "[model_providers.cliproxy]",
            'name = "Mini hub"',
            "base_url = " + json.dumps(base_url + "/v1"),
            'env_key = "CLIPROXY_API_KEY"',
            'wire_api = "responses"',
            "requires_openai_auth = false",
            "supports_websockets = true",
            # The hub already owns credential retries. Avoid multiplying them.
            "request_max_retries = 1",
            "stream_max_retries = 1",
            "",
        ])
        codex_mcp_servers = resolve_codex_mcp_servers(mcp_servers, USER_DIR / ".codex/config.toml")
        mcp_toml = render_toml_mcp_blocks(codex_mcp_servers, include_enabled=False)
        if mcp_toml:
            codex_text += "\n" + mcp_toml + "\n"
        private_write(codex_settings, codex_text)
    grok_dir = USER_DIR / ".grok-hub"
    grok_dir.mkdir(mode=0o700, exist_ok=True)
    grok_settings = grok_dir / "config.toml"
    if mcp_servers and not grok_settings.exists():
        grok_mcp = render_toml_mcp_blocks(mcp_servers, include_enabled=True)
        if grok_mcp:
            private_write(grok_settings, "# Isolated CLIProxyAPI client; credentials come from grok-hub.\n\n" + grok_mcp + "\n")
    gemini_dir = USER_DIR / ".gemini-hub/.gemini"
    gemini_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    (USER_DIR / ".gemini-hub").chmod(0o700)
    gemini_settings = gemini_dir / "settings.json"
    if not gemini_settings.exists():
        gemini_data = {"security": {"auth": {"selectedType": "gemini-api-key"}}}
        if mcp_servers:
            gemini_data["mcpServers"] = render_gemini_mcp(mcp_servers)
        json_write(gemini_settings, gemini_data)
    kimi_dir = USER_DIR / ".kimi-hub"
    kimi_dir.mkdir(mode=0o700, exist_ok=True)
    kimi_settings = kimi_dir / "config.toml"
    if not kimi_settings.exists():
        private_write(kimi_settings, render_kimi_config(base_url))
    kimi_mcp = kimi_dir / "mcp.json"
    if mcp_servers and not kimi_mcp.exists():
        json_write(kimi_mcp, {"mcpServers": render_kimi_mcp(mcp_servers)})
    opencode_dir = USER_DIR / ".opencode-hub"
    opencode_dir.mkdir(mode=0o700, exist_ok=True)
    opencode_settings = opencode_dir / "opencode.json"
    if not opencode_settings.exists():
        json_write(opencode_settings, default_opencode_config(base_url, mcp_servers))
    muse_settings = USER_DIR / ".config/muse/settings.json"
    if mcp_servers and not muse_settings.exists():
        json_write(muse_settings, {"schema_version": 1, "mcpServers": render_muse_mcp(mcp_servers)})
    target = STATE / "hubctl.py"
    for name in CLIENT_COMMANDS:
        destination = COMMANDS / name
        if destination.is_symlink() and destination.resolve() == target.resolve():
            continue
        if destination.exists() or destination.is_symlink():
            raise SystemExit(f"Refusing to replace existing command: {destination}")
        destination.symlink_to(target)
    for name in OBSOLETE_CLIENT_COMMANDS:
        destination = COMMANDS / name
        if destination.is_symlink() and destination.resolve() == target.resolve():
            destination.unlink()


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


def load_validated_daemon_plist(plist_path, state_dir, label=LABEL):
    data = load_plist_dict(plist_path)
    if data is None:
        return None
    if data.get("Label") != label:
        raise ValueError(f"Conflicting plist label in {plist_path}: expected {label!r}, got {data.get('Label')!r}")
    if data.get("WorkingDirectory") != str(state_dir):
        raise ValueError(
            f"Conflicting or missing WorkingDirectory in {plist_path}: expected {str(state_dir)!r}, got {data.get('WorkingDirectory')!r}"
        )
    return data


def is_system_daemon_for_state(plist_path, state_dir):
    return load_validated_daemon_plist(plist_path, state_dir) is not None


def has_tailscale_system_daemon(system_launch_dir=None):
    launch_dir = SYSTEM_LAUNCH_DIR if system_launch_dir is None else Path(system_launch_dir)
    return any(path_exists_strict(launch_dir / (name + ".plist")) for name in TAILSCALED_DAEMON_LABELS)


def build_service_plist(binary, config_path, logs, state_dir=None, system_daemon=False, user_name=None, group_name=None, home_dir=None):
    working_dir = STATE if state_dir is None else Path(state_dir)
    env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
    service = {
        "Label": LABEL,
        "ProgramArguments": ["/usr/bin/caffeinate", "-is", str(binary), "--config", str(config_path)],
        "WorkingDirectory": str(working_dir),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "Umask": 0o077,
        "ProcessType": "Background",
        "EnvironmentVariables": env,
        "StandardOutPath": str(logs / "launchd.log"),
        "StandardErrorPath": str(logs / "launchd.log"),
    }
    if system_daemon:
        entry = pwd.getpwuid(os.getuid())
        resolved_user = user_name or entry.pw_name
        resolved_group = group_name or grp.getgrgid(entry.pw_gid).gr_name
        resolved_home = str(USER_DIR if home_dir is None else Path(home_dir))
        service["UserName"] = resolved_user
        service["GroupName"] = resolved_group
        env["HOME"] = resolved_home
        env["USER"] = resolved_user
    return service


def launchctl_prefix(domain):
    return ["sudo", "launchctl"] if (domain == "system" and os.geteuid() != 0) else ["launchctl"]


def write_system_plist_bytes(plist_path, payload):
    plist_path = Path(plist_path)
    if os.geteuid() == 0:
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        private_write_bytes(plist_path, payload, mode=0o644)
        os.chown(plist_path, 0, 0)
        return
    fd, temporary = tempfile.mkstemp(prefix=".mini-hub-daemon-", suffix=".plist")
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        subprocess.run(["sudo", "install", "-o", "root", "-g", "wheel", "-m", "0644", temporary, str(plist_path)], check=True)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_system_plist(plist_path, content):
    plist_path = Path(plist_path)
    payload = content.encode() if isinstance(content, str) else content
    existing = load_plist_dict(plist_path)
    if existing is not None and existing == plistlib.loads(payload):
        return False
    write_system_plist_bytes(plist_path, payload)
    return True


def is_service_loaded(target, prefix=("launchctl",)):
    command = [*prefix, "print", target]
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode == 0:
        return True
    if result.returncode in LAUNCHCTL_ABSENT_CODES:
        return False
    if result.returncode == LAUNCHCTL_NO_GUI_DOMAIN_CODE and target.startswith("gui/"):
        return False
    raise subprocess.CalledProcessError(result.returncode, command)


def user_service_target(label, uid=None):
    resolved_uid = os.getuid() if uid is None else uid
    return "user/" + str(resolved_uid) + "/" + label


def disable_user_agent(label, uid=None):
    subprocess.run(["launchctl", "disable", user_service_target(label, uid=uid)], check=True)


def enable_user_agent(label, uid=None):
    subprocess.run(["launchctl", "enable", user_service_target(label, uid=uid)], check=True)


def stop_user_agent(label):
    target = "gui/" + str(os.getuid()) + "/" + label
    if is_service_loaded(target):
        subprocess.run(["launchctl", "bootout", target], check=True)
        return True
    return False


def reload_user_agent(user_plist, domain=None):
    resolved_domain = ("gui/" + str(os.getuid())) if domain is None else domain
    subprocess.run(["launchctl", "bootstrap", resolved_domain, str(user_plist)], check=True)


def remove_user_agent(launch_dir, label):
    stop_user_agent(label)
    plist_path = Path(launch_dir) / (label + ".plist")
    if path_exists_strict(plist_path):
        plist_path.unlink()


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


def restore_previous_system_daemon(cause, plist_path, previous_bytes, *, prefix=None):
    resolved_prefix = launchctl_prefix("system") if prefix is None else prefix
    try:
        system_loaded = is_service_loaded("system/" + LABEL, prefix=resolved_prefix)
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
        subprocess.run([*resolved_prefix, "enable", "system/" + LABEL], check=True)
        subprocess.run([*resolved_prefix, "bootstrap", "system", str(plist_path)], check=True)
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
    prefix=None,
    disabled_user=False,
    stopped_system=False,
    previous_system_bytes=None,
):
    if existed_before:
        if stopped_system:
            restore_previous_system_daemon(cause, plist_path, previous_system_bytes, prefix=prefix)
        return False
    resolved_prefix = launchctl_prefix("system") if prefix is None else prefix
    try:
        system_loaded = is_service_loaded("system/" + LABEL, prefix=resolved_prefix)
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
        return False
    try:
        restore_user_plist(user_plist, backup_plist)
    except OSError as restore_error:
        raise RuntimeError(
            f"Incomplete rollback: failed to restore {user_plist} ({restore_error}) after handoff error ({cause})"
        ) from cause
    if disabled_user:
        try:
            enable_user_agent(LABEL)
        except (OSError, subprocess.CalledProcessError) as enable_error:
            raise RuntimeError(
                f"Incomplete rollback: failed to re-enable {user_service_target(LABEL)} ({enable_error}) after handoff error ({cause})"
            ) from cause
    if stopped_user:
        try:
            if not path_exists_strict(user_plist):
                raise FileNotFoundError(str(user_plist))
            reload_user_agent(user_plist)
        except (OSError, subprocess.CalledProcessError) as reload_error:
            raise RuntimeError(
                f"Incomplete rollback: failed to reload {user_plist} ({reload_error}) after handoff error ({cause})"
            ) from cause
    return True


def install_system_daemon(service, user_launch_dir, system_launch_dir=None, start=True, state_dir=None, _locked=False):
    target_dir = SYSTEM_LAUNCH_DIR if system_launch_dir is None else Path(system_launch_dir)
    resolved_state = STATE if state_dir is None else Path(state_dir)
    plist_path = target_dir / (LABEL + ".plist")
    user_plist = Path(user_launch_dir) / (LABEL + ".plist")
    staged_plist = resolved_state / STAGED_SYSTEM_PLIST_NAME
    backup_plist = resolved_state / BACKUP_USER_PLIST_NAME
    plist_text = plistlib.dumps(service).decode()
    lock_ctx = contextlib.nullcontext() if _locked else handoff_lock(resolved_state)
    with lock_ctx:
        existing_system = load_validated_daemon_plist(plist_path, resolved_state)
        existing_staged = load_validated_daemon_plist(staged_plist, resolved_state)
        if not start:
            has_user_plist = path_exists_strict(user_plist)
            if existing_system is not None and not has_user_plist and existing_staged is None and existing_system == service:
                write_system_plist(plist_path, plist_text)
                return plist_path
            private_write(staged_plist, plist_text, mode=0o600)
            return staged_plist
        existed_before = existing_system is not None
        previous_system_bytes = plist_path.read_bytes() if existed_before else None
        plist_changed = existed_before and existing_system != service
        staged_existed_before = existing_staged is not None
        prefix = launchctl_prefix("system")
        stopped_system = False
        path_exists_strict(user_plist)
        if not existed_before or staged_existed_before:
            private_write(staged_plist, plist_text, mode=0o600)
        try:
            disable_user_agent(LABEL)
        except (OSError, subprocess.CalledProcessError):
            if not existed_before and not staged_existed_before and path_exists_strict(staged_plist):
                staged_plist.unlink()
            raise
        disabled_user = True
        stopped_user = False
        gui_target = "gui/" + str(os.getuid()) + "/" + LABEL
        gui_state = "absent"
        try:
            stopped_user = stop_user_agent(LABEL)
            if stopped_user:
                gui_state = "unknown"
                if is_service_loaded(gui_target):
                    gui_state = "active"
                    raise RuntimeError(f"GUI service {gui_target} remained active before park")
                gui_state = "absent"
            park_user_plist(user_plist, backup_plist)
            gui_state = "unknown"
            if is_service_loaded(gui_target):
                gui_state = "active"
                raise RuntimeError(f"GUI service {gui_target} became active before system write")
            gui_state = "absent"
            if plist_changed and is_service_loaded("system/" + LABEL, prefix=prefix):
                subprocess.run([*prefix, "bootout", "system/" + LABEL], check=True)
                stopped_system = True
                if is_service_loaded("system/" + LABEL, prefix=prefix):
                    stopped_system = False
                    raise RuntimeError(f"System service system/{LABEL} remained active before plist update")
            write_system_plist(plist_path, plist_text)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as write_error:
            rolled_back = rollback_system_handoff(
                write_error,
                plist_path,
                user_plist,
                backup_plist,
                existed_before=existed_before,
                stopped_user=stopped_user and gui_state == "absent",
                remove_plist=False,
                prefix=prefix,
                disabled_user=disabled_user,
                stopped_system=stopped_system,
                previous_system_bytes=previous_system_bytes,
            )
            if rolled_back and not staged_existed_before and path_exists_strict(staged_plist):
                staged_plist.unlink()
            raise
        try:
            subprocess.run([*prefix, "enable", "system/" + LABEL], check=True)
            if is_service_loaded("system/" + LABEL, prefix=prefix):
                subprocess.run([*prefix, "kickstart", "-k", "system/" + LABEL], check=True)
            else:
                subprocess.run([*prefix, "bootstrap", "system", str(plist_path)], check=True)
        except (OSError, subprocess.CalledProcessError) as start_error:
            rolled_back = rollback_system_handoff(
                start_error,
                plist_path,
                user_plist,
                backup_plist,
                existed_before=existed_before,
                stopped_user=stopped_user,
                remove_plist=True,
                prefix=prefix,
                disabled_user=disabled_user,
                stopped_system=stopped_system,
                previous_system_bytes=previous_system_bytes,
            )
            if rolled_back and not staged_existed_before and path_exists_strict(staged_plist):
                staged_plist.unlink()
            raise
        if path_exists_strict(backup_plist):
            backup_plist.unlink()
        if path_exists_strict(staged_plist):
            staged_plist.unlink()
        return plist_path


def install_tailscale_login(launch_dir, logs, start=True, system_launch_dir=None):
    label = LABEL + ".tailscale"
    if has_tailscale_system_daemon(system_launch_dir):
        if start:
            remove_user_agent(launch_dir, label)
        return False
    tailscale_app = Path("/Applications/Tailscale.app")
    if not tailscale_app.exists():
        return False
    plist_path = launch_dir / (label + ".plist")
    private_write(plist_path, plistlib.dumps({
        "Label": label,
        "ProgramArguments": ["/usr/bin/open", "-g", "-a", str(tailscale_app)],
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / "tailscale-startup.log"),
        "StandardErrorPath": str(logs / "tailscale-startup.log"),
    }).decode())
    if start:
        domain = "gui/" + str(os.getuid())
        if not is_service_loaded(domain + "/" + label):
            subprocess.run(["launchctl", "bootstrap", domain, str(plist_path)], check=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", action="store_true", help="install an exported client bundle")
    parser.add_argument("--helpers", action="store_true", help="update hubctl and client wrappers without rebuilding or restarting the proxy")
    parser.add_argument("--no-start", action="store_true", help="prepare service without loading launchd")
    parser.add_argument("--system-daemon", action="store_true", help="install as a pre-login system LaunchDaemon under /Library/LaunchDaemons")
    args = parser.parse_args()
    if args.client and args.helpers:
        parser.error("--client and --helpers are mutually exclusive")
    if sys.platform != "darwin" and not args.client and not args.helpers:
        parser.error("the server installer requires macOS")
    os.umask(0o077)
    for directory in (CONFIG, STATE, COMMANDS):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in (CONFIG, STATE):
        directory.chmod(0o700)
    with handoff_lock(STATE):
        staged_system_plist = STATE / STAGED_SYSTEM_PLIST_NAME
        if not args.client and not args.helpers:
            existing_system_daemon = is_system_daemon_for_state(SYSTEM_LAUNCH_DIR / (LABEL + ".plist"), STATE)
            existing_staged_daemon = is_system_daemon_for_state(staged_system_plist, STATE)
            use_system_daemon = args.system_daemon or existing_system_daemon or existing_staged_daemon
        runtime = (HERE / "hubctl.py").read_text()
        runtime = "#!" + sys.executable + "\n" + runtime.split("\n", 1)[1]
        private_write(STATE / "hubctl.py", runtime, 0o700)
        private_write(STATE / "install.py", (HERE / "install.py").read_text(), 0o700)
        bundled_mcp = HERE / "mcp-servers.json"
        if bundled_mcp.exists():
            mcp_text = bundled_mcp.read_text()
            private_write(STATE / "mcp-servers.json", mcp_text, 0o600)
            if not (CONFIG / "mcp-servers.json").exists():
                private_write(CONFIG / "mcp-servers.json", mcp_text, 0o600)
        if args.client:
            install_clients(json.loads((HERE / "client.json").read_text()))
            print(f"Installed {', '.join(CLIENT_COMMANDS)} in {COMMANDS}")
            print("Next: run `hubctl status` and `hubctl sync-clients` to sync all live hub models and default MCP servers.")
            return
        if args.helpers:
            client_path = CONFIG / "client.json"
            if not client_path.exists():
                raise SystemExit(f"Missing existing client configuration: {client_path}")
            install_clients(json.loads(client_path.read_text()))
            print(f"Updated {', '.join(CLIENT_COMMANDS)} in {COMMANDS}")
            return
        binary_dir = STATE / "bin"
        binary_dir.mkdir(mode=0o700, exist_ok=True)
        binary = binary_dir / "cli-proxy-api"
        build_env = dict(os.environ)
        # Use the installed CLT SDK, even if full Xcode awaits license acceptance.
        clt = Path("/Library/Developer/CommandLineTools")
        if (clt / "usr/bin/clang").exists():
            build_env.update(DEVELOPER_DIR=str(clt), CC=str(clt / "usr/bin/clang"))
            build_env["SDKROOT"] = subprocess.check_output(
                ["/usr/bin/xcrun", "--show-sdk-path"], env=build_env, text=True
            ).strip()
        build_env["CGO_ENABLED"] = "1"
        repository = HERE.parent.parent
        revision = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=repository, text=True).strip()
        version = subprocess.check_output(["git", "describe", "--tags", "--abbrev=0"], cwd=repository, text=True).strip()
        build_date = datetime.now(timezone.utc).isoformat(timespec="seconds")
        print("Building native proxy from your fork...", flush=True)
        subprocess.run([
            "go", "build", "-p", "4", "-trimpath", "-ldflags",
            f"-s -w -X main.Version={version}-mini-hub -X main.Commit={revision} -X main.BuildDate={build_date}",
            "-o", str(binary) + ".new", "./cmd/server",
        ], cwd=repository, env=build_env, check=True)
        if binary.exists():
            shutil.copy2(binary, str(binary) + ".previous")
        os.replace(str(binary) + ".new", binary)
        secret_path = CONFIG / "secrets.json"
        if secret_path.exists():
            credentials = json.loads(secret_path.read_text())
        else:
            credentials = {"api_key": secrets.token_urlsafe(48), "management_key": secrets.token_urlsafe(48)}
            json_write(secret_path, credentials)
        auth_dir = USER_DIR / ".cli-proxy-api"
        auth_dir.mkdir(mode=0o700, exist_ok=True)
        auth_dir.chmod(0o700)
        config_path = CONFIG / "config.yaml"
        if not config_path.exists():
            template = (HERE / "config.template.yaml").read_text()
            for marker, value in {
                "__MANAGEMENT_KEY__": credentials["management_key"],
                "__API_KEY__": credentials["api_key"],
                "__AUTH_DIR__": str(auth_dir),
            }.items():
                template = template.replace(marker, json.dumps(value))
            private_write(config_path, template)
        config_path.chmod(0o600)
        panel = CONFIG / "static/management.html"
        if not panel.exists():
            with urllib.request.urlopen(PANEL_URL, timeout=30) as response:
                asset = response.read()
            if hashlib.sha256(asset).hexdigest() != PANEL_SHA256:
                raise SystemExit("Management panel checksum mismatch; service not started.")
            private_write(panel, asset.decode())
        install_clients({"base_url": "http://127.0.0.1:8317", "api_key": credentials["api_key"]})
        logs = STATE / "logs"
        logs.mkdir(mode=0o700, exist_ok=True)
        launch_dir = USER_DIR / "Library/LaunchAgents"
        launch_dir.mkdir(parents=True, exist_ok=True)
        service = build_service_plist(binary, config_path, logs, state_dir=STATE, system_daemon=use_system_daemon, home_dir=USER_DIR)
        install_tailscale_login(launch_dir, logs, start=not args.no_start)
        if use_system_daemon:
            install_system_daemon(service, launch_dir, start=not args.no_start, state_dir=STATE, _locked=True)
        else:
            plist_path = launch_dir / (LABEL + ".plist")
            private_write(plist_path, plistlib.dumps(service).decode())
            if not args.no_start:
                enable_user_agent(LABEL)
                domain = "gui/" + str(os.getuid())
                if is_service_loaded(domain + "/" + LABEL):
                    subprocess.run(["launchctl", "kickstart", "-k", domain + "/" + LABEL], check=True)
                else:
                    subprocess.run(["launchctl", "bootstrap", domain, str(plist_path)], check=True)
    print(f"Installed native Mini hub. Config: {config_path}")
    print(f"Commands: {', '.join(CLIENT_COMMANDS)}")


if __name__ == "__main__":
    main()
