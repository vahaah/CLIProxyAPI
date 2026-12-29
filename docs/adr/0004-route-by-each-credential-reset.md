# 0004. Route by the subscription reset of each credential

Status: Accepted
Date: 2026-12-12

## Context

The `soonest-reset-first` strategy sends new sessions to the credential whose subscription window resets first.
The request path selects across providers and calls the selector with the provider `mixed`.
The reset parser knows only Claude and Codex signals, so every credential read as unknown.
The selector then sampled each credential once and fell back to round-robin.
The Codex WebSocket preference also read the request provider, so it did not apply on this path.

## Decisions

### D1. The selector reads the provider of each credential

Read the `SubscriptionReset` of each candidate with its own `CredentialProvider`.
Use the provider argument only when a credential has no provider.
Key each `ColdSample` by the credential ID.
Apply the Codex WebSocket preference when every candidate is a Codex credential.
Keep the scheduler, the session affinity selector and the request path unchanged.

> Note 2026-12-29: The WebSocket preference also needs a downstream WebSocket request and at least one available credential with WebSocket support. The selector applies the preference first. Then it compares the resets of the credentials that remain.

### Formal claim

The model routes requests across a pool with three Claude credentials and one credential that has no reset signal.
A routed credential is the known credential with the earliest reset, or a `ColdSample` of a credential with no reset signal.
A pool with no known reset falls back to round-robin. The fixed pool of the model does not reach this case.
The model has no clock, so it does not prove that an old observation or sample expires.

> Note 2026-12-29: A credential with no known reset and no pick in the last 15 minutes goes before each known reset. The fallback to round-robin applies only after each such credential had its sample.

### Category composition

The artifact arrow `Pick` maps a credential pool and a request to the routed credential.
Its effects are the clock and the sample timestamps of the selector.
Equality compares the ID of the routed credential.
One arrow declares no composite, functor, or monad.

### Implementation correspondence

`SoonestResetSelector.Pick` gets the provider of each candidate from `executorKeyFromAuth` and `canonicalSchedulingProvider`.
The manager uses the same two functions to choose the executor of a credential.
`subscriptionReset` keeps its parser for each provider.
Callers keep the same `Selector` contract.

### Verification

[criterion:ROUTING-1] A new request through `Manager.Execute` uses the credential with the earliest reset, for Claude and Codex, with and without session affinity.
A Codex WebSocket request keeps its preference for WebSocket credentials.
A pool with several providers reads the reset of each credential with its own provider.
Run `TestSoonestResetExecuteRoutesNewRequestsToEarliestReset`, `TestSoonestResetExecuteReadsEachCredentialProviderInMixedPool` and `TestSoonestResetExecutePrefersCodexWebsocketAccounts`.
The negative control makes `Pick` read the request provider and must violate `RoutingFollowsResets`.

[Model](../../formal/QuotaRouting.tla), [configuration](../../formal/QuotaRouting.cfg), and
[control matrix](../../formal/quota-routing-matrix.json) define the executable contract.

## Consequences and limits

Quota use now goes to the window that expires first, as `MINI_HUB.md` states.
A credential with no reset signal still gets a periodic cold sample.
Revert the selector change to roll back.
