---
plan: codex-quota-recovery
tier: standard
status: active
home: repo
tracker: none
delegate: off
checkpoints: report
owner-gates: [production merge, hosted migration, money, legal, accounts, secrets, client messages, destructive resets]
execute: S1
reviewed: 2026-12-26
terms: [QuotaEpoch, UsageProbe, EarlyQuotaRestoration]
---

# The hub recovers Codex routing when upstream quota resets early

When OpenAI resets a Codex account's quota before a persisted `resets_at` deadline, the hub keeps rejecting every Codex model with local HTTP 429 `"model_cooldown"`.
This plan adds an in-proxy Codex early-restoration worker on the `sdk/cliproxy/service` seam plus a manual `hubctl reset-cooldown` command.
Both changes keep upstream merge surface minimal, emit zero calls while accounts are healthy, and match `rung R4` proof rules.

## Context

Twice in eight days, the hub Codex credential hit HTTP 429 `"usage_limit_reached"` and entered a persisted `credential_quota` cooldown until the returned `resets_at`.
Both times, upstream quota reset 22 to 25 hours early (`GET https://chatgpt.com/backend-api/wham/usage` returned HTTP 200 with `"allowed": true`, `"limit_reached": false`, and `"used_percent": 1`).
CLIProxyAPI has early quota restoration for Devin only (`sdk/cliproxy/auth/conductor_refresh.go:1159-1304`), and `POST /v0/management/api-call` is a passthrough.
As a result, the hub returned local HTTP 429 for every Codex model until an operator ran a manual reset or verify call.

## Goal

Goal. Cooled Codex accounts resume routing within 5 minutes of an early upstream reset, and operators can clear them with `hubctl reset-cooldown`.
Decision. How should the hub detect early Codex quota resets and clear stale cooldowns without raising upstream merge cost or clearing non-quota cooldowns?
Done when. A Codex OAuth credential cooled by `usage_limit_reached` clears its cooldown and `.cds` file after `/backend-api/wham/usage` returns `"allowed": true` and `"limit_reached": false`. Healthy pools emit `0` usage calls, and `hubctl reset-cooldown` clears cooled Codex accounts over `/v8/management/routing/cooldown/reset`. Today `0` automatic probes exist and `hubctl` has no `reset-cooldown` command.

## Scope

- In. Pure Codex quota eligibility, `/backend-api/wham/usage` parsing via `moego/ojson`, restoration decision, and atomic `ResetCodexQuotaIfEpochMatches` in `sdk/cliproxy/auth/codex_quota_recovery.go`.
- In. Hook-driven `codexQuotaRecoveryWorker` (`NeedsOriginalRequestOnResult() == false`, disabled under `homeEnabled`) and zero-timeout uTLS HTTP fetcher (`helps.NewUtlsHTTPClient`) in `sdk/cliproxy/codex_quota_recovery.go`, wired in `sdk/cliproxy/service.go` and `sdk/cliproxy/service_lifecycle.go`.
- In. `hubctl reset-cooldown [target] [--dry-run]` and active cooldown output in `hubctl status` (`scripts/mini-hub/hubctl.py` and `scripts/mini-hub/test_mini_hub.py`).
- In. `ADR 0006`, `formal/CodexQuotaRecovery.tla`, `formal/CodexQuotaRecovery.cfg`, `formal/codex-quota-recovery-matrix.json`, and `MINI_HUB.md` updates.
- Out. Claude or other provider automatic quota probing (D5).
- Out. Background inference calls or `credentials/verify` probes (D6).
- Out. Disabling `.cds` persistence (`save-cooldown-status`) or modifying deprecated `/v0/management` endpoints (D7).
- Out. Changes under `internal/translator/`, `AGENTS.md`, or `ADR 0005` boot daemon plists.

## Decisions

| # | Kind | Decision | Rejected | Door | Settled | Record |
|---|---|---|---|---|---|---|
| D1 | goal | Plan `codex-quota-recovery` at standard tier in `docs/plans/codex-quota-recovery.md` | Quick chat plan | two-way | user R1 | plan |
| D2 | goal | Deliver both automatic early-restoration detection and manual `hubctl reset-cooldown` | Auto only or manual only | two-way | user R1 | plan |
| D3 | tech | Keep recovery isolated to standalone fork files and minimal `service*.go` hooks rather than hot upstream `conductor_*.go` files | Direct edits inside `conductor_refresh.go` and `conductor_cooldown.go` | one-way | user R1 | ADR 0006 D1 |
| D4 | rule | Probe `GET /backend-api/wham/usage` on a bounded interval only during active Codex quota cooldown with zero calls while healthy | Request-path checks on 429 rejections | two-way | user R1 | ADR 0006 D1 |
| D5 | rule | Scope automatic quota recovery and `hubctl reset-cooldown` to Codex only | Multi-provider Claude probing | two-way | user R1 | plan |
| D6 | rule | Use `/backend-api/wham/usage` metadata only and never run background inference calls | Periodic `credentials/verify` inference probes | two-way | user R1 | ADR 0006 D1 |
| D7 | rule | Keep `routing.cooldown.save-cooldown-status: true` enabled | Disabling `.cds` cooldown persistence | two-way | user R1 | plan |
| D8 | tech | Use Shape A (in-proxy SDK Go worker on `sdk/cliproxy/service` seam + thin `hubctl` CLI) from branch `sketch/codex-quota-recovery` | Shape B external Python `launchd` runner and Shape C RPC plugin | one-way | user R2 | ADR 0006 D1 |
| D9 | rule | Require explicit bools `rate_limit.allowed` true and `limit_reached` false, every present window under 100 percent (unless `!overage_limit_reached` and unlimited or positive credits), and zero exhausted `additional_rate_limits` (array or object) | Checking main `rate_limit` only | two-way | user R2 | ADR 0006 D1 |
| D10 | rule | Make `hubctl reset-cooldown` default to all active quota-cooled Codex accounts with optional target filter, `--dry-run`, fail-closed on ambiguous or zero explicit matches, and cooldown lines in `hubctl status` | Requiring explicit target or `--all` flag | two-way | user R2 | plan |
| D11 | tech | Target `rung R4` with `ADR 0006` and `formal/CodexQuotaRecovery.tla` matching ADRs 0001 to 0005 | Adding `formal/models.json` for `rung R3` | two-way | user R2 | ADR 0006 D1 |
| D12 | rule | Use `5m` probe interval, `15m` error backoff (or longer `Retry-After` on 429, reset on token rotation), `2m` minimum remaining, and `2m` symmetric anti-flap slack (`abs(deadline - lastResetDeadline) <= 2m`, max 1 auto-reset per epoch) | `15m` interval with one-sided deadline check | two-way | user R2 | plan |
| D13 | rule | Exclude `IsCodexUseSIWC`, empty/expired/rejected outer `access_token`, `RequiresSignIn`, and any `base_url` in `Attributes` or `Metadata` that fails strict `https://chatgpt.com` (port 443) parsing | Reusing `IsChatGPTCodexBackendBaseURL` or probing custom hosts | two-way | user R2 | ADR 0006 D1 |
| D14 | decision | Define `QuotaEpoch`, `UsageProbe`, and `EarlyQuotaRestoration` in `formal/CONTEXT.md` under `QuotaRecovery` | Reusing generic terms | two-way | user R2 | plan |
| D15 | tech | Use `helps.NewUtlsHTTPClient(ctx, cfg, auth, 0)` with `1 MiB` response cap and `Chatgpt-Account-Id` header for `chatgpt.com` probes | `helps.NewProxyAwareHTTPClient` without Chrome uTLS | two-way | user R3 | ADR 0006 D1 |
| D16 | rule | Restrict automatic recovery to account-level `credential_quota` (and model-less auth `quota`) via `ReleaseCredentialQuota` while preserving `credentialQuotaShadow` | Clearing model-scoped `quota` states automatically | two-way | user R3 | ADR 0006 D1 |
| D17 | rule | On `.cds` `Save` failure during `ResetCodexQuotaIfEpochMatches`, commit in-memory reset, log `PersistError`, and retry `.cds` save via pending store state | Rolling back in-memory reset on `.cds` I/O failure | two-way | user R3 | plan |
| D18 | rule | Display active cooldown lines for all providers in `hubctl status` while keeping `hubctl reset-cooldown` Codex-only | Showing Codex cooldowns only in `hubctl status` | two-way | user R3 | plan |

## Domain and effects

```domain
context QuotaRecovery

agg CodexCredentialCooldown @ sdk/cliproxy/auth/codex_quota_recovery.go: QuotaState, ResetCodexQuotaIfEpochMatches -> QuotaCleared
agg CodexRecoveryTracker @ sdk/cliproxy/codex_quota_recovery.go: ProbeSchedule, ReconcileCooldown -> ProbeScheduled

inv QR1 CodexCredentialCooldown: automatic recovery clears only active non-SIWC Codex OAuth quota cooldowns via ReleaseCredentialQuota and preserves shadows, auth, 401, 402, 403, cloudflare, disabled, and force cooldowns
inv QR2 CodexRecoveryTracker: zero upstream usage calls occur when no Codex credential has an active eligible quota cooldown or when homeEnabled is true
inv QR3 CodexRecoveryTracker: at most one automatic reset occurs per credential registration epoch and symmetric 2m cooldown deadline window
inv QR4 CodexCredentialCooldown: reset commits only when the credential epoch and force-cooldown checks still pass under lockAuthMutationContext
inv QR5 CodexRecoveryTracker: usage probe uTLS HTTP requests set Client.Timeout to zero, cap reads at 1 MiB, respect proxy and Chatgpt-Account-Id, and cancel on shutdown or auth change

cap Clock [clock] @ sdk/cliproxy/codex_quota_recovery.go: now(read)
cap CodexUsageAPI [network] @ sdk/cliproxy/codex_quota_recovery.go: fetch(read)
cap AuthManager [fs-write] @ sdk/cliproxy/auth/codex_quota_recovery.go: get(read), reset(write)
cap ManagementAPI [network] @ scripts/mini-hub/hubctl.py: listCredentials(read), resetCooldown(write)

step readAuth : string -> Eff<AuthManager.get | Clock.now, NotFound, TimedAuth>
step selectCandidate : TimedAuth -> CodexRecoveryCandidate
step fetchUsage : CodexRecoveryCandidate -> Eff<CodexUsageAPI.fetch, FetchError, RawUsageProbe>
step parseUsage : RawUsageProbe -> ParsedUsageProbe
step evaluateRestoration : ParsedUsageProbe -> RestorationAction
step commitReset : RestorationAction -> Eff<AuthManager.reset | Clock.now, PersistError, boolean>

step fetchCredentials : string -> Eff<ManagementAPI.listCredentials, HTTPError, CredentialQuery>
step selectManualTargets : CredentialQuery -> AuthIndex[]
step resetManualTargets : AuthIndex[] -> Eff<ManagementAPI.resetCooldown, HTTPError, number>

flow autoRecover = readAuth >=> selectCandidate >=> fetchUsage >=> parseUsage >=> evaluateRestoration >=> commitReset
flow manualReset = fetchCredentials >=> selectManualTargets >=> resetManualTargets

law L1 QR1 unseeded force cooldowns, credQuotaForceUntil, credentialQuotaShadow layers, SIWC, disabled, and non-quota cooldowns stay intact   check: prop codex-recovery-force-shadow
law L2 QR2 healthy pools and homeEnabled mode invoke zero usage fetches and startup scans restored .cds state   check: prop codex-recovery-lifecycle
law L3 QR3 repeating restored usage within 2m symmetric slack triggers at most one reset while new 5h or RegistrationEpoch windows re-enable recovery   check: prop codex-recovery-anti-flap
law L4 QR4 concurrent cooldown replacement or force cooldown arriving during fetch aborts commitReset without mutation   check: prop codex-recovery-epoch-cas
law L5 QR5 uTLS usage fetch client leaves Client.Timeout at zero, enforces 1 MiB limit, fails closed on non-200 or bad JSON, and cancels on shutdown   check: prop codex-recovery-probe-errors
law L6 AuthManager reset never rewrites token JSON files, surfaces .cds Save PersistError, and converges registry projections via applyAuthRegistryProjections   check: prop codex-recovery-persist-failure
law L7 ManagementAPI manual reset-cooldown requires secrets.json, handles null cooldowns, fails closed on 0 or ambiguous explicit targets, and never prints secrets   check: prop hubctl-reset-cooldown

abs sdk/cliproxy/auth/codex_quota_recovery.go: hides Codex OAuth quota epoch classification, force-shadow exclusion, /wham/usage restoration rules, and atomic epoch-CAS reset, callers sdk/cliproxy/codex_quota_recovery.go, deletion spreads 4, alt external Python launchd poller via /v8/management
abs sdk/cliproxy/codex_quota_recovery.go: hides bounded hook-driven cooldown polling, NeedsOriginalRequestOnResult false guard, anti-flap epoch memory, and uTLS zero-timeout fetch lifecycle, callers sdk/cliproxy/service_lifecycle.go, deletion spreads 3, alt inline polling loop inside Service.Run

rung R4
```

## Sessions

### S1 Recover Codex quota early in the proxy and expose hubctl cooldown reset

State. now
Depends on. None.
Baseline. `python3 scripts/mini-hub/test_mini_hub.py` passes 26 tests. `go test ./sdk/cliproxy/auth -run TestSoonestReset` passes. No Codex quota recovery or `hubctl reset-cooldown` tests exist.
Exit.
- [criterion:QR-FORCE-SHADOW] Given a cooled Codex auth with active force or `credentialQuotaShadow` layers, when recovery runs under `lockAuthMutationContext`, then `0` force or shadow layers clear.
- [criterion:QR-SCOPE-MODEL] Given `credential_quota`, model `quota`, `transient_rate_limit`, or `<= 2m` left, when selection runs, then only eligible account quota cooldowns match.
- [criterion:QR-PERSIST-CDS] Given a failing `.cds` save or changed registry epoch, when reset commits, then token JSON files stay untouched and projections converge.
- [criterion:QR-HOOK-LIFECYCLE] Given startup `.cds` restore, `homeEnabled`, 100 `OnResult` calls, or mid-probe `Shutdown`, then `homeEnabled` runs `0` probes and at most `1` runs per auth.
- [criterion:QR-AUTH-EDGE] [criterion:QR-PROBE-ERRORS] Given SIWC, bad `base_url`, missing token, HTTP 401/403/429/500, or `> 1 MiB` body, then `Client.Timeout` is `0` and errors back off `15m`.
- [criterion:QR-USAGE-EVAL] Given `primary_window`, `secondary_window`, `credits`, and `additional_rate_limits`, when evaluation runs, then restored usage clears at most `1` time per `2m` epoch window.
- [criterion:QR-HUBCTL-EDGES] Given missing `secrets.json`, `cooldowns: null`, bad targets, or `--dry-run`, when `hubctl` runs, then dry-run makes `0` writes and `0` secrets print.
Proof. `go test -race ./sdk/cliproxy/... && GOOS=solaris GOARCH=amd64 CGO_ENABLED=0 go build ./cmd/server && python3 scripts/mini-hub/test_mini_hub.py && python3 formal/check_upstream_sync.py && astack check proof`

| # | Step | Wave | Lane | Files | Covers | Exit | Proof | Checkpoint |
|---|---|---|---|---|---|---|---|---|
| 1 | Implement SDK Codex quota eligibility, `moego/ojson` parser, symmetric anti-flap decision, and atomic `ReleaseCredentialQuota` epoch-CAS reset with tests | W1 | a | sdk/cliproxy/auth/codex_quota_recovery.go#readAuth, sdk/cliproxy/auth/codex_quota_recovery.go#selectCandidate, sdk/cliproxy/auth/codex_quota_recovery.go#parseUsage, sdk/cliproxy/auth/codex_quota_recovery.go#evaluateRestoration, sdk/cliproxy/auth/codex_quota_recovery.go#commitReset, sdk/cliproxy/auth/codex_quota_recovery_test.go | D3, D5, D6, D8, D9, D12, D13, D16, D17 | All SDK controls pass with `-race` (`[control:codex-recovery-force-shadow]`, `[control:codex-recovery-scope-boundary]`, `[control:codex-recovery-persist-failure]`, `[control:codex-recovery-auth-edge]`, `[control:codex-recovery-usage-eval]`, `[control:codex-recovery-anti-flap]`, `[control:codex-recovery-epoch-cas]`) | `go test -race -v ./sdk/cliproxy/auth -run TestCodexQuotaRecovery` | report |
| 2 | Add `hubctl reset-cooldown` and `hubctl status` cooldown lines with edge-case unit tests | W1 | b | scripts/mini-hub/hubctl.py#fetchCredentials, scripts/mini-hub/hubctl.py#selectManualTargets, scripts/mini-hub/hubctl.py#resetManualTargets, scripts/mini-hub/test_mini_hub.py | D2, D5, D10, D18 | `[control:hubctl-reset-cooldown]` passes missing `secrets.json`, `cooldowns: null`, ambiguous target, zero-match, `--dry-run`, mid-batch HTTP failure, and secret-redaction checks | `python3 scripts/mini-hub/test_mini_hub.py` | report |
| 3 | Implement hook-driven `codexQuotaRecoveryWorker`, uTLS zero-timeout fetcher, and `Service` lifecycle hooks with deterministic clock tests | W2 | integrator | sdk/cliproxy/codex_quota_recovery.go#fetchUsage, sdk/cliproxy/codex_quota_recovery_test.go, sdk/cliproxy/service.go, sdk/cliproxy/service_lifecycle.go | D2, D3, D4, D6, D8, D12, D13, D15 | `[control:codex-recovery-lifecycle]`, `[control:codex-recovery-probe-errors]`, `[control:codex-recovery-no-post-connect-timeout]`, and `GOOS=solaris` build pass | `go test -race -v ./sdk/cliproxy -run TestCodexQuotaRecovery && GOOS=solaris GOARCH=amd64 CGO_ENABLED=0 go build ./sdk/cliproxy/...` | report |
| 4 | Add `CodexQuotaRecovery.tla`, proof matrix, finalize `ADR 0006` to `Accepted`, update `MINI_HUB.md`, and run `astack check proof` | W3 | integrator | formal/CodexQuotaRecovery.tla, formal/CodexQuotaRecovery.cfg, formal/codex-quota-recovery-matrix.json, docs/adr/0006-recover-codex-quota-early.md, docs/adr/README.md, MINI_HUB.md | D11, D14 | TLC passes all invariants, negative control violates an invariant, `astack check spec-drift`, `astack check adr`, `formal/check_upstream_sync.py`, and `astack check proof` exit 0 | `astack check spec-drift formal/codex-quota-recovery-matrix.json && python3 formal/check_upstream_sync.py && astack check proof` | report |

## Proof

- `go test -race ./sdk/cliproxy/...` passes with all new Codex quota recovery controls green.
- `go build -o test-output ./cmd/server && rm -f test-output && GOOS=solaris GOARCH=amd64 CGO_ENABLED=0 go build -o test-output-solaris ./cmd/server && rm -f test-output-solaris` exits `0`.
- `python3 scripts/mini-hub/test_mini_hub.py` passes including `[control:hubctl-reset-cooldown]`.
- `astack check spec-drift formal/codex-quota-recovery-matrix.json`, `python3 formal/check_upstream_sync.py`, and `astack check proof` exit `0`.

## Premises

- `GET https://chatgpt.com/backend-api/wham/usage` returns `"rate_limit.allowed": true` and `"rate_limit.limit_reached": false` when an early upstream Codex reset takes effect. Falsifier. A live Codex account accepts inference requests while `/backend-api/wham/usage` still reports `"limit_reached": true` or returns HTTP 404.
- `StartAutoRefresh` keeps Codex OAuth access tokens with a valid `refresh_token` fresh while in quota cooldown, and `OnAuthUpdated` clears 401 probe backoff after cold-boot token rotation. Falsifier. A cooled Codex credential with a valid `refresh_token` expires without refresh and stays stuck in 401 backoff.
- `helps.NewUtlsHTTPClient(ctx, cfg, auth, 0)` connects cleanly to `https://chatgpt.com/backend-api/wham/usage` with Chrome uTLS and zero `Client.Timeout`. Falsifier. `chatgpt.com` rejects the uTLS client with a TLS fingerprint 403 or `Client.Timeout` is non-zero.
- Upstream merges keep the 10-line `sdk/cliproxy/service.go` and `sdk/cliproxy/service_lifecycle.go` hook cheap to merge. Falsifier. Upstream removes `Service.Run` or `Service.Shutdown` lifecycle structure in one release.

## Risks

- Upstream OpenAI changes `/backend-api/wham/usage` schema or returns HTTP 401, 403, or 429. Mitigation. Fail closed on bad JSON, `> 1 MiB` bodies, or non-200 status. Back off `15m`, keep auth status unchanged, and keep `hubctl reset-cooldown` available.
- A model-specific `usage_limit_reached` cooldown triggers again right after reset. Mitigation. Require zero exhausted `additional_rate_limits` and cap automatic resets to 1 per symmetric `2m` `QuotaEpoch` window.
- Cooldown clears outside `OnAuthUpdated` (`RestoreCooldownStates`, `ResetQuota`, `RemoveIf`, `MarkResult`) leave stale state or race with `Shutdown`. Mitigation. Run startup reconcile, watch `OnResult` (`NeedsOriginalRequestOnResult() == false`), re-read live auth, cancel on `Shutdown`, and enforce epoch CAS under `lockAuthMutationContext`.

## Gates

- `subtract before you add`. n/a. Greenfield recovery worker and `hubctl` subcommand. Existing `/v8/management` endpoints are reused with no dead code to remove.
- `migrate callers then delete legacy APIs`. n/a. Existing `Manager.ResetQuota` stays intact for management and plugin callers, and `/v0/management` stays untouched per D7.

## Unresolved questions

None.
