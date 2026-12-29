# Mini hub installation

**HubInstallation** is the native proxy binary, its private configuration, and its launchd service.
The installer owns binary replacement and keeps existing credentials and configuration.
_Code_: `scripts/mini-hub/install.py:main`

**ReleaseCandidate** combines an upstream release with the fork's quota selector and service integration.
Build and regression checks establish whether the candidate can replace the installed binary.

**PrivateState** contains the existing server configuration, secrets, OAuth grants, and Claude/Codex preferences.
An update retains this state and saves the previous binary for recovery.
The installer regenerates `client.json` with the local endpoint and the existing API key.

# Persistent usage tracking

**TrackedHub** is the existing proxy with usage collection enabled and a local authenticated collector.
The deployment procedure changes usage settings without replacing existing provider credentials.

**UsageStore** is the collector's private SQLite database, daily aggregates, and scheduled backups.
The collector owns its schema and commits incoming usage events before aggregation.

**DailyTotal** is the sum of recorded usage for a calendar day in `Europe/London`.
A collector restart preserves committed records and their aggregates.

# Service shutdown

**ShutdownBudget** selects immediate HTTP closure or a bounded interval for active requests to finish.
The API server owns this policy.

**ActiveRequest** is an accepted HTTP request that can still use Home execution resources.
It completes or loses its connection before the service closes those resources.

**ExecutionResources** are the Home subscriber lifetime, execution registry, and request-owned upstream contexts.
The service retains them through HTTP draining and closes them during final teardown.

# Quota routing

**SubscriptionReset** is the time at which the current subscription window of a credential resets.
The selector reads it from fresh quota signals of Claude or Codex credentials.

**CredentialProvider** is the scheduling provider of one credential, such as `claude` or `codex`.
It selects the parser for the reset signals of that credential.

**ColdSample** is a new session that goes to a credential with no fresh reset signal.
Each such credential gets one sample in each observation window.

# Quota recovery

**QuotaEpoch** is the tuple of credential ID, registration epoch, credential version, account ID, and UTC cooldown deadline for one active Codex quota block.
It prevents an early restoration from clearing a different cooldown, clearing the cooldown of a replaced credential, or resetting the same deadline twice.
_Avoid_: cooldown window, reset token
_Code_: `sdk/cliproxy/auth/codex_quota_recovery.go:CodexQuotaEpoch`

**UsageProbe** is a metadata-only `GET /backend-api/wham/usage` check sent for a Codex OAuth credential during an active **QuotaEpoch**.
Healthy credentials emit zero probes and probes never call inference endpoints.
_Avoid_: quota ping, cooldown check
_Code_: `sdk/cliproxy/codex_quota_recovery.go:codexUsageFetcher`

**EarlyQuotaRestoration** is an atomic clear of a Codex quota cooldown when a **UsageProbe** confirms upstream availability before the stored **QuotaEpoch** deadline passes.
It leaves auth failures, non-quota cooldowns, and force cooldowns intact.
_Avoid_: forced clear, cooldown bypass
_Code_: `sdk/cliproxy/auth/codex_quota_recovery.go:ResetCodexQuotaIfEpochMatches`

# Boot daemon lifecycle

**BootService** is a launchd job under `/Library/LaunchDaemons` that runs before user login.
The Mini uses boot services for the proxy, the usage collector, and `tailscaled`.

**LaunchDomain** is the launchd domain that owns one service, either `system` or `gui`.
Each service runs in at most one domain at a time so port listeners and tunnels do not conflict.

**PowerRecovery** is the macOS `pmset` policy that powers the Mini on after a power cut (`autorestart 1`) and prevents idle sleep (`sleep 0`).
With `FileVault` enabled, power recovery waits for disk unlock before `system` daemons start.
