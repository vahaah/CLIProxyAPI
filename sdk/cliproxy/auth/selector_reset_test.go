package auth

import (
	"context"
	"errors"
	"net/http"
	"slices"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/registry"
	cliproxyexecutor "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/executor"
)

func resetTestAuth(id string, now time.Time, delay time.Duration) *Auth {
	return &Auth{ID: id, Quota: QuotaState{ObservedAt: now, Signals: map[string]string{
		"Anthropic-Ratelimit-Unified-7d-Reset": strconv.FormatInt(now.Add(delay).Unix(), 10),
	}}}
}

func TestSoonestResetPrefersWeeklyWindowAndHonorsAvailability(t *testing.T) {
	now := time.Now().Truncate(time.Second)
	selector := &SoonestResetSelector{nowFunc: func() time.Time { return now }}
	soon := resetTestAuth("soon", now, 24*time.Hour)
	later := resetTestAuth("later", now, 4*24*time.Hour)
	later.Quota.Signals["Anthropic-Ratelimit-Unified-5h-Reset"] = strconv.FormatInt(now.Add(time.Minute).Unix(), 10)
	disabled := resetTestAuth("disabled", now, time.Hour)
	disabled.Disabled = true
	cooling := resetTestAuth("cooling", now, 2*time.Hour)
	cooling.Quota.Exceeded, cooling.Quota.Reason, cooling.Quota.NextRecoverAt = true, "credential_quota", now.Add(time.Hour)
	for range 5 {
		got, errPick := selector.Pick(context.Background(), "claude", "model", cliproxyexecutor.Options{}, []*Auth{later, disabled, cooling, soon})
		if errPick != nil || got.ID != "soon" {
			t.Fatalf("Pick() = %v, %v; want soon", got, errPick)
		}
	}
	soon.Disabled = true
	got, errPick := selector.Pick(context.Background(), "claude", "model", cliproxyexecutor.Options{}, []*Auth{later, disabled, cooling, soon})
	if errPick != nil || got.ID != "later" {
		t.Fatalf("failover = %v, %v; want later", got, errPick)
	}
}

func TestSubscriptionResetParsesProviderSignalsAndRejectsStaleData(t *testing.T) {
	now := time.Date(2026, 10, 27, 12, 0, 0, 0, time.UTC)
	tests := []struct {
		name, provider string
		observed       time.Time
		signals        map[string]string
		want           time.Time
	}{
		{"claude RFC3339", "claude", now, map[string]string{"anthropic-ratelimit-unified-7d-reset": now.Add(time.Hour).Format(time.RFC3339)}, now.Add(time.Hour)},
		{"claude short fallback", "claude", now, map[string]string{"Anthropic-Ratelimit-Unified-5h-Reset": strconv.FormatInt(now.Add(time.Hour).Unix(), 10)}, now.Add(time.Hour)},
		{"codex weekly primary", "codex", now, map[string]string{
			"X-Codex-Primary-Window-Minutes": "10080", "X-Codex-Primary-Reset-After-Seconds": "86400",
			"X-Codex-Secondary-Window-Minutes": "300", "X-Codex-Secondary-Reset-After-Seconds": "60",
		}, now.Add(24 * time.Hour)},
		{"codex relative anchored to observation", "codex", now.Add(-5 * time.Minute), map[string]string{"X-Codex-Primary-Reset-After-Seconds": "600"}, now.Add(5 * time.Minute)},
		{"codex absolute wins", "codex", now, map[string]string{"X-Codex-Primary-Reset-At": strconv.FormatInt(now.Add(time.Hour).Unix(), 10), "X-Codex-Primary-Reset-After-Seconds": "600"}, now.Add(time.Hour)},
		{"expired", "claude", now, map[string]string{"Anthropic-Ratelimit-Unified-7d-Reset": strconv.FormatInt(now.Add(-time.Hour).Unix(), 10)}, time.Time{}},
		{"stale", "codex", now.Add(-16 * time.Minute), map[string]string{"X-Codex-Primary-Reset-After-Seconds": "86400"}, time.Time{}},
		{"missing observation", "codex", time.Time{}, map[string]string{"X-Codex-Primary-Reset-After-Seconds": "86400"}, time.Time{}},
		{"implausible", "codex", now, map[string]string{"X-Codex-Primary-Reset-After-Seconds": "999999999999999999"}, time.Time{}},
		{"future observation", "codex", now.Add(time.Hour), map[string]string{"X-Codex-Primary-Reset-After-Seconds": "600"}, time.Time{}},
		{"malformed", "claude", now, map[string]string{"Anthropic-Ratelimit-Unified-7d-Reset": "NaN"}, time.Time{}},
		{"unsupported provider", "gemini", now, map[string]string{"X-Codex-Primary-Reset-After-Seconds": "600"}, time.Time{}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := subscriptionReset(QuotaState{ObservedAt: test.observed, Signals: test.signals}, test.provider, now)
			if !got.Equal(test.want) {
				t.Fatalf("reset = %v, want %v", got, test.want)
			}
		})
	}
}

func TestSoonestResetSamplesUnknownAccountsAndRotatesTies(t *testing.T) {
	now := time.Now().Truncate(time.Second)
	selector := &SoonestResetSelector{nowFunc: func() time.Time { return now }}
	auths := []*Auth{resetTestAuth("known", now, time.Hour), {ID: "unknown-a"}, {ID: "unknown-b"}}
	for index, want := range []string{"unknown-a", "unknown-b", "known", "known"} {
		got, errPick := selector.Pick(context.Background(), "claude", "model", cliproxyexecutor.Options{}, auths)
		if errPick != nil || got.ID != want {
			t.Fatalf("pick %d = %v, %v; want %s", index, got, errPick, want)
		}
	}
	auths[1] = resetTestAuth("unknown-a", now, time.Hour)
	auths[2] = resetTestAuth("unknown-b", now, time.Hour)
	seen := make(map[string]bool)
	for range 3 {
		got, errPick := selector.Pick(context.Background(), "claude", "model", cliproxyexecutor.Options{}, auths)
		if errPick != nil {
			t.Fatal(errPick)
		}
		seen[got.ID] = true
	}
	if len(seen) != 3 {
		t.Fatalf("tied resets starved accounts: %v", seen)
	}
	// Expire the observation and sampling timestamps without sleeping.
	now = now.Add(16 * time.Minute)
	got, errPick := selector.Pick(context.Background(), "claude", "model", cliproxyexecutor.Options{}, auths)
	if errPick != nil || got == nil {
		t.Fatalf("stale pool should fall back to round-robin: %v", errPick)
	}
}

func TestSoonestResetPreservesSessionsWhenQuotaOrderChanges(t *testing.T) {
	now := time.Now().Truncate(time.Second)
	selector := NewSessionAffinitySelector(&SoonestResetSelector{})
	defer selector.Stop()
	auths := []*Auth{resetTestAuth("a", now, time.Hour), resetTestAuth("b", now, 24*time.Hour)}
	opts := cliproxyexecutor.Options{Headers: http.Header{"X-Claude-Code-Session-Id": {"sticky-session"}}}
	pick := func(want string) {
		t.Helper()
		got, errPick := selector.Pick(context.Background(), "claude", "model", opts, auths)
		if errPick != nil || got.ID != want {
			t.Fatalf("Pick() = %v, %v; want %s", got, errPick, want)
		}
	}
	pick("a")
	auths[1] = resetTestAuth("b", now, time.Minute)
	pick("a")
	opts.Headers.Set("X-Claude-Code-Session-Id", "new-session")
	pick("b")
	opts.Headers.Set("X-Claude-Code-Session-Id", "sticky-session")
	auths[0].Disabled = true
	pick("b")
}

type resetRouteLog struct {
	mu      sync.Mutex
	authIDs []string
}

type resetRouteExecutor struct {
	provider string
	log      *resetRouteLog
}

func (e *resetRouteExecutor) Identifier() string { return e.provider }

func (e *resetRouteExecutor) Execute(_ context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
	e.log.mu.Lock()
	defer e.log.mu.Unlock()
	e.log.authIDs = append(e.log.authIDs, auth.ID)
	return cliproxyexecutor.Response{Payload: []byte(`{}`)}, nil
}

func (e *resetRouteExecutor) ExecuteStream(context.Context, *Auth, cliproxyexecutor.Request, cliproxyexecutor.Options) (*cliproxyexecutor.StreamResult, error) {
	return nil, errors.New("streaming is not used by this test")
}

func (e *resetRouteExecutor) Refresh(_ context.Context, auth *Auth) (*Auth, error) {
	return auth, nil
}

func (e *resetRouteExecutor) CountTokens(context.Context, *Auth, cliproxyexecutor.Request, cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
	return cliproxyexecutor.Response{}, nil
}

func (e *resetRouteExecutor) HttpRequest(context.Context, *Auth, *http.Request) (*http.Response, error) {
	return nil, errors.New("raw HTTP is not used by this test")
}

func resetRouteSignals(provider string, now time.Time, delay time.Duration) map[string]string {
	switch provider {
	case "codex":
		return map[string]string{
			"X-Codex-Primary-Window-Minutes":      "10080",
			"X-Codex-Primary-Reset-After-Seconds": strconv.FormatInt(int64(delay/time.Second), 10),
		}
	case "claude":
		return map[string]string{"Anthropic-Ratelimit-Unified-7d-Reset": strconv.FormatInt(now.Add(delay).Unix(), 10)}
	default:
		return nil
	}
}

type resetRouteAccount struct {
	id, provider string
	delay        time.Duration
	websockets   bool
}

func executeResetRoute(t *testing.T, ctx context.Context, selector Selector, model string, accounts []resetRouteAccount, requests int) []string {
	t.Helper()
	manager := NewManager(nil, selector, nil)
	log := &resetRouteLog{}
	var providers []string
	now := time.Now()
	reg := registry.GetGlobalRegistry()
	for _, account := range accounts {
		if !slices.Contains(providers, account.provider) {
			providers = append(providers, account.provider)
			manager.RegisterExecutor(&resetRouteExecutor{provider: account.provider, log: log})
		}
		registerCapabilityTestAuth(t, manager, &Auth{
			ID:       account.id,
			Provider: account.provider,
			Attributes: map[string]string{
				AttributeAuthKind: AuthKindAPIKey,
				AttributeAPIKey:   account.id,
				"websockets":      strconv.FormatBool(account.websockets),
			},
			Quota: QuotaState{ObservedAt: now, Signals: resetRouteSignals(account.provider, now, account.delay)},
		})
		reg.RegisterClient(account.id, account.provider, []*registry.ModelInfo{{ID: model}})
		t.Cleanup(func() { reg.UnregisterClient(account.id) })
		manager.RefreshSchedulerEntry(account.id)
	}
	for request := range requests {
		opts := cliproxyexecutor.Options{Headers: http.Header{"X-Session-Id": {model + "-session-" + strconv.Itoa(request)}}}
		if _, errExecute := manager.Execute(ctx, providers, cliproxyexecutor.Request{Model: model}, opts); errExecute != nil {
			t.Fatalf("Execute() error = %v", errExecute)
		}
	}
	log.mu.Lock()
	defer log.mu.Unlock()
	return append([]string(nil), log.authIDs...)
}

func TestSoonestResetExecuteRoutesNewRequestsToEarliestReset(t *testing.T) {
	for _, tc := range []struct {
		name, key, provider string
		affinity            bool
	}{
		{"claude bare [control:reset-route-execute]", "claude-bare", "claude", false},
		{"claude with session affinity", "claude-affinity", "claude", true},
		{"codex bare", "codex-bare", "codex", false},
		{"codex with session affinity", "codex-affinity", "codex", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var selector Selector = &SoonestResetSelector{}
			if tc.affinity {
				sticky := NewSessionAffinitySelectorWithConfig(SessionAffinityConfig{Fallback: selector, TTL: time.Hour})
				t.Cleanup(sticky.Stop)
				selector = sticky
			}
			soonID := tc.key + "-soon"
			got := executeResetRoute(t, t.Context(), selector, "reset-route-"+tc.key, []resetRouteAccount{
				{id: tc.key + "-late", provider: tc.provider, delay: 4 * 24 * time.Hour},
				{id: soonID, provider: tc.provider, delay: 24 * time.Hour},
				{id: tc.key + "-middle", provider: tc.provider, delay: 2 * 24 * time.Hour},
			}, 3)
			if want := []string{soonID, soonID, soonID}; !slices.Equal(got, want) {
				t.Fatalf("routed auths = %v, want %v", got, want)
			}
		})
	}
}

func TestSoonestResetExecuteReadsEachCredentialProviderInMixedPool(t *testing.T) {
	t.Run("claude resets with a gemini cold sample [control:reset-route-mixed-pool]", func(t *testing.T) {
		got := executeResetRoute(t, t.Context(), &SoonestResetSelector{}, "reset-route-mixed-pool", []resetRouteAccount{
			{id: "mixed-pool-claude-late", provider: "claude", delay: 4 * 24 * time.Hour},
			{id: "mixed-pool-claude-soon", provider: "claude", delay: 24 * time.Hour},
			{id: "mixed-pool-gemini", provider: "gemini"},
		}, 3)
		if want := []string{"mixed-pool-gemini", "mixed-pool-claude-soon", "mixed-pool-claude-soon"}; !slices.Equal(got, want) {
			t.Fatalf("routed auths = %v, want %v", got, want)
		}
	})
}

func TestSoonestResetExecutePrefersCodexWebsocketAccounts(t *testing.T) {
	t.Run("websocket account wins [control:reset-route-websocket]", func(t *testing.T) {
		ctx := cliproxyexecutor.WithDownstreamWebsocket(t.Context())
		got := executeResetRoute(t, ctx, &SoonestResetSelector{}, "reset-route-codex-websocket", []resetRouteAccount{
			{id: "codex-websocket-soon-http", provider: "codex", delay: 24 * time.Hour},
			{id: "codex-websocket-late-ws", provider: "codex", delay: 4 * 24 * time.Hour, websockets: true},
		}, 2)
		if want := []string{"codex-websocket-late-ws", "codex-websocket-late-ws"}; !slices.Equal(got, want) {
			t.Fatalf("routed auths = %v, want %v", got, want)
		}
	})
	t.Run("mixed pool keeps every provider", func(t *testing.T) {
		ctx := cliproxyexecutor.WithDownstreamWebsocket(t.Context())
		got := executeResetRoute(t, ctx, &SoonestResetSelector{}, "reset-route-mixed-websocket", []resetRouteAccount{
			{id: "mixed-websocket-a-codex-late-ws", provider: "codex", delay: 4 * 24 * time.Hour, websockets: true},
			{id: "mixed-websocket-b-claude-soon", provider: "claude", delay: 24 * time.Hour},
		}, 2)
		if want := []string{"mixed-websocket-b-claude-soon", "mixed-websocket-b-claude-soon"}; !slices.Equal(got, want) {
			t.Fatalf("routed auths = %v, want %v", got, want)
		}
	})
}

func TestSoonestResetConcurrent(t *testing.T) {
	now := time.Now()
	selector := &SoonestResetSelector{}
	auths := []*Auth{resetTestAuth("a", now, time.Hour), resetTestAuth("b", now, time.Hour)}
	var wg sync.WaitGroup
	for range 32 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for range 20 {
				if _, errPick := selector.Pick(context.Background(), "claude", "model", cliproxyexecutor.Options{}, auths); errPick != nil {
					t.Error(errPick)
				}
			}
		}()
	}
	wg.Wait()
}
