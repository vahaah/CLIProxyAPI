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

> Note 2026-12-29: For the proxy, `install.py` takes `UserName` and `GroupName` from the user who runs it. Only the label `com.vahaah.cliproxyapi-mini` is fixed.

Stage `--no-start` updates and direct `--system-daemon` plists in `STATE` before any GUI plist move.
Hold an exclusive lock in `STATE/.handoff.lock` before shared file writes, binary builds, domain detection, and both system and GUI paths.
Validate existing system and staged plists for `Label` and `WorkingDirectory` before any handoff step, and handle valid binary plists as raw bytes.
Check launchd plist paths with `os.lstat` so only `FileNotFoundError` counts as absent.
Disable `user/<uid>/com.vahaah.cliproxyapi-mini` and confirm GUI absence before the GUI plist move.
Always probe `system/` absence before rollback changes.

> Note 2026-12-29: `--no-start` stages no plist when the installed system plist equals the new one and no GUI or staged plist exists. A direct `--system-daemon` install stages the plist only when no system plist exists or a staged plist exists.

### Formal claim

The finite model tracks file presence for proxy plists (`proxy_files`, `ts_agent_file`) separately from loaded proxy jobs (`proxy_loaded`), with `collector_domain` and `ts_daemon` as preconditions.
It splits handoff into `HandoffDisableGui`, `HandoffStopGui`, `HandoffParkGuiFail`, `HandoffParkGui`, `HandoffWriteSystem`, `HandoffBootstrapRegisteredFail`, `HandoffRollbackRemoveFail`, `HandoffRollbackRemoveSystem`, `HandoffRestoreGui`, `HandoffTsCleanupFail`, `HandoffStartSuccess`, and `PlainUpdateBlocked`.
`SingleDomainActive` guarantees that `"gui"` and `"system"` never coexist in `proxy_files` or `proxy_loaded`.
`LoadedHasPlist` guarantees that a loaded proxy job always keeps its auto-load plist on disk for the next boot.
`BootReadyBeforeLogin` makes sure that a migrated host loads `proxy_loaded = {"system"}` immediately after `FileVault` unlocks, before GUI login.

Python unit tests in `scripts/mini-hub/test_mini_hub.py` check plist key-value contents and Tailscale socket flags, while live host checks confirm all three daemons (`cli-proxy-api`, `cpa-usage-keeper`, and `sh.brew.tailscale`).
The model does not prove collector or `tailscaled` process launch, power recovery in hardware, pre-boot Wi-Fi SSH, or Tailscale control availability.

### Category composition

The artifact arrow `install_system_daemon` maps a built proxy binary and `BootService` plist to a staged plist in `STATE` or an active `system` job.
`service_target` maps the local installation state to its active `LaunchDomain` (`system` or `gui/<uid>`) for `hubctl` lifecycle commands.
Its effects are file reads, file writes, and `launchctl` process calls.
Equality compares the installed plist dictionary, preservation of parked user plists on failure, removal of legacy agents on success, and `launchctl` domain commands.
This contract declares two artifact arrows and no composite, functor, or monad.

### Implementation correspondence

`scripts/mini-hub/install.py:install_system_daemon` validates existing plists, refreshes any pending staged plist in `STATE`, disables `user/<uid>`, and confirms GUI absence.
It then moves the GUI plist atomically and writes `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.plist` as raw bytes.
`scripts/mini-hub/install.py:main` holds `STATE/.handoff.lock` before shared writes, binary builds, and both system and GUI paths, and rejects absent or mismatched `Label` or `WorkingDirectory` fields.

It inspects launchd plist paths with `os.lstat`, and treats only `FileNotFoundError`, codes `113` and `3` from `launchctl print`, and `gui/` code `112` as absent.
Before a changed system plist write, it stops an active system job and restores the previous plist and job if replacement or bootstrap fails.
In `rollback_system_handoff`, it always probes `system/` absence before plist removal (`remove_plist`), GUI restore, `user/<uid>` re-enable, or GUI reload.
`scripts/mini-hub/install.py:install_tailscale_login` recognizes `sh.brew.tailscale`, `homebrew.mxcl.tailscale`, and `com.tailscale.tailscaled`, and removes the legacy `Tailscale.app` login agent when `start` is true.

`scripts/mini-hub/hubctl.py:service_target` uses `os.lstat`, propagates plist read, parse, and field errors, and keeps `stop` and `restart` on `gui/<uid>` while a user agent plist exists.
`hubctl start` acquires `STATE/.handoff.lock`, disables `user/<uid>`, stops any active GUI agent before plist move or system launch, and copies validated staged plists as raw bytes.
On a system-domain retry, when staged and installed plists do not match, it stops any old job and installs the staged bytes.

If replacement or bootstrap fails, it restores the previous plist bytes and reloads the old system job.
It then runs the rollback-guarded handoff and retries Tailscale cleanup without duplicate `bootstrap`.
`tailscale_binary` selects `/opt/homebrew/bin/tailscale` and `/usr/local/bin/tailscale` before `PATH` shims, and `tailscale_command` adds `--socket=/var/run/tailscaled.socket` when a system daemon plist for Tailscale exists.
`formal/check_usage_tracking.py:check_usage_tracking` uses `os.lstat` to validate `/Library/LaunchDaemons/com.vahaah.cliproxyapi-mini.usage-keeper.plist` when installed and rejects a duplicate user agent.

### Verification

[criterion:BOOT-1] An install with `--system-daemon` writes a pre-login `LaunchDaemon` plist for user `vahaah`, deletes the legacy agents for that user, and targets `system/com.vahaah.cliproxyapi-mini`.
With `--no-start`, it stages the plist in `STATE` and keeps active user agents intact.
An interruption before `launchctl enable`, a post-copy write error, or a failed park move never leaves plists in both domains.
A concurrent start or a registered bootstrap error never removes a loaded system plist.
An unreadable or corrupt plist, an inaccessible launchd directory, or a failed `launchctl` or rollback call also fails closed with no dual-domain plists.

A plain `install.py` update detects the system daemon, preserves private state, and kickstarts `system/com.vahaah.cliproxyapi-mini` with no user agent.
`hubctl start`, `stop`, and `restart` target the active `LaunchDomain`, finish pending Tailscale cleanup on retry, and resolve `/opt/homebrew/bin/tailscale` first.

> Note 2026-12-29: A plain update uses `kickstart` only for a loaded job with an unchanged plist. For a loaded job with a changed plist, it uses `bootout` and then `bootstrap`.

Run `python3 scripts/mini-hub/test_mini_hub.py`, `python3 formal/check_upstream_sync.py`, `python3 formal/test_usage_tracking.py`, and `python3 formal/check_usage_tracking.py --tailscale`.
Negative controls mutate `PrepareSystemDaemon`, `HandoffBootoutFail`, `HandoffParkGui`, `HandoffParkGuiFail`, `HandoffBootstrapRegisteredFail`, `HandoffRollbackRemoveFail`, `PlainUpdateBlocked`, and `InstallUpdate`, and each must violate `SingleDomainActive` or `LoadedHasPlist`.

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
