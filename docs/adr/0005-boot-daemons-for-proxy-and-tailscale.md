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
Stage `--system-daemon --no-start` plists inside `STATE` rather than `/Library/LaunchDaemons/` while a user agent plist remains.
During handoff, verify `bootout` errors, roll back a new system plist on `bootstrap` failure, and delete legacy user agents only after startup succeeds.

### Formal claim

The finite model tracks independent migration of `tailscaled`, the collector, and the proxy.
It exercises staged preparation, failed `bootout`, failed `bootstrap`, handoff, updates, power cuts, disk unlock, and user login.
`SingleDomainActive` keeps each service in one `LaunchDomain` rather than in both `gui` and `system`.
`TailscaleVariantExclusive` stops `Tailscale.app` and `tailscaled` from active use at the same time.
`BootReadyBeforeLogin` makes sure that a migrated host holds no leftover staged plist after `FileVault` unlocks before GUI login.
The model does not prove power recovery in hardware, SSH reachability over Wi-Fi before boot, or availability of the Tailscale control server.

### Category composition

The artifact arrow `install_system_daemon` maps a built proxy binary and `BootService` plist to a staged plist in `STATE` or an active `system` job.
`service_target` maps the local installation state to its active `LaunchDomain` (`system` or `gui/<uid>`) for `hubctl` lifecycle commands.
Its effects are file reads, file writes, and `launchctl` process calls.
Equality compares the installed plist dictionary, absence of duplicate user agent files, and the `launchctl` domain commands.
This contract declares two artifact arrows and no composite, functor, or monad.

### Implementation correspondence

`scripts/mini-hub/install.py:install_system_daemon` stages a `--no-start` plist in `STATE` and installs `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.plist` on handoff.
It runs `launchctl print` before `bootout`, rolls back on `bootstrap` failure, and deletes legacy user plists only after startup succeeds.
`scripts/mini-hub/install.py:install_tailscale_login` recognizes `sh.brew.tailscale`, `homebrew.mxcl.tailscale`, and `com.tailscale.tailscaled`, and removes the legacy `Tailscale.app` login agent when `start` is true.
`scripts/mini-hub/hubctl.py:service_target` keeps `stop` and `restart` on `gui/<uid>` while a user agent plist exists, and `hubctl start` completes staged handoff including legacy Tailscale agent cleanup.
`scripts/mini-hub/hubctl.py:tailscale_binary` selects `/opt/homebrew/bin/tailscale` before `PATH` shims.
`formal/check_usage_tracking.py:check_usage_tracking` validates `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.usage-keeper.plist` when installed and rejects a duplicate user agent.

### Verification

[criterion:BOOT-1] An install with `--system-daemon` writes a pre-login `LaunchDaemon` plist for user `vahaah`, deletes the legacy agents for that user, and targets `system/com.vahaah.cliproxyapi-mini`.
With `--no-start`, it stages the plist in `STATE` and keeps active user agents intact.
Failed `bootout` or `bootstrap` calls stop handoff, preserve the user plist, and leave no duplicate plist in `/Library/LaunchDaemons/`.
A plain `install.py` update detects the system daemon, preserves private state, and kickstarts `system/com.vahaah.cliproxyapi-mini` with no user agent.
`hubctl start`, `stop`, and `restart` target the active `LaunchDomain`, clean up legacy Tailscale login agents on handoff, and resolve `/opt/homebrew/bin/tailscale` first.

Run `python3 scripts/mini-hub/test_mini_hub.py`, `python3 formal/check_upstream_sync.py`, `python3 formal/test_usage_tracking.py`, and `python3 formal/check_usage_tracking.py --tailscale`.
Negative controls make `PrepareSystemDaemon` and `InstallUpdate` set `proxy_domain` to `"both"` and must violate `SingleDomainActive`.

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
