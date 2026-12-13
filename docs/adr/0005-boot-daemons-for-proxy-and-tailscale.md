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
During handoff, park the GUI plist in `STATE` before writing `/Library/LaunchDaemons/`.
Check launchd plist paths with `os.lstat` so only `FileNotFoundError` counts as absent.
Fail closed on plist read and `launchctl print` errors.
Restore the GUI plist only after rollback makes sure that the system plist is absent.

### Formal claim

The finite model tracks installed plist files (`proxy_files`, `ts_agent_file`) separately from loaded jobs (`proxy_loaded`).
It splits handoff into `HandoffParkGuiFail`, `HandoffParkGui`, `HandoffWriteSystem`, `HandoffRollbackRemoveFail`, `HandoffRollbackRemoveSystem`, `HandoffRestoreGui`, `HandoffTsCleanupFail`, and `HandoffStartSuccess` so `PowerCut` and failures can occur between file writes.
`SingleDomainActive` guarantees that `"gui"` and `"system"` never coexist in `proxy_files` or `proxy_loaded`.
`BootReadyBeforeLogin` makes sure that a migrated host loads `proxy_loaded = {"system"}` immediately after `FileVault` unlocks, before GUI login.
The model does not prove power recovery in hardware, SSH reachability over Wi-Fi before boot, or availability of the Tailscale control server.

### Category composition

The artifact arrow `install_system_daemon` maps a built proxy binary and `BootService` plist to a staged plist in `STATE` or an active `system` job.
`service_target` maps the local installation state to its active `LaunchDomain` (`system` or `gui/<uid>`) for `hubctl` lifecycle commands.
Its effects are file reads, file writes, and `launchctl` process calls.
Equality compares the installed plist dictionary, preservation of parked user plists on failure, removal of legacy agents on success, and `launchctl` domain commands.
This contract declares two artifact arrows and no composite, functor, or monad.

### Implementation correspondence

`scripts/mini-hub/install.py:install_system_daemon` stages a `--no-start` plist in `STATE`, parks the GUI plist in `STATE`, and then writes `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.plist`.
It inspects launchd plist paths with `os.lstat`, and treats only `FileNotFoundError`, codes `113` and `3` from `launchctl print`, and `gui/` code `112` as absent.
After rollback makes sure that the new system plist is absent, it restores the parked GUI plist and reloads a previously stopped user agent.
`scripts/mini-hub/install.py:install_tailscale_login` recognizes `sh.brew.tailscale`, `homebrew.mxcl.tailscale`, and `com.tailscale.tailscaled`, and removes the legacy `Tailscale.app` login agent when `start` is true.

`scripts/mini-hub/hubctl.py:service_target` uses `os.lstat`, propagates plist read and parse errors, and keeps `stop` and `restart` on `gui/<uid>` while a user agent plist exists.
`hubctl start` resolves the target daemon path before staged installation, runs the parked-GUI handoff, and retries Tailscale cleanup without duplicate `bootstrap`.
`tailscale_binary` selects `/opt/homebrew/bin/tailscale` before `PATH` shims.
`formal/check_usage_tracking.py:check_usage_tracking` uses `os.lstat` to validate `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.usage-keeper.plist` when installed and rejects a duplicate user agent.

### Verification

[criterion:BOOT-1] An install with `--system-daemon` writes a pre-login `LaunchDaemon` plist for user `vahaah`, deletes the legacy agents for that user, and targets `system/com.vahaah.cliproxyapi-mini`.
With `--no-start`, it stages the plist in `STATE` and keeps active user agents intact.
An interruption before `launchctl enable`, a post-copy write error, or an inaccessible launchd directory never leaves plists in both domains.
An unreadable system plist, a corrupt XML plist, or a failed `launchctl` or rollback call also fails closed with no dual-domain plists.
A plain `install.py` update detects the system daemon, preserves private state, and kickstarts `system/com.vahaah.cliproxyapi-mini` with no user agent.
`hubctl start`, `stop`, and `restart` target the active `LaunchDomain`, finish pending Tailscale cleanup on retry, and resolve `/opt/homebrew/bin/tailscale` first.

Run `python3 scripts/mini-hub/test_mini_hub.py`, `python3 formal/check_upstream_sync.py`, `python3 formal/test_usage_tracking.py`, and `python3 formal/check_usage_tracking.py --tailscale`.
Negative controls mutate `PrepareSystemDaemon`, `HandoffBootoutFail`, `HandoffParkGui`, `HandoffParkGuiFail`, `HandoffRollbackRemoveFail`, and `InstallUpdate`, and each must violate `SingleDomainActive`.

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
