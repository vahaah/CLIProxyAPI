package cliproxy

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/runtime/executor/helps"
	coreauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth"
	"github.com/router-for-me/CLIProxyAPI/v8/sdk/config"
)

type fakeClock struct {
	mu      sync.Mutex
	now     time.Time
	waiters []*fakeTimer
	armed   chan time.Duration
}

type fakeTimer struct {
	deadline time.Time
	ch       chan time.Time
	stopped  bool
}

func newFakeClock(start time.Time) *fakeClock {
	return &fakeClock{
		now:   start.UTC().Round(0),
		armed: make(chan time.Duration, 64),
	}
}

func (c *fakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *fakeClock) NewTimer(d time.Duration) (<-chan time.Time, func() bool) {
	c.mu.Lock()
	ch := make(chan time.Time, 1)
	timer := &fakeTimer{deadline: c.now.Add(d), ch: ch}
	if d <= 0 {
		ch <- c.now
	} else {
		c.waiters = append(c.waiters, timer)
	}
	c.mu.Unlock()

	select {
	case c.armed <- d:
	default:
	}

	stop := func() bool {
		c.mu.Lock()
		defer c.mu.Unlock()
		if timer.stopped {
			return false
		}
		timer.stopped = true
		return true
	}
	return ch, stop
}

func (c *fakeClock) Advance(d time.Duration) {
	c.mu.Lock()
	c.now = c.now.Add(d)
	now := c.now
	remaining := c.waiters[:0]
	var fire []*fakeTimer
	for _, w := range c.waiters {
		if w.stopped {
			continue
		}
		if !w.deadline.After(now) {
			w.stopped = true
			fire = append(fire, w)
			continue
		}
		remaining = append(remaining, w)
	}
	c.waiters = remaining
	c.mu.Unlock()

	for _, w := range fire {
		select {
		case w.ch <- now:
		default:
		}
	}
}

func (c *fakeClock) WaitArmed(t *testing.T) time.Duration {
	t.Helper()
	select {
	case d := <-c.armed:
		return d
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for worker timer arm")
		return 0
	}
}

type stubCodexUsageFetcher struct {
	fn func(ctx context.Context, auth *coreauth.Auth, now time.Time) (codexUsageFetchResult, error)
}

func (s *stubCodexUsageFetcher) FetchCodexUsage(ctx context.Context, auth *coreauth.Auth, now time.Time) (codexUsageFetchResult, error) {
	return s.fn(ctx, auth, now)
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func newTestCodexAuth(id string, deadline, updatedAt time.Time) *coreauth.Auth {
	auth := &coreauth.Auth{
		ID:          id,
		Provider:    "codex",
		Status:      coreauth.StatusActive,
		Unavailable: false,
		UpdatedAt:   updatedAt.UTC().Round(0),
		Metadata: map[string]any{
			"type":         "codex",
			"access_token": "tok-" + id,
			"account_id":   "acct-" + id,
		},
	}
	if !deadline.IsZero() {
		dl := deadline.UTC().Round(0)
		auth.Unavailable = true
		auth.Status = coreauth.StatusError
		auth.NextRetryAfter = dl
		auth.Quota = coreauth.QuotaState{
			Exceeded:      true,
			Reason:        "credential_quota",
			NextRecoverAt: dl,
		}
		auth.ModelStates = map[string]*coreauth.ModelState{
			"gpt-6.1-terra": {
				Status:         coreauth.StatusError,
				Unavailable:    true,
				NextRetryAfter: dl,
				Quota: coreauth.QuotaState{
					Exceeded:      true,
					Reason:        "credential_quota",
					NextRecoverAt: dl,
				},
			},
		}
	}
	return auth
}

func restoredCodexUsageSnapshot() coreauth.CodexUsageSnapshot {
	return coreauth.CodexUsageSnapshot{
		PlanType: "pro",
		RateLimit: &coreauth.CodexRateLimit{
			Allowed:      true,
			LimitReached: false,
			Primary: &coreauth.CodexUsageWindow{
				UsedPercent:        1,
				LimitWindowSeconds: 604800,
			},
		},
	}
}

func exhaustedCodexUsageSnapshot() coreauth.CodexUsageSnapshot {
	return coreauth.CodexUsageSnapshot{
		PlanType: "pro",
		RateLimit: &coreauth.CodexRateLimit{
			Allowed:      false,
			LimitReached: true,
			Primary: &coreauth.CodexUsageWindow{
				UsedPercent:        100,
				LimitWindowSeconds: 604800,
			},
		},
	}
}

func waitFetch(t *testing.T, ch <-chan int) int {
	t.Helper()
	select {
	case v := <-ch:
		return v
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for probe fetch")
		return 0
	}
}

func syncWorker(t *testing.T, w *codexQuotaRecoveryWorker) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := w.waitSync(ctx); err != nil {
		t.Fatalf("waitSync: %v", err)
	}
}

func TestCodexQuotaRecoveryLifecycle(t *testing.T) {
	t.Log("[control:codex-recovery-lifecycle]")

	t.Run("disabled_when_home_enabled", func(t *testing.T) {
		mgr := coreauth.NewManager(nil, nil, nil)
		baseNow := time.Now().UTC().Truncate(time.Second)
		cooled := newTestCodexAuth("codex-home.json", baseNow.Add(4*time.Hour), baseNow.Add(-2*time.Hour))
		if _, err := mgr.Register(context.Background(), cooled); err != nil {
			t.Fatalf("register: %v", err)
		}
		cfg := &config.Config{}
		cfg.Home.Enabled = true
		svc := &Service{
			cfg:         cfg,
			coreManager: mgr,
		}
		var calls atomic.Int32
		clock := newFakeClock(baseNow)
		w := svc.startCodexQuotaRecoveryWithOptions(context.Background(), codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(context.Context, *coreauth.Auth, time.Time) (codexUsageFetchResult, error) {
				calls.Add(1)
				return codexUsageFetchResult{}, nil
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w != nil {
			t.Fatalf("expected nil worker when homeEnabled=true")
		}
		if calls.Load() != 0 {
			t.Fatalf("expected 0 fetches when homeEnabled=true, got %d", calls.Load())
		}
	})

	t.Run("healthy_pool_zero_probes_and_reduced_stream_hook_preserved", func(t *testing.T) {
		mgr := coreauth.NewManager(nil, nil, nil)
		baseNow := time.Now().UTC().Truncate(time.Second)
		healthy := newTestCodexAuth("codex-healthy.json", time.Time{}, baseNow)
		if _, err := mgr.Register(context.Background(), healthy); err != nil {
			t.Fatalf("register: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		var calls atomic.Int32
		clock := newFakeClock(baseNow)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(context.Context, *coreauth.Auth, time.Time) (codexUsageFetchResult, error) {
				calls.Add(1)
				return codexUsageFetchResult{}, nil
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected non-nil worker")
		}
		if w.NeedsOriginalRequestOnResult() {
			t.Fatal("NeedsOriginalRequestOnResult() must return false")
		}
		syncWorker(t, w)
		if err := w.stop(context.Background()); err != nil {
			t.Fatalf("stop: %v", err)
		}
		if len(clock.armed) != 0 {
			t.Fatalf("expected 0 armed timers for healthy pool, got %d", len(clock.armed))
		}
		if calls.Load() != 0 {
			t.Fatalf("expected 0 probes for healthy pool, got %d", calls.Load())
		}
	})

	t.Run("startup_restored_cds_recovers_immediately_and_anti_flaps_same_epoch", func(t *testing.T) {
		cdsDir := t.TempDir()
		cdsStore := coreauth.NewFileCooldownStateStore(cdsDir)
		baseNow := time.Now().UTC().Truncate(time.Second)
		deadline := baseNow.Add(13 * time.Hour)
		if err := cdsStore.Save(context.Background(), []coreauth.CooldownStateRecord{
			{
				Provider:       "codex",
				AuthID:         "codex-restored.json",
				Status:         string(coreauth.StatusError),
				NextRetryAfter: deadline,
				Reason:         "credential_quota",
				Quota: coreauth.QuotaState{
					Exceeded:      true,
					Reason:        "credential_quota",
					NextRecoverAt: deadline,
				},
				UpdatedAt:              baseNow.Add(-2 * time.Hour),
				ForceCooldownEvaluated: true,
			},
		}); err != nil {
			t.Fatalf("seed cds: %v", err)
		}
		mgr := coreauth.NewManager(nil, nil, nil)
		mgr.SetCooldownStateStore(cdsStore)
		healthy := newTestCodexAuth("codex-restored.json", time.Time{}, baseNow)
		if _, err := mgr.Register(context.Background(), healthy); err != nil {
			t.Fatalf("register: %v", err)
		}
		if err := mgr.RestoreCooldownStates(context.Background()); err != nil {
			t.Fatalf("RestoreCooldownStates: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		var calls atomic.Int32
		probeDone := make(chan struct{}, 4)
		clock := newFakeClock(baseNow)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(context.Context, *coreauth.Auth, time.Time) (codexUsageFetchResult, error) {
				calls.Add(1)
				defer func() { probeDone <- struct{}{} }()
				return codexUsageFetchResult{snapshot: restoredCodexUsageSnapshot()}, nil
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected worker")
		}
		defer func() { _ = w.stop(context.Background()) }()

		select {
		case <-probeDone:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for startup probe")
		}
		syncWorker(t, w)

		got, ok := mgr.GetByID("codex-restored.json")
		if !ok || got.Unavailable || got.Quota.Exceeded {
			t.Fatalf("expected restored codex auth cleared, got unavailable=%t exceeded=%t", got.Unavailable, got.Quota.Exceeded)
		}
		if calls.Load() != 1 {
			t.Fatalf("expected 1 startup probe, got %d", calls.Load())
		}
		loadedRecords, errLoad := cdsStore.Load(context.Background())
		if errLoad != nil {
			t.Fatalf("reload cds: %v", errLoad)
		}
		if len(loadedRecords) != 0 {
			t.Fatalf("expected persisted .cds cleared after recovery, got %d records", len(loadedRecords))
		}

		reCooled := got.Clone()
		reCooled.Unavailable = true
		reCooled.Status = coreauth.StatusError
		reCooled.NextRetryAfter = deadline.Add(30 * time.Second)
		reCooled.UpdatedAt = baseNow.Add(-1 * time.Hour)
		reCooled.Quota = coreauth.QuotaState{
			Exceeded:      true,
			Reason:        "credential_quota",
			NextRecoverAt: deadline.Add(30 * time.Second),
		}
		if _, err := mgr.Update(context.Background(), reCooled); err != nil {
			t.Fatalf("re-cool update: %v", err)
		}
		syncWorker(t, w)
		if calls.Load() != 1 {
			t.Fatalf("expected anti-flap to suppress second probe for same epoch window, got %d calls", calls.Load())
		}
	})

	t.Run("concurrent_on_result_coalesces_to_single_probe_and_service_shutdown_cancels_mid_probe", func(t *testing.T) {
		mgr := coreauth.NewManager(nil, nil, nil)
		baseNow := time.Now().UTC().Truncate(time.Second)
		cooled := newTestCodexAuth("codex-flood.json", baseNow.Add(6*time.Hour), baseNow)
		if _, err := mgr.Register(context.Background(), cooled); err != nil {
			t.Fatalf("register: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		clock := newFakeClock(baseNow)
		probeStarted := make(chan struct{}, 8)
		probeCanceled := make(chan struct{}, 8)
		var calls atomic.Int32

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(fetchCtx context.Context, _ *coreauth.Auth, _ time.Time) (codexUsageFetchResult, error) {
				calls.Add(1)
				probeStarted <- struct{}{}
				<-fetchCtx.Done()
				probeCanceled <- struct{}{}
				return codexUsageFetchResult{}, fetchCtx.Err()
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected worker")
		}

		gotDelay := clock.WaitArmed(t)
		if gotDelay != defaultCodexRecoveryInterval {
			t.Fatalf("expected initial delay %s, got %s", defaultCodexRecoveryInterval, gotDelay)
		}

		var wg sync.WaitGroup
		for range 100 {
			wg.Add(1)
			go func() {
				defer wg.Done()
				w.OnResult(context.Background(), coreauth.Result{AuthID: "codex-flood.json", Provider: "codex"})
			}()
		}
		wg.Wait()
		syncWorker(t, w)

		clock.Advance(defaultCodexRecoveryInterval)
		select {
		case <-probeStarted:
		case <-time.After(2 * time.Second):
			t.Fatal("expected probe to start after interval")
		}

		for range 50 {
			w.OnResult(context.Background(), coreauth.Result{AuthID: "codex-flood.json", Provider: "codex"})
		}
		syncWorker(t, w)

		stopCtx, stopCancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer stopCancel()
		if err := svc.Shutdown(stopCtx); err != nil {
			t.Fatalf("Service.Shutdown failed: %v", err)
		}

		select {
		case <-probeCanceled:
		case <-time.After(2 * time.Second):
			t.Fatal("expected in-flight probe context to cancel on Shutdown")
		}
		if calls.Load() != 1 {
			t.Fatalf("expected at most 1 in-flight probe under concurrent OnResult flood, got %d", calls.Load())
		}
	})

	t.Run("stale_canceled_probe_cannot_overlap_or_poison_replacement_probe", func(t *testing.T) {
		mgr := coreauth.NewManager(nil, nil, nil)
		baseNow := time.Now().UTC().Truncate(time.Second)
		deadline := baseNow.Add(6 * time.Hour)
		cooled := newTestCodexAuth("codex-overlap.json", deadline, baseNow.Add(-1*time.Hour))
		if _, err := mgr.Register(context.Background(), cooled); err != nil {
			t.Fatalf("register: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		clock := newFakeClock(baseNow)

		probe1Started := make(chan struct{})
		probe1Canceled := make(chan struct{})
		probe1Release := make(chan struct{})
		var releaseOnce sync.Once
		releaseProbe1 := func() { releaseOnce.Do(func() { close(probe1Release) }) }
		probe2Done := make(chan struct{})
		var calls atomic.Int32
		var activeCount atomic.Int32
		var maxConcurrent atomic.Int32

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(fetchCtx context.Context, _ *coreauth.Auth, _ time.Time) (codexUsageFetchResult, error) {
				cur := activeCount.Add(1)
				for {
					prev := maxConcurrent.Load()
					if cur <= prev || maxConcurrent.CompareAndSwap(prev, cur) {
						break
					}
				}
				defer activeCount.Add(-1)

				n := calls.Add(1)
				if n == 1 {
					close(probe1Started)
					<-fetchCtx.Done()
					close(probe1Canceled)
					<-probe1Release
					return codexUsageFetchResult{}, fetchCtx.Err()
				}
				defer close(probe2Done)
				return codexUsageFetchResult{snapshot: restoredCodexUsageSnapshot()}, nil
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected worker")
		}
		defer func() {
			releaseProbe1()
			_ = w.stop(context.Background())
		}()

		_ = clock.WaitArmed(t)
		clock.Advance(defaultCodexRecoveryInterval)
		select {
		case <-probe1Started:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for probe 1 start")
		}

		ineligible, _ := mgr.GetByID("codex-overlap.json")
		ineligible.Metadata["access_token"] = ""
		if _, err := mgr.Update(context.Background(), ineligible); err != nil {
			t.Fatalf("clear access token: %v", err)
		}
		syncWorker(t, w)
		select {
		case <-probe1Canceled:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for probe 1 cancel")
		}

		clock.Advance(defaultCodexRecoveryInterval)
		reenabled, _ := mgr.GetByID("codex-overlap.json")
		reenabled.Metadata["access_token"] = "tok-codex-overlap.json"
		if _, err := mgr.Update(context.Background(), reenabled); err != nil {
			t.Fatalf("restore access token: %v", err)
		}
		syncWorker(t, w)
		if gotCalls := calls.Load(); gotCalls != 1 {
			t.Fatalf("replacement probe overlapped still-unwinding probe 1: calls=%d maxConcurrent=%d", gotCalls, maxConcurrent.Load())
		}

		releaseProbe1()
		select {
		case <-probe2Done:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for replacement probe 2 after probe 1 unwound")
		}
		syncWorker(t, w)

		if maxConcurrent.Load() != 1 {
			t.Fatalf("expected maxConcurrent=1, got %d", maxConcurrent.Load())
		}
		got, ok := mgr.GetByID("codex-overlap.json")
		if !ok || got.Unavailable || got.Quota.Exceeded {
			t.Fatalf("expected replacement probe 2 to clear cooldown without backoff, got unavailable=%t exceeded=%t", got.Unavailable, got.Quota.Exceeded)
		}
	})

	t.Run("temporary_eligibility_block_reconsiders_after_expiry_without_probing_early", func(t *testing.T) {
		cdsDir := t.TempDir()
		cdsStore := coreauth.NewFileCooldownStateStore(cdsDir)
		baseNow := time.Now().UTC().Truncate(time.Second)
		quotaDeadline := baseNow.Add(8 * time.Hour)
		retryRestrictionUntil := baseNow.Add(10 * time.Minute)
		if err := cdsStore.Save(context.Background(), []coreauth.CooldownStateRecord{
			{
				Provider:                    "codex",
				AuthID:                      "codex-temp-block.json",
				Status:                      string(coreauth.StatusError),
				NextRetryAfter:              quotaDeadline,
				CredentialRetryAfter:        retryRestrictionUntil,
				NonAuthCredentialRetryAfter: retryRestrictionUntil,
				Reason:                      "credential_quota",
				Quota: coreauth.QuotaState{
					Exceeded:      true,
					Reason:        "credential_quota",
					NextRecoverAt: quotaDeadline,
				},
				UpdatedAt:              baseNow.Add(-2 * time.Hour),
				ForceCooldownEvaluated: true,
			},
		}); err != nil {
			t.Fatalf("seed cds: %v", err)
		}
		mgr := coreauth.NewManager(nil, nil, nil)
		mgr.SetCooldownStateStore(cdsStore)
		healthy := newTestCodexAuth("codex-temp-block.json", time.Time{}, baseNow)
		if _, err := mgr.Register(context.Background(), healthy); err != nil {
			t.Fatalf("register: %v", err)
		}
		if err := mgr.RestoreCooldownStates(context.Background()); err != nil {
			t.Fatalf("RestoreCooldownStates: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		clock := newFakeClock(baseNow)
		var calls atomic.Int32
		probeDone := make(chan struct{}, 4)

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(context.Context, *coreauth.Auth, time.Time) (codexUsageFetchResult, error) {
				calls.Add(1)
				defer func() { probeDone <- struct{}{} }()
				return codexUsageFetchResult{snapshot: restoredCodexUsageSnapshot()}, nil
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected worker")
		}
		defer func() { _ = w.stop(context.Background()) }()

		if gotDelay := clock.WaitArmed(t); gotDelay != 10*time.Minute {
			t.Fatalf("expected reconsideration timer for 10m restriction expiry, got %s", gotDelay)
		}
		clock.Advance(5 * time.Minute)
		syncWorker(t, w)
		if calls.Load() != 0 {
			t.Fatalf("expected 0 probes while temporary restriction is active, got %d", calls.Load())
		}

		clock.Advance(5 * time.Minute)
		select {
		case <-probeDone:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for probe after temporary restriction expired")
		}
		deadlineWait := time.Now().Add(2 * time.Second)
		var got *coreauth.Auth
		var ok bool
		for time.Now().Before(deadlineWait) {
			syncWorker(t, w)
			got, ok = mgr.GetByID("codex-temp-block.json")
			if ok && !got.Unavailable && !got.Quota.Exceeded {
				break
			}
		}
		if !ok || got.Unavailable || got.Quota.Exceeded {
			t.Fatalf("expected recovery after temporary restriction expired, got unavailable=%t exceeded=%t", got.Unavailable, got.Quota.Exceeded)
		}
		if calls.Load() != 1 {
			t.Fatalf("expected exactly 1 probe after expiry, got %d", calls.Load())
		}
	})

	t.Run("remove_and_manual_reset_prune_tracked_state", func(t *testing.T) {
		mgr := coreauth.NewManager(nil, nil, nil)
		baseNow := time.Now().UTC().Truncate(time.Second)
		cooled := newTestCodexAuth("codex-manual.json", baseNow.Add(6*time.Hour), baseNow)
		if _, err := mgr.Register(context.Background(), cooled); err != nil {
			t.Fatalf("register: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		clock := newFakeClock(baseNow)
		var calls atomic.Int32
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(context.Context, *coreauth.Auth, time.Time) (codexUsageFetchResult, error) {
				calls.Add(1)
				return codexUsageFetchResult{snapshot: exhaustedCodexUsageSnapshot()}, nil
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected worker")
		}
		defer func() { _ = w.stop(context.Background()) }()

		_ = clock.WaitArmed(t)
		if _, _, err := mgr.ResetQuota(context.Background(), "codex-manual.json"); err != nil {
			t.Fatalf("manual ResetQuota: %v", err)
		}
		clock.Advance(defaultCodexRecoveryInterval)
		syncWorker(t, w)
		if calls.Load() != 0 {
			t.Fatalf("expected 0 probes after manual ResetQuota cleared cooldown, got %d", calls.Load())
		}
	})
}

func TestCodexQuotaRecoveryProbeErrorsAndBackoff(t *testing.T) {
	t.Log("[control:codex-recovery-probe-errors]")
	t.Log("[control:codex-recovery-no-post-connect-timeout]")

	t.Run("http_fetcher_zero_timeout_headers_and_error_cases", func(t *testing.T) {
		baseNow := time.Now().UTC().Truncate(time.Second)
		mgr := coreauth.NewManager(nil, nil, nil)
		cfg := &config.Config{}
		cfg.CodexHeaderDefaults.UserAgent = "custom-codex-ua/1.0"
		svc := &Service{cfg: cfg, coreManager: mgr}

		auth := newTestCodexAuth("codex-http.json", baseNow.Add(4*time.Hour), baseNow)
		var inspectedTimeout time.Duration = -1
		var gotHeaders http.Header
		var gotMethod, gotURL string

		fetcher := &codexUsageHTTPFetcher{
			service:  svc,
			usageURL: defaultCodexUsageURL,
			clientBuilder: func(ctx context.Context, c *config.Config, a *coreauth.Auth, timeout time.Duration) *http.Client {
				client := helps.NewUtlsHTTPClient(ctx, c, a, timeout)
				inspectedTimeout = client.Timeout
				return client
			},
		}

		rt := roundTripFunc(func(req *http.Request) (*http.Response, error) {
			gotMethod = req.Method
			gotURL = req.URL.String()
			gotHeaders = req.Header.Clone()
			body := `{"plan_type":"pro","rate_limit":{"allowed":true,"limit_reached":false,"primary_window":{"used_percent":1,"limit_window_seconds":604800,"reset_after_seconds":570000,"reset_at":1798846432}}}`
			return &http.Response{
				StatusCode: http.StatusOK,
				Header:     make(http.Header),
				Body:       io.NopCloser(strings.NewReader(body)),
			}, nil
		})
		ctx := context.WithValue(context.Background(), "cliproxy.roundtripper", http.RoundTripper(rt))
		res, err := fetcher.FetchCodexUsage(ctx, auth, baseNow)
		if err != nil {
			t.Fatalf("FetchCodexUsage unexpected error: %v", err)
		}
		if inspectedTimeout != 0 {
			t.Fatalf("expected Client.Timeout == 0, got %s", inspectedTimeout)
		}
		if gotMethod != http.MethodGet || gotURL != defaultCodexUsageURL {
			t.Fatalf("unexpected request %s %s", gotMethod, gotURL)
		}
		if gotHeaders.Get("Authorization") != "Bearer tok-codex-http.json" {
			t.Fatalf("unexpected Authorization header: %q", gotHeaders.Get("Authorization"))
		}
		if gotHeaders.Get("Chatgpt-Account-Id") != "acct-codex-http.json" {
			t.Fatalf("unexpected Chatgpt-Account-Id header: %q", gotHeaders.Get("Chatgpt-Account-Id"))
		}
		if gotHeaders.Get("User-Agent") != "custom-codex-ua/1.0" {
			t.Fatalf("unexpected User-Agent header: %q", gotHeaders.Get("User-Agent"))
		}
		if res.snapshot.RateLimit == nil || !res.snapshot.RateLimit.Allowed {
			t.Fatalf("expected parsed restored snapshot, got %+v", res.snapshot)
		}

		errorCases := []struct {
			name            string
			rt              roundTripFunc
			wantRetryAfter  time.Duration
			wantErrContains string
		}{
			{
				name: "http_401",
				rt: func(*http.Request) (*http.Response, error) {
					return &http.Response{StatusCode: http.StatusUnauthorized, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`{"detail":"unauthorized"}`))}, nil
				},
				wantErrContains: "401",
			},
			{
				name: "http_403",
				rt: func(*http.Request) (*http.Response, error) {
					return &http.Response{StatusCode: http.StatusForbidden, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`forbidden`))}, nil
				},
				wantErrContains: "403",
			},
			{
				name: "http_429_with_retry_after",
				rt: func(*http.Request) (*http.Response, error) {
					h := make(http.Header)
					h.Set("Retry-After", "1800")
					return &http.Response{StatusCode: http.StatusTooManyRequests, Header: h, Body: io.NopCloser(strings.NewReader(`slow down`))}, nil
				},
				wantRetryAfter:  1800 * time.Second,
				wantErrContains: "429",
			},
			{
				name: "http_500",
				rt: func(*http.Request) (*http.Response, error) {
					return &http.Response{StatusCode: http.StatusInternalServerError, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`err`))}, nil
				},
				wantErrContains: "500",
			},
			{
				name: "network_eof",
				rt: func(*http.Request) (*http.Response, error) {
					return nil, io.ErrUnexpectedEOF
				},
			},
			{
				name: "truncated_json",
				rt: func(*http.Request) (*http.Response, error) {
					return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`{"rate_limit":{"allowed":true`))}, nil
				},
			},
			{
				name: "oversized_body_over_1MiB",
				rt: func(*http.Request) (*http.Response, error) {
					oversized := bytes.Repeat([]byte("a"), maxCodexUsageBodyBytes+16)
					return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: io.NopCloser(bytes.NewReader(oversized))}, nil
				},
			},
		}

		for _, tc := range errorCases {
			t.Run(tc.name, func(t *testing.T) {
				reqCtx := context.WithValue(context.Background(), "cliproxy.roundtripper", http.RoundTripper(tc.rt))
				gotRes, errFetch := fetcher.FetchCodexUsage(reqCtx, auth, baseNow)
				if errFetch == nil {
					t.Fatalf("expected error for %s, got nil", tc.name)
				}
				if tc.wantErrContains != "" && !strings.Contains(errFetch.Error(), tc.wantErrContains) {
					t.Fatalf("expected error containing %q, got %v", tc.wantErrContains, errFetch)
				}
				if tc.wantRetryAfter > 0 && gotRes.retryAfter != tc.wantRetryAfter {
					t.Fatalf("expected retryAfter %s, got %s", tc.wantRetryAfter, gotRes.retryAfter)
				}
			})
		}

		cancelCtx, cancel := context.WithCancel(context.Background())
		cancel()
		blockingRT := roundTripFunc(func(req *http.Request) (*http.Response, error) {
			<-req.Context().Done()
			return nil, req.Context().Err()
		})
		reqCtx := context.WithValue(cancelCtx, "cliproxy.roundtripper", http.RoundTripper(blockingRT))
		if _, errCancel := fetcher.FetchCodexUsage(reqCtx, auth, baseNow); !errors.Is(errCancel, context.Canceled) {
			t.Fatalf("expected context.Canceled, got %v", errCancel)
		}
	})

	t.Run("backoff_cadence_retry_after_and_token_rotation_reset", func(t *testing.T) {
		mgr := coreauth.NewManager(nil, nil, nil)
		baseNow := time.Now().UTC().Truncate(time.Second)
		cooled := newTestCodexAuth("codex-backoff.json", baseNow.Add(6*time.Hour), baseNow.Add(-1*time.Hour))
		if _, err := mgr.Register(context.Background(), cooled); err != nil {
			t.Fatalf("register: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		clock := newFakeClock(baseNow)

		var mu sync.Mutex
		step := 0
		fetchDone := make(chan int, 8)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(_ context.Context, _ *coreauth.Auth, _ time.Time) (codexUsageFetchResult, error) {
				mu.Lock()
				step++
				cur := step
				mu.Unlock()
				defer func() { fetchDone <- cur }()
				switch cur {
				case 1:
					return codexUsageFetchResult{snapshot: exhaustedCodexUsageSnapshot()}, nil
				case 2:
					return codexUsageFetchResult{retryAfter: 25 * time.Minute}, errors.New("status 429")
				case 3:
					return codexUsageFetchResult{}, errors.New("status 401 unauthorized")
				default:
					return codexUsageFetchResult{snapshot: restoredCodexUsageSnapshot()}, nil
				}
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected worker")
		}
		defer func() { _ = w.stop(context.Background()) }()

		if d := clock.WaitArmed(t); d != defaultCodexRecoveryInterval {
			t.Fatalf("expected initial 5m timer for fresh cooldown, got %s", d)
		}
		clock.Advance(defaultCodexRecoveryInterval)
		waitFetch(t, fetchDone)
		if d := clock.WaitArmed(t); d != defaultCodexRecoveryInterval {
			t.Fatalf("expected 5m cadence after HTTP 200 exhausted, got %s", d)
		}

		clock.Advance(defaultCodexRecoveryInterval)
		waitFetch(t, fetchDone)
		if d := clock.WaitArmed(t); d != 25*time.Minute {
			t.Fatalf("expected 25m Retry-After backoff on 429, got %s", d)
		}

		clock.Advance(25 * time.Minute)
		waitFetch(t, fetchDone)
		if d := clock.WaitArmed(t); d != defaultCodexRecoveryErrorBackoff {
			t.Fatalf("expected 15m backoff after 401 error, got %s", d)
		}
		stillAuth, _ := mgr.GetByID("codex-backoff.json")
		if stillAuth.Disabled || stillAuth.RequiresSignIn || !stillAuth.Quota.Exceeded {
			t.Fatalf("401 probe error must not mutate auth error/disabled state: %+v", stillAuth)
		}

		rotated := stillAuth.Clone()
		rotated.Metadata["access_token"] = "tok-rotated-fresh"
		if _, err := mgr.Update(context.Background(), rotated); err != nil {
			t.Fatalf("update rotated token: %v", err)
		}
		waitFetch(t, fetchDone)
		syncWorker(t, w)
		got, ok := mgr.GetByID("codex-backoff.json")
		if !ok || got.Unavailable || got.Quota.Exceeded {
			t.Fatalf("expected token rotation to clear backoff and restore quota, got unavailable=%t exceeded=%t", got.Unavailable, got.Quota.Exceeded)
		}
	})

	t.Run("auth_change_cancels_in_flight_probe_without_backoff_on_rotated_token", func(t *testing.T) {
		mgr := coreauth.NewManager(nil, nil, nil)
		baseNow := time.Now().UTC().Truncate(time.Second)
		cooled := newTestCodexAuth("codex-auth-change.json", baseNow.Add(6*time.Hour), baseNow)
		if _, err := mgr.Register(context.Background(), cooled); err != nil {
			t.Fatalf("register: %v", err)
		}
		svc := &Service{cfg: &config.Config{}, coreManager: mgr}
		clock := newFakeClock(baseNow)

		probeStarted := make(chan int, 8)
		probeCanceled := make(chan int, 8)
		var step atomic.Int32
		var seenTokens []string
		var seenProxies []string
		var seenAccounts []string
		var mu sync.Mutex

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		w := svc.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{
			fetcher: &stubCodexUsageFetcher{fn: func(fetchCtx context.Context, auth *coreauth.Auth, now time.Time) (codexUsageFetchResult, error) {
				cur := int(step.Add(1))
				tok, _ := coreauth.CodexUsageAccessToken(auth, now)
				mu.Lock()
				seenTokens = append(seenTokens, tok)
				seenProxies = append(seenProxies, auth.ProxyURL)
				seenAccounts = append(seenAccounts, coreauth.CodexUsageAccountID(auth))
				mu.Unlock()
				probeStarted <- cur
				switch cur {
				case 1:
					<-fetchCtx.Done()
					probeCanceled <- cur
					return codexUsageFetchResult{}, errors.New("status 401 unauthorized")
				case 2, 3:
					<-fetchCtx.Done()
					probeCanceled <- cur
					return codexUsageFetchResult{}, fetchCtx.Err()
				default:
					return codexUsageFetchResult{snapshot: restoredCodexUsageSnapshot()}, nil
				}
			}},
			nowFunc:  clock.Now,
			newTimer: clock.NewTimer,
		})
		if w == nil {
			t.Fatal("expected worker")
		}
		defer func() { _ = w.stop(context.Background()) }()

		_ = clock.WaitArmed(t)
		clock.Advance(defaultCodexRecoveryInterval)
		if gotStep := waitFetch(t, probeStarted); gotStep != 1 {
			t.Fatalf("expected step 1, got %d", gotStep)
		}

		rotated, _ := mgr.GetByID("codex-auth-change.json")
		rotated.Metadata["access_token"] = "tok-rotated-in-flight"
		if _, err := mgr.Update(context.Background(), rotated); err != nil {
			t.Fatalf("rotate token: %v", err)
		}
		if gotCancel := waitFetch(t, probeCanceled); gotCancel != 1 {
			t.Fatalf("expected probe 1 cancel on token rotation, got %d", gotCancel)
		}
		if gotStep := waitFetch(t, probeStarted); gotStep != 2 {
			t.Fatalf("expected immediate probe 2 with rotated token without 15m backoff, got %d", gotStep)
		}

		proxyChanged, _ := mgr.GetByID("codex-auth-change.json")
		proxyChanged.ProxyURL = "http://127.0.0.1:8080"
		if _, err := mgr.Update(context.Background(), proxyChanged); err != nil {
			t.Fatalf("update proxy: %v", err)
		}
		if gotCancel := waitFetch(t, probeCanceled); gotCancel != 2 {
			t.Fatalf("expected probe 2 cancel on ProxyURL change, got %d", gotCancel)
		}
		if gotStep := waitFetch(t, probeStarted); gotStep != 3 {
			t.Fatalf("expected immediate probe 3 with new ProxyURL, got %d", gotStep)
		}

		acctChanged, _ := mgr.GetByID("codex-auth-change.json")
		acctChanged.Metadata["account_id"] = "acct-rotated"
		if _, err := mgr.Update(context.Background(), acctChanged); err != nil {
			t.Fatalf("update account_id: %v", err)
		}
		if gotCancel := waitFetch(t, probeCanceled); gotCancel != 3 {
			t.Fatalf("expected probe 3 cancel on account_id change, got %d", gotCancel)
		}
		if gotStep := waitFetch(t, probeStarted); gotStep != 4 {
			t.Fatalf("expected immediate probe 4 with new account_id, got %d", gotStep)
		}

		deadlineWait := time.Now().Add(2 * time.Second)
		var got *coreauth.Auth
		var ok bool
		for time.Now().Before(deadlineWait) {
			syncWorker(t, w)
			got, ok = mgr.GetByID("codex-auth-change.json")
			if ok && !got.Unavailable && !got.Quota.Exceeded {
				break
			}
		}
		if !ok || got.Unavailable || got.Quota.Exceeded {
			t.Fatalf("expected probe 4 to clear cooldown, got unavailable=%t exceeded=%t", got.Unavailable, got.Quota.Exceeded)
		}
		mu.Lock()
		defer mu.Unlock()
		if len(seenTokens) != 4 || seenTokens[1] != "tok-rotated-in-flight" || seenProxies[2] != "http://127.0.0.1:8080" || seenAccounts[3] != "acct-rotated" {
			t.Fatalf("unexpected probe sequence tokens=%v proxies=%v accounts=%v", seenTokens, seenProxies, seenAccounts)
		}
	})
}
