import contextlib
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import urllib.error
import xml.parsers.expat


ROOT = Path(__file__).resolve().parent


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INSTALLER = load_module("mini_hub_install", "install.py")
HUBCTL = load_module("mini_hub_ctl", "hubctl.py")


@contextlib.contextmanager
def patch_synthetic_account(uid=501, user="mini", gid=20, group="staff"):
    def lookup_user(requested_uid):
        if requested_uid != uid:
            raise KeyError(requested_uid)
        return types.SimpleNamespace(pw_name=user, pw_gid=gid)

    def lookup_group(requested_gid):
        if requested_gid != gid:
            raise KeyError(requested_gid)
        return types.SimpleNamespace(gr_name=group)

    with patch.object(INSTALLER.os, "getuid", return_value=uid), \
            patch.object(INSTALLER.os, "geteuid", return_value=uid), \
            patch.object(INSTALLER.pwd, "getpwuid", side_effect=lookup_user), \
            patch.object(INSTALLER.grp, "getgrgid", side_effect=lookup_group):
        yield


@contextlib.contextmanager
def deny_fs_access(paths=(), directories=(), *, deny_read=False, deny_stat=False, deny_replace=False, active=None):
    target_paths = {Path(path) for path in paths}
    target_dirs = {Path(directory) for directory in directories}
    is_active = (lambda: True) if active is None else active

    def matches(path):
        if not is_active():
            return False
        candidate = Path(path)
        return candidate in target_paths or candidate in target_dirs or candidate.parent in target_dirs

    with contextlib.ExitStack() as stack:
        if deny_read:
            orig_read_bytes = Path.read_bytes

            def guarded_read_bytes(self):
                if matches(self):
                    raise PermissionError(errno.EACCES, "Permission denied", str(self))
                return orig_read_bytes(self)

            stack.enter_context(patch.object(Path, "read_bytes", autospec=True, side_effect=guarded_read_bytes))
        if deny_stat:
            orig_lstat = os.lstat
            orig_stat = os.stat

            def guarded_lstat(path, *args, **kwargs):
                if matches(path):
                    raise PermissionError(errno.EACCES, "Permission denied", str(path))
                return orig_lstat(path, *args, **kwargs)

            def guarded_stat(path, *args, **kwargs):
                if matches(path):
                    raise PermissionError(errno.EACCES, "Permission denied", str(path))
                return orig_stat(path, *args, **kwargs)

            stack.enter_context(patch.object(os, "lstat", side_effect=guarded_lstat))
            stack.enter_context(patch.object(os, "stat", side_effect=guarded_stat))
        if deny_replace:
            orig_replace = os.replace

            def guarded_replace(src, dst, *args, **kwargs):
                if matches(src) or matches(dst):
                    raise PermissionError(errno.EACCES, "Permission denied", str(src))
                return orig_replace(src, dst, *args, **kwargs)

            stack.enter_context(patch.object(os, "replace", side_effect=guarded_replace))
        yield


SAMPLE_MODELS = {
    "data": [
        {"id": "claude-opus-5-5", "owned_by": "anthropic"},
        {"id": "gemini-2.5-pro", "owned_by": "vertex"},
        {"id": "gemini-retired", "owned_by": "antigravity"},
        {"id": "gemini-3.1-flash-image", "owned_by": "vertex"},
        {"id": "gpt-6.1-sol", "owned_by": "openai"},
        {"id": "gpt-image-2.5", "owned_by": "openai"},
        {"id": "grok-4.7", "owned_by": "xai"},
        {"id": "grok-imagine-video-1.5", "owned_by": "xai"},
        {"id": "grok-tts", "owned_by": "xai"},
        {"id": "kimi-k3.1-pro", "owned_by": "moonshot"},
        {"id": "kimi-k2.5", "owned_by": "moonshot"},
        {"id": "muse-spark-1.3", "owned_by": "meta"},
        {"id": "muse-wonder-full-1.0", "owned_by": "meta"},
    ]
}


class MiniHubHelpersTest(unittest.TestCase):
    def test_client_install_creates_all_wrappers_and_default_mcps_without_plaintext_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            bundle = home / "bundle"
            bundle.mkdir()
            for filename in ("install.py", "hubctl.py", "mcp-servers.json"):
                (bundle / filename).write_text((ROOT / filename).read_text())
            secret_key = "secret-client-token-value"
            (bundle / "client.json").write_text(json.dumps({
                "base_url": "https://mini.tailnet.ts.net:8317",
                "api_key": secret_key,
                "client_name": "macbook",
            }))

            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            commands = home / ".local/bin"
            with patch.multiple(INSTALLER, HERE=bundle, USER_DIR=home, CONFIG=config, STATE=state, COMMANDS=commands), \
                    patch.object(sys, "argv", ["install.py", "--client"]), \
                    patch.object(sys, "platform", "linux"), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()

            for name in INSTALLER.CLIENT_COMMANDS:
                link = commands / name
                self.assertTrue(link.is_symlink(), name)
                self.assertEqual(link.resolve(), (state / "hubctl.py").resolve())

            for cfg_path in (
                home / ".claude-hub/settings.json",
                home / ".claude-hub/.claude.json",
                home / ".codex-hub/config.toml",
                home / ".grok-hub/config.toml",
                home / ".gemini-hub/.gemini/settings.json",
                home / ".kimi-hub/config.toml",
                home / ".kimi-hub/mcp.json",
                home / ".opencode-hub/opencode.json",
                home / ".config/muse/settings.json",
            ):
                self.assertTrue(cfg_path.exists(), str(cfg_path))
                self.assertNotIn(secret_key, cfg_path.read_text(), str(cfg_path))
                self.assertEqual(cfg_path.stat().st_mode & 0o077, 0, str(cfg_path))

            muse_settings = json.loads((home / ".config/muse/settings.json").read_text())
            self.assertEqual(muse_settings["schema_version"], 1)
            self.assertEqual(muse_settings["mcpServers"]["linear"], {"type": "streamable-http", "url": "https://mcp.linear.app/mcp"})
            self.assertEqual(muse_settings["mcpServers"]["argent"], {"type": "stdio", "command": "argent", "args": ["mcp"]})

            kimi_toml_fresh = (home / ".kimi-hub/config.toml").read_text()
            self.assertIn('type = "openai"', kimi_toml_fresh)
            self.assertIn("max_context_size = 262144", kimi_toml_fresh)

            opencode = json.loads((home / ".opencode-hub/opencode.json").read_text())
            self.assertEqual(
                set(opencode["provider"]),
                {"cliproxy-claude", "cliproxy-codex", "cliproxy-xai", "cliproxy-kimi", "cliproxy-meta"},
            )
            self.assertEqual(opencode["mcp"]["linear"], {"type": "remote", "url": "https://mcp.linear.app/mcp", "enabled": True})
            self.assertEqual(opencode["mcp"]["playwright"], {"type": "local", "command": ["npx", "@playwright/mcp@latest"], "enabled": True})

            gemini = json.loads((home / ".gemini-hub/.gemini/settings.json").read_text())
            self.assertEqual(gemini["security"]["auth"]["selectedType"], "gemini-api-key")
            self.assertEqual(gemini["mcpServers"]["linear"], {"httpUrl": "https://mcp.linear.app/mcp"})
            self.assertEqual(gemini["mcpServers"]["argent"], {"command": "argent", "args": ["mcp"]})

            claude_mcp = json.loads((home / ".claude-hub/.claude.json").read_text())["mcpServers"]
            self.assertIn("linear", claude_mcp)
            self.assertIn("argent", claude_mcp)
            self.assertIn("fly-mcp", claude_mcp)

            codex_toml = (home / ".codex-hub/config.toml").read_text()
            self.assertIn("[mcp_servers.fly-mcp]", codex_toml)
            self.assertIn('command = "argent"', codex_toml)

            grok_toml = (home / ".grok-hub/config.toml").read_text()
            self.assertIn("[mcp_servers.linear]", grok_toml)
            self.assertIn("enabled = true", grok_toml)

            kimi_mcp = json.loads((home / ".kimi-hub/mcp.json").read_text())["mcpServers"]
            self.assertEqual(kimi_mcp["supabase"], {"url": "https://mcp.supabase.com/mcp"})

    def test_helpers_only_update_preserves_existing_configs(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            commands = home / ".local/bin"
            config.mkdir(parents=True)
            (config / "client.json").write_text(json.dumps({"base_url": "http://127.0.0.1:8317", "api_key": "k"}))
            state.mkdir(parents=True)
            commands.mkdir(parents=True)
            (state / "hubctl.py").write_text("#!/usr/bin/env python3\n")
            (commands / "agy-hub").symlink_to(state / "hubctl.py")
            codex_cfg = home / ".codex-hub/config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text('custom = true\n')

            with patch.multiple(INSTALLER, HERE=ROOT, USER_DIR=home, CONFIG=config, STATE=state, COMMANDS=commands), \
                    patch.object(sys, "argv", ["install.py", "--helpers"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()

            self.assertEqual(codex_cfg.read_text(), 'custom = true\n')
            self.assertTrue((commands / "grok-hub").is_symlink())
            self.assertFalse((commands / "agy-hub").exists())
            self.assertFalse((commands / "agy-hub").is_symlink())
            self.assertTrue((commands / "opencode-hub").is_symlink())
            self.assertTrue((commands / "muse-hub").is_symlink())

    def test_client_launchers_isolate_homes_and_strip_conflicts(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            client = {"base_url": "https://mini.tailnet.ts.net:8317/", "api_key": "tok-123"}
            base_env = {
                "ANTHROPIC_API_KEY": "old-anthropic",
                "GOOGLE_API_KEY": "old-google",
                "GOOGLE_GENAI_USE_VERTEXAI": "true",
                "AGY_ADC_AUTH": "true",
                "GROK_AUTH": "old-grok-auth",
                "GROK_DEPLOYMENT_KEY": "old-deploy",
            }
            with patch.object(HUBCTL, "USER_DIR", home):
                claude_env = HUBCTL.build_client_env("claude", client, base_env)
                self.assertEqual(claude_env["CLAUDE_CONFIG_DIR"], str(home / ".claude-hub"))
                self.assertEqual(claude_env["ANTHROPIC_BASE_URL"], "https://mini.tailnet.ts.net:8317")
                self.assertEqual(claude_env["ANTHROPIC_AUTH_TOKEN"], "tok-123")
                self.assertNotIn("ANTHROPIC_API_KEY", claude_env)

                grok_env = HUBCTL.build_client_env("grok", client, base_env)
                self.assertEqual(grok_env["GROK_HOME"], str(home / ".grok-hub"))
                self.assertEqual(grok_env["XAI_API_KEY"], "tok-123")
                self.assertEqual(grok_env["GROK_XAI_API_BASE_URL"], "https://mini.tailnet.ts.net:8317/v1")
                self.assertEqual(grok_env["GROK_MODELS_BASE_URL"], "https://mini.tailnet.ts.net:8317/v1")
                self.assertNotIn("GROK_AUTH", grok_env)
                self.assertNotIn("GROK_DEPLOYMENT_KEY", grok_env)

                gemini_env = HUBCTL.build_client_env("gemini", client, base_env)
                self.assertEqual(gemini_env["GEMINI_CLI_HOME"], str(home / ".gemini-hub"))
                self.assertEqual(gemini_env["GOOGLE_GEMINI_BASE_URL"], "https://mini.tailnet.ts.net:8317")
                self.assertEqual(gemini_env["GEMINI_API_KEY"], "tok-123")
                self.assertNotIn("GOOGLE_API_KEY", gemini_env)
                self.assertNotIn("GOOGLE_GENAI_USE_VERTEXAI", gemini_env)

                kimi_env = HUBCTL.build_client_env("kimi", client, base_env)
                self.assertEqual(kimi_env["KIMI_CODE_HOME"], str(home / ".kimi-hub"))
                self.assertEqual(kimi_env["KIMI_SHARE_DIR"], str(home / ".kimi-hub"))
                self.assertEqual(kimi_env["KIMI_BASE_URL"], "https://mini.tailnet.ts.net:8317/v1")
                self.assertEqual(kimi_env["KIMI_API_KEY"], "tok-123")

                opencode_env = HUBCTL.build_client_env("opencode", client, base_env)
                self.assertEqual(opencode_env["OPENCODE_CONFIG_DIR"], str(home / ".opencode-hub"))
                self.assertEqual(opencode_env["OPENCODE_CONFIG"], str(home / ".opencode-hub/opencode.json"))
                self.assertEqual(opencode_env["CLIPROXY_API_KEY"], "tok-123")

                muse_env = HUBCTL.build_client_env("muse", client, base_env)
                self.assertEqual(muse_env["META_API_KEY"], "tok-123")
                self.assertNotIn("XDG_CONFIG_HOME", muse_env)

                expected_ep = [
                    "-c",
                    'endpoint_transport.base_url="https://mini.tailnet.ts.net:8317/v1"',
                    "-c",
                    'endpoint_transport.auth="bearer"',
                ]
                self.assertEqual(HUBCTL.build_muse_args(client, []), expected_ep)
                self.assertEqual(HUBCTL.build_muse_args(client, ["exec", "--list-models"]), ["exec", *expected_ep, "--list-models"])
                self.assertEqual(HUBCTL.build_muse_args(client, ["serve", "--provider", "meta"]), ["serve", *expected_ep, "--provider", "meta"])
                self.assertEqual(HUBCTL.build_muse_args(client, ["acp"]), ["acp", *expected_ep])
                self.assertEqual(HUBCTL.build_muse_args(client, ["mcp", "list"]), ["mcp", "list"])
                self.assertEqual(HUBCTL.build_muse_args(client, ["--version"]), ["--version"])
                self.assertEqual(HUBCTL.build_muse_args(client, ["hello"]), [*expected_ep, "hello"])

                generic_env = HUBCTL.build_generic_env(client, base_env)
                self.assertEqual(generic_env["OPENAI_BASE_URL"], "https://mini.tailnet.ts.net:8317/v1")
                self.assertEqual(generic_env["META_API_BASE_URL"], "https://mini.tailnet.ts.net:8317/v1")
                self.assertEqual(generic_env["MODEL_API_KEY"], "tok-123")
                self.assertEqual(generic_env["META_API_KEY"], "tok-123")

    def test_sync_clients_populates_all_providers_and_merges_mcps_non_destructively(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            (config / "mcp-servers.json").write_text((ROOT / "mcp-servers.json").read_text())

            # Claude has linear enabled via plugin so sync must skip linear to avoid duplicates.
            claude_settings = home / ".claude-hub/settings.json"
            claude_settings.parent.mkdir(parents=True)
            claude_settings.write_text(json.dumps({"enabledPlugins": {"linear@claude-plugins-official": True}}))

            opencode_path = home / ".opencode-hub/opencode.json"
            opencode_path.parent.mkdir(parents=True)
            opencode_path.write_text(json.dumps({
                "provider": {
                    "my-local-ollama": {"name": "Ollama", "options": {"baseURL": "http://127.0.0.1:11434/v1"}},
                    "cliproxy-stale": {"name": "Old"},
                },
                "mcp": {
                    "custom-mcp": {"type": "remote", "url": "https://custom.example/mcp", "enabled": True},
                },
            }))
            codex_path = home / ".codex-hub/config.toml"
            codex_path.parent.mkdir(parents=True)
            codex_path.write_text(
                'model_provider = "cliproxy"\n\n'
                "[model_providers.cliproxy]\n"
                'name = "Mini hub"\n'
                'base_url = "https://old.tailnet.ts.net:8317/v1"\n'
                'env_key = "CLIPROXY_API_KEY"\n\n'
                "[mcp_servers.linear]\n"
                'url = "https://custom.linear.override/mcp"\n\n'
                "[projects.\"/tmp\"]\n"
                'trust_level = "trusted"\n'
            )
            kimi_path = home / ".kimi-hub/config.toml"
            kimi_path.parent.mkdir(parents=True)
            kimi_path.write_text(
                'default_model = "custom-kimi"\n\n'
                "[providers.custom]\n"
                'type = "kimi"\n'
                'base_url = "https://custom.kimi.example/v1"\n\n'
                "[providers.cliproxy]\n"
                'type = "openai_legacy"\n'
                'base_url = "https://old.tailnet.ts.net:8317/v1"\n'
                'api_key_env = "KIMI_API_KEY"\n\n'
                '[models."custom-kimi"]\n'
                'provider = "custom"\n'
                'model = "custom-kimi"\n\n'
                'display_name = """Custom\n\n\nKimi"""\n\n'
                '[models."gemini-4-neon-xhigh"]\n'
                'provider = "cliproxy"\n'
                'model = "gemini-4-neon-xhigh"\n'
                "max_context_size = 262144\n"
            )
            grok_cache = home / ".grok-hub/models_cache.json"
            grok_cache.parent.mkdir(parents=True)
            grok_cache.write_text('{"models": ["gemini-4-neon-xhigh"]}\n')
            # Pre-create an empty 0-byte Antigravity mcp_config.json to ensure empty files merge cleanly.
            agy_mcp_path = home / ".gemini/config/mcp_config.json"
            agy_mcp_path.parent.mkdir(parents=True)
            agy_mcp_path.write_text("")
            # Pre-create Muse settings.json with existing user preferences to ensure extend-only merge.
            muse_cfg_path = home / ".config/muse/settings.json"
            muse_cfg_path.parent.mkdir(parents=True)
            muse_cfg_path.write_text(json.dumps({"schema_version": 1, "provider": "meta", "model": "muse-spark-1.3"}))

            client = {"base_url": "https://mini.tailnet.ts.net:8317", "api_key": "tok-sync"}
            out = io.StringIO()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                    patch.object(HUBCTL, "request", return_value=SAMPLE_MODELS), \
                    contextlib.redirect_stdout(out):
                HUBCTL.sync_clients(client)

            opencode = json.loads(opencode_path.read_text())
            self.assertIn("my-local-ollama", opencode["provider"])
            self.assertNotIn("cliproxy-stale", opencode["provider"])
            self.assertIn("claude-opus-5-5", opencode["provider"]["cliproxy-claude"]["models"])
            self.assertIn("gemini-2.5-pro", opencode["provider"]["cliproxy-gemini"]["models"])
            self.assertEqual(opencode["provider"]["cliproxy-gemini"]["name"], "Mini hub (Gemini / Vertex)")
            self.assertNotIn("gemini-3.1-flash-image", opencode["provider"]["cliproxy-gemini"]["models"])
            self.assertNotIn("gemini-retired", opencode["provider"]["cliproxy-gemini"]["models"])
            self.assertNotIn("cliproxy-antigravity", opencode["provider"])
            self.assertIn("gpt-6.1-sol", opencode["provider"]["cliproxy-codex"]["models"])
            self.assertNotIn("gpt-image-2.5", opencode["provider"]["cliproxy-codex"]["models"])
            self.assertIn("grok-4.7", opencode["provider"]["cliproxy-xai"]["models"])
            self.assertNotIn("grok-tts", opencode["provider"]["cliproxy-xai"]["models"])
            self.assertIn("kimi-k3.1-pro", opencode["provider"]["cliproxy-kimi"]["models"])
            self.assertIn("muse-spark-1.3", opencode["provider"]["cliproxy-meta"]["models"])
            self.assertIn("custom-mcp", opencode["mcp"])
            self.assertIn("supabase", opencode["mcp"])
            self.assertNotIn("tok-sync", opencode_path.read_text())
            self.assertFalse(grok_cache.exists())

            claude_mcps = json.loads((home / ".claude-hub/.claude.json").read_text())["mcpServers"]
            self.assertNotIn("linear", claude_mcps)
            self.assertIn("argent", claude_mcps)
            self.assertIn("fly-mcp", claude_mcps)

            agy_mcps = json.loads((home / ".gemini/config/mcp_config.json").read_text())["mcpServers"]
            self.assertEqual(agy_mcps["linear"], {"serverUrl": "https://mcp.linear.app/mcp"})
            self.assertEqual(agy_mcps["playwright"], {"command": "npx", "args": ["@playwright/mcp@latest"]})

            codex_toml = codex_path.read_text()
            self.assertIn('base_url = "https://mini.tailnet.ts.net:8317/v1"', codex_toml)
            self.assertIn('url = "https://custom.linear.override/mcp"', codex_toml)
            self.assertEqual(codex_toml.count("[mcp_servers.linear]"), 1)
            self.assertIn("[mcp_servers.supabase]", codex_toml)
            self.assertIn('trust_level = "trusted"', codex_toml)

            kimi_toml = kimi_path.read_text()
            self.assertIn('default_model = "custom-kimi"', kimi_toml)
            self.assertIn("[providers.custom]", kimi_toml)
            self.assertIn('[models."custom-kimi"]', kimi_toml)
            self.assertIn('display_name = """Custom\n\n\nKimi"""', kimi_toml)
            self.assertNotIn('[models."gemini-4-neon-xhigh"]', kimi_toml)
            self.assertNotIn('[models."gemini-retired"]', kimi_toml)
            self.assertIn('type = "openai"', kimi_toml)
            self.assertNotIn('type = "openai_legacy"', kimi_toml)
            self.assertIn('base_url = "https://mini.tailnet.ts.net:8317/v1"', kimi_toml)
            self.assertIn('[models."kimi-k3.1-pro"]', kimi_toml)
            self.assertIn('[models."gpt-6.1-sol"]', kimi_toml)
            self.assertIn("max_context_size = 262144", kimi_toml)

            muse_cfg = json.loads(muse_cfg_path.read_text())
            self.assertEqual(muse_cfg["provider"], "meta")
            self.assertEqual(muse_cfg["model"], "muse-spark-1.3")
            self.assertEqual(muse_cfg["mcpServers"]["linear"], {"type": "streamable-http", "url": "https://mcp.linear.app/mcp"})

    def test_kimi_sync_replaces_retired_default_and_preserves_model_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".kimi-hub/config.toml"
            config.parent.mkdir()
            custom_model = (
                '[models.work]\n'
                'provider = "cliproxy"\n'
                'model = "kimi-k3.1-pro"\n'
                'display_name = """Model notes\n'
                '[models.ghost]\n'
                'provider = "cliproxy"\n'
                'model = "ghost"\n'
                '"""\n'
            )
            config.write_text(
                "default_model = 'retired'\n\n"
                "[models.retired]\n"
                "provider = 'cliproxy'\n"
                "model = 'retired'\n\n"
                + custom_model
            )

            client = {"base_url": "https://mini.tailnet.ts.net:8317", "api_key": "tok-sync"}
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=home, STATE=home), \
                    patch.object(HUBCTL, "request", return_value=SAMPLE_MODELS), \
                    contextlib.redirect_stdout(io.StringIO()):
                HUBCTL.sync_clients(client)

            updated = config.read_text()
            self.assertIn(custom_model, updated)
            self.assertNotIn("[models.retired]", updated)
            self.assertIn('default_model = "kimi-k3.1-pro"', updated)

    def test_agy_mode_restores_native_account_and_preserves_other_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            agy_settings = home / ".gemini/antigravity-cli/settings.json"
            agy_settings.parent.mkdir(parents=True)
            agy_settings.write_text(json.dumps({"modelProvider": "gemini", "colorScheme": "tokyo night"}))

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                    contextlib.redirect_stdout(io.StringIO()):
                HUBCTL.set_agy_mode("account")
                data = json.loads(agy_settings.read_text())
                self.assertNotIn("modelProvider", data)
                self.assertEqual(data["colorScheme"], "tokyo night")
                self.assertNotIn("antigravity", HUBCTL.LOGIN_PROVIDERS)
                self.assertNotIn("agy-hub", HUBCTL.WRAPPER_NAMES)

    def test_named_client_export_and_revoke_uses_etag_and_never_prints_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            for filename in ("install.py", "hubctl.py", "mcp-servers.json"):
                (state / filename).write_text((ROOT / filename).read_text())
            secrets_data = {
                "api_key": "hub-primary-key",
                "management_key": "hub-mgmt-key",
                "remote_url": "https://mini.tailnet.ts.net:8317",
            }
            (config / "secrets.json").write_text(json.dumps(secrets_data))

            server_keys = ["hub-primary-key"]
            etag = '"sha256-v1"'
            seen_if_match = []

            def fake_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None, extra_headers=None):
                nonlocal server_keys, etag
                self.assertEqual(path, "/v8/management/config/access/api-keys")
                self.assertEqual(key, "hub-mgmt-key")
                if method == "PUT":
                    seen_if_match.append((extra_headers or {}).get("If-Match"))
                    server_keys = list(payload)
                    etag = '"sha256-v2"'
                    return {"status": "ok"}, {"ETag": etag}
                return list(server_keys), {"ETag": etag}

            export_dir = home / "bundle-mbp"
            out = io.StringIO()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                    patch.object(HUBCTL, "request_with_headers", side_effect=fake_request), \
                    patch.object(sys, "argv", ["hubctl", "export-client", str(export_dir), "--name", "macbook-pro"]), \
                    contextlib.redirect_stdout(out):
                HUBCTL.main()

            exported = json.loads((export_dir / "client.json").read_text())
            self.assertEqual(exported["client_name"], "macbook-pro")
            self.assertEqual(exported["base_url"], "https://mini.tailnet.ts.net:8317")
            self.assertNotEqual(exported["api_key"], "hub-primary-key")
            self.assertTrue((export_dir / "mcp-servers.json").exists())
            self.assertIn(exported["api_key"], server_keys)
            self.assertEqual(seen_if_match, ['"sha256-v1"'])
            self.assertNotIn(exported["api_key"], out.getvalue())
            self.assertNotIn("hub-mgmt-key", out.getvalue())

            saved_secrets = json.loads((config / "secrets.json").read_text())
            self.assertEqual(saved_secrets["client_keys"]["macbook-pro"], exported["api_key"])

            revoke_out = io.StringIO()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                    patch.object(HUBCTL, "request_with_headers", side_effect=fake_request), \
                    patch.object(sys, "argv", ["hubctl", "revoke-client", "macbook-pro"]), \
                    contextlib.redirect_stdout(revoke_out):
                HUBCTL.main()

            self.assertEqual(server_keys, ["hub-primary-key"])
            self.assertEqual(seen_if_match, ['"sha256-v1"', '"sha256-v2"'])
            self.assertNotIn(exported["api_key"], revoke_out.getvalue())

            # Existing destination must fail before mutating hub API keys.
            existing_dir = home / "already-exists"
            existing_dir.mkdir()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                    patch.object(HUBCTL, "request_with_headers", side_effect=fake_request), \
                    patch.object(sys, "argv", ["hubctl", "export-client", str(existing_dir), "--name", "should-not-register"]):
                with self.assertRaises(SystemExit):
                    HUBCTL.main()
            self.assertEqual(server_keys, ["hub-primary-key"])

    def test_login_supports_all_builtin_providers_and_options(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            commands = []

            def fake_run(cmd, check=False):
                commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                    patch.object(HUBCTL.os, "chdir"), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_run), \
                    patch.object(HUBCTL, "enable_websockets") as ws_mock:
                for provider, expected_flag in HUBCTL.LOGIN_PROVIDERS.items():
                    with patch.object(sys, "argv", ["hubctl", "login", provider, "--no-browser"]):
                        HUBCTL.main()
                    self.assertIn(expected_flag, commands[-1])
                    self.assertIn("--no-browser", commands[-1])
                self.assertEqual(ws_mock.call_count, 1)

                with patch.object(sys, "argv", ["hubctl", "login", "codex", "--browser", "--oauth-callback-port", "1456"]):
                    HUBCTL.main()
                self.assertIn("--codex-login", commands[-1])
                self.assertIn("1456", commands[-1])
                self.assertEqual(ws_mock.call_count, 2)

    def test_codex_hub_aligns_conflicting_mcp_transport_with_native_codex_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            (config / "mcp-servers.json").write_text((ROOT / "mcp-servers.json").read_text())

            native_codex = home / ".codex/config.toml"
            native_codex.parent.mkdir(parents=True)
            native_text = (
                "[mcp_servers.context7]\n"
                'command = "npx"\n'
                'args = ["-y", "@upstash/context7-mcp"]\n\n'
                "[mcp_servers.context7.env]\n"
                'SECRET_TOKEN = "do-not-copy"\n\n'
                "[mcp_servers.linear]\n"
                'url = "https://mcp.linear.app/mcp"\n'
            )
            native_codex.write_text(native_text)

            # 1. Existing conflicting HTTP entry in ~/.codex-hub/config.toml is reconciled cleanly.
            codex_hub = home / ".codex-hub/config.toml"
            codex_hub.parent.mkdir(parents=True)
            codex_hub.write_text(
                'model_provider = "cliproxy"\n\n'
                "[mcp_servers.context7]\n"
                'url = "https://mcp.context7.com/mcp"\n'
                "startup_timeout_sec = 45\n"
            )
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state):
                HUBCTL.sync_mcp_servers(HUBCTL.load_mcp_servers())

            updated = codex_hub.read_text()
            self.assertIn('[mcp_servers.context7]\ncommand = "npx"\nargs = ["-y", "@upstash/context7-mcp"]\nstartup_timeout_sec = 45', updated)
            self.assertNotIn("https://mcp.context7.com/mcp", updated)
            self.assertNotIn("do-not-copy", updated)
            self.assertEqual(native_codex.read_text(), native_text)

            # 2. Fresh install also picks the matching stdio transport directly.
            codex_hub.unlink()
            (home / ".local/bin").mkdir(parents=True, exist_ok=True)
            with patch.multiple(INSTALLER, HERE=ROOT, USER_DIR=home, CONFIG=config, STATE=state, COMMANDS=home / ".local/bin"):
                INSTALLER.install_clients({"base_url": "http://127.0.0.1:8317", "api_key": "tok"})
            fresh = codex_hub.read_text()
            self.assertIn('[mcp_servers.context7]\ncommand = "npx"\nargs = ["-y", "@upstash/context7-mcp"]', fresh)
            self.assertNotIn("https://mcp.context7.com/mcp", fresh)
            self.assertNotIn("do-not-copy", fresh)

    def test_system_daemon_install_writes_prelogin_plist_and_removes_conflicting_user_agents(self):
        """[control:boot-system-daemon-install]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            commands = home / ".local/bin"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            commands.mkdir(parents=True)
            user_agents.mkdir(parents=True)
            system_daemons.mkdir(parents=True)
            (config / "config.yaml").write_text("existing\n")
            (config / "secrets.json").write_text(json.dumps({"api_key": "k", "management_key": "m"}))
            (config / "static").mkdir(parents=True)
            (config / "static/management.html").write_text("panel")
            (user_agents / (INSTALLER.LABEL + ".plist")).write_text("legacy proxy agent")
            (user_agents / (INSTALLER.LABEL + ".tailscale.plist")).write_text("legacy tailscale agent")
            (system_daemons / "sh.brew.tailscale.plist").write_text("tailscaled daemon")

            executed = []
            gui_loaded = True

            def fake_run(cmd, **kwargs):
                nonlocal gui_loaded
                executed.append(cmd)
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                elif cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                elif len(cmd) >= 2 and cmd[-2] == "bootout" and cmd[-1].endswith("/" + INSTALLER.LABEL):
                    gui_loaded = False
                elif len(cmd) >= 2 and cmd[-2] == "print" and cmd[-1].startswith("gui/") and cmd[-1].endswith("/" + INSTALLER.LABEL):
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                elif cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            def fake_check_output(cmd, **kwargs):
                if cmd[0] == "/usr/bin/xcrun":
                    return "/sdk\n"
                if cmd[1] == "describe":
                    return "v8.1.23\n"
                return "deadbeef\n"

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ), patch.object(INSTALLER.subprocess, "run", side_effect=fake_run), \
                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["install.py", "--system-daemon"]), \
                    patch.object(sys, "platform", "darwin"), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()

            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            self.assertTrue(daemon_plist.exists())
            parsed = plistlib.loads(daemon_plist.read_bytes())
            self.assertEqual(parsed["Label"], INSTALLER.LABEL)
            self.assertTrue(parsed["RunAtLoad"])
            self.assertTrue(parsed["KeepAlive"])
            self.assertEqual(parsed["Umask"], 0o077)
            self.assertEqual(parsed["WorkingDirectory"], str(state))
            self.assertEqual(parsed["EnvironmentVariables"]["HOME"], str(home))
            self.assertIn("UserName", parsed)
            self.assertIn("GroupName", parsed)
            self.assertFalse((user_agents / (INSTALLER.LABEL + ".plist")).exists())
            self.assertFalse((user_agents / (INSTALLER.LABEL + ".tailscale.plist")).exists())
            self.assertIn(["sudo", "launchctl", "enable", "system/" + INSTALLER.LABEL], executed)
            self.assertIn(["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)], executed)

            with patch.object(INSTALLER.subprocess, "run", side_effect=fake_run), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                installed_path = INSTALLER.install_system_daemon(parsed, user_agents, system_launch_dir=system_daemons, start=False, state_dir=state)
            self.assertEqual(installed_path, daemon_plist)

    def test_system_daemon_no_start_preserves_running_user_agents(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            commands = home / ".local/bin"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config / "static", state, commands, user_agents, system_daemons):
                directory.mkdir(parents=True, exist_ok=True)
            (config / "config.yaml").write_text("existing\n")
            (config / "secrets.json").write_text(json.dumps({"api_key": "k", "management_key": "m"}))
            (config / "static/management.html").write_text("panel")
            proxy_agent = user_agents / (INSTALLER.LABEL + ".plist")
            proxy_agent.write_text("active user proxy agent")
            ts_agent = user_agents / (INSTALLER.LABEL + ".tailscale.plist")
            ts_agent.write_text("active user tailscale agent")
            (system_daemons / "sh.brew.tailscale.plist").write_text("tailscaled daemon")

            executed = []

            def fake_run(cmd, **kwargs):
                executed.append(cmd)
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                elif cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                return subprocess.CompletedProcess(cmd, 0)

            def fake_check_output(cmd, **kwargs):
                if cmd[0] == "/usr/bin/xcrun":
                    return "/sdk\n"
                if cmd[1] == "describe":
                    return "v8.1.23\n"
                return "deadbeef\n"

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ), patch.object(INSTALLER.subprocess, "run", side_effect=fake_run), \
                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["install.py", "--system-daemon", "--no-start"]), \
                    patch.object(sys, "platform", "darwin"), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()

            self.assertFalse((system_daemons / (INSTALLER.LABEL + ".plist")).exists())
            staged_plist = state / (INSTALLER.LABEL + ".system-daemon.plist")
            self.assertTrue(staged_plist.exists())
            parsed_staged = plistlib.loads(staged_plist.read_bytes())
            self.assertEqual(parsed_staged["WorkingDirectory"], str(state))
            self.assertTrue(proxy_agent.exists())
            self.assertTrue(ts_agent.exists())
            self.assertFalse(any("launchctl" in cmd for cmd in executed), executed)

    def test_tailscale_login_recognizes_legacy_homebrew_daemon_label(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            user_agents = root / "LaunchAgents"
            system_daemons = root / "LaunchDaemons"
            logs = root / "logs"
            for directory in (user_agents, system_daemons, logs):
                directory.mkdir(parents=True)
            (system_daemons / "homebrew.mxcl.tailscale.plist").write_text("legacy brew tailscaled")
            ts_agent = user_agents / (INSTALLER.LABEL + ".tailscale.plist")
            ts_agent.write_text("legacy tailscale app agent")

            self.assertTrue(INSTALLER.has_tailscale_system_daemon(system_daemons))
            with patch.object(INSTALLER.subprocess, "run", return_value=subprocess.CompletedProcess(["launchctl"], 0)):
                installed = INSTALLER.install_tailscale_login(user_agents, logs, start=True, system_launch_dir=system_daemons)
            self.assertFalse(installed)
            self.assertFalse(ts_agent.exists())

    def test_hubctl_handles_prepared_system_daemon_while_user_agent_exists(self):
        """[control:boot-staged-handoff]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config, state, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            staged_plist.write_text(plistlib.dumps({"Label": HUBCTL.LABEL, "WorkingDirectory": str(state)}).decode())
            daemon_plist = system_daemons / (HUBCTL.LABEL + ".plist")
            user_plist = user_agents / (HUBCTL.LABEL + ".plist")
            user_plist.write_text("active user proxy agent")
            (system_daemons / "homebrew.mxcl.tailscale.plist").write_text("legacy brew tailscaled")
            ts_agent = user_agents / (HUBCTL.LABEL + ".tailscale.plist")
            ts_agent.write_text("legacy tailscale app agent")

            commands = []
            gui_loaded = True

            def fake_run(cmd, **kwargs):
                nonlocal gui_loaded
                commands.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                    gui_loaded = False
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL + ".tailscale"]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501):
                self.assertEqual(HUBCTL.service_target(), ("gui/501", user_plist))
                for action in ("restart", "stop"):
                    with patch.object(sys, "argv", ["hubctl", action]):
                        HUBCTL.main()
                self.assertTrue(user_plist.exists())
                self.assertTrue(ts_agent.exists())
                self.assertFalse(daemon_plist.exists())
                gui_loaded = True
                with patch.object(sys, "argv", ["hubctl", "start"]):
                    HUBCTL.main()

            self.assertTrue(daemon_plist.exists())
            self.assertFalse(staged_plist.exists())
            self.assertFalse(user_plist.exists())
            self.assertFalse(ts_agent.exists())
            self.assertEqual([cmd for cmd in commands if cmd[:2] != ["sudo", "install"]], [
                ["launchctl", "kickstart", "-k", "gui/501/" + HUBCTL.LABEL],
                ["launchctl", "bootout", "gui/501/" + HUBCTL.LABEL],
                ["launchctl", "disable", "user/501/" + HUBCTL.LABEL],
                ["launchctl", "print", "gui/501/" + HUBCTL.LABEL],
                ["launchctl", "bootout", "gui/501/" + HUBCTL.LABEL],
                ["launchctl", "print", "gui/501/" + HUBCTL.LABEL],
                ["launchctl", "print", "gui/501/" + HUBCTL.LABEL],
                ["sudo", "launchctl", "enable", "system/" + HUBCTL.LABEL],
                ["sudo", "launchctl", "print", "system/" + HUBCTL.LABEL],
                ["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)],
                ["launchctl", "print", "gui/501/" + HUBCTL.LABEL + ".tailscale"],
            ])

    def test_handoff_stops_on_bootout_or_bootstrap_error_and_keeps_user_plist(self):
        """[control:boot-handoff-failures]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config, state, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            user_plist = user_agents / (INSTALLER.LABEL + ".plist")
            user_plist.write_text("active user proxy agent")
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                state / "logs",
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )

            seen = []

            def fail_bootout(cmd, **kwargs):
                seen.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if "bootout" in cmd:
                    if kwargs.get("check"):
                        raise subprocess.CalledProcessError(1, cmd)
                    return subprocess.CompletedProcess(cmd, 1)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=fail_bootout), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                with self.assertRaises(subprocess.CalledProcessError):
                    INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True)
            self.assertTrue(user_plist.exists())
            self.assertFalse((system_daemons / (INSTALLER.LABEL + ".plist")).exists())
            self.assertFalse(any("bootstrap" in cmd or "kickstart" in cmd for cmd in seen), seen)

            seen.clear()
            gui_loaded = True

            def fail_bootstrap(cmd, **kwargs):
                nonlocal gui_loaded
                seen.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[:2] == ["sudo", "rm"]:
                    Path(cmd[-1]).unlink(missing_ok=True)
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[:3] == ["launchctl", "bootstrap", "gui/501"]:
                    gui_loaded = True
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if "bootstrap" in cmd and "system" in cmd:
                    if kwargs.get("check"):
                        raise subprocess.CalledProcessError(5, cmd)
                    return subprocess.CompletedProcess(cmd, 5)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=fail_bootstrap), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                with self.assertRaises(subprocess.CalledProcessError):
                    INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True)
            self.assertTrue(user_plist.exists())
            self.assertFalse((system_daemons / (INSTALLER.LABEL + ".plist")).exists())
            self.assertIn(["launchctl", "enable", "user/501/" + INSTALLER.LABEL], seen)
            self.assertIn(["launchctl", "bootstrap", "gui/501", str(user_plist)], seen)
            self.assertLess(
                seen.index(["launchctl", "enable", "user/501/" + INSTALLER.LABEL]),
                seen.index(["launchctl", "bootstrap", "gui/501", str(user_plist)]),
            )

            seen.clear()
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            staged_plist.write_text(plistlib.dumps(service).decode())
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fail_bootstrap), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaises(subprocess.CalledProcessError):
                    HUBCTL.main()
            self.assertTrue(user_plist.exists())
            self.assertTrue(staged_plist.exists())
            self.assertFalse((system_daemons / (HUBCTL.LABEL + ".plist")).exists())
            self.assertIn(["launchctl", "enable", "user/501/" + INSTALLER.LABEL], seen)
            self.assertIn(["launchctl", "bootstrap", "gui/501", str(user_plist)], seen)
            self.assertLess(
                seen.index(["launchctl", "enable", "user/501/" + INSTALLER.LABEL]),
                seen.index(["launchctl", "bootstrap", "gui/501", str(user_plist)]),
            )

            seen.clear()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fail_bootout), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaises(subprocess.CalledProcessError):
                    HUBCTL.main()
            self.assertTrue(user_plist.exists())
            self.assertTrue(staged_plist.exists())
            self.assertFalse((system_daemons / (HUBCTL.LABEL + ".plist")).exists())
            self.assertFalse(any("bootstrap" in cmd or "kickstart" in cmd for cmd in seen), seen)

            def fail_print(cmd, **kwargs):
                seen.append(cmd)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 1)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            seen.clear()
            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=fail_print), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                with self.assertRaises(subprocess.CalledProcessError):
                    INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True)
            self.assertTrue(user_plist.exists())
            self.assertFalse((system_daemons / (INSTALLER.LABEL + ".plist")).exists())
            self.assertFalse(any("bootstrap" in cmd or "kickstart" in cmd for cmd in seen), seen)

            seen.clear()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fail_print), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaises(subprocess.CalledProcessError):
                    HUBCTL.main()
            self.assertTrue(user_plist.exists())
            self.assertFalse((system_daemons / (HUBCTL.LABEL + ".plist")).exists())
            self.assertFalse(any("bootstrap" in cmd or "kickstart" in cmd for cmd in seen), seen)

            gui_loaded = True

            def fail_bootstrap_and_rollback(cmd, **kwargs):
                nonlocal gui_loaded
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[:2] == ["sudo", "rm"]:
                    if kwargs.get("check"):
                        raise subprocess.CalledProcessError(1, cmd)
                    return subprocess.CompletedProcess(cmd, 1)
                if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if "bootstrap" in cmd:
                    if kwargs.get("check"):
                        raise subprocess.CalledProcessError(5, cmd)
                    return subprocess.CompletedProcess(cmd, 5)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=fail_bootstrap_and_rollback), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                    INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
            self.assertFalse(user_plist.exists())
            self.assertTrue((state / INSTALLER.BACKUP_USER_PLIST_NAME).exists())
            (system_daemons / (INSTALLER.LABEL + ".plist")).unlink()
            INSTALLER.restore_user_plist(user_plist, state / INSTALLER.BACKUP_USER_PLIST_NAME)
            gui_loaded = True

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fail_bootstrap_and_rollback), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                    HUBCTL.main()
                self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
            self.assertFalse(user_plist.exists())
            self.assertTrue((state / HUBCTL.BACKUP_USER_PLIST_NAME).exists())

    def test_system_daemon_install_and_cleanup_allow_missing_gui_domain_over_ssh(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            logs = state / "logs"
            for directory in (config, state, logs, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            (system_daemons / "sh.brew.tailscale.plist").write_text("tailscaled daemon")
            ts_agent = user_agents / (INSTALLER.LABEL + ".tailscale.plist")
            ts_agent.write_text("legacy tailscale agent")
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                logs,
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )

            def missing_gui_domain(cmd, **kwargs):
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if len(cmd) >= 2 and cmd[-2] == "print" and cmd[-1].startswith("gui/"):
                    return subprocess.CompletedProcess(cmd, 112)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=missing_gui_domain), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                self.assertFalse(INSTALLER.install_tailscale_login(user_agents, logs, start=True, system_launch_dir=system_daemons))
                daemon_plist = INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
            self.assertFalse(ts_agent.exists())
            self.assertTrue(daemon_plist.exists())

            ts_agent.write_text("legacy tailscale agent")
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=missing_gui_domain), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertFalse(ts_agent.exists())

            def fail_system_112(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 112)

            with patch.object(INSTALLER.subprocess, "run", side_effect=fail_system_112):
                with self.assertRaises(subprocess.CalledProcessError):
                    INSTALLER.is_service_loaded("system/" + INSTALLER.LABEL)
            with patch.object(HUBCTL.subprocess, "run", side_effect=fail_system_112):
                with self.assertRaises(subprocess.CalledProcessError):
                    HUBCTL.is_service_loaded("system/" + HUBCTL.LABEL, "system")

    def test_handoff_serializes_overlaps_and_keeps_loaded_system_job_on_rollback(self):
        """[control:boot-handoff-serialized]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            logs = state / "logs"
            for directory in (config, state, logs, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                logs,
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )
            user_plist = user_agents / (INSTALLER.LABEL + ".plist")
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if daemon_plist.exists():
                    daemon_plist.unlink()
                backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
                if backup_plist.exists():
                    backup_plist.unlink()
                staged_plist.write_text(plistlib.dumps(service).decode())
                overlap_errors = []
                nested_ran = False
                gui_loaded = True

                def overlap_run(cmd, **kwargs):
                    nonlocal nested_ran, gui_loaded
                    if cmd[:2] == ["sudo", "install"]:
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                        gui_loaded = False
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                    if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                        return subprocess.CompletedProcess(cmd, 113)
                    if "bootstrap" in cmd and "system" in cmd and not nested_ran:
                        nested_ran = True
                        try:
                            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                    patch.object(HUBCTL.subprocess, "run", side_effect=overlap_run), \
                                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                                    patch.object(sys, "argv", ["hubctl", "start"]):
                                HUBCTL.main()
                        except RuntimeError as error:
                            overlap_errors.append(error)
                        return subprocess.CompletedProcess(cmd, 0)
                    return subprocess.CompletedProcess(cmd, 0)

                if mode == "install":
                    with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(INSTALLER.subprocess, "run", side_effect=overlap_run), \
                            patch.object(INSTALLER.os, "getuid", return_value=501), \
                            patch.object(INSTALLER.os, "geteuid", return_value=501):
                        INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                else:
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=overlap_run), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        HUBCTL.main()
                self.assertEqual(len(overlap_errors), 1, mode)
                self.assertIn("handoff", str(overlap_errors[0]).lower())
                self.assertTrue(daemon_plist.exists(), mode)
                self.assertFalse(user_plist.exists(), mode)

            commands_dir = home / ".local/bin"
            commands_dir.mkdir(parents=True, exist_ok=True)
            (config / "static").mkdir(parents=True, exist_ok=True)
            (config / "config.yaml").write_text("existing\n")
            (config / "static/management.html").write_text("panel")
            binary_path = state / "bin/cli-proxy-api"
            binary_path.parent.mkdir(parents=True, exist_ok=True)
            binary_path.write_bytes(b"orig-bin")
            previous_path = Path(str(binary_path) + ".previous")
            user_plist.write_text("active user proxy agent")
            if daemon_plist.exists():
                daemon_plist.unlink()
            if staged_plist.exists():
                staged_plist.unlink()
            backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
            if backup_plist.exists():
                backup_plist.unlink()
            plain_overlap_errors = []
            nested_plain_ran = False
            gui_loaded = True
            current_build = b"build-A"
            binary_at_bootstrap = None

            def fake_check_output(cmd, **kwargs):
                if cmd[0] == "/usr/bin/xcrun":
                    return "/sdk\n"
                if cmd[1] == "describe":
                    return "v8.1.23\n"
                return "deadbeef\n"

            def overlap_plain_install(cmd, **kwargs):
                nonlocal nested_plain_ran, gui_loaded, current_build, binary_at_bootstrap
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(current_build)
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[:2] == ["sudo", "install"]:
                    if not nested_plain_ran:
                        nested_plain_ran = True
                        previous_build = current_build
                        current_build = b"build-B"
                        try:
                            with patch.multiple(
                                INSTALLER,
                                USER_DIR=home,
                                CONFIG=config,
                                STATE=state,
                                COMMANDS=commands_dir,
                                SYSTEM_LAUNCH_DIR=system_daemons,
                            ), patch.object(INSTALLER.subprocess, "run", side_effect=overlap_plain_install), \
                                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                                    patch_synthetic_account(501), \
                                    patch.object(sys, "argv", ["install.py"]), \
                                    patch.object(sys, "platform", "darwin"), \
                                    contextlib.redirect_stdout(io.StringIO()):
                                INSTALLER.main()
                        except RuntimeError as error:
                            plain_overlap_errors.append(error)
                        finally:
                            current_build = previous_build
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if "bootstrap" in cmd and "system" in cmd:
                    binary_at_bootstrap = binary_path.read_bytes()
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands_dir,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ), patch.object(INSTALLER.subprocess, "run", side_effect=overlap_plain_install), \
                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                    patch_synthetic_account(501), \
                    patch.object(sys, "argv", ["install.py", "--system-daemon"]), \
                    patch.object(sys, "platform", "darwin"), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()
            self.assertEqual(len(plain_overlap_errors), 1)
            self.assertIn("handoff", str(plain_overlap_errors[0]).lower())
            self.assertEqual(binary_at_bootstrap, b"build-A")
            self.assertEqual(binary_path.read_bytes(), b"build-A")
            self.assertEqual(previous_path.read_bytes(), b"orig-bin")
            self.assertTrue(daemon_plist.exists())
            parsed_daemon = plistlib.loads(daemon_plist.read_bytes())
            self.assertEqual(parsed_daemon["UserName"], "mini")
            self.assertEqual(parsed_daemon["GroupName"], "staff")
            self.assertFalse(user_plist.exists())

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if daemon_plist.exists():
                    daemon_plist.unlink()
                backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
                if backup_plist.exists():
                    backup_plist.unlink()
                staged_plist.write_text(plistlib.dumps(service).decode())
                system_loaded = False
                gui_loaded = True
                seen = []

                def register_then_error(cmd, **kwargs):
                    nonlocal system_loaded, gui_loaded
                    seen.append(cmd)
                    if cmd[:2] == ["sudo", "install"]:
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                        gui_loaded = False
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                    if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                    if "bootstrap" in cmd and "system" in cmd:
                        system_loaded = True
                        raise subprocess.CalledProcessError(5, cmd)
                    return subprocess.CompletedProcess(cmd, 0)

                if mode == "install":
                    with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(INSTALLER.subprocess, "run", side_effect=register_then_error), \
                            patch.object(INSTALLER.os, "getuid", return_value=501), \
                            patch.object(INSTALLER.os, "geteuid", return_value=501):
                        with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                            INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                        self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
                else:
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=register_then_error), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                            HUBCTL.main()
                        self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
                self.assertTrue(daemon_plist.exists(), mode)
                self.assertFalse(user_plist.exists(), mode)
                self.assertTrue(backup_plist.exists(), mode)
                self.assertNotIn(["launchctl", "bootstrap", "gui/501", str(user_plist)], seen)

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if daemon_plist.exists():
                    daemon_plist.unlink()
                backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
                if backup_plist.exists():
                    backup_plist.unlink()
                staged_plist.write_text(plistlib.dumps(service).decode())
                rollback_probe_failed = False
                gui_loaded = True

                def fail_bootstrap_and_probe(cmd, **kwargs):
                    nonlocal rollback_probe_failed, gui_loaded
                    if cmd[:2] == ["sudo", "install"]:
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                        gui_loaded = False
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                    if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                        if rollback_probe_failed:
                            return subprocess.CompletedProcess(cmd, 1)
                        return subprocess.CompletedProcess(cmd, 113)
                    if "bootstrap" in cmd and "system" in cmd:
                        rollback_probe_failed = True
                        raise subprocess.CalledProcessError(5, cmd)
                    return subprocess.CompletedProcess(cmd, 0)

                if mode == "install":
                    with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(INSTALLER.subprocess, "run", side_effect=fail_bootstrap_and_probe), \
                            patch.object(INSTALLER.os, "getuid", return_value=501), \
                            patch.object(INSTALLER.os, "geteuid", return_value=501):
                        with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                            INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                        self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
                else:
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=fail_bootstrap_and_probe), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                            HUBCTL.main()
                        self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
                self.assertTrue(daemon_plist.exists(), mode)
                self.assertFalse(user_plist.exists(), mode)
                self.assertTrue(backup_plist.exists(), mode)

            for mode in ("install", "hubctl"):
                for system_probe_code in (0, 1):
                    user_plist.write_text("active user proxy agent")
                    if daemon_plist.exists():
                        daemon_plist.unlink()
                    backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
                    if backup_plist.exists():
                        backup_plist.unlink()
                    staged_plist.write_text(plistlib.dumps(service).decode())
                    gui_loaded = True
                    seen = []

                    def fail_copy_with_orphan_system(cmd, **kwargs):
                        nonlocal gui_loaded
                        seen.append(cmd)
                        if cmd[:2] == ["sudo", "install"]:
                            raise subprocess.CalledProcessError(1, cmd)
                        if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                            gui_loaded = False
                            return subprocess.CompletedProcess(cmd, 0)
                        if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                            return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                        if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                            return subprocess.CompletedProcess(cmd, system_probe_code)
                        return subprocess.CompletedProcess(cmd, 0)

                    if mode == "install":
                        with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(INSTALLER.subprocess, "run", side_effect=fail_copy_with_orphan_system), \
                                patch.object(INSTALLER.os, "getuid", return_value=501), \
                                patch.object(INSTALLER.os, "geteuid", return_value=501):
                            with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                                INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                            self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
                    else:
                        with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(HUBCTL.subprocess, "run", side_effect=fail_copy_with_orphan_system), \
                                patch.object(HUBCTL.os, "getuid", return_value=501), \
                                patch.object(HUBCTL.os, "geteuid", return_value=501), \
                                patch.object(sys, "argv", ["hubctl", "start"]):
                            with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                                HUBCTL.main()
                            self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
                    self.assertFalse(daemon_plist.exists(), (mode, system_probe_code))
                    self.assertFalse(user_plist.exists(), (mode, system_probe_code))
                    self.assertTrue(backup_plist.exists(), (mode, system_probe_code))
                    self.assertIn(["sudo", "launchctl", "print", "system/" + HUBCTL.LABEL], seen, (mode, system_probe_code))
                    self.assertNotIn(["launchctl", "bootstrap", "gui/501", str(user_plist)], seen, (mode, system_probe_code))

    def test_failed_park_move_reloads_stopped_agent_or_reports_incomplete_rollback(self):
        """[control:boot-park-rollback]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            logs = state / "logs"
            for directory in (config, state, logs, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                logs,
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )
            user_plist = user_agents / (INSTALLER.LABEL + ".plist")
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if backup_plist.exists():
                    backup_plist.unlink()
                staged_plist.write_text(plistlib.dumps(service).decode())
                seen = []
                gui_loaded = True

                def ok_run(cmd, **kwargs):
                    nonlocal gui_loaded
                    seen.append(cmd)
                    if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                        gui_loaded = False
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                    if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 113)
                    return subprocess.CompletedProcess(cmd, 0)

                with deny_fs_access(paths=(user_plist,), deny_replace=True):
                    if mode == "install":
                        with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(INSTALLER.subprocess, "run", side_effect=ok_run), \
                                patch.object(INSTALLER.os, "getuid", return_value=501), \
                                patch.object(INSTALLER.os, "geteuid", return_value=501):
                            with self.assertRaises(PermissionError):
                                INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                    else:
                        with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(HUBCTL.subprocess, "run", side_effect=ok_run), \
                                patch.object(HUBCTL.os, "getuid", return_value=501), \
                                patch.object(HUBCTL.os, "geteuid", return_value=501), \
                                patch.object(sys, "argv", ["hubctl", "start"]):
                            with self.assertRaises(PermissionError):
                                HUBCTL.main()
                self.assertTrue(user_plist.exists(), mode)
                self.assertFalse(daemon_plist.exists(), mode)
                self.assertFalse(backup_plist.exists(), mode)
                self.assertIn(["sudo", "launchctl", "print", "system/" + INSTALLER.LABEL], seen)
                self.assertIn(["launchctl", "enable", "user/501/" + INSTALLER.LABEL], seen)
            self.assertIn(["launchctl", "bootstrap", "gui/501", str(user_plist)], seen)
            self.assertLess(
                seen.index(["launchctl", "enable", "user/501/" + INSTALLER.LABEL]),
                seen.index(["launchctl", "bootstrap", "gui/501", str(user_plist)]),
            )

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if backup_plist.exists():
                    backup_plist.unlink()
                staged_plist.write_text(plistlib.dumps(service).decode())
                gui_dir_locked = False
                gui_loaded = True

                def lock_gui_after_bootout(cmd, **kwargs):
                    nonlocal gui_dir_locked, gui_loaded
                    if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 113)
                    if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                    if "bootout" in cmd:
                        gui_loaded = False
                        gui_dir_locked = True
                    return subprocess.CompletedProcess(cmd, 0)

                with deny_fs_access(
                    directories=(user_agents,),
                    deny_stat=True,
                    deny_replace=True,
                    active=lambda: gui_dir_locked,
                ):
                    if mode == "install":
                        with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(INSTALLER.subprocess, "run", side_effect=lock_gui_after_bootout), \
                                patch.object(INSTALLER.os, "getuid", return_value=501), \
                                patch.object(INSTALLER.os, "geteuid", return_value=501):
                            with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                                INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                            self.assertIsInstance(ctx.exception.__cause__, PermissionError)
                    else:
                        with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(HUBCTL.subprocess, "run", side_effect=lock_gui_after_bootout), \
                                patch.object(HUBCTL.os, "getuid", return_value=501), \
                                patch.object(HUBCTL.os, "geteuid", return_value=501), \
                                patch.object(sys, "argv", ["hubctl", "start"]):
                            with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                                HUBCTL.main()
                            self.assertIsInstance(ctx.exception.__cause__, PermissionError)
                self.assertTrue(user_plist.exists(), mode)
                self.assertFalse(daemon_plist.exists(), mode)
                self.assertFalse(backup_plist.exists(), mode)

    def test_hubctl_start_retry_finishes_pending_tailscale_cleanup_without_double_bootstrap(self):
        """[control:boot-retry-cleanup]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config, state, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            staged_plist.write_text(plistlib.dumps({"Label": HUBCTL.LABEL, "WorkingDirectory": str(state)}).decode())
            user_plist = user_agents / (HUBCTL.LABEL + ".plist")
            user_plist.write_text("active user proxy agent")
            (system_daemons / "homebrew.mxcl.tailscale.plist").write_text("legacy brew tailscaled")
            ts_agent = user_agents / (HUBCTL.LABEL + ".tailscale.plist")
            ts_agent.write_text("legacy tailscale app agent")

            system_loaded = False
            gui_loaded = True
            ts_bootout_attempts = 0
            retry_commands = []

            def fake_run(cmd, **kwargs):
                nonlocal system_loaded, gui_loaded, ts_bootout_attempts
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                if "bootstrap" in cmd and "system" in cmd:
                    if system_loaded:
                        raise subprocess.CalledProcessError(5, cmd)
                    system_loaded = True
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL + ".tailscale"]:
                    ts_bootout_attempts += 1
                    if ts_bootout_attempts == 1:
                        raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaises(subprocess.CalledProcessError):
                    HUBCTL.main()
            self.assertTrue(system_loaded)
            self.assertTrue(ts_agent.exists())

            def record_retry(cmd, **kwargs):
                retry_commands.append(cmd)
                return fake_run(cmd, **kwargs)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=record_retry), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()

            self.assertFalse(ts_agent.exists())
            self.assertFalse(any("bootstrap" in cmd for cmd in retry_commands), retry_commands)

    def test_unreadable_or_corrupt_system_plist_fails_closed_instead_of_falling_back_to_gui(self):
        """[control:boot-plist-errors]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            commands = home / ".local/bin"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config / "static", state, commands, user_agents, system_daemons):
                directory.mkdir(parents=True, exist_ok=True)
            (config / "config.yaml").write_text("existing\n")
            (config / "secrets.json").write_text(json.dumps({"api_key": "k", "management_key": "m"}))
            (config / "static/management.html").write_text("panel")
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            daemon_plist.write_text("not valid xml")

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ):
                with self.assertRaises(plistlib.InvalidFileException):
                    INSTALLER.is_system_daemon_for_state(daemon_plist, state)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons):
                with self.assertRaises(plistlib.InvalidFileException):
                    HUBCTL.service_target()

            daemon_plist.write_text('<?xml version="1.0"?><plist><broken')
            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ):
                with self.assertRaises(xml.parsers.expat.ExpatError):
                    INSTALLER.is_system_daemon_for_state(daemon_plist, state)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons):
                with self.assertRaises(xml.parsers.expat.ExpatError):
                    HUBCTL.service_target()

            daemon_plist.write_text(plistlib.dumps({"Label": INSTALLER.LABEL, "WorkingDirectory": str(state)}).decode())
            with deny_fs_access(paths=(daemon_plist,), deny_read=True):
                with patch.multiple(
                    INSTALLER,
                    USER_DIR=home,
                    CONFIG=config,
                    STATE=state,
                    COMMANDS=commands,
                    SYSTEM_LAUNCH_DIR=system_daemons,
                ):
                    with self.assertRaises(PermissionError):
                        INSTALLER.is_system_daemon_for_state(daemon_plist, state)

                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons):
                    with self.assertRaises(PermissionError):
                        HUBCTL.service_target()

            user_plist = user_agents / (INSTALLER.LABEL + ".plist")
            backup_plist = state / INSTALLER.BACKUP_USER_PLIST_NAME
            (system_daemons / "sh.brew.tailscale.plist").write_text("tailscaled daemon")

            def build_only_run(cmd, **kwargs):
                executed.append(cmd)
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                return subprocess.CompletedProcess(cmd, 0)

            def fake_check_output(cmd, **kwargs):
                if cmd[0] == "/usr/bin/xcrun":
                    return "/sdk\n"
                if cmd[1] == "describe":
                    return "v8.1.23\n"
                return "deadbeef\n"

            for payload, expected_error, deny_read in (
                ('<?xml version="1.0"?><plist><broken', xml.parsers.expat.ExpatError, False),
                ("not valid xml", plistlib.InvalidFileException, False),
                (plistlib.dumps({"Label": INSTALLER.LABEL}).decode(), ValueError, False),
                (plistlib.dumps({"Label": INSTALLER.LABEL, "WorkingDirectory": "/other/state"}).decode(), ValueError, False),
                (plistlib.dumps({"Label": "com.example.other", "WorkingDirectory": str(state)}).decode(), ValueError, False),
                (plistlib.dumps({"Label": INSTALLER.LABEL, "WorkingDirectory": str(state)}).decode(), PermissionError, True),
            ):
                user_plist.write_text("active user proxy agent")
                if backup_plist.exists():
                    backup_plist.unlink()
                daemon_plist.write_text(payload)
                executed = []
                read_guard = deny_fs_access(paths=(daemon_plist,), deny_read=True) if deny_read else contextlib.nullcontext()
                with read_guard:
                    for argv in (["install.py"], ["install.py", "--system-daemon"]):
                        executed.clear()
                        with patch.multiple(
                            INSTALLER,
                            USER_DIR=home,
                            CONFIG=config,
                            STATE=state,
                            COMMANDS=commands,
                            SYSTEM_LAUNCH_DIR=system_daemons,
                        ), patch.object(INSTALLER.subprocess, "run", side_effect=build_only_run), \
                                patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                                patch_synthetic_account(501), \
                                patch.object(sys, "argv", argv), \
                                patch.object(sys, "platform", "darwin"), \
                                contextlib.redirect_stdout(io.StringIO()):
                            with self.assertRaises(expected_error):
                                INSTALLER.main()
                        self.assertTrue(user_plist.exists())
                        self.assertFalse(backup_plist.exists())
                        self.assertFalse(
                            any("bootout" in cmd or "bootstrap" in cmd or "kickstart" in cmd or "install" in cmd for cmd in executed),
                            executed,
                        )
                    user_plist.unlink()
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons):
                        with self.assertRaises(expected_error):
                            HUBCTL.service_target()
                    user_plist.write_text("active user proxy agent")
                self.assertEqual(daemon_plist.read_text(), payload)

    def test_interrupted_handoff_before_enable_never_leaves_both_autoload_plists(self):
        """[control:boot-interrupted-handoff]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config, state, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                state / "logs",
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )

            gui_loaded = True

            def interrupt_on_enable(cmd, **kwargs):
                nonlocal gui_loaded
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if "enable" in cmd:
                    raise KeyboardInterrupt("simulated power cut before enable")
                return subprocess.CompletedProcess(cmd, 0)

            user_plist = user_agents / (INSTALLER.LABEL + ".plist")
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            user_plist.write_text("active user proxy agent")
            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=interrupt_on_enable), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                with self.assertRaises(KeyboardInterrupt):
                    INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
            self.assertTrue(daemon_plist.exists())
            self.assertFalse(user_plist.exists())
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons):
                self.assertEqual(HUBCTL.service_target(), ("system", daemon_plist))

            daemon_plist.unlink()
            user_plist.write_text("active user proxy agent")
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            staged_plist.write_text(plistlib.dumps(service).decode())
            gui_loaded = True
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=interrupt_on_enable), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaises(KeyboardInterrupt):
                    HUBCTL.main()
            self.assertTrue(daemon_plist.exists())
            self.assertFalse(user_plist.exists())
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons):
                self.assertEqual(HUBCTL.service_target(), ("system", daemon_plist))

            daemon_plist.unlink()
            user_plist.write_text("active user proxy agent")
            staged_plist.write_text(plistlib.dumps(service).decode())
            gui_loaded = True

            def fail_after_copy(cmd, **kwargs):
                nonlocal gui_loaded
                if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fail_after_copy), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaises(subprocess.CalledProcessError):
                    HUBCTL.main()
            self.assertTrue(daemon_plist.exists())
            self.assertFalse(user_plist.exists())
            self.assertTrue((state / HUBCTL.BACKUP_USER_PLIST_NAME).exists())

            daemon_plist.unlink()
            (state / HUBCTL.BACKUP_USER_PLIST_NAME).unlink()
            if staged_plist.exists():
                staged_plist.unlink()
            user_plist.write_text("active user proxy agent")
            gui_loaded = True

            def interrupt_before_copy(cmd, **kwargs):
                nonlocal gui_loaded
                if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[:2] == ["sudo", "install"]:
                    raise KeyboardInterrupt("simulated power cut before system copy")
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=interrupt_before_copy), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                with self.assertRaises(KeyboardInterrupt):
                    INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
            self.assertFalse(daemon_plist.exists())
            self.assertFalse(user_plist.exists())
            self.assertTrue((state / HUBCTL.BACKUP_USER_PLIST_NAME).exists())
            self.assertTrue(staged_plist.exists())

            recovered = []

            def recover_run(cmd, **kwargs):
                recovered.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=recover_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertTrue(daemon_plist.exists())
            self.assertFalse(user_plist.exists())
            self.assertFalse((state / HUBCTL.BACKUP_USER_PLIST_NAME).exists())
            self.assertFalse(staged_plist.exists())
            self.assertIn(["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)], recovered)

    def test_binary_system_and_staged_plists_complete_handoff_and_updates(self):
        """[control:boot-binary-plist]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            logs = state / "logs"
            for directory in (config, state, logs, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                logs,
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )
            binary_plist = plistlib.dumps(service, fmt=plistlib.FMT_BINARY)
            user_plist = user_agents / (HUBCTL.LABEL + ".plist")
            daemon_plist = system_daemons / (HUBCTL.LABEL + ".plist")
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            user_plist.write_text("active user proxy agent")
            staged_plist.write_bytes(binary_plist)
            commands = []
            gui_loaded = True

            def ok_run(cmd, **kwargs):
                nonlocal gui_loaded
                commands.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=ok_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertTrue(daemon_plist.exists())
            self.assertFalse(user_plist.exists())
            self.assertFalse(staged_plist.exists())
            self.assertEqual(plistlib.loads(daemon_plist.read_bytes()), service)
            self.assertIn(["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)], commands)

            daemon_plist.write_bytes(binary_plist)
            commands.clear()

            def loaded_run(cmd, **kwargs):
                commands.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(INSTALLER.subprocess, "run", side_effect=loaded_run), \
                    patch.object(INSTALLER.os, "getuid", return_value=501), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
            self.assertEqual(plistlib.loads(daemon_plist.read_bytes()), service)
            self.assertIn(["sudo", "launchctl", "kickstart", "-k", "system/" + INSTALLER.LABEL], commands)

            old_service = dict(service, KeepAlive=False)
            backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
            for trigger in ("copy_fail", "login_during_move"):
                user_plist.write_text("active user proxy agent")
                daemon_plist.write_bytes(plistlib.dumps(old_service))
                if backup_plist.exists():
                    backup_plist.unlink()
                staged_plist.write_bytes(binary_plist)
                gui_loaded = trigger == "copy_fail"
                system_loaded = False
                fail_first_copy = trigger == "copy_fail"
                retry_commands = []

                def staged_retry_run(cmd, **kwargs):
                    nonlocal gui_loaded, system_loaded, fail_first_copy
                    retry_commands.append(cmd)
                    if cmd[:2] == ["sudo", "install"]:
                        if fail_first_copy:
                            fail_first_copy = False
                            raise subprocess.CalledProcessError(1, cmd)
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                        gui_loaded = False
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                    if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                    if "bootstrap" in cmd and "system" in cmd:
                        system_loaded = True
                        return subprocess.CompletedProcess(cmd, 0)
                    return subprocess.CompletedProcess(cmd, 0)

                orig_park = HUBCTL.park_user_plist

                def park_with_login(src, dst):
                    nonlocal gui_loaded
                    if trigger == "login_during_move":
                        gui_loaded = True
                    return orig_park(src, dst)

                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(HUBCTL.subprocess, "run", side_effect=staged_retry_run), \
                        patch.object(HUBCTL, "park_user_plist", side_effect=park_with_login), \
                        patch.object(HUBCTL.os, "getuid", return_value=501), \
                        patch.object(HUBCTL.os, "geteuid", return_value=501), \
                        patch.object(sys, "argv", ["hubctl", "start"]):
                    expected_exc = subprocess.CalledProcessError if trigger == "copy_fail" else RuntimeError
                    with self.assertRaises(expected_exc):
                        HUBCTL.main()
                self.assertFalse(user_plist.exists(), trigger)
                self.assertTrue(backup_plist.exists(), trigger)
                self.assertTrue(staged_plist.exists(), trigger)
                self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["KeepAlive"], False, trigger)

                retry_commands.clear()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(HUBCTL.subprocess, "run", side_effect=staged_retry_run), \
                        patch.object(HUBCTL.os, "getuid", return_value=501), \
                        patch.object(HUBCTL.os, "geteuid", return_value=501), \
                        patch.object(sys, "argv", ["hubctl", "start"]):
                    HUBCTL.main()
                self.assertEqual(daemon_plist.read_bytes(), binary_plist, trigger)
                self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["KeepAlive"], True, trigger)
                self.assertFalse(staged_plist.exists(), trigger)
                self.assertFalse(backup_plist.exists(), trigger)
                self.assertTrue(system_loaded, trigger)
                self.assertFalse(gui_loaded, trigger)
                self.assertIn(["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)], retry_commands, trigger)

            daemon_plist.write_bytes(plistlib.dumps(old_service))
            staged_plist.write_bytes(binary_plist)
            system_loaded = True
            gui_loaded = False
            reload_commands = []

            def loaded_staged_run(cmd, **kwargs):
                nonlocal system_loaded
                reload_commands.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                if cmd[-2:] == ["bootout", "system/" + HUBCTL.LABEL]:
                    system_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if "bootstrap" in cmd and "system" in cmd:
                    system_loaded = True
                    return subprocess.CompletedProcess(cmd, 0)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=loaded_staged_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertEqual(daemon_plist.read_bytes(), binary_plist)
            self.assertFalse(staged_plist.exists())
            self.assertIn(["sudo", "launchctl", "bootout", "system/" + HUBCTL.LABEL], reload_commands)
            self.assertIn(["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)], reload_commands)

            user_plist.write_text("active user proxy agent")
            daemon_plist.unlink()
            if backup_plist.exists():
                backup_plist.unlink()
            if staged_plist.exists():
                staged_plist.unlink()
            INSTALLER.install_system_daemon(old_service, user_agents, system_launch_dir=system_daemons, start=False, state_dir=state)
            self.assertTrue(staged_plist.exists())
            gui_loaded = True
            system_loaded = False

            def cut_before_enable_run(cmd, **kwargs):
                nonlocal gui_loaded
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if "enable" in cmd:
                    raise KeyboardInterrupt("cut before enable")
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=cut_before_enable_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                with self.assertRaises(KeyboardInterrupt):
                    HUBCTL.main()
            self.assertFalse(user_plist.exists())
            self.assertTrue(daemon_plist.exists())
            self.assertTrue(staged_plist.exists())
            self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["KeepAlive"], False)

            with patch.object(INSTALLER.subprocess, "run", side_effect=loaded_staged_run), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=False, state_dir=state)
            self.assertEqual(plistlib.loads(staged_plist.read_bytes())["KeepAlive"], True)

            reload_commands.clear()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=loaded_staged_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["KeepAlive"], True)
            self.assertFalse(staged_plist.exists())
            self.assertFalse(backup_plist.exists())
            self.assertTrue(system_loaded)

            daemon_plist.write_bytes(plistlib.dumps(old_service))
            system_loaded = True
            with patch.object(INSTALLER.subprocess, "run", side_effect=loaded_staged_run), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501):
                INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=False, state_dir=state)
            self.assertTrue(staged_plist.exists())
            self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["KeepAlive"], False)
            reload_commands.clear()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=loaded_staged_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["KeepAlive"], True)
            self.assertFalse(staged_plist.exists())
            self.assertIn(["sudo", "launchctl", "bootout", "system/" + HUBCTL.LABEL], reload_commands)
            self.assertIn(["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)], reload_commands)

            for interruption in ("cut_before_enable", "registered_bootstrap_error"):
                service_30 = dict(service, ThrottleInterval=30)
                service_20 = dict(service, ThrottleInterval=20)
                service_10 = dict(service, ThrottleInterval=10)
                daemon_plist.write_bytes(plistlib.dumps(service_30))
                if staged_plist.exists():
                    staged_plist.unlink()
                if backup_plist.exists():
                    backup_plist.unlink()
                if user_plist.exists():
                    user_plist.unlink()
                loaded_throttle = 30
                interrupt_pending = True

                def refresh_stage_run(cmd, **kwargs):
                    nonlocal loaded_throttle, interrupt_pending
                    if cmd[:2] == ["sudo", "install"]:
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 113)
                    if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if loaded_throttle is not None else 113)
                    if cmd[-2:] == ["bootout", "system/" + INSTALLER.LABEL]:
                        loaded_throttle = None
                        return subprocess.CompletedProcess(cmd, 0)
                    if "enable" in cmd and interrupt_pending and interruption == "cut_before_enable":
                        interrupt_pending = False
                        raise KeyboardInterrupt("cut before enable")
                    if "bootstrap" in cmd and "system" in cmd:
                        loaded_throttle = plistlib.loads(daemon_plist.read_bytes())["ThrottleInterval"]
                        if interrupt_pending and interruption == "registered_bootstrap_error":
                            interrupt_pending = False
                            raise subprocess.CalledProcessError(5, cmd)
                        return subprocess.CompletedProcess(cmd, 0)
                    return subprocess.CompletedProcess(cmd, 0)

                with patch.object(INSTALLER.subprocess, "run", side_effect=refresh_stage_run), \
                        patch.object(INSTALLER.os, "geteuid", return_value=501):
                    INSTALLER.install_system_daemon(service_20, user_agents, system_launch_dir=system_daemons, start=False, state_dir=state)
                self.assertEqual(plistlib.loads(staged_plist.read_bytes())["ThrottleInterval"], 20, interruption)

                with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(INSTALLER.subprocess, "run", side_effect=refresh_stage_run), \
                        patch.object(INSTALLER.os, "getuid", return_value=501), \
                        patch.object(INSTALLER.os, "geteuid", return_value=501):
                    if interruption == "cut_before_enable":
                        with self.assertRaises(KeyboardInterrupt):
                            INSTALLER.install_system_daemon(service_10, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                            INSTALLER.install_system_daemon(service_10, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                        self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
                self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["ThrottleInterval"], 10, interruption)
                self.assertEqual(plistlib.loads(staged_plist.read_bytes())["ThrottleInterval"], 10, interruption)

                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(HUBCTL.subprocess, "run", side_effect=refresh_stage_run), \
                        patch.object(HUBCTL.os, "getuid", return_value=501), \
                        patch.object(HUBCTL.os, "geteuid", return_value=501), \
                        patch.object(sys, "argv", ["hubctl", "start"]):
                    HUBCTL.main()
                self.assertEqual(plistlib.loads(daemon_plist.read_bytes())["ThrottleInterval"], 10, interruption)
                self.assertFalse(staged_plist.exists(), interruption)
                self.assertEqual(loaded_throttle, 10, interruption)

    def test_gui_login_before_park_aborts_handoff_and_restores_user_plist(self):
        """[control:boot-login-race]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            logs = state / "logs"
            for directory in (config, state, logs, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                logs,
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )
            user_plist = user_agents / (INSTALLER.LABEL + ".plist")
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if daemon_plist.exists():
                    daemon_plist.unlink()
                if backup_plist.exists():
                    backup_plist.unlink()
                if staged_plist.exists():
                    staged_plist.unlink()
                if mode == "hubctl":
                    staged_plist.write_text(plistlib.dumps(service).decode())
                gui_logged_in = False
                seen = []

                def login_before_park_run(cmd, **kwargs):
                    seen.append(cmd)
                    if cmd[:2] == ["sudo", "install"]:
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_logged_in else 112)
                    if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 113)
                    return subprocess.CompletedProcess(cmd, 0)

                orig_park = INSTALLER.park_user_plist if mode == "install" else HUBCTL.park_user_plist

                def park_after_login(u, b):
                    nonlocal gui_logged_in
                    gui_logged_in = True
                    return orig_park(u, b)

                if mode == "install":
                    with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(INSTALLER.subprocess, "run", side_effect=login_before_park_run), \
                            patch.object(INSTALLER, "park_user_plist", side_effect=park_after_login), \
                            patch.object(INSTALLER.os, "getuid", return_value=501), \
                            patch.object(INSTALLER.os, "geteuid", return_value=501):
                        with self.assertRaisesRegex(RuntimeError, "active"):
                            INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                else:
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=login_before_park_run), \
                            patch.object(HUBCTL, "park_user_plist", side_effect=park_after_login), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        with self.assertRaisesRegex(RuntimeError, "active"):
                            HUBCTL.main()
                self.assertTrue(user_plist.exists(), mode)
                self.assertFalse(daemon_plist.exists(), mode)
                self.assertFalse(backup_plist.exists(), mode)
                self.assertFalse(any("bootstrap" in cmd or "install" in cmd for cmd in seen), (mode, seen))

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if daemon_plist.exists():
                    daemon_plist.unlink()
                if backup_plist.exists():
                    backup_plist.unlink()
                if staged_plist.exists():
                    staged_plist.unlink()
                if mode == "hubctl":
                    staged_plist.write_text(plistlib.dumps(service).decode())
                gui_disabled = False
                gui_loaded = False
                seen = []

                def disable_blocks_login_run(cmd, **kwargs):
                    nonlocal gui_disabled
                    seen.append(cmd)
                    if cmd == ["launchctl", "disable", "user/501/" + INSTALLER.LABEL]:
                        gui_disabled = True
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd == ["launchctl", "enable", "user/501/" + INSTALLER.LABEL]:
                        gui_disabled = False
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 112)
                    if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 1)
                    return subprocess.CompletedProcess(cmd, 0)

                orig_park = INSTALLER.park_user_plist if mode == "install" else HUBCTL.park_user_plist

                def login_and_interrupt_after_park(u, b):
                    nonlocal gui_loaded
                    if not gui_disabled:
                        gui_loaded = True
                    orig_park(u, b)
                    raise KeyboardInterrupt("interrupted right after park")

                if mode == "install":
                    with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(INSTALLER.subprocess, "run", side_effect=disable_blocks_login_run), \
                            patch.object(INSTALLER, "park_user_plist", side_effect=login_and_interrupt_after_park), \
                            patch.object(INSTALLER.os, "getuid", return_value=501), \
                            patch.object(INSTALLER.os, "geteuid", return_value=501):
                        with self.assertRaises(KeyboardInterrupt):
                            INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                else:
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=disable_blocks_login_run), \
                            patch.object(HUBCTL, "park_user_plist", side_effect=login_and_interrupt_after_park), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        with self.assertRaises(KeyboardInterrupt):
                            HUBCTL.main()
                self.assertIn(["launchctl", "disable", "user/501/" + INSTALLER.LABEL], seen, mode)
                self.assertTrue(gui_disabled, mode)
                self.assertFalse(gui_loaded, mode)

            for mode in ("install", "hubctl"):
                user_plist.write_text("active user proxy agent")
                if daemon_plist.exists():
                    daemon_plist.unlink()
                if backup_plist.exists():
                    backup_plist.unlink()
                if staged_plist.exists():
                    staged_plist.unlink()
                if mode == "hubctl":
                    staged_plist.write_text(plistlib.dumps(service).decode())
                gui_probes = 0
                seen = []

                def fail_post_park_probe(cmd, **kwargs):
                    nonlocal gui_probes
                    seen.append(cmd)
                    if cmd[:2] == ["sudo", "install"]:
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                        gui_probes += 1
                        return subprocess.CompletedProcess(cmd, 0 if gui_probes == 1 else 1)
                    if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                        return subprocess.CompletedProcess(cmd, 113)
                    return subprocess.CompletedProcess(cmd, 0)

                if mode == "install":
                    with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(INSTALLER.subprocess, "run", side_effect=fail_post_park_probe), \
                            patch.object(INSTALLER.os, "getuid", return_value=501), \
                            patch.object(INSTALLER.os, "geteuid", return_value=501):
                        with self.assertRaises(subprocess.CalledProcessError):
                            INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                else:
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=fail_post_park_probe), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        with self.assertRaises(subprocess.CalledProcessError):
                            HUBCTL.main()
                self.assertTrue(user_plist.exists(), mode)
                self.assertFalse(daemon_plist.exists(), mode)
                self.assertFalse(backup_plist.exists(), mode)
                self.assertFalse(any("bootstrap" in cmd or "install" in cmd for cmd in seen), (mode, seen))

            for mode in ("install", "hubctl"):
                for with_staged in (False, True):
                    user_plist.write_text("active user proxy agent")
                    daemon_plist.write_text(plistlib.dumps(service).decode())
                    if backup_plist.exists():
                        backup_plist.unlink()
                    if staged_plist.exists():
                        staged_plist.unlink()
                    if with_staged:
                        staged_plist.write_text(plistlib.dumps(service).decode())
                    gui_loaded = False
                    system_loaded = False

                    def dual_plist_login_run(cmd, **kwargs):
                        nonlocal gui_loaded, system_loaded
                        if cmd[:2] == ["sudo", "install"]:
                            shutil.copy2(cmd[-2], cmd[-1])
                            return subprocess.CompletedProcess(cmd, 0)
                        if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                            gui_loaded = False
                            return subprocess.CompletedProcess(cmd, 0)
                        if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                            return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 112)
                        if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                            return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                        if "bootstrap" in cmd and "system" in cmd:
                            system_loaded = True
                            return subprocess.CompletedProcess(cmd, 0)
                        return subprocess.CompletedProcess(cmd, 0)

                    orig_park = INSTALLER.park_user_plist if mode == "install" else HUBCTL.park_user_plist

                    def park_after_dual_login(u, b):
                        nonlocal gui_loaded
                        gui_loaded = True
                        return orig_park(u, b)

                    if mode == "install":
                        with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(INSTALLER.subprocess, "run", side_effect=dual_plist_login_run), \
                                patch.object(INSTALLER, "park_user_plist", side_effect=park_after_dual_login), \
                                patch.object(INSTALLER.os, "getuid", return_value=501), \
                                patch.object(INSTALLER.os, "geteuid", return_value=501):
                            with self.assertRaisesRegex(RuntimeError, "active"):
                                INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                    else:
                        with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                                patch.object(HUBCTL.subprocess, "run", side_effect=dual_plist_login_run), \
                                patch.object(HUBCTL, "park_user_plist", side_effect=park_after_dual_login), \
                                patch.object(HUBCTL.os, "getuid", return_value=501), \
                                patch.object(HUBCTL.os, "geteuid", return_value=501), \
                                patch.object(sys, "argv", ["hubctl", "start"]):
                            with self.assertRaisesRegex(RuntimeError, "active"):
                                HUBCTL.main()
                    self.assertTrue(gui_loaded, (mode, with_staged))
                    self.assertFalse(system_loaded, (mode, with_staged))
                    self.assertTrue(backup_plist.exists(), (mode, with_staged))

                    def fail_retry_bootout(cmd, **kwargs):
                        if cmd[-2:] == ["bootout", "gui/501/" + HUBCTL.LABEL]:
                            raise subprocess.CalledProcessError(1, cmd)
                        return dual_plist_login_run(cmd, **kwargs)

                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=fail_retry_bootout), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        with self.assertRaises(subprocess.CalledProcessError):
                            HUBCTL.main()
                    self.assertTrue(gui_loaded, (mode, with_staged))
                    self.assertFalse(system_loaded, (mode, with_staged))
                    self.assertTrue(backup_plist.exists(), (mode, with_staged))

                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=dual_plist_login_run), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        HUBCTL.main()
                    self.assertFalse(gui_loaded, (mode, with_staged))
                    self.assertTrue(system_loaded, (mode, with_staged))
                    self.assertFalse(backup_plist.exists(), (mode, with_staged))

    def test_first_install_system_daemon_no_start_stages_in_state_without_boot_plist(self):
        """[control:boot-first-no-start]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            commands = home / ".local/bin"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config / "static", state, commands, user_agents, system_daemons):
                directory.mkdir(parents=True, exist_ok=True)
            (config / "config.yaml").write_text("existing\n")
            (config / "secrets.json").write_text(json.dumps({"api_key": "k", "management_key": "m"}))
            (config / "static/management.html").write_text("panel")
            (system_daemons / "sh.brew.tailscale.plist").write_text("tailscaled daemon")
            executed = []

            def fake_run(cmd, **kwargs):
                executed.append(cmd)
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if len(cmd) >= 2 and cmd[-2] == "print":
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            def fake_check_output(cmd, **kwargs):
                if cmd[0] == "/usr/bin/xcrun":
                    return "/sdk\n"
                if cmd[1] == "describe":
                    return "v8.1.23\n"
                return "deadbeef\n"

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ), patch.object(INSTALLER.subprocess, "run", side_effect=fake_run), \
                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                    patch_synthetic_account(501), \
                    patch.object(sys, "argv", ["install.py", "--system-daemon", "--no-start"]), \
                    patch.object(sys, "platform", "darwin"), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()

            staged_plist = state / INSTALLER.STAGED_SYSTEM_PLIST_NAME
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            self.assertTrue(staged_plist.exists())
            parsed_staged = plistlib.loads(staged_plist.read_bytes())
            self.assertEqual(parsed_staged["UserName"], "mini")
            self.assertEqual(parsed_staged["GroupName"], "staff")
            self.assertFalse(daemon_plist.exists())
            self.assertFalse((user_agents / (INSTALLER.LABEL + ".plist")).exists())
            self.assertFalse(any(cmd[:2] == ["sudo", "install"] or "launchctl" in cmd for cmd in executed), executed)

            executed.clear()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertTrue(daemon_plist.exists())
            self.assertFalse(staged_plist.exists())
            self.assertIn(["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)], executed)

    def test_inaccessible_launchd_directory_fails_closed_on_park_and_rollback(self):
        """[control:boot-strict-exists]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config, state, user_agents, system_daemons):
                directory.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            service = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                state / "logs",
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )
            user_plist = user_agents / (INSTALLER.LABEL + ".plist")
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            user_plist.write_text("active user proxy agent")
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            staged_plist.write_text(plistlib.dumps(service).decode())
            executed = []

            def ok_run(cmd, **kwargs):
                executed.append(cmd)
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                return subprocess.CompletedProcess(cmd, 0)

            with deny_fs_access(directories=(user_agents,), deny_stat=True):
                with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(INSTALLER.subprocess, "run", side_effect=ok_run), \
                        patch.object(INSTALLER.os, "getuid", return_value=501), \
                        patch.object(INSTALLER.os, "geteuid", return_value=501):
                    with self.assertRaises(PermissionError):
                        INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                self.assertFalse(daemon_plist.exists())
                self.assertEqual(executed, [])

                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(HUBCTL.subprocess, "run", side_effect=ok_run), \
                        patch.object(HUBCTL.os, "getuid", return_value=501), \
                        patch.object(HUBCTL.os, "geteuid", return_value=501), \
                        patch.object(sys, "argv", ["hubctl", "start"]):
                    with self.assertRaises(PermissionError):
                        HUBCTL.main()
                self.assertFalse(daemon_plist.exists())
                self.assertEqual(executed, [])

            gui_loaded = True
            system_dir_locked = False

            def fail_enable_after_locking_system_dir(cmd, **kwargs):
                nonlocal gui_loaded, system_dir_locked
                if cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["bootout", "gui/501/" + INSTALLER.LABEL]:
                    gui_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[-2:] == ["print", "gui/501/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if gui_loaded else 113)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if "enable" in cmd:
                    system_dir_locked = True
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with deny_fs_access(directories=(system_daemons,), deny_stat=True, active=lambda: system_dir_locked):
                with patch.multiple(INSTALLER, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(INSTALLER.subprocess, "run", side_effect=fail_enable_after_locking_system_dir), \
                        patch.object(INSTALLER.os, "getuid", return_value=501), \
                        patch.object(INSTALLER.os, "geteuid", return_value=501):
                    with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                        INSTALLER.install_system_daemon(service, user_agents, system_launch_dir=system_daemons, start=True, state_dir=state)
                    self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
            self.assertFalse(user_plist.exists())
            self.assertTrue((state / INSTALLER.BACKUP_USER_PLIST_NAME).exists())
            daemon_plist.unlink()
            INSTALLER.restore_user_plist(user_plist, state / INSTALLER.BACKUP_USER_PLIST_NAME)
            gui_loaded = True
            system_dir_locked = False

            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            staged_plist.write_text(plistlib.dumps(service).decode())
            with deny_fs_access(directories=(system_daemons,), deny_stat=True, active=lambda: system_dir_locked):
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                        patch.object(HUBCTL.subprocess, "run", side_effect=fail_enable_after_locking_system_dir), \
                        patch.object(HUBCTL.os, "getuid", return_value=501), \
                        patch.object(HUBCTL.os, "geteuid", return_value=501), \
                        patch.object(sys, "argv", ["hubctl", "start"]):
                    with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                        HUBCTL.main()
                    self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)
            self.assertFalse(user_plist.exists())
            self.assertTrue((state / HUBCTL.BACKUP_USER_PLIST_NAME).exists())

    def test_subsequent_install_detects_system_daemon_without_recreating_user_agent(self):
        """[control:boot-system-daemon-autodetect]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            commands = home / ".local/bin"
            user_agents = home / "Library/LaunchAgents"
            system_daemons = home / "Library/LaunchDaemons"
            for directory in (config / "static", state / "logs", commands, user_agents, system_daemons):
                directory.mkdir(parents=True, exist_ok=True)
            (config / "config.yaml").write_text("existing\n")
            (config / "secrets.json").write_text(json.dumps({"api_key": "k", "management_key": "m"}))
            (config / "static/management.html").write_text("panel")
            (system_daemons / "sh.brew.tailscale.plist").write_text("tailscaled daemon")
            existing_plist = INSTALLER.build_service_plist(
                state / "bin/cli-proxy-api",
                config / "config.yaml",
                state / "logs",
                state_dir=state,
                system_daemon=True,
                home_dir=home,
            )
            daemon_plist = system_daemons / (INSTALLER.LABEL + ".plist")
            daemon_plist.write_text(plistlib.dumps(existing_plist).decode())

            executed = []

            def fake_run(cmd, **kwargs):
                executed.append(cmd)
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                elif len(cmd) >= 2 and cmd[-2] == "print" and cmd[-1].startswith("gui/"):
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            def fake_check_output(cmd, **kwargs):
                if cmd[0] == "/usr/bin/xcrun":
                    return "/sdk\n"
                if cmd[1] == "describe":
                    return "v8.1.23\n"
                return "deadbeef\n"

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ), patch.object(INSTALLER.subprocess, "run", side_effect=fake_run), \
                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["install.py"]), \
                    patch.object(sys, "platform", "darwin"), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()

            self.assertFalse((user_agents / (INSTALLER.LABEL + ".plist")).exists())
            self.assertFalse((user_agents / (INSTALLER.LABEL + ".tailscale.plist")).exists())
            self.assertNotIn(["sudo", "install"], [cmd[:2] for cmd in executed])
            self.assertEqual(executed[-1], ["sudo", "launchctl", "kickstart", "-k", "system/" + INSTALLER.LABEL])

            stale_plist = dict(existing_plist, ProgramArguments=["/old/bin/cli-proxy-api", "-config", str(config / "config.yaml")])
            daemon_plist.write_text(plistlib.dumps(stale_plist).decode())
            executed.clear()
            system_loaded = True

            def reload_changed_run(cmd, **kwargs):
                nonlocal system_loaded
                executed.append(cmd)
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                elif cmd[:2] == ["sudo", "install"]:
                    shutil.copy2(cmd[-2], cmd[-1])
                elif len(cmd) >= 2 and cmd[-2] == "print" and cmd[-1].startswith("gui/"):
                    return subprocess.CompletedProcess(cmd, 113)
                elif cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                elif cmd[-2:] == ["bootout", "system/" + INSTALLER.LABEL]:
                    system_loaded = False
                elif "bootstrap" in cmd and "system" in cmd:
                    system_loaded = True
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ), patch.object(INSTALLER.subprocess, "run", side_effect=reload_changed_run), \
                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["install.py"]), \
                    patch.object(sys, "platform", "darwin"), \
                    contextlib.redirect_stdout(io.StringIO()):
                INSTALLER.main()

            self.assertEqual(plistlib.loads(daemon_plist.read_bytes()), existing_plist)
            bootout_cmd = ["sudo", "launchctl", "bootout", "system/" + INSTALLER.LABEL]
            bootstrap_cmd = ["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)]
            self.assertIn(bootout_cmd, executed)
            self.assertIn(bootstrap_cmd, executed)
            install_idx = next(i for i, cmd in enumerate(executed) if cmd[:2] == ["sudo", "install"])
            self.assertLess(executed.index(bootout_cmd), install_idx)
            self.assertLess(install_idx, executed.index(bootstrap_cmd))
            self.assertNotIn(["sudo", "launchctl", "kickstart", "-k", "system/" + INSTALLER.LABEL], executed)

            (user_agents / (HUBCTL.LABEL + ".plist")).write_text("active user proxy agent")
            daemon_plist.write_text(plistlib.dumps(stale_plist).decode())
            staged_plist = state / HUBCTL.STAGED_SYSTEM_PLIST_NAME
            staged_plist.write_text(plistlib.dumps(existing_plist).decode())
            executed.clear()
            system_loaded = True
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=reload_changed_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["hubctl", "start"]):
                HUBCTL.main()
            self.assertEqual(plistlib.loads(daemon_plist.read_bytes()), existing_plist)
            self.assertIn(bootout_cmd, executed)
            self.assertIn(bootstrap_cmd, executed)
            install_idx = next(i for i, cmd in enumerate(executed) if cmd[:2] == ["sudo", "install"])
            self.assertLess(executed.index(bootout_cmd), install_idx)
            self.assertLess(install_idx, executed.index(bootstrap_cmd))
            self.assertNotIn(["sudo", "launchctl", "kickstart", "-k", "system/" + HUBCTL.LABEL], executed)

            for path_kind in (
                "install_copy_fail",
                "install_bootstrap_fail",
                "install_post_bootout_probe_fail",
                "hubctl_gui_copy_fail",
                "hubctl_gui_post_bootout_probe_fail",
                "hubctl_system_copy_fail",
                "hubctl_system_bootstrap_fail",
                "hubctl_system_post_bootout_probe_fail",
            ):
                daemon_plist.write_text(plistlib.dumps(stale_plist).decode())
                user_plist = user_agents / (HUBCTL.LABEL + ".plist")
                if path_kind.startswith("hubctl_gui_"):
                    user_plist.write_text("active user proxy agent")
                elif user_plist.exists():
                    user_plist.unlink()
                backup_plist = state / HUBCTL.BACKUP_USER_PLIST_NAME
                if backup_plist.exists():
                    backup_plist.unlink()
                if path_kind.startswith("hubctl_"):
                    staged_plist.write_text(plistlib.dumps(existing_plist).decode())
                elif staged_plist.exists():
                    staged_plist.unlink()
                executed.clear()
                system_loaded = True
                loaded_args = stale_plist["ProgramArguments"]
                fail_once = True
                saw_bootout = False

                def fail_update_run(cmd, **kwargs):
                    nonlocal system_loaded, loaded_args, fail_once, saw_bootout
                    executed.append(cmd)
                    if cmd[0] == "go":
                        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                        return subprocess.CompletedProcess(cmd, 0)
                    if cmd[:2] == ["sudo", "install"]:
                        if fail_once and path_kind.endswith("_copy_fail"):
                            fail_once = False
                            raise subprocess.CalledProcessError(1, cmd)
                        shutil.copy2(cmd[-2], cmd[-1])
                        return subprocess.CompletedProcess(cmd, 0)
                    if len(cmd) >= 2 and cmd[-2] == "print" and cmd[-1].startswith("gui/"):
                        return subprocess.CompletedProcess(cmd, 113)
                    if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                        if saw_bootout and fail_once and path_kind.endswith("_post_bootout_probe_fail"):
                            fail_once = False
                            return subprocess.CompletedProcess(cmd, 1)
                        return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                    if cmd[-2:] == ["bootout", "system/" + INSTALLER.LABEL]:
                        saw_bootout = True
                        system_loaded = False
                        loaded_args = None
                        return subprocess.CompletedProcess(cmd, 0)
                    if "bootstrap" in cmd and "system" in cmd:
                        if fail_once and path_kind.endswith("_bootstrap_fail"):
                            fail_once = False
                            raise subprocess.CalledProcessError(5, cmd)
                        system_loaded = True
                        loaded_args = plistlib.loads(daemon_plist.read_bytes())["ProgramArguments"]
                        return subprocess.CompletedProcess(cmd, 0)
                    return subprocess.CompletedProcess(cmd, 0)

                if path_kind.startswith("install_"):
                    with patch.multiple(
                        INSTALLER,
                        USER_DIR=home,
                        CONFIG=config,
                        STATE=state,
                        COMMANDS=commands,
                        SYSTEM_LAUNCH_DIR=system_daemons,
                    ), patch.object(INSTALLER.subprocess, "run", side_effect=fail_update_run), \
                            patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                            patch.object(INSTALLER.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["install.py"]), \
                            patch.object(sys, "platform", "darwin"), \
                            contextlib.redirect_stdout(io.StringIO()):
                        with self.assertRaises(subprocess.CalledProcessError):
                            INSTALLER.main()
                else:
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                            patch.object(HUBCTL.subprocess, "run", side_effect=fail_update_run), \
                            patch.object(HUBCTL.os, "getuid", return_value=501), \
                            patch.object(HUBCTL.os, "geteuid", return_value=501), \
                            patch.object(sys, "argv", ["hubctl", "start"]):
                        with self.assertRaises(subprocess.CalledProcessError):
                            HUBCTL.main()

                self.assertEqual(plistlib.loads(daemon_plist.read_bytes()), stale_plist, path_kind)
                self.assertTrue(system_loaded, path_kind)
                self.assertEqual(loaded_args, stale_plist["ProgramArguments"], path_kind)
                if path_kind.startswith("hubctl_"):
                    self.assertTrue(staged_plist.exists(), path_kind)

            daemon_plist.write_text(plistlib.dumps(stale_plist).decode())
            if staged_plist.exists():
                staged_plist.unlink()
            system_loaded = True

            def fail_copy_and_restore(cmd, **kwargs):
                nonlocal system_loaded
                if cmd[0] == "go":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"proxy-bin")
                    return subprocess.CompletedProcess(cmd, 0)
                if cmd[:2] == ["sudo", "install"]:
                    raise subprocess.CalledProcessError(1, cmd)
                if len(cmd) >= 2 and cmd[-2] == "print" and cmd[-1].startswith("gui/"):
                    return subprocess.CompletedProcess(cmd, 113)
                if cmd[-2:] == ["print", "system/" + INSTALLER.LABEL]:
                    return subprocess.CompletedProcess(cmd, 0 if system_loaded else 113)
                if cmd[-2:] == ["bootout", "system/" + INSTALLER.LABEL]:
                    system_loaded = False
                    return subprocess.CompletedProcess(cmd, 0)
                if "bootstrap" in cmd and "system" in cmd:
                    raise subprocess.CalledProcessError(9, cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(
                INSTALLER,
                USER_DIR=home,
                CONFIG=config,
                STATE=state,
                COMMANDS=commands,
                SYSTEM_LAUNCH_DIR=system_daemons,
            ), patch.object(INSTALLER.subprocess, "run", side_effect=fail_copy_and_restore), \
                    patch.object(INSTALLER.subprocess, "check_output", side_effect=fake_check_output), \
                    patch.object(INSTALLER.os, "geteuid", return_value=501), \
                    patch.object(sys, "argv", ["install.py"]), \
                    patch.object(sys, "platform", "darwin"), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "rollback") as ctx:
                    INSTALLER.main()
                self.assertIsInstance(ctx.exception.__cause__, subprocess.CalledProcessError)

    def test_hubctl_service_commands_target_system_daemon_and_prefer_homebrew_tailscale(self):
        """[control:boot-hubctl-lifecycle]"""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            system_daemons = home / "Library/LaunchDaemons"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            system_daemons.mkdir(parents=True)
            (config / "secrets.json").write_text(json.dumps({"api_key": "a", "management_key": "m"}))
            daemon_plist = system_daemons / (HUBCTL.LABEL + ".plist")
            daemon_plist.write_text(plistlib.dumps({"Label": HUBCTL.LABEL, "WorkingDirectory": str(state)}).decode())

            commands = []

            def fake_run(cmd, **kwargs):
                commands.append(cmd)
                if cmd[-2:] == ["print", "gui/501/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                if cmd[-2:] == ["print", "system/" + HUBCTL.LABEL]:
                    return subprocess.CompletedProcess(cmd, 113)
                return subprocess.CompletedProcess(cmd, 0)

            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501):
                self.assertEqual(HUBCTL.service_target(), ("system", daemon_plist))
                for action in ("restart", "stop", "start"):
                    with patch.object(sys, "argv", ["hubctl", action]):
                        HUBCTL.main()

            self.assertEqual(commands, [
                ["sudo", "launchctl", "kickstart", "-k", "system/" + HUBCTL.LABEL],
                ["sudo", "launchctl", "bootout", "system/" + HUBCTL.LABEL],
                ["launchctl", "disable", "user/501/" + HUBCTL.LABEL],
                ["launchctl", "print", "gui/501/" + HUBCTL.LABEL],
                ["sudo", "launchctl", "print", "system/" + HUBCTL.LABEL],
                ["sudo", "launchctl", "enable", "system/" + HUBCTL.LABEL],
                ["sudo", "launchctl", "bootstrap", "system", str(daemon_plist)],
            ])

            daemon_plist.unlink()
            commands.clear()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_run), \
                    patch.object(HUBCTL.os, "getuid", return_value=501), \
                    patch.object(HUBCTL.os, "geteuid", return_value=501):
                with patch.object(sys, "argv", ["hubctl", "restart"]):
                    HUBCTL.main()
            self.assertEqual(commands, [["launchctl", "kickstart", "-k", "gui/501/" + HUBCTL.LABEL]])

            with patch.object(HUBCTL.shutil, "which", return_value="/Applications/Tailscale.app/Contents/MacOS/Tailscale"), \
                    patch.object(
                        HUBCTL.Path,
                        "exists",
                        autospec=True,
                        side_effect=lambda self: str(self) in ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
                    ):
                self.assertEqual(HUBCTL.tailscale_binary(), "/opt/homebrew/bin/tailscale")

            with patch.object(HUBCTL.shutil, "which", return_value="/Applications/Tailscale.app/Contents/MacOS/Tailscale"), \
                    patch.object(
                        HUBCTL.Path,
                        "exists",
                        autospec=True,
                        side_effect=lambda self: str(self) in ("/usr/local/bin/tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
                    ):
                self.assertEqual(HUBCTL.tailscale_binary(), "/usr/local/bin/tailscale")

            ts_status = json.dumps({"BackendState": "Running", "Self": {"DNSName": "mini.tailnet.ts.net."}}).encode()
            serve_status_cmds = []
            serve_run_cmds = []

            def fake_check_output(cmd, **kwargs):
                serve_status_cmds.append(cmd)
                return ts_status

            def fake_serve_run(cmd, **kwargs):
                serve_run_cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            (system_daemons / "sh.brew.tailscale.plist").write_text("tailscaled daemon")
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL, "tailscale_binary", return_value="/opt/homebrew/bin/tailscale"), \
                    patch.object(HUBCTL.subprocess, "check_output", side_effect=fake_check_output), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_serve_run), \
                    patch.object(sys, "argv", ["hubctl", "serve"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                HUBCTL.main()
            self.assertEqual(
                serve_status_cmds,
                [["/opt/homebrew/bin/tailscale", "--socket=/var/run/tailscaled.socket", "status", "--json"]],
            )
            self.assertEqual(
                serve_run_cmds,
                [["/opt/homebrew/bin/tailscale", "--socket=/var/run/tailscaled.socket", "serve", "--bg", "--https=8317", HUBCTL.LOCAL_URL]],
            )

            (system_daemons / "sh.brew.tailscale.plist").unlink()
            serve_status_cmds.clear()
            serve_run_cmds.clear()
            with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state, SYSTEM_LAUNCH_DIR=system_daemons), \
                    patch.object(HUBCTL, "tailscale_binary", return_value="/Applications/Tailscale.app/Contents/MacOS/Tailscale"), \
                    patch.object(HUBCTL.subprocess, "check_output", side_effect=fake_check_output), \
                    patch.object(HUBCTL.subprocess, "run", side_effect=fake_serve_run), \
                    patch.object(sys, "argv", ["hubctl", "serve"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                HUBCTL.main()
            self.assertEqual(
                serve_status_cmds,
                [["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "status", "--json"]],
            )
            self.assertEqual(
                serve_run_cmds,
                [["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "serve", "--bg", "--https=8317", HUBCTL.LOCAL_URL]],
            )

    def test_hubctl_reset_cooldown_and_status_cooldowns(self):
        """[control:hubctl-reset-cooldown]"""
        mgmt_key = "secret-mgmt-key-999"
        api_key = "secret-api-key-888"
        raw_status_secret = "raw-status-secret-777"

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / ".config/cliproxyapi-mini"
            state = home / ".local/share/cliproxyapi-mini"
            config.mkdir(parents=True)
            state.mkdir(parents=True)
            (config / "client.json").write_text(json.dumps({
                "base_url": "https://mini.tailnet.ts.net:8317",
                "api_key": api_key,
                "client_name": "macbook",
            }))

            with self.subTest("status without secrets.json skips management api"):
                calls = []

                def client_only_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    calls.append((path, key, base, payload, method))
                    if path == "/v1/models":
                        return {"data": [{"id": "gpt-5.4", "owned_by": "openai"}]}
                    raise AssertionError(f"unexpected request on client machine: {path}")

                out = io.StringIO()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=client_only_request), \
                        patch.object(sys, "argv", ["hubctl", "status"]), \
                        contextlib.redirect_stdout(out):
                    HUBCTL.main()

                output = out.getvalue()
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], "/v1/models")
                self.assertIn("Endpoint: https://mini.tailnet.ts.net:8317", output)
                self.assertNotIn("Accounts:", output)
                self.assertNotIn("Cooldown:", output)
                self.assertNotIn(api_key, output)

            with self.subTest("reset-cooldown without secrets.json fails with parser error and zero calls"):
                for argv in (["hubctl", "reset-cooldown"], ["hubctl", "reset-cooldown", "--dry-run"]):
                    calls = []
                    err = io.StringIO()
                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                            patch.object(HUBCTL, "request", side_effect=lambda *a, **kw: calls.append((a, kw))), \
                            patch.object(sys, "argv", argv), \
                            contextlib.redirect_stderr(err):
                        with self.assertRaises(SystemExit) as ctx:
                            HUBCTL.main()
                    self.assertEqual(ctx.exception.code, 2)
                    self.assertIn("this command runs on the Mini hub", err.getvalue())
                    self.assertEqual(calls, [])

            (config / "secrets.json").write_text(json.dumps({
                "api_key": api_key,
                "management_key": mgmt_key,
                "remote_url": "https://mini.tailnet.ts.net:8317",
            }))

            with self.subTest("status with secrets.json prints healthy status cleanly and shows all-provider cooldowns"):
                healthy_files = [
                    {"name": "codex-ok.json", "provider": "codex", "auth_index": "idx-ok", "disabled": False, "cooldowns": []},
                    {"name": "claude-null.json", "provider": "claude", "auth_index": "idx-cl", "disabled": False, "cooldowns": None},
                ]

                def healthy_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    if path == "/v1/models":
                        return {"data": [{"id": "gpt-5.4", "owned_by": "openai"}]}
                    if path == "/v8/management/credentials":
                        return {"files": healthy_files}
                    raise AssertionError(path)

                healthy_out = io.StringIO()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=healthy_request), \
                        patch.object(sys, "argv", ["hubctl", "status"]), \
                        contextlib.redirect_stdout(healthy_out):
                    HUBCTL.main()
                self.assertIn("Accounts: codex enabled=1", healthy_out.getvalue())
                self.assertNotIn("Cooldown:", healthy_out.getvalue())

                cooled_files = [
                    {
                        "name": "codex-pro.json",
                        "provider": "codex",
                        "auth_index": "idx-pro",
                        "disabled": False,
                        "status_message": raw_status_secret,
                        "cooldowns": [
                            {
                                "scope": "credential",
                                "reason": "credential_quota",
                                "retry_at": "2026-12-26T22:03:54Z",
                                "remaining_seconds": 46920,
                            },
                            {
                                "scope": "model",
                                "model_key": "gpt-5.4",
                                "reason": "credential_quota",
                                "retry_at": "2026-12-26T22:03:54Z",
                                "remaining_seconds": 46920,
                            },
                            {
                                "scope": "model",
                                "model_key": "gpt-5.3-codex",
                                "reason": "credential_quota",
                                "retry_at": "2026-12-26T22:03:54Z",
                                "remaining_seconds": 46920,
                            },
                            {
                                "scope": "model",
                                "model_key": "gpt-4.5",
                                "reason": "model_not_supported",
                                "remaining_seconds": 300,
                            },
                        ],
                    },
                    {
                        "name": "claude-work.json",
                        "provider": "claude",
                        "auth_index": "idx-claude",
                        "disabled": False,
                        "status_message": raw_status_secret,
                        "cooldowns": [
                            {
                                "scope": "model",
                                "model_key": "claude-opus-4-6",
                                "reason": "quota",
                                "retry_at": "2026-12-26T11:17:00Z",
                                "remaining_seconds": 900,
                            },
                            {
                                "scope": "model",
                                "model_key": "claude-sonnet-4-6",
                                "reason": "quota",
                                "remaining_seconds": 0,
                            },
                            {
                                "scope": "model",
                                "model_key": "claude-bad-str",
                                "reason": "quota",
                                "remaining_seconds": "900",
                            },
                            {
                                "scope": "model",
                                "model_key": "claude-bad-bool",
                                "reason": "quota",
                                "remaining_seconds": True,
                            },
                        ],
                    },
                    {
                        "name": "gemini-null.json",
                        "provider": "gemini",
                        "auth_index": "idx-gem",
                        "disabled": False,
                        "cooldowns": None,
                    },
                ]
                status_calls = []

                def cooled_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    status_calls.append(path)
                    if path == "/v1/models":
                        return {"data": [{"id": "gpt-5.4", "owned_by": "openai"}]}
                    if path == "/v8/management/credentials":
                        return {"files": cooled_files}
                    raise AssertionError(path)

                cooled_out = io.StringIO()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=cooled_request), \
                        patch.object(sys, "argv", ["hubctl", "status"]), \
                        contextlib.redirect_stdout(cooled_out):
                    HUBCTL.main()

                output = cooled_out.getvalue()
                lines = output.splitlines()
                self.assertEqual(status_calls.count("/v8/management/credentials"), 1)
                expected_claude = "Cooldown: claude claude-work.json [claude-opus-4-6] (quota, 15m remaining, until 2026-12-26T11:17:00Z)"
                expected_codex = "Cooldown: codex codex-pro.json (credential_quota, 13h2m remaining, until 2026-12-26T22:03:54Z)"
                expected_distinct_model = "Cooldown: codex codex-pro.json [gpt-4.5] (model_not_supported, 5m remaining)"
                self.assertIn(expected_claude, lines)
                self.assertIn(expected_codex, lines)
                self.assertIn(expected_distinct_model, lines)
                self.assertEqual(sum(1 for line in lines if line.startswith("Cooldown:")), 3)
                cooldown_block = "\n".join(line for line in lines if line.startswith("Cooldown:"))
                self.assertNotIn("gpt-5.4", cooldown_block)
                self.assertNotIn("gpt-5.3-codex", output)
                self.assertNotIn("claude-sonnet-4-6", output)
                self.assertNotIn("claude-bad-str", output)
                self.assertNotIn("claude-bad-bool", output)
                last_account_idx = max(i for i, line in enumerate(lines) if line.startswith("Accounts:"))
                first_cooldown_idx = min(i for i, line in enumerate(lines) if line.startswith("Cooldown:"))
                self.assertEqual(first_cooldown_idx, last_account_idx + 1)
                for secret in (mgmt_key, api_key, raw_status_secret):
                    self.assertNotIn(secret, output)

            with self.subTest("reset-cooldown with no target and zero eligible codex accounts exits 0 with 0 posts"):
                ineligible_pool = [
                    {"name": "codex-healthy.json", "provider": "codex", "auth_index": "idx-h", "disabled": False, "cooldowns": []},
                    {"name": "codex-null.json", "provider": "codex", "auth_index": "idx-n", "disabled": False, "cooldowns": None},
                    {
                        "name": "codex-transient.json",
                        "provider": "codex",
                        "auth_index": "idx-t",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "transient_rate_limit", "remaining_seconds": 300}],
                    },
                    {
                        "name": "claude-quota.json",
                        "provider": "claude",
                        "auth_index": "idx-cl",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 600}],
                    },
                ]
                posts = []

                def no_target_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    if path == "/v8/management/credentials":
                        return {"files": ineligible_pool}
                    posts.append((path, payload, method))
                    return {"status": "ok"}

                out = io.StringIO()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=no_target_request), \
                        patch.object(sys, "argv", ["hubctl", "reset-cooldown"]), \
                        contextlib.redirect_stdout(out):
                    HUBCTL.main()

                self.assertEqual(out.getvalue().strip(), "No active Codex quota cooldowns to reset.")
                self.assertEqual(posts, [])

            mixed_pool = [
                {
                    "id": "codex-beta-id",
                    "name": "codex-beta.json",
                    "email": "beta@example.com",
                    "label": "Team Beta",
                    "provider": "codex",
                    "auth_index": "idx-beta",
                    "disabled": False,
                    "cooldowns": [
                        {"scope": "model", "model_key": "gpt-5.4", "reason": "quota", "remaining_seconds": 1800},
                    ],
                },
                {
                    "id": "codex-alpha-id",
                    "name": "codex-alpha.json",
                    "email": "alpha@example.com",
                    "label": "Team Alpha",
                    "provider": "codex",
                    "auth_index": "idx-alpha",
                    "disabled": False,
                    "cooldowns": [
                        {"scope": "credential", "reason": "credential_quota", "remaining_seconds": 46920},
                        {"scope": "model", "model_key": "gpt-5.4", "reason": "credential_quota", "remaining_seconds": 46920},
                    ],
                },
                {
                    "id": "codex-alpha-bak-id",
                    "name": "codex-alpha.json.bak",
                    "provider": "codex",
                    "auth_index": "idx-alpha-bak",
                    "disabled": True,
                    "cooldowns": [
                        {"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600},
                    ],
                },
                {
                    "name": "codex-no-index.json",
                    "provider": "codex",
                    "auth_index": "   ",
                    "disabled": False,
                    "cooldowns": [
                        {"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600},
                    ],
                },
                {
                    "name": "codex-null.json",
                    "provider": "codex",
                    "auth_index": "idx-null",
                    "disabled": False,
                    "cooldowns": None,
                },
                {
                    "name": "codex-transient.json",
                    "provider": "codex",
                    "auth_index": "idx-transient",
                    "disabled": False,
                    "cooldowns": [
                        {"scope": "credential", "reason": "transient_rate_limit", "remaining_seconds": 600},
                    ],
                },
                {
                    "name": "codex-healthy.json",
                    "provider": "codex",
                    "auth_index": "idx-healthy",
                    "disabled": False,
                    "cooldowns": [
                        {"scope": "credential", "reason": "credential_quota", "remaining_seconds": 0},
                    ],
                },
                {
                    "name": "claude-cooled.json",
                    "provider": "claude",
                    "auth_index": "idx-claude",
                    "disabled": False,
                    "cooldowns": [
                        {"scope": "credential", "reason": "credential_quota", "remaining_seconds": 7200},
                    ],
                },
            ]

            with self.subTest("reset-cooldown --dry-run lists eligible codex accounts with 0 posts"):
                posts = []

                def dry_run_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    if path == "/v8/management/credentials":
                        return {"files": mixed_pool}
                    posts.append((path, payload, method))
                    return {"status": "ok"}

                out = io.StringIO()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=dry_run_request), \
                        patch.object(sys, "argv", ["hubctl", "reset-cooldown", "--dry-run"]), \
                        contextlib.redirect_stdout(out):
                    HUBCTL.main()

                output = out.getvalue()
                self.assertEqual(posts, [])
                self.assertIn("[dry-run] Would reset Codex cooldown: codex-alpha.json (auth_index=idx-alpha; credential_quota 13h2m remaining)", output)
                self.assertIn("[dry-run] Would reset Codex cooldown: codex-beta.json (auth_index=idx-beta; gpt-5.4: quota 30m remaining)", output)
                self.assertNotIn("claude-cooled.json", output)
                self.assertNotIn("codex-alpha.json.bak", output)
                self.assertNotIn("codex-transient.json", output)
                self.assertNotIn("codex-no-index.json", output)
                self.assertNotIn(mgmt_key, output)

            with self.subTest("reset-cooldown with no target resets only eligible enabled codex quota accounts"):
                posts = []

                def reset_all_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    self.assertEqual(key, mgmt_key)
                    if path == "/v8/management/credentials":
                        return {"files": mixed_pool}
                    posts.append((path, payload, method))
                    return {"status": "ok", "auth_index": payload["auth_index"], "models": ["gpt-5.4"]}

                out = io.StringIO()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=reset_all_request), \
                        patch.object(sys, "argv", ["hubctl", "reset-cooldown"]), \
                        contextlib.redirect_stdout(out):
                    HUBCTL.main()

                self.assertEqual(posts, [
                    ("/v8/management/routing/cooldown/reset", {"auth_index": "idx-alpha"}, "POST"),
                    ("/v8/management/routing/cooldown/reset", {"auth_index": "idx-beta"}, "POST"),
                ])
                self.assertIn("codex-alpha.json", out.getvalue())
                self.assertIn("codex-beta.json", out.getvalue())
                self.assertNotIn(mgmt_key, out.getvalue())
                self.assertNotIn(api_key, out.getvalue())

            with self.subTest("reset-cooldown explicit target matches exact before substring"):
                exact_vs_prefix_pool = [
                    {
                        "id": "id-1",
                        "name": "codex-pro.json",
                        "email": "pro@example.com",
                        "label": "Pro Primary",
                        "provider": "codex",
                        "auth_index": "IDX-PRO-1",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600}],
                    },
                    {
                        "id": "id-2",
                        "name": "codex-pro.json.backup",
                        "email": "backup@example.com",
                        "label": "Pro Backup",
                        "provider": "codex",
                        "auth_index": "IDX-PRO-2",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600}],
                    },
                ]
                for target_arg, expected_index in (
                    ("CODEX-PRO.JSON", "IDX-PRO-1"),
                    ("idx-pro-2", "IDX-PRO-2"),
                    ("PRO@EXAMPLE.COM", "IDX-PRO-1"),
                    ("Pro Primary", "IDX-PRO-1"),
                    ("backup", "IDX-PRO-2"),
                ):
                    posts = []

                    def targeted_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                        if path == "/v8/management/credentials":
                            return {"files": exact_vs_prefix_pool}
                        posts.append((path, payload, method))
                        return {"status": "ok", "auth_index": payload["auth_index"], "models": []}

                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                            patch.object(HUBCTL, "request", side_effect=targeted_request), \
                            patch.object(sys, "argv", ["hubctl", "reset-cooldown", target_arg]), \
                            contextlib.redirect_stdout(io.StringIO()):
                        HUBCTL.main()
                    self.assertEqual(
                        posts,
                        [("/v8/management/routing/cooldown/reset", {"auth_index": expected_index}, "POST")],
                        target_arg,
                    )

            with self.subTest("reset-cooldown ambiguous target fails closed with 0 posts including dry-run"):
                for extra in ([], ["--dry-run"]):
                    posts = []

                    def ambig_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                        if path == "/v8/management/credentials":
                            return {"files": mixed_pool}
                        posts.append((path, payload, method))
                        return {"status": "ok"}

                    with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                            patch.object(HUBCTL, "request", side_effect=ambig_request), \
                            patch.object(sys, "argv", ["hubctl", "reset-cooldown", "codex-", *extra]):
                        with self.assertRaises(SystemExit) as ctx:
                            HUBCTL.main()
                    msg = str(ctx.exception)
                    self.assertIn("codex-alpha.json", msg)
                    self.assertIn("idx-alpha", msg)
                    self.assertIn("codex-beta.json", msg)
                    self.assertIn("idx-beta", msg)
                    self.assertEqual(posts, [])

                duplicate_label_pool = [
                    {
                        "name": "codex-one.json",
                        "label": "SharedLabel",
                        "type": "codex",
                        "auth_index": "idx-one",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600}],
                    },
                    {
                        "name": "codex-two.json",
                        "label": "sharedlabel",
                        "type": "codex",
                        "auth_index": "idx-two",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600}],
                    },
                ]
                with self.assertRaises(SystemExit) as ctx:
                    HUBCTL.select_codex_reset_targets(duplicate_label_pool, target="sharedlabel")
                self.assertIn("codex-one.json", str(ctx.exception))
                self.assertIn("codex-two.json", str(ctx.exception))

            with self.subTest("reset-cooldown zero-match target fails closed with 0 posts including dry-run"):
                for missing_target in ("missing-account", "claude-cooled.json", "codex-healthy.json", "codex-transient.json"):
                    for extra in ([], ["--dry-run"]):
                        posts = []

                        def zero_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                            if path == "/v8/management/credentials":
                                return {"files": mixed_pool}
                            posts.append((path, payload, method))
                            return {"status": "ok"}

                        with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                                patch.object(HUBCTL, "request", side_effect=zero_request), \
                                patch.object(sys, "argv", ["hubctl", "reset-cooldown", missing_target, *extra]):
                            with self.assertRaises(SystemExit) as ctx:
                                HUBCTL.main()
                        self.assertIn(missing_target, str(ctx.exception))
                        self.assertEqual(posts, [])

            with self.subTest("reset-cooldown blank explicit target fails closed with 0 posts including dry-run"):
                for blank_target in ("", "   "):
                    for extra in ([], ["--dry-run"]):
                        posts = []

                        def blank_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                            if path == "/v8/management/credentials":
                                return {"files": mixed_pool}
                            posts.append((path, payload, method))
                            return {"status": "ok"}

                        with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                                patch.object(HUBCTL, "request", side_effect=blank_request), \
                                patch.object(sys, "argv", ["hubctl", "reset-cooldown", blank_target, *extra]):
                            with self.assertRaises(SystemExit) as ctx:
                                HUBCTL.main()
                        self.assertIn(repr(blank_target), str(ctx.exception))
                        self.assertEqual(posts, [])

            with self.subTest("reset-cooldown mid-batch HTTP 500/404 reports partial results and redacts secrets"):
                batch_pool = [
                    {
                        "name": "codex-1.json",
                        "provider": "codex",
                        "auth_index": "idx-1",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600}],
                    },
                    {
                        "name": "codex-2.json",
                        "provider": "codex",
                        "auth_index": "idx-2",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600}],
                    },
                    {
                        "name": "codex-3.json",
                        "provider": "codex",
                        "auth_index": "idx-3",
                        "disabled": False,
                        "cooldowns": [{"scope": "credential", "reason": "credential_quota", "remaining_seconds": 3600}],
                    },
                ]
                seen_posts = []

                def partial_fail_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    if path == "/v8/management/credentials":
                        return {"files": batch_pool}
                    seen_posts.append(payload["auth_index"])
                    if payload["auth_index"] == "idx-2":
                        raise urllib.error.HTTPError(
                            HUBCTL.LOCAL_URL + path,
                            500,
                            f"Internal Error Authorization: Bearer {mgmt_key} {api_key}",
                            {"Authorization": "Bearer " + mgmt_key},
                            io.BytesIO(b'{"error": "boom"}'),
                        )
                    if payload["auth_index"] == "idx-3":
                        raise urllib.error.HTTPError(
                            HUBCTL.LOCAL_URL + path,
                            404,
                            f"Not Found {api_key}",
                            None,
                            io.BytesIO(b'{"error": "auth not found"}'),
                        )
                    return {"status": "ok", "auth_index": payload["auth_index"], "models": ["gpt-5.4"]}

                out = io.StringIO()
                err = io.StringIO()
                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=partial_fail_request), \
                        patch.object(sys, "argv", ["hubctl", "reset-cooldown"]), \
                        contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as ctx:
                        HUBCTL.main()

                self.assertEqual(ctx.exception.code, 1)
                self.assertEqual(seen_posts, ["idx-1", "idx-2", "idx-3"])
                stdout_text = out.getvalue()
                stderr_text = err.getvalue()
                self.assertIn("codex-1.json", stdout_text)
                self.assertIn("codex-2.json", stderr_text)
                self.assertIn("HTTP 500", stderr_text)
                self.assertIn("codex-3.json", stderr_text)
                self.assertIn("HTTP 404", stderr_text)
                self.assertIn("1 succeeded, 2 failed", stderr_text)
                for secret in (mgmt_key, api_key):
                    self.assertNotIn(secret, stdout_text)
                    self.assertNotIn(secret, stderr_text)

                def fail_list_request(path, key, base=HUBCTL.LOCAL_URL, payload=None, method=None):
                    raise urllib.error.URLError(f"connection refused with Authorization: Bearer {mgmt_key} {api_key}")

                with patch.multiple(HUBCTL, USER_DIR=home, CONFIG=config, STATE=state), \
                        patch.object(HUBCTL, "request", side_effect=fail_list_request), \
                        patch.object(sys, "argv", ["hubctl", "reset-cooldown"]):
                    with self.assertRaises(SystemExit) as ctx:
                        HUBCTL.main()
                for secret in (mgmt_key, api_key):
                    self.assertNotIn(secret, str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
