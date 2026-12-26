package cliproxy

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/runtime/executor/helps"
	coreauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth"
	"github.com/router-for-me/CLIProxyAPI/v8/sdk/config"
	log "github.com/sirupsen/logrus"
)

const (
	defaultCodexUsageURL             = "https://chatgpt.com/backend-api/wham/usage"
	defaultCodexUsageUserAgent       = "codex-tui/0.154.0 (Mac OS 26.5.2; arm64) iTerm.app/3.6.11 (codex-tui; 0.154.0)"
	defaultCodexUsageOriginator      = "codex-tui"
	defaultCodexRecoveryInterval     = 5 * time.Minute
	defaultCodexRecoveryMinRemaining = coreauth.DefaultCodexRecoveryMinRemaining
	defaultCodexRecoveryErrorBackoff = 15 * time.Minute
	defaultCodexAntiFlapSlack        = coreauth.DefaultCodexAntiFlapSlack
	maxCodexUsageBodyBytes           = 1 << 20
)

var errCodexUsageBodyTooLarge = errors.New("codex usage response body exceeds 1 MiB limit")

type codexUsageFetchResult struct {
	snapshot   coreauth.CodexUsageSnapshot
	retryAfter time.Duration
}

type codexUsageFetcher interface {
	FetchCodexUsage(ctx context.Context, auth *coreauth.Auth, now time.Time) (codexUsageFetchResult, error)
}

type codexUsageHTTPFetcher struct {
	service       *Service
	usageURL      string
	clientBuilder func(context.Context, *config.Config, *coreauth.Auth, time.Duration) *http.Client
}

func (f *codexUsageHTTPFetcher) FetchCodexUsage(ctx context.Context, auth *coreauth.Auth, now time.Time) (codexUsageFetchResult, error) {
	if f == nil || f.service == nil || f.service.coreManager == nil || auth == nil {
		return codexUsageFetchResult{}, errors.New("codex usage fetcher unavailable")
	}
	if !coreauth.IsStrictChatGPTCodexBaseURL(auth) {
		return codexUsageFetchResult{}, errors.New("codex credential base_url is not https://chatgpt.com")
	}
	token, ok := coreauth.CodexUsageAccessToken(auth, now)
	if !ok {
		return codexUsageFetchResult{}, errors.New("codex credential has no active outer access token")
	}
	usageURL := strings.TrimSpace(f.usageURL)
	if usageURL == "" {
		usageURL = defaultCodexUsageURL
	}
	reqCtx := f.service.coreManager.WithAuthTransport(ctx, auth)
	req, errReq := http.NewRequestWithContext(reqCtx, http.MethodGet, usageURL, nil)
	if errReq != nil {
		return codexUsageFetchResult{}, fmt.Errorf("build codex usage request: %w", errReq)
	}
	cfg := f.service.currentConfig()
	userAgent := defaultCodexUsageUserAgent
	if cfg != nil {
		if configured := strings.TrimSpace(cfg.CodexHeaderDefaults.UserAgent); configured != "" {
			userAgent = configured
		}
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", userAgent)
	req.Header.Set("Originator", defaultCodexUsageOriginator)
	if accountID := coreauth.CodexUsageAccountID(auth); accountID != "" {
		req.Header.Set("Chatgpt-Account-Id", accountID)
	}

	builder := f.clientBuilder
	if builder == nil {
		builder = helps.NewUtlsHTTPClient
	}
	client := builder(reqCtx, cfg, auth, 0)
	resp, errDo := client.Do(req)
	if errDo != nil {
		return codexUsageFetchResult{}, errDo
	}
	defer func() {
		if errClose := resp.Body.Close(); errClose != nil {
			log.Errorf("codex usage response body close error: %v", errClose)
		}
	}()

	if resp.StatusCode != http.StatusOK {
		result := codexUsageFetchResult{}
		if resp.StatusCode == http.StatusTooManyRequests {
			result.retryAfter = parseCodexRetryAfterHeader(resp.Header.Get("Retry-After"), now)
		}
		return result, fmt.Errorf("codex usage endpoint returned HTTP %d", resp.StatusCode)
	}

	body, errRead := io.ReadAll(io.LimitReader(resp.Body, maxCodexUsageBodyBytes+1))
	if errRead != nil {
		return codexUsageFetchResult{}, fmt.Errorf("read codex usage response: %w", errRead)
	}
	if len(body) > maxCodexUsageBodyBytes {
		return codexUsageFetchResult{}, errCodexUsageBodyTooLarge
	}

	snapshot, errParse := coreauth.ParseCodexUsageSnapshot(body)
	if errParse != nil {
		return codexUsageFetchResult{}, errParse
	}
	return codexUsageFetchResult{snapshot: snapshot}, nil
}

func parseCodexRetryAfterHeader(raw string, now time.Time) time.Duration {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0
	}
	if secs, errInt := strconv.ParseInt(raw, 10, 64); errInt == nil && secs > 0 {
		return time.Duration(secs) * time.Second
	}
	if parsed, errDate := http.ParseTime(raw); errDate == nil {
		if parsed.After(now) {
			return parsed.Sub(now)
		}
	}
	return 0
}

type codexRecoveryOptions struct {
	fetcher       codexUsageFetcher
	interval      time.Duration
	minRemaining  time.Duration
	errorBackoff  time.Duration
	antiFlapSlack time.Duration
	nowFunc       func() time.Time
	newTimer      func(time.Duration) (<-chan time.Time, func() bool)
}

type codexProbeAuthConfig struct {
	accessToken string
	proxyURL    string
	accountID   string
}

type codexProbeState struct {
	epoch          coreauth.CodexQuotaEpoch
	authCfg        codexProbeAuthConfig
	nextProbeAt    time.Time
	inErrorBackoff bool
}

type codexActiveProbe struct {
	probeID  uint64
	epoch    coreauth.CodexQuotaEpoch
	authCfg  codexProbeAuthConfig
	cancel   context.CancelFunc
	canceled bool
}

type codexProbeResult struct {
	probeID uint64
	authID  string
	epoch   coreauth.CodexQuotaEpoch
	fetch   codexUsageFetchResult
	err     error
	skip    bool
}

type codexQuotaRecoveryWorker struct {
	coreauth.NoopHook
	service      *Service
	opts         codexRecoveryOptions
	cancel       context.CancelFunc
	done         chan struct{}
	wake         chan struct{}
	results      chan codexProbeResult
	syncCh       chan chan struct{}
	removeHook   func()
	pending      sync.Map
	probesWG     sync.WaitGroup
	nextProbeID  uint64
	inFlight     map[string]codexActiveProbe
	states       map[string]*codexProbeState
	reconsiderAt map[string]time.Time
	resetEpochs  map[string]coreauth.CodexQuotaEpoch
}

func (s *Service) startCodexQuotaRecovery(ctx context.Context) *codexQuotaRecoveryWorker {
	return s.startCodexQuotaRecoveryWithOptions(ctx, codexRecoveryOptions{})
}

func (s *Service) startCodexQuotaRecoveryWithOptions(ctx context.Context, opts codexRecoveryOptions) *codexQuotaRecoveryWorker {
	if s == nil || s.coreManager == nil {
		return nil
	}
	if cfg := s.currentConfig(); cfg != nil && cfg.Home.Enabled {
		return nil
	}
	s.cfgMu.Lock()
	defer s.cfgMu.Unlock()
	if s.codexQuotaRecovery != nil {
		return s.codexQuotaRecovery
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if opts.fetcher == nil {
		opts.fetcher = &codexUsageHTTPFetcher{service: s, usageURL: defaultCodexUsageURL}
	}
	if opts.interval <= 0 {
		opts.interval = defaultCodexRecoveryInterval
	}
	if opts.minRemaining <= 0 {
		opts.minRemaining = defaultCodexRecoveryMinRemaining
	}
	if opts.errorBackoff <= 0 {
		opts.errorBackoff = defaultCodexRecoveryErrorBackoff
	}
	if opts.antiFlapSlack <= 0 {
		opts.antiFlapSlack = defaultCodexAntiFlapSlack
	}
	if opts.nowFunc == nil {
		opts.nowFunc = time.Now
	}
	if opts.newTimer == nil {
		opts.newTimer = func(d time.Duration) (<-chan time.Time, func() bool) {
			t := time.NewTimer(d)
			return t.C, t.Stop
		}
	}

	workerCtx, cancel := context.WithCancel(ctx)
	w := &codexQuotaRecoveryWorker{
		service:      s,
		opts:         opts,
		cancel:       cancel,
		done:         make(chan struct{}),
		wake:         make(chan struct{}, 1),
		results:      make(chan codexProbeResult, 16),
		syncCh:       make(chan chan struct{}, 1),
		inFlight:     make(map[string]codexActiveProbe),
		states:       make(map[string]*codexProbeState),
		reconsiderAt: make(map[string]time.Time),
		resetEpochs:  make(map[string]coreauth.CodexQuotaEpoch),
	}
	w.removeHook = s.coreManager.AddHook(w)
	s.codexQuotaRecovery = w
	go w.run(workerCtx)
	return w
}

func (w *codexQuotaRecoveryWorker) stop(ctx context.Context) error {
	if w == nil {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	w.cancel()
	select {
	case <-w.done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (w *codexQuotaRecoveryWorker) waitSync(ctx context.Context) error {
	if w == nil {
		return nil
	}
	ack := make(chan struct{})
	select {
	case w.syncCh <- ack:
	case <-w.done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
	select {
	case <-ack:
		return nil
	case <-w.done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (*codexQuotaRecoveryWorker) NeedsOriginalRequestOnResult() bool { return false }

func (w *codexQuotaRecoveryWorker) OnAuthRegistered(ctx context.Context, auth *coreauth.Auth) {
	w.OnAuthUpdated(ctx, auth)
}

func (w *codexQuotaRecoveryWorker) OnAuthUpdated(_ context.Context, auth *coreauth.Auth) {
	if w == nil || auth == nil || !strings.EqualFold(strings.TrimSpace(auth.Provider), "codex") {
		return
	}
	w.markDirty(auth.ID)
}

func (w *codexQuotaRecoveryWorker) OnResult(_ context.Context, result coreauth.Result) {
	if w == nil || !strings.EqualFold(strings.TrimSpace(result.Provider), "codex") {
		return
	}
	w.markDirty(result.AuthID)
}

func (w *codexQuotaRecoveryWorker) markDirty(id string) {
	id = strings.TrimSpace(id)
	if id == "" {
		return
	}
	w.pending.Store(id, struct{}{})
	select {
	case w.wake <- struct{}{}:
	default:
	}
}

func (w *codexQuotaRecoveryWorker) now() time.Time {
	return w.opts.nowFunc().UTC().Round(0)
}

func (w *codexQuotaRecoveryWorker) run(ctx context.Context) {
	defer func() {
		if w.removeHook != nil {
			w.removeHook()
		}
		for _, active := range w.inFlight {
			if active.cancel != nil {
				active.cancel()
			}
		}
		w.probesWG.Wait()
		close(w.done)
	}()

	w.reconcileAll(ctx, w.now())

	var timerCh <-chan time.Time
	var stopTimer func() bool
	var armedAt time.Time
	hasArmed := false

	rearm := func() {
		nextAt, ok := w.nextWakeAt()
		if !ok {
			if stopTimer != nil {
				stopTimer()
				stopTimer = nil
			}
			timerCh = nil
			hasArmed = false
			return
		}
		if hasArmed && nextAt.Equal(armedAt) && timerCh != nil {
			return
		}
		if stopTimer != nil {
			stopTimer()
		}
		delay := nextAt.Sub(w.now())
		if delay < 0 {
			delay = 0
		}
		timerCh, stopTimer = w.opts.newTimer(delay)
		armedAt = nextAt
		hasArmed = true
	}

	drainPending := func() {
		w.pending.Range(func(key, _ any) bool {
			w.pending.Delete(key)
			if id, ok := key.(string); ok {
				w.reconcileID(ctx, id, w.now())
			}
			return ctx.Err() == nil
		})
	}

	rearm()
	for {
		select {
		case <-ctx.Done():
			if stopTimer != nil {
				stopTimer()
			}
			return
		case <-w.wake:
			drainPending()
			rearm()
		case <-timerCh:
			timerCh = nil
			stopTimer = nil
			hasArmed = false
			w.reconcileAll(ctx, w.now())
			rearm()
		case res := <-w.results:
			w.handleProbeResult(ctx, res, w.now())
			rearm()
		case ack := <-w.syncCh:
			drainPending()
			rearm()
			close(ack)
		}
	}
}

func (w *codexQuotaRecoveryWorker) reconcileAll(ctx context.Context, now time.Time) {
	seen := make(map[string]bool)
	for _, id := range w.service.coreManager.IDsByProvider("codex") {
		if ctx.Err() != nil {
			return
		}
		seen[id] = true
		w.reconcileID(ctx, id, now)
	}
	for id := range w.states {
		if !seen[id] {
			w.dropState(id)
		}
	}
	for id := range w.inFlight {
		if !seen[id] {
			w.cancelInFlight(id)
		}
	}
	for id := range w.reconsiderAt {
		if !seen[id] {
			delete(w.reconsiderAt, id)
		}
	}
	for id, lastReset := range w.resetEpochs {
		if !seen[id] || now.After(lastReset.Deadline.Add(w.opts.antiFlapSlack)) {
			delete(w.resetEpochs, id)
		}
	}
}

func (w *codexQuotaRecoveryWorker) reconcileID(ctx context.Context, id string, now time.Time) {
	auth, found := w.service.coreManager.GetByID(id)
	if !found || auth == nil {
		w.dropState(id)
		delete(w.reconsiderAt, id)
		delete(w.resetEpochs, id)
		return
	}
	if lastReset, hasLast := w.resetEpochs[id]; hasLast {
		currentAccountID := coreauth.CodexUsageAccountID(auth)
		if auth.RegistrationEpoch != lastReset.RegistrationEpoch ||
			currentAccountID != lastReset.AccountID ||
			(lastReset.AccountID == "" && auth.CredentialVersion != lastReset.CredentialVersion) ||
			now.After(lastReset.Deadline.Add(w.opts.antiFlapSlack)) {
			delete(w.resetEpochs, id)
		}
	}

	cand, eligible := coreauth.CodexQuotaRecoveryCandidate(auth, now)
	if !eligible || cand.Epoch.Deadline.Sub(now) <= w.opts.minRemaining {
		w.dropState(id)
		w.scheduleReconsideration(id, auth, now)
		return
	}

	if lastReset, hasLast := w.resetEpochs[id]; hasLast && cand.Epoch.WithinResetWindow(lastReset, w.opts.antiFlapSlack) {
		w.dropState(id)
		delete(w.reconsiderAt, id)
		return
	}
	delete(w.reconsiderAt, id)

	token, _ := coreauth.CodexUsageAccessToken(auth, now)
	authCfg := codexProbeAuthConfig{
		accessToken: token,
		proxyURL:    strings.TrimSpace(auth.ProxyURL),
		accountID:   cand.Epoch.AccountID,
	}
	state := w.states[id]
	sameWindow := state != nil &&
		state.epoch.AuthID == cand.Epoch.AuthID &&
		state.epoch.RegistrationEpoch == cand.Epoch.RegistrationEpoch &&
		state.epoch.Deadline.Equal(cand.Epoch.Deadline)
	if state == nil {
		state = &codexProbeState{
			epoch:       cand.Epoch,
			authCfg:     authCfg,
			nextProbeAt: w.initialProbeAt(cand.CooldownUpdatedAt, now),
		}
		w.states[id] = state
	} else if !sameWindow {
		w.cancelInFlight(id)
		state.epoch = cand.Epoch
		state.authCfg = authCfg
		state.inErrorBackoff = false
		state.nextProbeAt = w.initialProbeAt(cand.CooldownUpdatedAt, now)
	} else if !state.epoch.Equal(cand.Epoch) || state.authCfg != authCfg {
		credChanged := state.authCfg.accessToken != authCfg.accessToken ||
			state.epoch.CredentialVersion != cand.Epoch.CredentialVersion ||
			state.epoch.AccountID != cand.Epoch.AccountID
		state.epoch = cand.Epoch
		state.authCfg = authCfg
		if credChanged && state.inErrorBackoff {
			state.inErrorBackoff = false
			state.nextProbeAt = now
		}
	}

	if active, busy := w.inFlight[id]; busy {
		if !active.epoch.Equal(cand.Epoch) || active.authCfg != authCfg {
			w.cancelInFlight(id)
		}
		return
	}
	if now.Before(state.nextProbeAt) {
		return
	}
	w.launchProbe(ctx, id, state, now)
}

func (w *codexQuotaRecoveryWorker) initialProbeAt(cooldownUpdatedAt, now time.Time) time.Time {
	if cooldownUpdatedAt.IsZero() {
		return now
	}
	if cooldownUpdatedAt.After(now) {
		return now.Add(w.opts.interval)
	}
	if earliest := cooldownUpdatedAt.Add(w.opts.interval); earliest.After(now) {
		return earliest
	}
	return now
}

func (w *codexQuotaRecoveryWorker) scheduleReconsideration(id string, auth *coreauth.Auth, now time.Time) {
	wakeAt, ok := coreauth.CodexQuotaRecoveryReconsiderAt(auth, now)
	if !ok {
		delete(w.reconsiderAt, id)
		return
	}
	deadline := auth.Quota.NextRecoverAt.UTC().Round(0)
	if deadline.Sub(wakeAt) <= w.opts.minRemaining {
		delete(w.reconsiderAt, id)
		return
	}
	potentialEpoch := coreauth.CodexQuotaEpoch{
		AuthID:            auth.ID,
		RegistrationEpoch: auth.RegistrationEpoch,
		CredentialVersion: auth.CredentialVersion,
		AccountID:         coreauth.CodexUsageAccountID(auth),
		Deadline:          deadline,
	}
	if lastReset, hasLast := w.resetEpochs[id]; hasLast && potentialEpoch.WithinResetWindow(lastReset, w.opts.antiFlapSlack) {
		delete(w.reconsiderAt, id)
		return
	}
	w.reconsiderAt[id] = wakeAt
}

func (w *codexQuotaRecoveryWorker) dropState(id string) {
	delete(w.states, id)
	w.cancelInFlight(id)
}

func (w *codexQuotaRecoveryWorker) cancelInFlight(id string) {
	active, ok := w.inFlight[id]
	if !ok || active.canceled {
		return
	}
	if active.cancel != nil {
		active.cancel()
	}
	active.canceled = true
	w.inFlight[id] = active
}

func (w *codexQuotaRecoveryWorker) launchProbe(ctx context.Context, id string, state *codexProbeState, scheduledAt time.Time) {
	probeCtx, probeCancel := context.WithCancel(ctx)
	epoch := state.epoch
	w.nextProbeID++
	probeID := w.nextProbeID
	w.inFlight[id] = codexActiveProbe{
		probeID: probeID,
		epoch:   epoch,
		authCfg: state.authCfg,
		cancel:  probeCancel,
	}

	w.probesWG.Go(func() {
		defer probeCancel()
		liveAuth, found := w.service.coreManager.GetByID(id)
		if !found || liveAuth == nil {
			w.deliverResult(ctx, codexProbeResult{probeID: probeID, authID: id, epoch: epoch, skip: true})
			return
		}
		cand, eligible := coreauth.CodexQuotaRecoveryCandidate(liveAuth, scheduledAt)
		if !eligible || !cand.Epoch.Equal(epoch) || cand.Epoch.Deadline.Sub(scheduledAt) <= w.opts.minRemaining {
			w.deliverResult(ctx, codexProbeResult{probeID: probeID, authID: id, epoch: epoch, skip: true})
			return
		}
		res, errFetch := w.opts.fetcher.FetchCodexUsage(probeCtx, liveAuth, scheduledAt)
		w.deliverResult(ctx, codexProbeResult{
			probeID: probeID,
			authID:  id,
			epoch:   epoch,
			fetch:   res,
			err:     errFetch,
		})
	})
}

func (w *codexQuotaRecoveryWorker) deliverResult(ctx context.Context, res codexProbeResult) {
	select {
	case w.results <- res:
	case <-ctx.Done():
	}
}

func (w *codexQuotaRecoveryWorker) handleProbeResult(ctx context.Context, res codexProbeResult, now time.Time) {
	active, busy := w.inFlight[res.authID]
	if !busy || active.probeID != res.probeID {
		return
	}
	delete(w.inFlight, res.authID)

	state := w.states[res.authID]
	if active.canceled || res.skip || state == nil || !state.epoch.Equal(res.epoch) {
		w.reconcileID(ctx, res.authID, now)
		return
	}
	if res.err != nil {
		if ctx.Err() != nil {
			return
		}
		backoff := w.opts.errorBackoff
		if res.fetch.retryAfter > backoff {
			backoff = res.fetch.retryAfter
		}
		state.inErrorBackoff = true
		state.nextProbeAt = now.Add(backoff)
		return
	}

	var lastPtr *coreauth.CodexQuotaEpoch
	if lastReset, ok := w.resetEpochs[res.authID]; ok {
		copied := lastReset
		lastPtr = &copied
	}
	decision := coreauth.EvaluateCodexQuotaRestoration(res.fetch.snapshot, res.epoch, lastPtr, w.opts.antiFlapSlack)
	switch decision.Outcome {
	case coreauth.CodexRestorationReady:
		_, _, cleared, errReset := w.service.coreManager.ResetCodexQuotaIfEpochMatches(ctx, res.epoch, now)
		if cleared {
			w.resetEpochs[res.authID] = res.epoch
			delete(w.states, res.authID)
			if errReset != nil {
				log.Warnf("codex early quota restoration committed in memory with cooldown save error for %s: %v", res.authID, errReset)
			} else {
				log.Infof("codex early quota restoration cleared cooldown for %s", res.authID)
			}
			return
		}
		if errReset != nil && ctx.Err() == nil {
			log.Warnf("codex early quota restoration failed for %s: %v", res.authID, errReset)
		}
		w.reconcileID(ctx, res.authID, now)
	case coreauth.CodexRestorationStillExhausted:
		state.inErrorBackoff = false
		state.nextProbeAt = now.Add(w.opts.interval)
	default:
		delete(w.states, res.authID)
	}
}

func (w *codexQuotaRecoveryWorker) nextWakeAt() (time.Time, bool) {
	var earliest time.Time
	for id, state := range w.states {
		if state == nil || state.nextProbeAt.IsZero() {
			continue
		}
		if _, busy := w.inFlight[id]; busy {
			continue
		}
		if earliest.IsZero() || state.nextProbeAt.Before(earliest) {
			earliest = state.nextProbeAt
		}
	}
	for id, wakeAt := range w.reconsiderAt {
		if wakeAt.IsZero() {
			continue
		}
		if _, busy := w.inFlight[id]; busy {
			continue
		}
		if earliest.IsZero() || wakeAt.Before(earliest) {
			earliest = wakeAt
		}
	}
	if earliest.IsZero() {
		return time.Time{}, false
	}
	return earliest, true
}
