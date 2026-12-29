# 0006. Recover Codex quota early inside the proxy

Status: Accepted
Date: 2026-12-26
Supersedes: none
Amends: none

## Context

When a Codex Pro account reaches 100 percent of its weekly window, OpenAI returns HTTP 429 `"usage_limit_reached"` with a `resets_at` timestamp.
CLIProxyAPI sets a `credential_quota` cooldown until `resets_at` and persists it in a `.cds` file.
Twice in eight days, upstream quota reset 22 to 25 hours before `resets_at`, while the proxy kept rejecting every Codex model with local HTTP 429 `"model_cooldown"`.
CLIProxyAPI has early quota restoration for Devin in `sdk/cliproxy/auth/conductor_refresh.go`, but none for Codex.
The `/v8/management/credentials` response hides unexported `forceCooldownUntil` fields (`sdk/cliproxy/auth/cooldown_view.go`), so an external tool cannot safely distinguish ordinary quota cooldowns from force cooldowns.

## Decisions

### D1. Probe cooled Codex OAuth credentials inside the proxy and add a manual hubctl override

Keep pure Codex recovery rules, `/backend-api/wham/usage` parsing via `moego/ojson`, and atomic epoch-CAS reset (`ResetCodexQuotaIfEpochMatches`) in standalone file `sdk/cliproxy/auth/codex_quota_recovery.go`.
Run a hook-driven `codexQuotaRecoveryWorker` in standalone file `sdk/cliproxy/codex_quota_recovery.go` wired through `sdk/cliproxy/service.go` and `sdk/cliproxy/service_lifecycle.go`, disabled when `homeEnabled` is true, implementing `NeedsOriginalRequestOnResult() bool { return false }`, and using `helps.NewUtlsHTTPClient(ctx, cfg, auth, 0)` with zero post-connection timeout.
Trigger probes only for active non-SIWC Codex OAuth account quota cooldowns with valid outer `access_token`, `!RequiresSignIn`, and exact `https://chatgpt.com` base URL; require main `rate_limit` availability and zero exhausted `additional_rate_limits` buckets; cap automatic resets to one per `QuotaEpoch` within symmetric `2m` slack; and release only the account-level quota wrap via `releaseCredentialQuota` without rewriting OAuth token JSON files or clearing `credentialQuotaShadow` layers.
Add `hubctl reset-cooldown [target] [--dry-run]` and all-provider active cooldown output in `hubctl status` (`scripts/mini-hub/hubctl.py`) calling existing `/v8/management/credentials` and `/v8/management/routing/cooldown/reset`.

> Note 2026-12-29: Four details of D1 are different in the code.
>
> - The base URL can be unset. If it is set, its scheme is `https` and its host is `chatgpt.com`, in any letter case. Port `443` and any path are permitted.
> - `releaseCredentialQuota` releases only a `credential_quota` cooldown. For a model-less `quota` cooldown, the reset clears the quota fields directly.
> - The worker keeps its record of automatic resets only in memory. A proxy restart clears that record.
> - `hubctl reset-cooldown` also resets accounts with a model-scoped `quota` cooldown. Automatic recovery excludes them.

#### Formal claim

The finite model tracks one credential across `codex_oauth` and `other_or_siwc` kinds, cooldown states (`none`, `quota`, `force`, `non_quota`), `credentialQuotaShadow` presence (`none`, `live`), registration epochs (`1..2`), in-flight probes, upstream exhaustion or early restoration, and per-epoch reset counts.
`NoProbeWhenIneligible` guarantees zero usage probes when the credential is ineligible or not in quota cooldown.
`ForceAndShadowPreserved` guarantees that committing an early restoration never clears a `force` cooldown or strips a live `shadow`.
`AtMostOneResetPerEpoch` guarantees at most one automatic reset per epoch.
`EpochCASExact` guarantees a reset commits only when the current epoch still equals the probed epoch under the mutation lock.

#### Category composition

`CodexQuotaRecoveryCandidate`, `ParseCodexUsageSnapshot`, and `EvaluateCodexQuotaRestoration` are pure transforms over auth snapshots, raw `/backend-api/wham/usage` bytes, and `QuotaEpoch` values.
`FetchCodexUsage` reads the network edge through Chrome uTLS with zero post-connection timeout (`CodexUsageAPI.fetch`), and `ResetCodexQuotaIfEpochMatches` mutates `coreauth.Manager` and `.cds` persistence (`AuthManager.reset`).
`reset_codex_cooldowns` in `scripts/mini-hub/hubctl.py` composes `/v8/management/credentials` reads (`ManagementAPI.listCredentials`) with `POST /v8/management/routing/cooldown/reset` writes (`ManagementAPI.resetCooldown`).

#### Implementation correspondence

`sdk/cliproxy/auth/codex_quota_recovery.go:CodexQuotaRecoveryCandidate` maps to the eligibility guard of `StartProbe`.
`sdk/cliproxy/codex_quota_recovery.go:codexQuotaRecoveryWorker` maps to `StartProbe`, `FinishProbeExhausted`, and `AbortResetOnMismatch`, and disables itself when `homeEnabled` is true.
`sdk/cliproxy/auth/codex_quota_recovery.go:ResetCodexQuotaIfEpochMatches` maps to `CommitReset` and `AbortResetOnMismatch` under `lockAuthMutationContext`, calling `releaseCredentialQuota` without touching OAuth token files and surfacing `.cds` save failures via `ErrCodexCooldownPersist`.
`scripts/mini-hub/hubctl.py:reset_codex_cooldowns` and `format_account_cooldowns` expose manual operator reset and all-provider cooldown status over `/v8/management`.

#### Verification

- [criterion:QR-FORCE-SHADOW] Under `lockAuthMutationContext`, recovery rejects unseeded force cooldowns, `credQuotaForceUntil`, and concurrent force arrivals, and preserves `credentialQuotaShadow` layers via `releaseCredentialQuota`.
- [criterion:QR-SCOPE-MODEL] Candidate selection targets account-level `credential_quota` (and model-less auth `quota`) with more than `2m` remaining, excluding model-scoped `quota` (`model-level-cooling: true`) and `transient_rate_limit`.
- [criterion:QR-PERSIST-CDS] `ResetCodexQuotaIfEpochMatches` never rewrites OAuth token JSON files, surfaces `.cds` `Save` errors as `ErrCodexCooldownPersist` while retaining the in-memory clear and pending store retry, and converges registry projections via `applyAuthRegistryProjections`.
- [criterion:QR-HOOK-LIFECYCLE] Startup reconciliation clears restored `.cds` state with zero client requests, `homeEnabled: true` emits zero probes, `NeedsOriginalRequestOnResult()` returns `false`, 100 concurrent `OnResult` calls coalesce to at most one probe, and `Service.Shutdown` cancels in-flight probes.
- [criterion:QR-AUTH-EDGE] Recovery excludes `IsCodexUseSIWC`, missing/expired/rejected outer tokens, `RequiresSignIn`, and non-`https://chatgpt.com` base URLs, sends `Chatgpt-Account-Id`, and leaves `Client.Timeout` at zero via `helps.NewUtlsHTTPClient`.
- [criterion:QR-PROBE-ERRORS] HTTP 401, 403, 429, 500, EOF, truncated JSON, and `> 1 MiB` responses fail closed, apply `15m` backoff (or longer `Retry-After` on 429), preserve auth error/disabled status, and clear backoff on token rotation via `OnAuthUpdated`.
- [criterion:QR-USAGE-EVAL] `ParseCodexUsageSnapshot` and `EvaluateCodexQuotaRestoration` enforce explicit `allowed`/`limit_reached` booleans, window `< 100%` (unless unlimited or positive non-overage credits), array or object `additional_rate_limits` checks, and symmetric `2m` anti-flap slack.
- [criterion:QR-HUBCTL-EDGES] `hubctl reset-cooldown` requires `secrets.json`, handles `cooldowns: null`, fails closed on ambiguous or zero explicit targets (including `--dry-run`), reports partial mid-batch HTTP errors, never prints secrets, and `hubctl status` displays active cooldowns for all providers.

> Note 2026-12-29: For `QR-USAGE-EVAL`, `overage_limit_reached` blocks unlimited credits too. Credits never cover an exhausted `additional_rate_limits` bucket.

[Model](../../formal/CodexQuotaRecovery.tla), [configuration](../../formal/CodexQuotaRecovery.cfg), and
[control matrix](../../formal/codex-quota-recovery-matrix.json) define the executable contract.

## Domain and effects

Terms. QuotaEpoch, UsageProbe, EarlyQuotaRestoration

```domain
context QuotaRecovery
agg CodexCredentialCooldown @ sdk/cliproxy/auth/codex_quota_recovery.go: QuotaState, ResetCodexQuotaIfEpochMatches -> QuotaCleared
agg CodexRecoveryTracker @ sdk/cliproxy/codex_quota_recovery.go: ProbeSchedule, ReconcileCooldown -> ProbeScheduled
inv QR1 CodexCredentialCooldown: automatic recovery clears only active non-SIWC Codex OAuth quota cooldowns and preserves shadows, auth, non-quota, and force cooldowns
inv QR2 CodexRecoveryTracker: healthy pools emit zero upstream usage probes and at most one automatic reset occurs per quota epoch
inv QR3 CodexCredentialCooldown: epoch CAS commits only when the credential epoch and force checks still pass under the mutation lock
step fetchUsage : CodexRecoveryCandidate -> Eff<CodexUsageAPI.fetch, FetchError, RawUsageProbe>
step commitReset : RestorationAction -> Eff<AuthManager.reset | Clock.now, PersistError, boolean>
law L1 QR1 non-quota, SIWC, disabled, unauthorized, api-key, non-chatgpt, and force-shadow cooldowns stay untouched   check: prop codex-recovery-force-shadow
law L2 QR2 healthy pools emit zero probes and each epoch auto-resets at most once   check: prop codex-recovery-anti-flap
law L3 QR3 concurrent cooldown or force change aborts commitReset   check: prop codex-recovery-epoch-cas
law L4 CodexUsageAPI uTLS usage client sets zero post-connection timeout   check: prop codex-recovery-no-post-connect-timeout
rung R4
```

## Consequences

Cooldowned Codex OAuth accounts recover within 5 minutes of an early upstream quota reset without operator intervention, and operators can clear stale cooldowns immediately with `hubctl reset-cooldown`.
The fork diff stays isolated to two standalone Go files, 10 lines in `sdk/cliproxy/service*.go`, and `scripts/mini-hub/hubctl.py`, avoiding hot upstream cooldown files and keeping `ADR 0005` boot daemons unchanged.
`CLIProxyAPIHome` can inherit the public SDK recovery rules directly through `go.mod`.
Future upstream merges must preserve the 10-line lifecycle hook in `sdk/cliproxy/service.go` and `sdk/cliproxy/service_lifecycle.go`.

> Note 2026-12-29: The 5 minutes apply when probes succeed and no other timed block is active. After a probe error, the worker waits 15 minutes, or a longer `Retry-After` on HTTP 429. It sends no probe while another timed block is active. The lifecycle hook has 9 lines, not 10.

## Alternatives considered

- External Python `launchd` `StartInterval` runner calling `/v8/management/*`. Rejected because `/v8/management/credentials` hides unexported `forceCooldownUntil` fields, three external HTTP calls introduce a TOCTOU race, `api_tools.go` does not refresh Codex OAuth tokens, and a fourth boot daemon conflicts with `ADR 0005` (`BootDaemons.tla`).
- Direct edits inside upstream `sdk/cliproxy/auth/conductor_refresh.go` and `conductor_cooldown.go` (mirroring Devin). Rejected because those 6,500-line upstream files churn on every release and raise merge conflict cost.
- External CLIProxyAPI RPC plugin (`internal/pluginhost/`). Rejected because `pluginhost` has no cooldown-triggered background loop and `host.routing.reset_cooldown` has no epoch-CAS guard.
