# 0005. Run proxy, collector, and Tailscale as pre-login boot daemons

Status: Accepted
Date: 2026-12-13

## Context

The Mini hub originally installed `cli-proxy-api`, `cpa-usage-keeper`, and a `Tailscale.app` opener as per-user `LaunchAgent` jobs under `~/Library/LaunchAgents/`.
Those jobs started only after user `vahaah` logged in to the macOS GUI.
Power settings also had `autorestart 0` and `sleep 1`, so the Mini stayed off after a power cut.
The standalone `/Applications/Tailscale.app` does not start before user login on macOS.

## Decisions

### D1. Move hub services and Tailscale to system LaunchDaemons with power recovery

Run `cli-proxy-api` and `cpa-usage-keeper` as `/Library/LaunchDaemons/` services under `UserName=vahaah`, `GroupName=staff`, `Umask=0077`, `RunAtLoad=true`, and `KeepAlive=true`.
Replace `/Applications/Tailscale.app` and its login agent with Homebrew `tailscaled` as a `/Library/LaunchDaemons/` service (`sh.brew.tailscale`).
Configure `tailscaled` with `--operator=vahaah`, `--advertise-exit-node`, and `tailscale serve` for loopback ports `8317` and `8318`.
Keep `FileVault` enabled and set `pmset -a autorestart 1` and `pmset -a sleep 0`.
Update `install.py` and `hubctl.py` to detect an installed system `LaunchDaemon` for `STATE`.
Remove duplicate user `LaunchAgent` plists and target `system/<label>` instead of user agents.

### Formal claim

The finite model moves the proxy, the collector, and Tailscale from user agents to `system` boot services.
It examines later updates, power cuts, disk unlock, and user login.
`SingleDomainActive` keeps each service in one `LaunchDomain` rather than in both `gui` and `system`.
`TailscaleVariantExclusive` stops `Tailscale.app` and `tailscaled` from active use at the same time.
`BootReadyBeforeLogin` makes sure that after `FileVault` unlocks, all three services run in `system` before GUI login.
The model does not prove power recovery in hardware, SSH reachability over Wi-Fi before boot, or availability of the Tailscale control server.

### Category composition

The artifact arrow `install_system_daemon` maps a built proxy binary and `BootService` plist to an active `system` `LaunchDomain` job with no duplicate user agent.
`service_target` maps the local installation state to its active `LaunchDomain` (`system` or `gui/<uid>`) for `hubctl` lifecycle commands.
Its effects are file reads, file writes, and `launchctl` process calls.
Equality compares the installed plist dictionary, absence of duplicate user agent files, and the `launchctl` domain commands.
This contract declares two artifact arrows and no composite, functor, or monad.

### Implementation correspondence

`scripts/mini-hub/install.py:install_system_daemon` installs `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.plist`, removes any legacy user `LaunchAgent`, and targets `system/com.vahaah.cliproxyapi-mini`.
`scripts/mini-hub/install.py:install_tailscale_login` removes the legacy `Tailscale.app` login agent when a plist for `tailscaled` exists under `/Library/LaunchDaemons/`.
`scripts/mini-hub/hubctl.py:service_target` selects `system` when the plist in `/Library/LaunchDaemons/` matches `STATE`, and `hubctl.py:tailscale_binary` prefers `/opt/homebrew/bin/tailscale`.
`formal/check_usage_tracking.py:check_usage_tracking` validates `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.usage-keeper.plist` when installed and rejects a duplicate user agent.

### Verification

[criterion:BOOT-1] An install with `--system-daemon` writes a pre-login `LaunchDaemon` plist for user `vahaah`, deletes the legacy agents for that user, and targets `system/com.vahaah.cliproxyapi-mini`.
A plain `install.py` update detects the system daemon, preserves private state, and kickstarts `system/com.vahaah.cliproxyapi-mini` with no user agent.
`hubctl start`, `stop`, and `restart` target the active `LaunchDomain`, and `tailscale_binary` resolves `/opt/homebrew/bin/tailscale`.
Run `python3 scripts/mini-hub/test_mini_hub.py`, `python3 formal/check_upstream_sync.py`, `python3 formal/test_usage_tracking.py`, and `python3 formal/check_usage_tracking.py --tailscale`.
The negative control makes `InstallUpdate` set `proxy_domain` to `"both"` and must violate `SingleDomainActive`.

[Model](../../formal/BootDaemons.tla), [configuration](../../formal/BootDaemons.cfg), and
[control matrix](../../formal/boot-daemons-matrix.json) define the executable contract.

## Consequences and limits

After a power cut, `PowerRecovery` (`autorestart 1`) turns the Mini back on automatically.
Because `FileVault` stays on, an operator unlocks the disk locally or over LAN SSH once, and then `tailscaled`, `cli-proxy-api`, and `cpa-usage-keeper` start automatically before GUI login.
For planned restarts, `sudo fdesetup authrestart` skips the `FileVault` prompt once so all three services return automatically before login.
The switch from `Tailscale.app` to Homebrew `tailscaled` removes the menu bar icon and creates a new tailnet node.
Clients with a static IP entry in `/etc/hosts` must update that IP if it changes.
To roll back, boot out and delete the `/Library/LaunchDaemons/` plists, run `sudo brew services stop tailscale`, reinstall `/Applications/Tailscale.app`, and run `python3 scripts/mini-hub/install.py`.

## Alternatives considered

- Per-user `LaunchAgent` jobs need a GUI login before the proxy or Tailscale can serve traffic.
- Turning off `FileVault` removes the pre-boot password lock for credentials in `~/.cli-proxy-api` and `~/.config/cliproxyapi-mini`.
- `/Applications/Tailscale.app` cannot start before user login unless macOS Automatic Login is active.
