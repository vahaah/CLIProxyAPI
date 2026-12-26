package auth

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"math"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/MoeForge/moego/base64"
	"github.com/MoeForge/moego/ojson"
)

const (
	// DefaultCodexAntiFlapSlack bounds symmetric deadline drift suppressed after an automatic Codex quota reset.
	DefaultCodexAntiFlapSlack = 2 * time.Minute
	// DefaultCodexRecoveryMinRemaining is the minimum cooldown remaining required to consider early Codex recovery.
	DefaultCodexRecoveryMinRemaining = 2 * time.Minute
)

// ErrCodexCooldownPersist reports that an in-memory Codex quota reset committed while saving cooldown state failed.
var ErrCodexCooldownPersist = errors.New("persist codex cooldown state")

// CodexQuotaEpoch uniquely identifies one cooldown window of one registered Codex credential.
type CodexQuotaEpoch struct {
	AuthID            string
	RegistrationEpoch uint64
	Deadline          time.Time
}

// Equal reports whether e and other refer to the same credential registration epoch and cooldown deadline.
func (e CodexQuotaEpoch) Equal(other CodexQuotaEpoch) bool {
	return e.AuthID == other.AuthID &&
		e.RegistrationEpoch == other.RegistrationEpoch &&
		e.Deadline.Equal(other.Deadline)
}

// WithinResetWindow reports whether e falls within symmetric slack of a previously reset epoch for the same registration.
func (e CodexQuotaEpoch) WithinResetWindow(lastReset CodexQuotaEpoch, slack time.Duration) bool {
	if e.AuthID == "" || e.AuthID != lastReset.AuthID || e.RegistrationEpoch != lastReset.RegistrationEpoch {
		return false
	}
	cur := normalizeQuotaTimestamp(e.Deadline)
	prev := normalizeQuotaTimestamp(lastReset.Deadline)
	if cur.IsZero() || prev.IsZero() {
		return false
	}
	if slack < 0 {
		slack = 0
	}
	var diff time.Duration
	if cur.Before(prev) {
		diff = prev.Sub(cur)
	} else {
		diff = cur.Sub(prev)
	}
	return diff <= slack
}

// CodexRecoveryCandidate captures an eligible Codex quota cooldown and its last mutation timestamp.
type CodexRecoveryCandidate struct {
	Epoch             CodexQuotaEpoch
	CooldownUpdatedAt time.Time
}

// CodexUsageWindow holds one quota window from the ChatGPT Codex usage endpoint.
type CodexUsageWindow struct {
	UsedPercent        float64
	LimitWindowSeconds int64
	ResetAfterSeconds  int64
	ResetAt            time.Time
}

// CodexRateLimit holds availability flags and quota windows for a Codex rate limit bucket.
type CodexRateLimit struct {
	Allowed      bool
	LimitReached bool
	Primary      *CodexUsageWindow
	Secondary    *CodexUsageWindow
}

// CodexAdditionalLimit represents a feature-specific or model-specific rate limit returned with the primary limit.
type CodexAdditionalLimit struct {
	LimitName string
	RateLimit CodexRateLimit
}

// CodexUsageCredits captures credit overage flags and balance from the ChatGPT Codex usage endpoint.
type CodexUsageCredits struct {
	HasCredits          bool
	Unlimited           bool
	OverageLimitReached bool
	Balance             float64
}

// CodexUsageSnapshot is the parsed payload of GET /backend-api/wham/usage.
type CodexUsageSnapshot struct {
	PlanType   string
	RateLimit  *CodexRateLimit
	Additional []CodexAdditionalLimit
	Credits    *CodexUsageCredits
}

// CodexRestorationOutcome classifies the result of evaluating a usage snapshot against an active cooldown epoch.
type CodexRestorationOutcome string

const (
	CodexRestorationSkipIneligible   CodexRestorationOutcome = "skip_ineligible"
	CodexRestorationSkipAlreadyReset CodexRestorationOutcome = "skip_already_reset"
	CodexRestorationStillExhausted   CodexRestorationOutcome = "still_exhausted"
	CodexRestorationReady            CodexRestorationOutcome = "ready"
)

// CodexRestorationDecision reports the outcome and machine-readable reason for a restoration check.
type CodexRestorationDecision struct {
	Outcome CodexRestorationOutcome
	Reason  string
}

func normalizeQuotaTimestamp(t time.Time) time.Time {
	if t.IsZero() {
		return time.Time{}
	}
	return t.UTC().Round(0)
}

// CodexUsageAccessToken returns the active non-rejected, unexpired outer OAuth access token for a Codex credential.
func CodexUsageAccessToken(auth *Auth, now time.Time) (string, bool) {
	if auth == nil || now.IsZero() || IsCodexUseSIWC(auth) {
		return "", false
	}
	token := authOuterAccessToken(auth)
	if token == "" {
		return "", false
	}
	if rejected := strings.TrimSpace(auth.RejectedAccessToken); rejected != "" && rejected == token {
		return "", false
	}
	if exp, ok := auth.OuterAccessTokenExpirationTime(); ok && !exp.After(now) {
		return "", false
	}
	return token, true
}

// CodexUsageAccountID extracts the ChatGPT account identifier from auth metadata or its id_token JWT payload.
func CodexUsageAccountID(auth *Auth) string {
	if auth == nil || IsCodexUseSIWC(auth) {
		return ""
	}
	if accountID := authMetadataString(auth, "account_id"); accountID != "" {
		return accountID
	}
	if accountID := authMetadataString(auth, "accountId"); accountID != "" {
		return accountID
	}
	if accountID := authAttribute(auth, "account_id"); accountID != "" {
		return accountID
	}
	idToken := authMetadataString(auth, "id_token")
	if idToken == "" {
		idToken = authMetadataString(auth, "idToken")
	}
	if idToken == "" {
		return ""
	}
	return extractCodexJWTAccountID(idToken)
}

func extractCodexJWTAccountID(token string) string {
	parts := strings.Split(strings.TrimSpace(token), ".")
	if len(parts) != 3 || parts[1] == "" {
		return ""
	}
	payloadBytes, errDecode := decodeJWTURLSegment(parts[1])
	if errDecode != nil || !ojson.ValidBytes(payloadBytes) {
		return ""
	}
	root := ojson.ParseBytes(payloadBytes)
	if !root.IsObject() {
		return ""
	}
	if nested := root.Get(ojson.Escape("https://api.openai.com/auth")).Get("chatgpt_account_id"); nested.Type == ojson.String {
		if accountID := strings.TrimSpace(nested.String()); accountID != "" {
			return accountID
		}
	}
	if top := root.Get("chatgpt_account_id"); top.Type == ojson.String {
		if accountID := strings.TrimSpace(top.String()); accountID != "" {
			return accountID
		}
	}
	return ""
}

func decodeJWTURLSegment(segment string) ([]byte, error) {
	if decoded, errRaw := base64.RawURLEncoding.DecodeString(segment); errRaw == nil {
		return decoded, nil
	}
	padded := segment
	switch len(padded) % 4 {
	case 2:
		padded += "=="
	case 3:
		padded += "="
	}
	return base64.URLEncoding.DecodeString(padded)
}

// IsStrictChatGPTCodexBaseURL reports whether all configured base_url values target https://chatgpt.com on port 443.
func IsStrictChatGPTCodexBaseURL(auth *Auth) bool {
	if auth == nil {
		return false
	}
	if auth.Attributes != nil {
		if raw := strings.TrimSpace(auth.Attributes["base_url"]); raw != "" && !isStrictChatGPTCodexURL(raw) {
			return false
		}
	}
	if auth.Metadata != nil {
		if rawVal, exists := auth.Metadata["base_url"]; exists && rawVal != nil {
			rawStr, ok := rawVal.(string)
			if !ok {
				return false
			}
			if raw := strings.TrimSpace(rawStr); raw != "" && !isStrictChatGPTCodexURL(raw) {
				return false
			}
		}
	}
	return true
}

func isStrictChatGPTCodexURL(raw string) bool {
	parsed, errParse := url.Parse(raw)
	if errParse != nil || parsed == nil {
		return false
	}
	if !strings.EqualFold(parsed.Scheme, "https") || parsed.Opaque != "" || parsed.User != nil {
		return false
	}
	if strings.ToLower(parsed.Hostname()) != "chatgpt.com" {
		return false
	}
	port := parsed.Port()
	if strings.Contains(parsed.Host, ":") {
		return port == "443"
	}
	return port == "" || port == "443"
}

// CodexQuotaRecoveryCandidate returns an eligible account-level Codex OAuth quota cooldown candidate at now.
func CodexQuotaRecoveryCandidate(auth *Auth, now time.Time) (CodexRecoveryCandidate, bool) {
	if auth == nil || now.IsZero() || strings.TrimSpace(auth.ID) == "" {
		return CodexRecoveryCandidate{}, false
	}
	if !strings.EqualFold(strings.TrimSpace(auth.Provider), "codex") {
		return CodexRecoveryCandidate{}, false
	}
	if auth.AuthKind() != AuthKindOAuth || IsCodexUseSIWC(auth) {
		return CodexRecoveryCandidate{}, false
	}
	if auth.Disabled || auth.Status == StatusDisabled || auth.RequiresSignIn {
		return CodexRecoveryCandidate{}, false
	}
	if !IsStrictChatGPTCodexBaseURL(auth) {
		return CodexRecoveryCandidate{}, false
	}
	if _, ok := CodexUsageAccessToken(auth, now); !ok {
		return CodexRecoveryCandidate{}, false
	}
	if hasCodexNonQuotaBlock(auth, now) || hasActiveCodexForceCooldown(auth, now) {
		return CodexRecoveryCandidate{}, false
	}
	if !isEligibleCodexQuotaScope(auth) || auth.Quota.NextRecoverAt.IsZero() {
		return CodexRecoveryCandidate{}, false
	}
	deadline := normalizeQuotaTimestamp(auth.Quota.NextRecoverAt)
	if deadline.Sub(normalizeQuotaTimestamp(now)) <= DefaultCodexRecoveryMinRemaining {
		return CodexRecoveryCandidate{}, false
	}
	return CodexRecoveryCandidate{
		Epoch: CodexQuotaEpoch{
			AuthID:            auth.ID,
			RegistrationEpoch: auth.RegistrationEpoch,
			Deadline:          deadline,
		},
		CooldownUpdatedAt: normalizeQuotaTimestamp(auth.UpdatedAt),
	}, true
}

func hasCodexNonQuotaBlock(auth *Auth, now time.Time) bool {
	if auth.credentialRetryAfter.After(now) ||
		auth.nonAuthCredentialRetryAfter.After(now) ||
		auth.nonQuotaCooldownUntil.After(now) ||
		hasUnauthorizedAuthFailure(auth) {
		return true
	}
	if auth.LastError != nil {
		status := statusCodeFromResult(auth.LastError)
		if status == http.StatusUnauthorized || status == http.StatusPaymentRequired || status == http.StatusForbidden {
			return true
		}
		if isUnauthorizedError(auth.LastError) ||
			isInvalidGrantResultError(auth.LastError) ||
			isCreditBalanceTooLowResultError(auth.LastError) ||
			isCloudflareChallengeResultError(auth.LastError) ||
			isTransientRateLimitResultError(auth.LastError) {
			return true
		}
		switch strings.ToLower(strings.TrimSpace(auth.LastError.Code)) {
		case "unauthorized", ErrorCodeTerminalUnauthorized, "cloudflare_challenge", "cloudflare challenge", ErrorCodeTransientRateLimit:
			return true
		}
	}
	statusMsg := strings.TrimSpace(auth.StatusMessage)
	if strings.EqualFold(statusMsg, "cloudflare challenge") ||
		strings.EqualFold(statusMsg, "cloudflare_challenge") ||
		strings.EqualFold(statusMsg, ErrorCodeTransientRateLimit) ||
		isCloudflareChallengeErrorMessage(statusMsg) {
		return true
	}
	return false
}

func hasActiveCodexForceCooldown(auth *Auth, now time.Time) bool {
	seeded := auth.Clone()
	seedInitialForceCooldownDeadlines(seeded)
	if seeded.credQuotaForceUntil.After(now) ||
		seeded.forceCooldownUntil.After(now) ||
		seeded.quotaForceCooldownUntil.After(now) ||
		effectiveAuthForceUntil(seeded).After(now) ||
		effectiveCredQuotaForceUntil(seeded).After(now) {
		return true
	}
	if isForceCooldownError(seeded.LastError) {
		return true
	}
	if strings.EqualFold(strings.TrimSpace(seeded.Quota.Reason), ErrorCodeForceCooldown) ||
		strings.EqualFold(strings.TrimSpace(seeded.StatusMessage), ErrorCodeForceCooldown) {
		return true
	}
	return false
}

func isEligibleCodexQuotaScope(auth *Auth) bool {
	if !auth.Quota.Exceeded {
		return false
	}
	switch strings.TrimSpace(auth.Quota.Reason) {
	case "credential_quota":
		return true
	case "quota":
		return len(auth.ModelStates) == 0
	default:
		return false
	}
}

// ParseCodexUsageSnapshot strictly parses a /backend-api/wham/usage JSON response body.
func ParseCodexUsageSnapshot(body []byte) (CodexUsageSnapshot, error) {
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) == 0 {
		return CodexUsageSnapshot{}, errors.New("codex usage payload is empty")
	}
	if !ojson.ValidBytes(trimmed) {
		return CodexUsageSnapshot{}, errors.New("codex usage payload is not valid JSON")
	}
	root := ojson.ParseBytes(trimmed)
	if !root.IsObject() {
		return CodexUsageSnapshot{}, errors.New("codex usage payload root must be a JSON object")
	}

	rateLimitRes := root.Get("rate_limit")
	if !rateLimitRes.Exists() || !rateLimitRes.IsObject() {
		return CodexUsageSnapshot{}, errors.New("codex usage payload missing rate_limit object")
	}
	rateLimit, errRateLimit := parseCodexRateLimit(rateLimitRes)
	if errRateLimit != nil {
		return CodexUsageSnapshot{}, errRateLimit
	}

	snapshot := CodexUsageSnapshot{
		RateLimit: rateLimit,
	}
	if planType := root.Get("plan_type"); planType.Type == ojson.String {
		snapshot.PlanType = strings.TrimSpace(planType.String())
	}

	if creditsRes := root.Get("credits"); creditsRes.Exists() && creditsRes.Type != ojson.Null {
		credits, errCredits := parseCodexUsageCredits(creditsRes)
		if errCredits != nil {
			return CodexUsageSnapshot{}, errCredits
		}
		snapshot.Credits = credits
	}

	if addRes := root.Get("additional_rate_limits"); addRes.Exists() && addRes.Type != ojson.Null {
		additional, errAdd := parseCodexAdditionalLimits(addRes)
		if errAdd != nil {
			return CodexUsageSnapshot{}, errAdd
		}
		snapshot.Additional = additional
	}

	return snapshot, nil
}

func parseCodexRateLimit(obj ojson.Result) (*CodexRateLimit, error) {
	if !obj.IsObject() {
		return nil, errors.New("rate_limit must be a JSON object")
	}
	allowed, errAllowed := parseCodexRequiredBool(obj, "allowed")
	if errAllowed != nil {
		return nil, errAllowed
	}
	limitReached, errReached := parseCodexRequiredBool(obj, "limit_reached")
	if errReached != nil {
		return nil, errReached
	}

	primary, errPrimary := parseCodexWindowAlias(obj, "primary_window", "primary")
	if errPrimary != nil {
		return nil, errPrimary
	}
	secondary, errSecondary := parseCodexWindowAlias(obj, "secondary_window", "secondary")
	if errSecondary != nil {
		return nil, errSecondary
	}

	return &CodexRateLimit{
		Allowed:      allowed,
		LimitReached: limitReached,
		Primary:      primary,
		Secondary:    secondary,
	}, nil
}

func parseCodexWindowAlias(obj ojson.Result, primaryKey, fallbackKey string) (*CodexUsageWindow, error) {
	res := obj.Get(primaryKey)
	if !res.Exists() {
		res = obj.Get(fallbackKey)
	}
	if !res.Exists() || res.Type == ojson.Null {
		return nil, nil
	}
	return parseCodexUsageWindow(res)
}

func parseCodexUsageWindow(res ojson.Result) (*CodexUsageWindow, error) {
	if !res.IsObject() {
		return nil, errors.New("usage window must be a JSON object")
	}
	usedRes := res.Get("used_percent")
	if !usedRes.Exists() || usedRes.Type != ojson.Number {
		return nil, errors.New("usage window missing numeric used_percent")
	}
	used := usedRes.Float()
	if math.IsNaN(used) || math.IsInf(used, 0) || used < 0 || used > 100 {
		return nil, fmt.Errorf("usage window used_percent out of range: %v", used)
	}

	win := &CodexUsageWindow{
		UsedPercent: used,
	}
	limitWindow, errLimit := parseCodexOptionalInt64(res, "limit_window_seconds")
	if errLimit != nil {
		return nil, errLimit
	}
	win.LimitWindowSeconds = limitWindow

	resetAfter, errAfter := parseCodexOptionalInt64(res, "reset_after_seconds")
	if errAfter != nil {
		return nil, errAfter
	}
	win.ResetAfterSeconds = resetAfter

	resetAtSec, errResetAt := parseCodexOptionalInt64(res, "reset_at")
	if errResetAt != nil {
		return nil, errResetAt
	}
	if resetAtSec > 0 {
		win.ResetAt = time.Unix(resetAtSec, 0).UTC()
	}
	return win, nil
}

func parseCodexUsageCredits(res ojson.Result) (*CodexUsageCredits, error) {
	if !res.IsObject() {
		return nil, errors.New("credits must be a JSON object")
	}
	hasCredits, errHas := parseCodexOptionalBool(res, "has_credits")
	if errHas != nil {
		return nil, errHas
	}
	unlimited, errUnlimited := parseCodexOptionalBool(res, "unlimited")
	if errUnlimited != nil {
		return nil, errUnlimited
	}
	overageReached, errOverage := parseCodexOptionalBool(res, "overage_limit_reached")
	if errOverage != nil {
		return nil, errOverage
	}
	balance, errBalance := parseCodexOptionalFloat(res, "balance")
	if errBalance != nil {
		return nil, errBalance
	}
	return &CodexUsageCredits{
		HasCredits:          hasCredits,
		Unlimited:           unlimited,
		OverageLimitReached: overageReached,
		Balance:             balance,
	}, nil
}

func parseCodexAdditionalLimits(res ojson.Result) ([]CodexAdditionalLimit, error) {
	if !res.IsArray() && !res.IsObject() {
		return nil, errors.New("additional_rate_limits must be a JSON array or object")
	}
	isMap := res.IsObject()
	limits := make([]CodexAdditionalLimit, 0)
	var parseErr error
	res.ForEach(func(key, entry ojson.Result) bool {
		if !entry.IsObject() {
			parseErr = errors.New("additional_rate_limits entry must be a JSON object")
			return false
		}
		target := entry
		if nested := entry.Get("rate_limit"); nested.Exists() {
			if !nested.IsObject() {
				parseErr = errors.New("additional_rate_limits entry rate_limit must be a JSON object")
				return false
			}
			target = nested
		}
		rateLimit, errRL := parseCodexRateLimit(target)
		if errRL != nil {
			parseErr = errRL
			return false
		}
		name := ""
		if n := entry.Get("limit_name"); n.Type == ojson.String {
			name = strings.TrimSpace(n.String())
		}
		if name == "" {
			if f := entry.Get("metered_feature"); f.Type == ojson.String {
				name = strings.TrimSpace(f.String())
			}
		}
		if name == "" && isMap {
			name = strings.TrimSpace(key.String())
		}
		limits = append(limits, CodexAdditionalLimit{
			LimitName: name,
			RateLimit: *rateLimit,
		})
		return true
	})
	if parseErr != nil {
		return nil, parseErr
	}
	return limits, nil
}

func parseCodexRequiredBool(obj ojson.Result, field string) (bool, error) {
	res := obj.Get(field)
	if !res.Exists() || (res.Type != ojson.True && res.Type != ojson.False) {
		return false, fmt.Errorf("field %q must be a boolean", field)
	}
	return res.Type == ojson.True, nil
}

func parseCodexOptionalBool(obj ojson.Result, field string) (bool, error) {
	res := obj.Get(field)
	if !res.Exists() || res.Type == ojson.Null {
		return false, nil
	}
	if res.Type != ojson.True && res.Type != ojson.False {
		return false, fmt.Errorf("field %q must be a boolean", field)
	}
	return res.Type == ojson.True, nil
}

func parseCodexOptionalInt64(obj ojson.Result, field string) (int64, error) {
	res := obj.Get(field)
	if !res.Exists() || res.Type == ojson.Null {
		return 0, nil
	}
	if res.Type != ojson.Number {
		return 0, fmt.Errorf("field %q must be a number", field)
	}
	val := res.Float()
	if math.IsNaN(val) || math.IsInf(val, 0) {
		return 0, fmt.Errorf("field %q must be finite", field)
	}
	return res.Int(), nil
}

func parseCodexOptionalFloat(obj ojson.Result, field string) (float64, error) {
	res := obj.Get(field)
	if !res.Exists() || res.Type == ojson.Null {
		return 0, nil
	}
	switch res.Type {
	case ojson.Number:
		val := res.Float()
		if math.IsNaN(val) || math.IsInf(val, 0) {
			return 0, fmt.Errorf("field %q must be finite", field)
		}
		return val, nil
	case ojson.String:
		val, errParse := strconv.ParseFloat(strings.TrimSpace(res.String()), 64)
		if errParse != nil || math.IsNaN(val) || math.IsInf(val, 0) {
			return 0, fmt.Errorf("field %q must be a finite numeric string", field)
		}
		return val, nil
	default:
		return 0, fmt.Errorf("field %q must be a number or numeric string", field)
	}
}

// EvaluateCodexQuotaRestoration decides whether snapshot proves quota recovery for epoch without flapping.
func EvaluateCodexQuotaRestoration(snapshot CodexUsageSnapshot, epoch CodexQuotaEpoch, lastReset *CodexQuotaEpoch, slack time.Duration) CodexRestorationDecision {
	if strings.TrimSpace(epoch.AuthID) == "" || epoch.Deadline.IsZero() {
		return CodexRestorationDecision{
			Outcome: CodexRestorationSkipIneligible,
			Reason:  "invalid_epoch",
		}
	}
	if lastReset != nil && epoch.WithinResetWindow(*lastReset, slack) {
		return CodexRestorationDecision{
			Outcome: CodexRestorationSkipAlreadyReset,
			Reason:  "already_reset_within_window",
		}
	}
	if snapshot.RateLimit == nil || !snapshot.RateLimit.Allowed || snapshot.RateLimit.LimitReached {
		return CodexRestorationDecision{
			Outcome: CodexRestorationStillExhausted,
			Reason:  "rate_limit_exhausted",
		}
	}

	creditsAllowOverage := snapshot.Credits != nil &&
		!snapshot.Credits.OverageLimitReached &&
		(snapshot.Credits.Unlimited || (snapshot.Credits.HasCredits && snapshot.Credits.Balance > 0))

	if snapshot.RateLimit.Primary != nil && snapshot.RateLimit.Primary.UsedPercent >= 100 && !creditsAllowOverage {
		return CodexRestorationDecision{
			Outcome: CodexRestorationStillExhausted,
			Reason:  "primary_window_exhausted",
		}
	}
	if snapshot.RateLimit.Secondary != nil && snapshot.RateLimit.Secondary.UsedPercent >= 100 && !creditsAllowOverage {
		return CodexRestorationDecision{
			Outcome: CodexRestorationStillExhausted,
			Reason:  "secondary_window_exhausted",
		}
	}

	for _, entry := range snapshot.Additional {
		if !entry.RateLimit.Allowed || entry.RateLimit.LimitReached {
			return CodexRestorationDecision{
				Outcome: CodexRestorationStillExhausted,
				Reason:  "additional_rate_limit_exhausted",
			}
		}
		if entry.RateLimit.Primary != nil && entry.RateLimit.Primary.UsedPercent >= 100 {
			return CodexRestorationDecision{
				Outcome: CodexRestorationStillExhausted,
				Reason:  "additional_primary_window_exhausted",
			}
		}
		if entry.RateLimit.Secondary != nil && entry.RateLimit.Secondary.UsedPercent >= 100 {
			return CodexRestorationDecision{
				Outcome: CodexRestorationStillExhausted,
				Reason:  "additional_secondary_window_exhausted",
			}
		}
	}

	return CodexRestorationDecision{
		Outcome: CodexRestorationReady,
		Reason:  "quota_available",
	}
}

// ResetCodexQuotaIfEpochMatches atomically releases an eligible Codex account quota cooldown when epoch still matches.
func (m *Manager) ResetCodexQuotaIfEpochMatches(ctx context.Context, epoch CodexQuotaEpoch, now time.Time) (*Auth, []string, bool, error) {
	if m == nil || strings.TrimSpace(epoch.AuthID) == "" || epoch.Deadline.IsZero() {
		return nil, nil, false, nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if now.IsZero() {
		now = time.Now()
	}
	now = normalizeQuotaTimestamp(now)

	registeredModels := modelsForRegisteredAuth(epoch.AuthID)
	releaseMutation, errLock := m.lockAuthMutationContext(ctx, epoch.AuthID)
	if errLock != nil {
		return nil, nil, false, errLock
	}
	defer releaseMutation()

	m.mu.Lock()
	auth, ok := m.auths[epoch.AuthID]
	if !ok || auth == nil {
		m.mu.Unlock()
		return nil, nil, false, nil
	}

	seedInitialForceCooldownDeadlines(auth)
	cand, eligible := CodexQuotaRecoveryCandidate(auth, now)
	if !eligible || !cand.Epoch.Equal(epoch) {
		m.mu.Unlock()
		return nil, nil, false, nil
	}

	var cooldownRecordsBefore []CooldownStateRecord
	trackCooldownState := m.cooldownStore != nil
	if trackCooldownState {
		cooldownRecordsBefore = m.cooldownStateRecordsForAuthLocked(auth, now)
	}

	existing := auth.Clone()
	if strings.TrimSpace(auth.Quota.Reason) == "credential_quota" {
		releaseCredentialQuota(auth, existing, now, false)
	} else {
		applyCooldownFields(&auth.Quota, QuotaState{})
		updateAggregatedAvailability(auth, now)
		if !auth.Unavailable && (auth.Status == StatusError || isQuotaCooldownResultError(auth.LastError)) {
			auth.Status = StatusActive
			auth.StatusMessage = ""
			auth.LastError = nil
		}
	}

	if resetSeq := m.currentExecutionSeq(); resetSeq > 0 {
		if resetSeq > auth.quotaResetSeq {
			auth.quotaResetSeq = resetSeq
		}
		for model, state := range auth.ModelStates {
			if state == nil || state.Unavailable || state.Quota.Exceeded {
				continue
			}
			existingState := existing.ModelStates[model]
			if existingState == nil {
				continue
			}
			if existingState.credentialQuotaPropagated || strings.TrimSpace(existingState.Quota.Reason) == "credential_quota" {
				if resetSeq > state.quotaResetSeq {
					state.quotaResetSeq = resetSeq
				}
			}
		}
	}

	models := make([]string, 0, len(auth.ModelStates))
	for key := range auth.ModelStates {
		if trimmedKey := strings.TrimSpace(key); trimmedKey != "" {
			models = append(models, trimmedKey)
		}
	}
	if len(models) == 0 {
		models = registeredModels
	}
	sort.Strings(models)
	models = dedupeStrings(models)

	auth.Generation++
	auth.UpdatedAt = now
	snapshot := auth.Clone()

	cooldownStateChanged := false
	if trackCooldownState {
		cooldownRecordsAfter := m.cooldownStateRecordsForAuthLocked(auth, now)
		cooldownStateChanged = !cooldownStateRecordsEqual(cooldownRecordsBefore, cooldownRecordsAfter)
	}
	m.mu.Unlock()
	releaseMutation()

	if m.scheduler != nil && snapshot != nil {
		m.scheduler.upsertAuth(snapshot)
	}
	if !m.applyAuthRegistryProjections(snapshot, now) {
		m.scheduleAuthRegistryProjectionResync(snapshot)
	}

	var errPersist error
	if cooldownStateChanged {
		errPersist = m.persistCodexCooldownStates(ctx, now)
	}
	return snapshot, models, true, errPersist
}

func (m *Manager) persistCodexCooldownStates(ctx context.Context, now time.Time) error {
	if m == nil {
		return nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	m.configCooldownMu.Lock()
	defer m.configCooldownMu.Unlock()

	m.mu.RLock()
	store := m.cooldownStore
	m.mu.RUnlock()
	if store == nil {
		return nil
	}

	records := m.cooldownStateRecordsSnapshotAt(now)
	if errSave := store.Save(ctx, records); errSave != nil {
		logEntryWithRequestID(ctx).Warnf("failed to persist codex cooldown state: %v", errSave)
		m.mu.Lock()
		if m.cooldownStore == store {
			m.pendingCooldownStateStore = store
		}
		m.mu.Unlock()
		return fmt.Errorf("%w: %w", ErrCodexCooldownPersist, errSave)
	}

	m.mu.Lock()
	if m.pendingCooldownStateStore == store {
		m.pendingCooldownStateStore = nil
	}
	m.mu.Unlock()
	return nil
}

func (m *Manager) cooldownStateRecordsSnapshotAt(now time.Time) []CooldownStateRecord {
	if now.IsZero() {
		now = time.Now()
	}
	records := make([]CooldownStateRecord, 0)
	m.mu.RLock()
	for _, auth := range m.auths {
		records = append(records, m.cooldownStateRecordsForAuthLocked(auth, now)...)
	}
	m.mu.RUnlock()

	sort.Slice(records, func(i, j int) bool {
		if records[i].Provider != records[j].Provider {
			return records[i].Provider < records[j].Provider
		}
		if records[i].AuthID != records[j].AuthID {
			return records[i].AuthID < records[j].AuthID
		}
		return records[i].Model < records[j].Model
	})
	return records
}
