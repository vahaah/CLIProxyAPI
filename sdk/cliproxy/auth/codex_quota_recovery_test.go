package auth

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"runtime"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/MoeForge/moego/base64"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/registry"
)

func makeCodexTestJWT(payloadJSON string) string {
	header := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none","typ":"JWT"}`))
	payload := base64.RawURLEncoding.EncodeToString([]byte(payloadJSON))
	return header + "." + payload + ".sig"
}

func newEligibleCodexQuotaAuth(id string, now, deadline time.Time, modelStates map[string]*ModelState) *Auth {
	token := makeCodexTestJWT(fmt.Sprintf(`{"exp":%d}`, now.Add(24*time.Hour).Unix()))
	a := &Auth{
		ID:                id,
		Provider:          "codex",
		RegistrationEpoch: 1,
		Status:            StatusError,
		StatusMessage:     "usage_limit_reached",
		Unavailable:       true,
		NextRetryAfter:    deadline,
		UpdatedAt:         now.Add(-5 * time.Minute),
		Metadata: map[string]any{
			"type":         "codex",
			"access_token": token,
			"account_id":   "acct-codex-1",
		},
		Quota: QuotaState{
			Exceeded:      true,
			Reason:        "credential_quota",
			NextRecoverAt: deadline,
			BackoffLevel:  1,
		},
		LastError: &Error{
			Code:       "usage_limit_reached",
			Message:    "usage limit reached",
			HTTPStatus: http.StatusTooManyRequests,
			Retryable:  true,
		},
		ModelStates: modelStates,
	}
	return a
}

type trackingTokenStore struct {
	saveCount atomic.Int32
}

func (s *trackingTokenStore) List(context.Context) ([]*Auth, error) {
	return nil, nil
}

func (s *trackingTokenStore) Save(_ context.Context, _ *Auth) (string, error) {
	s.saveCount.Add(1)
	return "saved.json", nil
}

func (s *trackingTokenStore) Delete(context.Context, string) error {
	return nil
}

type controlledCooldownStore struct {
	mu      sync.Mutex
	saveErr error
	saves   int
	records []CooldownStateRecord
}

func (s *controlledCooldownStore) Load(context.Context) ([]CooldownStateRecord, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return CloneCredentialCooldowns(s.records), nil
}

func (s *controlledCooldownStore) Save(_ context.Context, records []CooldownStateRecord) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.saves++
	if s.saveErr != nil {
		return s.saveErr
	}
	s.records = CloneCredentialCooldowns(records)
	return nil
}

func (s *controlledCooldownStore) setSaveErr(err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.saveErr = err
}

func (s *controlledCooldownStore) snapshot() (int, []CooldownStateRecord) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.saves, CloneCredentialCooldowns(s.records)
}

func TestCodexQuotaRecovery_AuthEdge(t *testing.T) {
	t.Log("[control:codex-recovery-auth-edge]")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	deadline := now.Add(6 * time.Hour)

	t.Run("IsStrictChatGPTCodexBaseURL", func(t *testing.T) {
		cases := []struct {
			name string
			auth *Auth
			want bool
		}{
			{name: "nil auth", auth: nil, want: false},
			{name: "both empty", auth: &Auth{}, want: true},
			{name: "standard chatgpt https", auth: &Auth{Attributes: map[string]string{"base_url": "https://chatgpt.com/backend-api/codex"}}, want: true},
			{name: "uppercase host and explicit 443", auth: &Auth{Attributes: map[string]string{"base_url": "https://CHATGPT.COM:443/backend-api/codex"}}, want: true},
			{name: "valid metadata base_url", auth: &Auth{Metadata: map[string]any{"base_url": "https://chatgpt.com"}}, want: true},
			{name: "http scheme rejected", auth: &Auth{Attributes: map[string]string{"base_url": "http://chatgpt.com/backend-api/codex"}}, want: false},
			{name: "non-443 port rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://chatgpt.com:8443/backend-api/codex"}}, want: false},
			{name: "empty trailing port rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://chatgpt.com:/backend-api/codex"}}, want: false},
			{name: "lookalike suffix host rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://chatgpt.com.evil.example/backend-api/codex"}}, want: false},
			{name: "subdomain rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://api.chatgpt.com/backend-api/codex"}}, want: false},
			{name: "userinfo rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://user:pass@chatgpt.com/backend-api/codex"}}, want: false},
			{name: "empty userinfo rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://@chatgpt.com/backend-api/codex"}}, want: false},
			{name: "malformed url rejected", auth: &Auth{Attributes: map[string]string{"base_url": "://bad-url"}}, want: false},
			{name: "valid attr but bad metadata rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://chatgpt.com/backend-api/codex"}, Metadata: map[string]any{"base_url": "https://proxy.example.com"}}, want: false},
			{name: "bad attr but valid metadata rejected", auth: &Auth{Attributes: map[string]string{"base_url": "https://proxy.example.com"}, Metadata: map[string]any{"base_url": "https://chatgpt.com"}}, want: false},
			{name: "non-string metadata base_url rejected", auth: &Auth{Metadata: map[string]any{"base_url": 123}}, want: false},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				if got := IsStrictChatGPTCodexBaseURL(tc.auth); got != tc.want {
					t.Fatalf("IsStrictChatGPTCodexBaseURL() = %v, want %v", got, tc.want)
				}
			})
		}
	})

	t.Run("CodexUsageAccessToken", func(t *testing.T) {
		validJWT := makeCodexTestJWT(fmt.Sprintf(`{"exp":%d}`, now.Add(time.Hour).Unix()))
		expiredJWT := makeCodexTestJWT(fmt.Sprintf(`{"exp":%d}`, now.Add(-time.Minute).Unix()))
		atNowJWT := makeCodexTestJWT(fmt.Sprintf(`{"exp":%d}`, now.Unix()))

		cases := []struct {
			name      string
			auth      *Auth
			now       time.Time
			wantToken string
			wantOK    bool
		}{
			{name: "nil auth", auth: nil, now: now, wantOK: false},
			{name: "zero now", auth: &Auth{Metadata: map[string]any{"access_token": validJWT}}, now: time.Time{}, wantOK: false},
			{name: "missing token", auth: &Auth{Provider: "codex", Metadata: map[string]any{}}, now: now, wantOK: false},
			{name: "rejected token", auth: &Auth{Provider: "codex", RejectedAccessToken: validJWT, Metadata: map[string]any{"access_token": validJWT}}, now: now, wantOK: false},
			{name: "expired jwt", auth: &Auth{Provider: "codex", Metadata: map[string]any{"access_token": expiredJWT}}, now: now, wantOK: false},
			{name: "jwt expiring at now", auth: &Auth{Provider: "codex", Metadata: map[string]any{"access_token": atNowJWT}}, now: now, wantOK: false},
			{name: "valid jwt", auth: &Auth{Provider: "codex", Metadata: map[string]any{"access_token": validJWT}}, now: now, wantToken: validJWT, wantOK: true},
			{name: "opaque token expired metadata", auth: &Auth{Provider: "codex", Metadata: map[string]any{"access_token": "opaque-tok", "expired": now.Add(-time.Second).Format(time.RFC3339)}}, now: now, wantOK: false},
			{name: "opaque token future metadata", auth: &Auth{Provider: "codex", Metadata: map[string]any{"access_token": "opaque-tok", "expired": now.Add(time.Hour).Format(time.RFC3339)}}, now: now, wantToken: "opaque-tok", wantOK: true},
			{name: "opaque token no expiry", auth: &Auth{Provider: "codex", Metadata: map[string]any{"access_token": "opaque-tok"}}, now: now, wantToken: "opaque-tok", wantOK: true},
			{name: "siwc excluded", auth: &Auth{Provider: "codex", Metadata: map[string]any{"access_token": validJWT, "use_siwc": true}}, now: now, wantOK: false},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				gotToken, gotOK := CodexUsageAccessToken(tc.auth, tc.now)
				if gotOK != tc.wantOK || gotToken != tc.wantToken {
					t.Fatalf("CodexUsageAccessToken() = (%q, %v), want (%q, %v)", gotToken, gotOK, tc.wantToken, tc.wantOK)
				}
			})
		}
	})

	t.Run("CodexUsageAccountID", func(t *testing.T) {
		jwtWithAccount := makeCodexTestJWT(`{"https://api.openai.com/auth":{"chatgpt_account_id":"acct-from-jwt"}}`)
		cases := []struct {
			name string
			auth *Auth
			want string
		}{
			{name: "nil auth", auth: nil, want: ""},
			{name: "metadata account_id preferred", auth: &Auth{Provider: "codex", Metadata: map[string]any{"account_id": "acct-meta", "id_token": jwtWithAccount}}, want: "acct-meta"},
			{name: "id_token jwt fallback", auth: &Auth{Provider: "codex", Metadata: map[string]any{"id_token": jwtWithAccount}}, want: "acct-from-jwt"},
			{name: "malformed id_token returns empty", auth: &Auth{Provider: "codex", Metadata: map[string]any{"id_token": "not-a-jwt"}}, want: ""},
			{name: "siwc returns empty", auth: &Auth{Provider: "codex", Metadata: map[string]any{"account_id": "acct-meta", "use_siwc": true}}, want: ""},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				if got := CodexUsageAccountID(tc.auth); got != tc.want {
					t.Fatalf("CodexUsageAccountID() = %q, want %q", got, tc.want)
				}
			})
		}
	})

	t.Run("CandidateAuthExclusions", func(t *testing.T) {
		cases := []struct {
			name   string
			mutate func(*Auth)
		}{
			{name: "non-codex provider", mutate: func(a *Auth) { a.Provider = "claude" }},
			{name: "api key auth", mutate: func(a *Auth) {
				a.Attributes = map[string]string{AttributeAPIKey: "sk-test", AttributeAuthKind: AuthKindAPIKey}
			}},
			{name: "siwc metadata true", mutate: func(a *Auth) { a.Metadata["use_siwc"] = true }},
			{name: "siwc attribute true", mutate: func(a *Auth) { a.Attributes = map[string]string{"use_siwc": "true"} }},
			{name: "disabled bool", mutate: func(a *Auth) { a.Disabled = true }},
			{name: "status disabled", mutate: func(a *Auth) { a.Status = StatusDisabled }},
			{name: "requires sign in", mutate: func(a *Auth) { a.RequiresSignIn = true }},
			{name: "custom base_url in attributes", mutate: func(a *Auth) { a.Attributes = map[string]string{"base_url": "https://custom.example.com"} }},
			{name: "custom base_url in metadata", mutate: func(a *Auth) { a.Metadata["base_url"] = "http://chatgpt.com/backend-api/codex" }},
			{name: "missing access token", mutate: func(a *Auth) { delete(a.Metadata, "access_token") }},
			{name: "rejected access token", mutate: func(a *Auth) { a.RejectedAccessToken = a.Metadata["access_token"].(string) }},
			{name: "expired access token", mutate: func(a *Auth) {
				a.Metadata["access_token"] = makeCodexTestJWT(fmt.Sprintf(`{"exp":%d}`, now.Add(-time.Minute).Unix()))
			}},
			{name: "empty auth id", mutate: func(a *Auth) { a.ID = "" }},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				a := newEligibleCodexQuotaAuth("codex-edge", now, deadline, nil)
				tc.mutate(a)
				if cand, ok := CodexQuotaRecoveryCandidate(a, now); ok {
					t.Fatalf("CodexQuotaRecoveryCandidate() = (%+v, true), want false", cand)
				}
			})
		}
	})
}

func TestCodexQuotaRecovery_ScopeBoundary(t *testing.T) {
	t.Log("[control:codex-recovery-scope-boundary]")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)

	cases := []struct {
		name   string
		mutate func(*Auth)
		wantOK bool
	}{
		{
			name:   "account credential_quota above 2m",
			mutate: func(a *Auth) {},
			wantOK: true,
		},
		{
			name: "model-less auth quota above 2m",
			mutate: func(a *Auth) {
				a.Quota.Reason = "quota"
				a.ModelStates = nil
			},
			wantOK: true,
		},
		{
			name: "model-scoped quota excluded",
			mutate: func(a *Auth) {
				a.Quota.Reason = "quota"
				a.ModelStates = map[string]*ModelState{
					"gpt-5-codex": {
						Status:         StatusError,
						Unavailable:    true,
						NextRetryAfter: now.Add(6 * time.Hour),
						Quota:          QuotaState{Exceeded: true, Reason: "quota", NextRecoverAt: now.Add(6 * time.Hour)},
					},
				}
			},
			wantOK: false,
		},
		{
			name: "model quota without auth quota excluded",
			mutate: func(a *Auth) {
				a.Quota = QuotaState{}
				a.ModelStates = map[string]*ModelState{
					"gpt-5-codex": {
						Status:         StatusError,
						Unavailable:    true,
						NextRetryAfter: now.Add(6 * time.Hour),
						Quota:          QuotaState{Exceeded: true, Reason: "quota", NextRecoverAt: now.Add(6 * time.Hour)},
					},
				}
			},
			wantOK: false,
		},
		{
			name: "transient_rate_limit error code excluded",
			mutate: func(a *Auth) {
				a.LastError = &Error{Code: ErrorCodeTransientRateLimit, HTTPStatus: http.StatusTooManyRequests, Message: "turn_rate_limit_exceeded"}
			},
			wantOK: false,
		},
		{
			name: "transient_rate_limit status message excluded",
			mutate: func(a *Auth) {
				a.StatusMessage = ErrorCodeTransientRateLimit
			},
			wantOK: false,
		},
		{
			name: "cloudflare challenge quota reason excluded",
			mutate: func(a *Auth) {
				a.Quota.Reason = "cloudflare challenge"
			},
			wantOK: false,
		},
		{
			name: "cloudflare challenge error excluded",
			mutate: func(a *Auth) {
				a.LastError = &Error{HTTPStatus: http.StatusForbidden, Message: "cf-mitigated: challenge"}
			},
			wantOK: false,
		},
		{
			name: "active credentialRetryAfter excluded",
			mutate: func(a *Auth) {
				a.credentialRetryAfter = now.Add(time.Hour)
			},
			wantOK: false,
		},
		{
			name: "active nonAuthCredentialRetryAfter excluded",
			mutate: func(a *Auth) {
				a.nonAuthCredentialRetryAfter = now.Add(time.Hour)
			},
			wantOK: false,
		},
		{
			name: "active nonQuotaCooldownUntil excluded",
			mutate: func(a *Auth) {
				a.nonQuotaCooldownUntil = now.Add(time.Hour)
			},
			wantOK: false,
		},
		{
			name: "unauthorized auth failure excluded",
			mutate: func(a *Auth) {
				a.NextRetryAfter = time.Time{}
				a.NextRefreshAfter = time.Time{}
				a.LastError = &Error{Code: "unauthorized", HTTPStatus: http.StatusUnauthorized, Message: "401 unauthorized"}
			},
			wantOK: false,
		},
		{
			name: "http 401 last error excluded",
			mutate: func(a *Auth) {
				a.LastError = &Error{HTTPStatus: http.StatusUnauthorized, Message: "token invalid"}
			},
			wantOK: false,
		},
		{
			name: "http 402 last error excluded",
			mutate: func(a *Auth) {
				a.LastError = &Error{HTTPStatus: http.StatusPaymentRequired, Message: "payment required"}
			},
			wantOK: false,
		},
		{
			name: "http 403 last error excluded",
			mutate: func(a *Auth) {
				a.LastError = &Error{HTTPStatus: http.StatusForbidden, Message: "forbidden"}
			},
			wantOK: false,
		},
		{
			name: "exactly 2m remaining excluded",
			mutate: func(a *Auth) {
				a.Quota.NextRecoverAt = now.Add(DefaultCodexRecoveryMinRemaining)
			},
			wantOK: false,
		},
		{
			name: "below 2m remaining excluded",
			mutate: func(a *Auth) {
				a.Quota.NextRecoverAt = now.Add(DefaultCodexRecoveryMinRemaining - time.Second)
			},
			wantOK: false,
		},
		{
			name: "2m plus 1s remaining eligible",
			mutate: func(a *Auth) {
				a.Quota.NextRecoverAt = now.Add(DefaultCodexRecoveryMinRemaining + time.Second)
			},
			wantOK: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			a := newEligibleCodexQuotaAuth("codex-scope", now, now.Add(6*time.Hour), nil)
			tc.mutate(a)
			cand, ok := CodexQuotaRecoveryCandidate(a, now)
			if ok != tc.wantOK {
				t.Fatalf("CodexQuotaRecoveryCandidate() ok = %v, want %v (cand=%+v)", ok, tc.wantOK, cand)
			}
			if ok {
				wantDeadline := a.Quota.NextRecoverAt.UTC().Round(0)
				if !cand.Epoch.Deadline.Equal(wantDeadline) || cand.Epoch.Deadline.Location() != time.UTC {
					t.Fatalf("cand.Epoch.Deadline = %v, want UTC %v", cand.Epoch.Deadline, wantDeadline)
				}
				if cand.Epoch.AuthID != a.ID || cand.Epoch.RegistrationEpoch != a.RegistrationEpoch {
					t.Fatalf("cand.Epoch = %+v, want id=%q reg=%d", cand.Epoch, a.ID, a.RegistrationEpoch)
				}
			}
		})
	}

	t.Run("CodexQuotaRecoveryReconsiderAt", func(t *testing.T) {
		shortBlock := now.Add(15 * time.Minute)
		longerBlock := now.Add(30 * time.Minute)
		quotaDeadline := now.Add(6 * time.Hour)

		a := newEligibleCodexQuotaAuth("codex-reconsider", now, quotaDeadline, nil)
		a.credentialRetryAfter = shortBlock
		a.nonAuthCredentialRetryAfter = longerBlock
		gotWake, ok := CodexQuotaRecoveryReconsiderAt(a, now)
		if !ok || !gotWake.Equal(longerBlock) {
			t.Fatalf("CodexQuotaRecoveryReconsiderAt() = (%v, %v), want (%v, true)", gotWake, ok, longerBlock)
		}

		tooClose := newEligibleCodexQuotaAuth("codex-reconsider-close", now, quotaDeadline, nil)
		tooClose.credentialRetryAfter = quotaDeadline.Add(-DefaultCodexRecoveryMinRemaining)
		if wake, ok := CodexQuotaRecoveryReconsiderAt(tooClose, now); ok {
			t.Fatalf("expected false when <=2m remains after block expiry, got %v", wake)
		}

		permBlock := newEligibleCodexQuotaAuth("codex-reconsider-perm", now, quotaDeadline, nil)
		permBlock.credentialRetryAfter = shortBlock
		permBlock.LastError = &Error{HTTPStatus: http.StatusUnauthorized, Code: "unauthorized", Message: "401"}
		if wake, ok := CodexQuotaRecoveryReconsiderAt(permBlock, now); ok {
			t.Fatalf("expected false when permanent auth error is present, got %v", wake)
		}
	})

	t.Run("ResetModelLessAuthQuota", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		cds := &controlledCooldownStore{}
		mgr.SetCooldownStateStore(cds)
		deadline := now.Add(5 * time.Hour)
		a := newEligibleCodexQuotaAuth("codex-modelless", now, deadline, nil)
		a.Quota.Reason = "quota"
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected model-less auth quota to be eligible")
		}
		updated, _, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if errReset != nil || !reset || updated == nil {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v), want non-nil/true/nil", updated, reset, errReset)
		}
		if updated.Quota.Exceeded || updated.Unavailable || updated.Status != StatusActive || updated.LastError != nil || updated.StatusMessage != "" {
			t.Fatalf("model-less auth not cleanly cleared: status=%q msg=%q unavail=%v quota=%+v err=%+v", updated.Status, updated.StatusMessage, updated.Unavailable, updated.Quota, updated.LastError)
		}
	})
}

func TestCodexQuotaRecovery_ForceShadow(t *testing.T) {
	t.Log("[control:codex-recovery-force-shadow]")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	deadline := now.Add(8 * time.Hour)

	t.Run("AuthForceCooldownExcludedAndUnmutated", func(t *testing.T) {
		forceCases := []struct {
			name   string
			mutate func(*Auth)
		}{
			{
				name: "unseeded cred_quota force cooldown",
				mutate: func(a *Auth) {
					a.forceCooldownSeeded = false
					a.LastError = &Error{Code: ErrorCodeForceCooldown, HTTPStatus: http.StatusTooManyRequests, Message: "forced 429"}
				},
			},
			{
				name: "unseeded model-less force cooldown with zero NextRetryAfter",
				mutate: func(a *Auth) {
					a.forceCooldownSeeded = false
					a.Quota.Reason = "quota"
					a.NextRetryAfter = time.Time{}
					a.LastError = &Error{Code: ErrorCodeForceCooldown, HTTPStatus: http.StatusTooManyRequests, Message: "forced quota"}
				},
			},
			{
				name: "seeded credQuotaForceUntil active",
				mutate: func(a *Auth) {
					a.forceCooldownSeeded = true
					a.credQuotaForceUntil = now.Add(3 * time.Hour)
				},
			},
			{
				name: "seeded forceCooldownUntil active",
				mutate: func(a *Auth) {
					a.forceCooldownSeeded = true
					a.forceCooldownUntil = now.Add(2 * time.Hour)
				},
			},
			{
				name: "seeded quotaForceCooldownUntil active",
				mutate: func(a *Auth) {
					a.forceCooldownSeeded = true
					a.quotaForceCooldownUntil = now.Add(2 * time.Hour)
				},
			},
			{
				name: "force cooldown status message",
				mutate: func(a *Auth) {
					a.StatusMessage = ErrorCodeForceCooldown
				},
			},
		}

		for _, tc := range forceCases {
			t.Run(tc.name, func(t *testing.T) {
				mgr := NewManager(nil, nil, nil)
				a := newEligibleCodexQuotaAuth("codex-force-"+tc.name, now, deadline, nil)
				tc.mutate(a)
				if _, ok := CodexQuotaRecoveryCandidate(a, now); ok {
					t.Fatal("CodexQuotaRecoveryCandidate() = true, want false for active force cooldown")
				}
				mgr.mu.Lock()
				mgr.auths[a.ID] = a
				mgr.authEpochs[a.ID] = a.RegistrationEpoch
				mgr.mu.Unlock()

				epoch := CodexQuotaEpoch{AuthID: a.ID, RegistrationEpoch: a.RegistrationEpoch, CredentialVersion: a.CredentialVersion, AccountID: CodexUsageAccountID(a), Deadline: deadline}
				updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), epoch, now)
				if errReset != nil || reset || updated != nil || len(models) != 0 {
					t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want nil/nil/false/nil", updated, models, reset, errReset)
				}
				mgr.mu.RLock()
				live := mgr.auths[a.ID]
				stillExceeded := live.Quota.Exceeded
				stillDeadline := live.Quota.NextRecoverAt
				mgr.mu.RUnlock()
				if !stillExceeded || !stillDeadline.Equal(deadline) {
					t.Fatalf("force-cooled auth mutated: exceeded=%v deadline=%v", stillExceeded, stillDeadline)
				}
			})
		}
	})

	t.Run("ReleaseCredentialQuotaReinstatesShadowsAndPreservesUnwrapped", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		cds := &controlledCooldownStore{}
		mgr.SetCooldownStateStore(cds)
		mgr.executionSeq.Store(42)

		forceShadowUntil := now.Add(2 * time.Hour)
		modelQuotaShadowUntil := now.Add(90 * time.Minute)
		unwrapped503Until := now.Add(45 * time.Minute)

		a := newEligibleCodexQuotaAuth("codex-shadow", now, deadline, map[string]*ModelState{
			"gpt-5-codex": {
				Status:                    StatusError,
				StatusMessage:             "usage_limit_reached",
				Unavailable:               true,
				NextRetryAfter:            deadline,
				Quota:                     QuotaState{Exceeded: true, Reason: "credential_quota", NextRecoverAt: deadline},
				credentialQuotaPropagated: true,
				credentialQuotaShadow: &ModelState{
					Status:              StatusError,
					StatusMessage:       ErrorCodeForceCooldown,
					Unavailable:         true,
					NextRetryAfter:      forceShadowUntil,
					forceCooldownUntil:  forceShadowUntil,
					forceCooldownSeeded: true,
					LastError:           &Error{Code: ErrorCodeForceCooldown, HTTPStatus: http.StatusForbidden, Message: "forced 403"},
					UpdatedAt:           now.Add(-10 * time.Minute),
				},
				UpdatedAt: now.Add(-5 * time.Minute),
			},
			"gpt-5.3-codex": {
				Status:                    StatusError,
				StatusMessage:             "usage_limit_reached",
				Unavailable:               true,
				NextRetryAfter:            deadline,
				Quota:                     QuotaState{Exceeded: true, Reason: "credential_quota", NextRecoverAt: deadline},
				credentialQuotaPropagated: true,
				credentialQuotaShadow: &ModelState{
					Status:         StatusError,
					StatusMessage:  "quota exhausted",
					Unavailable:    true,
					NextRetryAfter: modelQuotaShadowUntil,
					Quota:          QuotaState{Exceeded: true, Reason: "quota", NextRecoverAt: modelQuotaShadowUntil, BackoffLevel: 2},
					LastError:      &Error{Code: "rate_limit_exceeded", HTTPStatus: http.StatusTooManyRequests, Message: "model quota"},
					UpdatedAt:      now.Add(-10 * time.Minute),
				},
				UpdatedAt: now.Add(-5 * time.Minute),
			},
			"gpt-5.4": {
				Status:                    StatusError,
				StatusMessage:             "usage_limit_reached",
				Unavailable:               true,
				NextRetryAfter:            deadline,
				Quota:                     QuotaState{Exceeded: true, Reason: "credential_quota", NextRecoverAt: deadline},
				credentialQuotaPropagated: true,
				UpdatedAt:                 now.Add(-5 * time.Minute),
			},
			"o4-mini": {
				Status:         StatusError,
				StatusMessage:  "transient upstream error",
				Unavailable:    true,
				NextRetryAfter: unwrapped503Until,
				LastError:      &Error{HTTPStatus: http.StatusServiceUnavailable, Message: "503"},
				UpdatedAt:      now.Add(-3 * time.Minute),
			},
		})

		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected ordinary credential_quota with model shadows to be eligible")
		}

		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if errReset != nil || !reset || updated == nil {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want reset=true, err=nil", updated, models, reset, errReset)
		}
		if updated.Quota.Reason == "credential_quota" || updated.Unavailable || updated.Status != StatusActive {
			t.Fatalf("account state after release = status:%q unavail:%v quota:%+v", updated.Status, updated.Unavailable, updated.Quota)
		}
		if !updated.Quota.Exceeded || updated.Quota.Reason != "quota" || !updated.Quota.NextRecoverAt.Equal(modelQuotaShadowUntil) {
			t.Fatalf("aggregated quota after reinstating model quota shadow = %+v, want model shadow quota until %v", updated.Quota, modelQuotaShadowUntil)
		}
		if _, stillEligible := CodexQuotaRecoveryCandidate(updated, now); stillEligible {
			t.Fatal("surviving model-scoped quota shadow must not remain eligible for automatic account recovery")
		}
		if updated.quotaResetSeq != 42 {
			t.Fatalf("auth.quotaResetSeq = %d, want 42", updated.quotaResetSeq)
		}

		forceModel := updated.ModelStates["gpt-5-codex"]
		if forceModel == nil || !forceModel.Unavailable || !forceModel.NextRetryAfter.Equal(forceShadowUntil) ||
			!forceModel.forceCooldownUntil.Equal(forceShadowUntil) || forceModel.LastError == nil ||
			forceModel.LastError.Code != ErrorCodeForceCooldown || forceModel.credentialQuotaPropagated || forceModel.credentialQuotaShadow != nil {
			t.Fatalf("force shadow was not reinstated intact: %+v", forceModel)
		}
		if forceModel.quotaResetSeq != 0 {
			t.Fatalf("reinstated force shadow quotaResetSeq = %d, want 0", forceModel.quotaResetSeq)
		}

		quotaShadowModel := updated.ModelStates["gpt-5.3-codex"]
		if quotaShadowModel == nil || !quotaShadowModel.Unavailable || !quotaShadowModel.Quota.Exceeded ||
			quotaShadowModel.Quota.Reason != "quota" || !quotaShadowModel.Quota.NextRecoverAt.Equal(modelQuotaShadowUntil) ||
			quotaShadowModel.credentialQuotaPropagated || quotaShadowModel.credentialQuotaShadow != nil {
			t.Fatalf("model quota shadow was not reinstated intact: %+v", quotaShadowModel)
		}
		if quotaShadowModel.quotaResetSeq != 0 {
			t.Fatalf("reinstated model quota shadow quotaResetSeq = %d, want 0", quotaShadowModel.quotaResetSeq)
		}

		releasedModel := updated.ModelStates["gpt-5.4"]
		if releasedModel == nil || releasedModel.Unavailable || releasedModel.Status != StatusActive ||
			releasedModel.Quota.Exceeded || releasedModel.quotaResetSeq != 42 {
			t.Fatalf("pure propagated model was not released cleanly: %+v", releasedModel)
		}

		unwrappedModel := updated.ModelStates["o4-mini"]
		if unwrappedModel == nil || !unwrappedModel.Unavailable || !unwrappedModel.NextRetryAfter.Equal(unwrapped503Until) ||
			unwrappedModel.LastError == nil || unwrappedModel.LastError.HTTPStatus != http.StatusServiceUnavailable {
			t.Fatalf("unwrapped independent model was disturbed: %+v", unwrappedModel)
		}

		wantModels := []string{"gpt-5-codex", "gpt-5.3-codex", "gpt-5.4", "o4-mini"}
		if !slices.Equal(models, wantModels) {
			t.Fatalf("reconciled models = %v, want %v", models, wantModels)
		}

		saves, persistedRecords := cds.snapshot()
		if saves == 0 {
			t.Fatal("expected cooldown store Save after credential_quota release")
		}
		persistedModels := make([]string, 0, len(persistedRecords))
		for _, rec := range persistedRecords {
			if rec.Quota.Reason == "credential_quota" {
				t.Fatalf("unexpected credential_quota record still persisted: %+v", rec)
			}
			persistedModels = append(persistedModels, rec.Model)
		}
		wantPersisted := []string{"gpt-5-codex", "gpt-5.3-codex", "o4-mini"}
		if !slices.Equal(persistedModels, wantPersisted) {
			t.Fatalf("persisted cooldown models = %v, want %v", persistedModels, wantPersisted)
		}
	})
}

func TestCodexQuotaRecovery_UsageEval(t *testing.T) {
	t.Log("[control:codex-recovery-usage-eval]")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	epoch := CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 1, Deadline: now.Add(6 * time.Hour)}

	t.Run("ParseCodexUsageSnapshot_ValidAndMalformed", func(t *testing.T) {
		validBody := []byte(`{
			"plan_type": "pro",
			"rate_limit": {
				"allowed": true,
				"limit_reached": false,
				"primary_window": {"used_percent": 1.5, "limit_window_seconds": 18000, "reset_after_seconds": 17000, "reset_at": 1770000000},
				"secondary_window": {"used_percent": 12, "limit_window_seconds": 604800, "reset_after_seconds": 600000, "reset_at": 1770600000}
			},
			"credits": {
				"has_credits": true,
				"unlimited": false,
				"overage_limit_reached": false,
				"balance": "12.50"
			},
			"additional_rate_limits": [
				{
					"limit_name": "GPT-5.3-Codex-Spark",
					"rate_limit": {
						"allowed": true,
						"limit_reached": false,
						"primary": {"used_percent": 5}
					}
				}
			]
		}`)
		snap, errParse := ParseCodexUsageSnapshot(validBody)
		if errParse != nil {
			t.Fatalf("ParseCodexUsageSnapshot(valid) error = %v", errParse)
		}
		if snap.PlanType != "pro" || snap.RateLimit == nil || !snap.RateLimit.Allowed || snap.RateLimit.LimitReached {
			t.Fatalf("unexpected rate limit: %+v", snap)
		}
		if snap.RateLimit.Primary == nil || snap.RateLimit.Primary.UsedPercent != 1.5 ||
			snap.RateLimit.Primary.LimitWindowSeconds != 18000 || snap.RateLimit.Primary.ResetAfterSeconds != 17000 ||
			!snap.RateLimit.Primary.ResetAt.Equal(time.Unix(1770000000, 0).UTC()) {
			t.Fatalf("unexpected primary window: %+v", snap.RateLimit.Primary)
		}
		if snap.Credits == nil || !snap.Credits.HasCredits || snap.Credits.Unlimited || snap.Credits.OverageLimitReached || snap.Credits.Balance != 12.5 {
			t.Fatalf("unexpected credits: %+v", snap.Credits)
		}
		if len(snap.Additional) != 1 || snap.Additional[0].LimitName != "GPT-5.3-Codex-Spark" || snap.Additional[0].RateLimit.Primary == nil || snap.Additional[0].RateLimit.Primary.UsedPercent != 5 {
			t.Fatalf("unexpected additional limits: %+v", snap.Additional)
		}

		mapBody := []byte(`{
			"rate_limit": {"allowed": true, "limit_reached": false, "primary_window": null, "secondary_window": null},
			"credits": {"has_credits": false, "unlimited": true, "balance": 0},
			"additional_rate_limits": {
				"spark": {"rate_limit": {"allowed": true, "limit_reached": false, "secondary": {"used_percent": 20}}},
				"direct": {"allowed": false, "limit_reached": true}
			}
		}`)
		mapSnap, errMap := ParseCodexUsageSnapshot(mapBody)
		if errMap != nil {
			t.Fatalf("ParseCodexUsageSnapshot(map) error = %v", errMap)
		}
		if len(mapSnap.Additional) != 2 || mapSnap.Additional[0].LimitName != "spark" || mapSnap.Additional[1].LimitName != "direct" || !mapSnap.Additional[1].RateLimit.LimitReached {
			t.Fatalf("unexpected map additional limits: %+v", mapSnap.Additional)
		}

		malformedBodies := []struct {
			name string
			body string
		}{
			{name: "empty body", body: ""},
			{name: "invalid json", body: "{not-json"},
			{name: "array root", body: "[]"},
			{name: "missing rate_limit", body: `{"plan_type":"pro"}`},
			{name: "null rate_limit", body: `{"rate_limit":null}`},
			{name: "missing allowed", body: `{"rate_limit":{"limit_reached":false}}`},
			{name: "string allowed", body: `{"rate_limit":{"allowed":"true","limit_reached":false}}`},
			{name: "missing limit_reached", body: `{"rate_limit":{"allowed":true}}`},
			{name: "numeric limit_reached", body: `{"rate_limit":{"allowed":true,"limit_reached":0}}`},
			{name: "non-object primary window", body: `{"rate_limit":{"allowed":true,"limit_reached":false,"primary_window":"bad"}}`},
			{name: "missing used_percent", body: `{"rate_limit":{"allowed":true,"limit_reached":false,"primary_window":{}}}`},
			{name: "string used_percent", body: `{"rate_limit":{"allowed":true,"limit_reached":false,"primary_window":{"used_percent":"50"}}}`},
			{name: "negative used_percent", body: `{"rate_limit":{"allowed":true,"limit_reached":false,"primary_window":{"used_percent":-1}}}`},
			{name: "over-100 used_percent", body: `{"rate_limit":{"allowed":true,"limit_reached":false,"primary_window":{"used_percent":101}}}`},
			{name: "non-object credits", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"credits":true}`},
			{name: "non-bool credits flag", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"credits":{"unlimited":"yes"}}`},
			{name: "bad string credits balance", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"credits":{"balance":"abc"}}`},
			{name: "NaN string credits balance", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"credits":{"balance":"NaN"}}`},
			{name: "Inf string credits balance", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"credits":{"balance":"Inf"}}`},
			{name: "scalar additional_rate_limits", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"additional_rate_limits":"bad"}`},
			{name: "bool additional_rate_limits", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"additional_rate_limits":true}`},
			{name: "malformed additional entry", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"additional_rate_limits":[{"limit_name":"x"}]}`},
			{name: "null nested additional rate_limit", body: `{"rate_limit":{"allowed":true,"limit_reached":false},"additional_rate_limits":[{"rate_limit":null}]}`},
		}
		for _, tc := range malformedBodies {
			t.Run(tc.name, func(t *testing.T) {
				if _, err := ParseCodexUsageSnapshot([]byte(tc.body)); err == nil {
					t.Fatalf("ParseCodexUsageSnapshot(%s) succeeded, want error", tc.body)
				}
			})
		}
	})

	t.Run("EvaluateCodexQuotaRestoration", func(t *testing.T) {
		readyRate := func(primary, secondary float64) *CodexRateLimit {
			return &CodexRateLimit{
				Allowed:      true,
				LimitReached: false,
				Primary:      &CodexUsageWindow{UsedPercent: primary},
				Secondary:    &CodexUsageWindow{UsedPercent: secondary},
			}
		}

		cases := []struct {
			name        string
			snap        CodexUsageSnapshot
			epoch       CodexQuotaEpoch
			wantOutcome CodexRestorationOutcome
		}{
			{name: "empty auth id", snap: CodexUsageSnapshot{RateLimit: readyRate(1, 1)}, epoch: CodexQuotaEpoch{Deadline: epoch.Deadline}, wantOutcome: CodexRestorationSkipIneligible},
			{name: "zero deadline", snap: CodexUsageSnapshot{RateLimit: readyRate(1, 1)}, epoch: CodexQuotaEpoch{AuthID: "codex-1"}, wantOutcome: CodexRestorationSkipIneligible},
			{name: "nil rate_limit", snap: CodexUsageSnapshot{}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "allowed false", snap: CodexUsageSnapshot{RateLimit: &CodexRateLimit{Allowed: false, LimitReached: false}}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "limit_reached true", snap: CodexUsageSnapshot{RateLimit: &CodexRateLimit{Allowed: true, LimitReached: true}}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "primary 100 without credits", snap: CodexUsageSnapshot{RateLimit: readyRate(100, 10)}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "secondary 100 without credits", snap: CodexUsageSnapshot{RateLimit: readyRate(10, 100)}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "primary 100 covered by unlimited credits", snap: CodexUsageSnapshot{RateLimit: readyRate(100, 100), Credits: &CodexUsageCredits{Unlimited: true}}, epoch: epoch, wantOutcome: CodexRestorationReady},
			{name: "primary 100 covered by positive credits", snap: CodexUsageSnapshot{RateLimit: readyRate(100, 50), Credits: &CodexUsageCredits{HasCredits: true, Balance: 4.5}}, epoch: epoch, wantOutcome: CodexRestorationReady},
			{name: "primary 100 zero credits balance not covered", snap: CodexUsageSnapshot{RateLimit: readyRate(100, 50), Credits: &CodexUsageCredits{HasCredits: true, Balance: 0}}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "primary 100 overage_limit_reached blocks unlimited", snap: CodexUsageSnapshot{RateLimit: readyRate(100, 50), Credits: &CodexUsageCredits{Unlimited: true, OverageLimitReached: true}}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "primary 100 overage_limit_reached blocks balance", snap: CodexUsageSnapshot{RateLimit: readyRate(100, 50), Credits: &CodexUsageCredits{HasCredits: true, Balance: 25, OverageLimitReached: true}}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "additional not allowed blocks even with unlimited credits", snap: CodexUsageSnapshot{
				RateLimit:  readyRate(5, 10),
				Credits:    &CodexUsageCredits{Unlimited: true},
				Additional: []CodexAdditionalLimit{{LimitName: "spark", RateLimit: CodexRateLimit{Allowed: false, LimitReached: false}}},
			}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "additional primary 100 blocks even with unlimited credits", snap: CodexUsageSnapshot{
				RateLimit:  readyRate(5, 10),
				Credits:    &CodexUsageCredits{Unlimited: true},
				Additional: []CodexAdditionalLimit{{LimitName: "spark", RateLimit: *readyRate(100, 10)}},
			}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "additional secondary 100 blocks even with positive balance", snap: CodexUsageSnapshot{
				RateLimit:  readyRate(5, 10),
				Credits:    &CodexUsageCredits{HasCredits: true, Balance: 100},
				Additional: []CodexAdditionalLimit{{LimitName: "spark", RateLimit: *readyRate(10, 100)}},
			}, epoch: epoch, wantOutcome: CodexRestorationStillExhausted},
			{name: "all limits healthy", snap: CodexUsageSnapshot{
				RateLimit:  readyRate(1, 20),
				Additional: []CodexAdditionalLimit{{LimitName: "spark", RateLimit: *readyRate(0, 99.5)}},
			}, epoch: epoch, wantOutcome: CodexRestorationReady},
		}

		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				got := EvaluateCodexQuotaRestoration(tc.snap, tc.epoch, nil, DefaultCodexAntiFlapSlack)
				if got.Outcome != tc.wantOutcome {
					t.Fatalf("EvaluateCodexQuotaRestoration() = %+v, want outcome %q", got, tc.wantOutcome)
				}
			})
		}
	})
}

func TestCodexQuotaRecovery_AntiFlap(t *testing.T) {
	t.Log("[control:codex-recovery-anti-flap]")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	weeklyDeadline := now.Add(7 * 24 * time.Hour)
	lastReset := CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline}
	readySnap := CodexUsageSnapshot{
		RateLimit: &CodexRateLimit{
			Allowed:      true,
			LimitReached: false,
			Primary:      &CodexUsageWindow{UsedPercent: 1},
		},
	}

	cases := []struct {
		name        string
		current     CodexQuotaEpoch
		slack       time.Duration
		wantWithin  bool
		wantOutcome CodexRestorationOutcome
	}{
		{
			name:        "exact same deadline suppressed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  true,
			wantOutcome: CodexRestorationSkipAlreadyReset,
		},
		{
			name:        "same account routine token refresh still suppressed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 2, AccountID: "acct-1", Deadline: weeklyDeadline},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  true,
			wantOutcome: CodexRestorationSkipAlreadyReset,
		},
		{
			name:        "different account_id allowed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-2", Deadline: weeklyDeadline},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
		{
			name:        "positive drift within 2m suppressed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline.Add(DefaultCodexAntiFlapSlack)},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  true,
			wantOutcome: CodexRestorationSkipAlreadyReset,
		},
		{
			name:        "negative drift within 2m suppressed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline.Add(-DefaultCodexAntiFlapSlack)},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  true,
			wantOutcome: CodexRestorationSkipAlreadyReset,
		},
		{
			name:        "positive drift past 2m allowed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline.Add(DefaultCodexAntiFlapSlack + time.Second)},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
		{
			name:        "negative drift past 2m allowed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline.Add(-DefaultCodexAntiFlapSlack - time.Second)},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
		{
			name:        "new earlier 5h window after weekly reset allowed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: now.Add(5 * time.Hour)},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
		{
			name:        "new later 7d window allowed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline.Add(7 * 24 * time.Hour)},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
		{
			name:        "new registration epoch allowed",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 3, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
		{
			name:        "different auth id allowed",
			current:     CodexQuotaEpoch{AuthID: "codex-2", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline},
			slack:       DefaultCodexAntiFlapSlack,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
		{
			name:        "negative slack clamps to zero",
			current:     CodexQuotaEpoch{AuthID: "codex-1", RegistrationEpoch: 2, CredentialVersion: 1, AccountID: "acct-1", Deadline: weeklyDeadline.Add(time.Second)},
			slack:       -time.Minute,
			wantWithin:  false,
			wantOutcome: CodexRestorationReady,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := tc.current.WithinResetWindow(lastReset, tc.slack); got != tc.wantWithin {
				t.Fatalf("WithinResetWindow() = %v, want %v", got, tc.wantWithin)
			}
			decision := EvaluateCodexQuotaRestoration(readySnap, tc.current, &lastReset, tc.slack)
			if decision.Outcome != tc.wantOutcome {
				t.Fatalf("EvaluateCodexQuotaRestoration() = %+v, want %q", decision, tc.wantOutcome)
			}
		})
	}
}

func TestCodexQuotaRecovery_EpochCAS(t *testing.T) {
	t.Log("[control:codex-recovery-epoch-cas]")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	deadline := now.Add(5 * time.Hour)

	t.Run("MismatchedDeadlineAborts", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		a := newEligibleCodexQuotaAuth("codex-cas-deadline", now, deadline, nil)
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected candidate")
		}
		mgr.mu.Lock()
		mgr.auths[a.ID].Quota.NextRecoverAt = now.Add(7 * 24 * time.Hour)
		mgr.mu.Unlock()

		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if errReset != nil || reset || updated != nil || len(models) != 0 {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want nil/nil/false/nil", updated, models, reset, errReset)
		}
		mgr.mu.RLock()
		stillExceeded := mgr.auths[a.ID].Quota.Exceeded
		mgr.mu.RUnlock()
		if !stillExceeded {
			t.Fatal("live auth quota was cleared despite deadline mismatch")
		}
	})

	t.Run("MismatchedRegistrationEpochAborts", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		a := newEligibleCodexQuotaAuth("codex-cas-regepoch", now, deadline, nil)
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected candidate")
		}
		staleEpoch := cand.Epoch
		staleEpoch.RegistrationEpoch++

		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), staleEpoch, now)
		if errReset != nil || reset || updated != nil || len(models) != 0 {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want nil/nil/false/nil", updated, models, reset, errReset)
		}
	})

	t.Run("ForceArrivingDuringFetchAborts", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		a := newEligibleCodexQuotaAuth("codex-cas-force", now, deadline, nil)
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected candidate")
		}
		mgr.mu.Lock()
		mgr.auths[a.ID].credQuotaForceUntil = deadline
		mgr.mu.Unlock()

		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if errReset != nil || reset || updated != nil || len(models) != 0 {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want nil/nil/false/nil", updated, models, reset, errReset)
		}
	})

	t.Run("AccountIDOrCredentialReplacementAbortsEvenWithSameRegEpochAndDeadline", func(t *testing.T) {
		cases := []struct {
			name   string
			mutate func(*Auth)
		}{
			{
				name: "account_id_changed_via_update",
				mutate: func(a *Auth) {
					a.Metadata["account_id"] = "acct-codex-2"
				},
			},
			{
				name: "credentials_replaced_via_update",
				mutate: func(a *Auth) {
					a.Metadata["access_token"] = makeCodexTestJWT(fmt.Sprintf(`{"exp":%d}`, now.Add(48*time.Hour).Unix()))
				},
			},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				mgr := NewManager(nil, nil, nil)
				a := newEligibleCodexQuotaAuth("codex-cas-cred-"+tc.name, now, deadline, nil)
				registered, errReg := mgr.Register(context.Background(), a)
				if errReg != nil {
					t.Fatalf("Register() error = %v", errReg)
				}
				cand, ok := CodexQuotaRecoveryCandidate(registered, now)
				if !ok {
					t.Fatal("expected initial candidate")
				}

				replaced := registered.Clone()
				tc.mutate(replaced)
				if _, errUpd := mgr.Update(context.Background(), replaced); errUpd != nil {
					t.Fatalf("Update() error = %v", errUpd)
				}

				updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
				if errReset != nil || reset || updated != nil || len(models) != 0 {
					t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want nil/nil/false/nil", updated, models, reset, errReset)
				}
				live, _ := mgr.GetByID(a.ID)
				if !live.Quota.Exceeded || !live.Unavailable {
					t.Fatalf("updated credential cooldown was cleared by stale probe epoch: exceeded=%v unavailable=%v", live.Quota.Exceeded, live.Unavailable)
				}
			})
		}
	})

	t.Run("UnseededAuthNotMutatedOnAbort", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		a := newEligibleCodexQuotaAuth("codex-cas-unseeded", now, deadline, nil)
		a.forceCooldownSeeded = false
		mgr.mu.Lock()
		mgr.auths[a.ID] = a
		mgr.authEpochs[a.ID] = a.RegistrationEpoch
		mgr.mu.Unlock()

		mismatchedEpoch := CodexQuotaEpoch{AuthID: a.ID, RegistrationEpoch: a.RegistrationEpoch, Deadline: now.Add(9 * time.Hour)}
		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), mismatchedEpoch, now)
		if errReset != nil || reset || updated != nil || len(models) != 0 {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want nil/nil/false/nil", updated, models, reset, errReset)
		}
		mgr.mu.RLock()
		seededAfterAbort := mgr.auths[a.ID].forceCooldownSeeded
		mgr.mu.RUnlock()
		if seededAfterAbort {
			t.Fatal("ResetCodexQuotaIfEpochMatches mutated forceCooldownSeeded on aborted epoch CAS")
		}
	})

	t.Run("CanceledContextWaitingOnMutationLock", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		a := newEligibleCodexQuotaAuth("codex-cas-cancel", now, deadline, nil)
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected candidate")
		}

		releaseHolder, errLock := mgr.lockAuthMutationContext(context.Background(), a.ID)
		if errLock != nil {
			t.Fatalf("lockAuthMutationContext() error = %v", errLock)
		}
		defer releaseHolder()

		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(ctx, cand.Epoch, now)
		if !errors.Is(errReset, context.Canceled) || reset || updated != nil || len(models) != 0 {
			t.Fatalf("ResetCodexQuotaIfEpochMatches(canceled) = (%v, %v, %v, %v), want context.Canceled", updated, models, reset, errReset)
		}
	})

	t.Run("MatchingEpochCommitsOnceAndUpdatesRegistry", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		cds := &controlledCooldownStore{}
		mgr.SetCooldownStateStore(cds)
		authID := "codex-cas-commit"
		modelID := "codex-cas-model"

		reg := registry.GetGlobalRegistry()
		reg.RegisterClient(authID, "codex", []*registry.ModelInfo{{ID: modelID}})
		t.Cleanup(func() { reg.UnregisterClient(authID) })

		a := newEligibleCodexQuotaAuth(authID, now, deadline, map[string]*ModelState{
			modelID: {
				Status:                    StatusError,
				StatusMessage:             "usage_limit_reached",
				Unavailable:               true,
				NextRetryAfter:            deadline,
				Quota:                     QuotaState{Exceeded: true, Reason: "credential_quota", NextRecoverAt: deadline},
				credentialQuotaPropagated: true,
				UpdatedAt:                 now.Add(-5 * time.Minute),
			},
		})
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		reg.SetModelQuotaExceeded(authID, modelID)
		reg.SuspendClientModel(authID, modelID, "credential_quota")
		if count := reg.GetModelCount(modelID); count != 0 {
			t.Fatalf("model count before reset = %d, want 0", count)
		}

		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected candidate")
		}
		prevGen := registered.Generation

		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if errReset != nil || !reset || updated == nil {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want reset=true, err=nil", updated, models, reset, errReset)
		}
		if updated.Generation != prevGen+1 {
			t.Fatalf("Generation = %d, want %d", updated.Generation, prevGen+1)
		}
		if !slices.Equal(models, []string{modelID}) {
			t.Fatalf("models = %v, want [%s]", models, modelID)
		}
		if count := reg.GetModelCount(modelID); count != 1 {
			t.Fatalf("model count after reset = %d, want 1", count)
		}
		saves, records := cds.snapshot()
		if saves == 0 || len(records) != 0 {
			t.Fatalf("cooldown store after reset = saves:%d records:%d, want saves>0 records:0", saves, len(records))
		}

		second, secondModels, secondReset, secondErr := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if secondErr != nil || secondReset || second != nil || len(secondModels) != 0 {
			t.Fatalf("second ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want nil/nil/false/nil", second, secondModels, secondReset, secondErr)
		}
	})
}

func TestCodexQuotaRecovery_PersistFailureAndProjectionResync(t *testing.T) {
	t.Log("[control:codex-recovery-persist-failure]")
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	deadline := now.Add(6 * time.Hour)

	t.Run("CooldownPersistFailureCommitsInMemoryWithoutTouchingTokenStore", func(t *testing.T) {
		tokenStore := &trackingTokenStore{}
		mgr := NewManager(tokenStore, nil, nil)
		cds := &controlledCooldownStore{}
		mgr.SetCooldownStateStore(cds)

		authID := "codex-persist-fail"
		modelID := "codex-persist-model"
		reg := registry.GetGlobalRegistry()
		reg.RegisterClient(authID, "codex", []*registry.ModelInfo{{ID: modelID}})
		t.Cleanup(func() { reg.UnregisterClient(authID) })

		a := newEligibleCodexQuotaAuth(authID, now, deadline, map[string]*ModelState{
			modelID: {
				Status:                    StatusError,
				Unavailable:               true,
				NextRetryAfter:            deadline,
				Quota:                     QuotaState{Exceeded: true, Reason: "credential_quota", NextRecoverAt: deadline},
				credentialQuotaPropagated: true,
				UpdatedAt:                 now.Add(-5 * time.Minute),
			},
		})
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		tokenStore.saveCount.Store(0)
		reg.SetModelQuotaExceeded(authID, modelID)
		reg.SuspendClientModel(authID, modelID, "credential_quota")

		saveErr := errors.New("disk full")
		cds.setSaveErr(saveErr)

		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected candidate")
		}

		updated, models, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if !reset || updated == nil {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v, %v), want committed in-memory reset", updated, models, reset, errReset)
		}
		if !errors.Is(errReset, ErrCodexCooldownPersist) {
			t.Fatalf("error = %v, want ErrCodexCooldownPersist", errReset)
		}
		if gotTokenSaves := tokenStore.saveCount.Load(); gotTokenSaves != 0 {
			t.Fatalf("token store Save calls = %d, want 0", gotTokenSaves)
		}
		if updated.Quota.Exceeded || updated.Unavailable || updated.Status != StatusActive {
			t.Fatalf("in-memory state not cleared on .cds save failure: status=%q unavail=%v quota=%+v", updated.Status, updated.Unavailable, updated.Quota)
		}
		if count := reg.GetModelCount(modelID); count != 1 {
			t.Fatalf("registry model count after reset = %d, want 1", count)
		}
		mgr.mu.RLock()
		pending := mgr.pendingCooldownStateStore
		mgr.mu.RUnlock()
		if pending != cds {
			t.Fatalf("pendingCooldownStateStore = %v, want cds store marked for retry", pending)
		}

		cds.setSaveErr(nil)
		mgr.PersistCooldownStates(context.Background())
		mgr.mu.RLock()
		pendingAfterRetry := mgr.pendingCooldownStateStore
		mgr.mu.RUnlock()
		if pendingAfterRetry != nil {
			t.Fatalf("pendingCooldownStateStore after retry = %v, want nil", pendingAfterRetry)
		}
	})

	t.Run("ProjectionEpochChurnConvergesViaResync", func(t *testing.T) {
		mgr := NewManager(nil, nil, nil)
		authID := "codex-resync-churn"
		modelID := "codex-resync-model"

		reg := registry.GetGlobalRegistry()
		reg.RegisterClient(authID, "codex", []*registry.ModelInfo{{ID: modelID}})
		t.Cleanup(func() { reg.UnregisterClient(authID) })

		a := newEligibleCodexQuotaAuth(authID, now, deadline, map[string]*ModelState{
			modelID: {
				Status:                    StatusError,
				Unavailable:               true,
				NextRetryAfter:            deadline,
				Quota:                     QuotaState{Exceeded: true, Reason: "credential_quota", NextRecoverAt: deadline},
				credentialQuotaPropagated: true,
				UpdatedAt:                 now.Add(-5 * time.Minute),
			},
		})
		registered, errReg := mgr.Register(context.Background(), a)
		if errReg != nil {
			t.Fatalf("Register() error = %v", errReg)
		}
		reg.SetModelQuotaExceeded(authID, modelID)
		reg.SuspendClientModel(authID, modelID, "credential_quota")
		if count := reg.GetModelCount(modelID); count != 0 {
			t.Fatalf("model count before reset = %d, want 0", count)
		}

		var attempts atomic.Int32
		resyncReached := make(chan struct{})
		mgr.beforeApplyRegistryProjectionsHook = func(id string, _ uint64, _ int) {
			if id != authID {
				return
			}
			n := attempts.Add(1)
			if n <= maxAuthRegistryProjectionRetries {
				reg.RegisterClient(authID, "codex", []*registry.ModelInfo{{ID: modelID}})
				reg.SetModelQuotaExceeded(authID, modelID)
				reg.SuspendClientModel(authID, modelID, "credential_quota")
				return
			}
			if n == maxAuthRegistryProjectionRetries+1 {
				close(resyncReached)
			}
		}

		cand, ok := CodexQuotaRecoveryCandidate(registered, now)
		if !ok {
			t.Fatal("expected candidate")
		}
		updated, _, reset, errReset := mgr.ResetCodexQuotaIfEpochMatches(context.Background(), cand.Epoch, now)
		if errReset != nil || !reset || updated == nil {
			t.Fatalf("ResetCodexQuotaIfEpochMatches() = (%v, %v, %v), want reset=true, err=nil", updated, reset, errReset)
		}

		<-resyncReached
		for reg.GetModelCount(modelID) != 1 {
			runtime.Gosched()
		}
		if attempts.Load() <= maxAuthRegistryProjectionRetries {
			t.Fatalf("projection attempts = %d, want > %d", attempts.Load(), maxAuthRegistryProjectionRetries)
		}
	})
}
