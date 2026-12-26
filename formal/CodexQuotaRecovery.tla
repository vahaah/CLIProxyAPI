------------------------- MODULE CodexQuotaRecovery -------------------------
EXTENDS Integers

Epochs == {1, 2}
CredKinds == {"codex_oauth", "other_or_siwc"}
Cooldowns == {"none", "quota", "force", "non_quota"}
Shadows == {"none", "live"}
UpstreamStates == {"exhausted", "restored"}

VARIABLES credKind, cooldown, shadow, epoch, probing, probedEpoch, upstream,
          resetEpochs, resetCount, healthyProbed, forceOrShadowCleared,
          wrongEpochCleared

vars == <<credKind, cooldown, shadow, epoch, probing, probedEpoch, upstream,
          resetEpochs, resetCount, healthyProbed, forceOrShadowCleared,
          wrongEpochCleared>>

Init == /\ credKind \in CredKinds
        /\ cooldown \in Cooldowns
        /\ shadow \in Shadows
        /\ epoch = 1
        /\ probing = FALSE
        /\ probedEpoch = 0
        /\ upstream = "exhausted"
        /\ resetEpochs = {}
        /\ resetCount = [e \in Epochs |-> 0]
        /\ healthyProbed = FALSE
        /\ forceOrShadowCleared = FALSE
        /\ wrongEpochCleared = FALSE

EnterQuotaCooldown ==
    /\ cooldown = "none"
    /\ cooldown' = "quota"
    /\ UNCHANGED <<credKind, shadow, epoch, probing, probedEpoch, upstream,
                   resetEpochs, resetCount, healthyProbed,
                   forceOrShadowCleared, wrongEpochCleared>>

EnterForceCooldown ==
    /\ cooldown # "force"
    /\ cooldown' = "force"
    /\ UNCHANGED <<credKind, shadow, epoch, probing, probedEpoch, upstream,
                   resetEpochs, resetCount, healthyProbed,
                   forceOrShadowCleared, wrongEpochCleared>>

UpstreamResetEarly ==
    /\ upstream = "exhausted"
    /\ upstream' = "restored"
    /\ UNCHANGED <<credKind, cooldown, shadow, epoch, probing, probedEpoch,
                   resetEpochs, resetCount, healthyProbed,
                   forceOrShadowCleared, wrongEpochCleared>>

StartProbe ==
    /\ ~probing
    /\ credKind = "codex_oauth"
    /\ cooldown = "quota"
    /\ epoch \notin resetEpochs
    /\ probing' = TRUE
    /\ probedEpoch' = epoch
    /\ healthyProbed' = (healthyProbed \/ credKind # "codex_oauth" \/ cooldown # "quota")
    /\ UNCHANGED <<credKind, cooldown, shadow, epoch, upstream, resetEpochs,
                   resetCount, forceOrShadowCleared, wrongEpochCleared>>

FinishProbeExhausted ==
    /\ probing
    /\ upstream = "exhausted"
    /\ probing' = FALSE
    /\ UNCHANGED <<credKind, cooldown, shadow, epoch, probedEpoch, upstream,
                   resetEpochs, resetCount, healthyProbed,
                   forceOrShadowCleared, wrongEpochCleared>>

CommitReset ==
    /\ probing
    /\ upstream = "restored"
    /\ cooldown = "quota"
    /\ epoch = probedEpoch
    /\ epoch \notin resetEpochs
    /\ probing' = FALSE
    /\ cooldown' = "none"
    /\ shadow' = shadow
    /\ resetEpochs' = resetEpochs \cup {epoch}
    /\ resetCount' = [resetCount EXCEPT ![epoch] = @ + 1]
    /\ forceOrShadowCleared' = (forceOrShadowCleared \/ cooldown = "force" \/ shadow' # shadow)
    /\ wrongEpochCleared' = (wrongEpochCleared \/ epoch # probedEpoch)
    /\ UNCHANGED <<credKind, epoch, probedEpoch, upstream, healthyProbed>>

AbortResetOnMismatch ==
    /\ probing
    /\ upstream = "restored"
    /\ (cooldown # "quota" \/ epoch # probedEpoch \/ epoch \in resetEpochs)
    /\ probing' = FALSE
    /\ UNCHANGED <<credKind, cooldown, shadow, epoch, probedEpoch, upstream,
                   resetEpochs, resetCount, healthyProbed,
                   forceOrShadowCleared, wrongEpochCleared>>

BumpEpoch ==
    /\ epoch = 1
    /\ epoch' = 2
    /\ UNCHANGED <<credKind, cooldown, shadow, probing, probedEpoch, upstream,
                   resetEpochs, resetCount, healthyProbed,
                   forceOrShadowCleared, wrongEpochCleared>>

Finish == UNCHANGED vars

Next == \/ EnterQuotaCooldown
        \/ EnterForceCooldown
        \/ UpstreamResetEarly
        \/ StartProbe
        \/ FinishProbeExhausted
        \/ CommitReset
        \/ AbortResetOnMismatch
        \/ BumpEpoch
        \/ Finish

Spec == Init /\ [][Next]_vars

NoProbeWhenIneligible == ~healthyProbed
ForceAndShadowPreserved == ~forceOrShadowCleared
AtMostOneResetPerEpoch == \A e \in Epochs : resetCount[e] <= 1
EpochCASExact == ~wrongEpochCleared
=============================================================================
