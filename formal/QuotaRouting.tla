----------------------------- MODULE QuotaRouting -----------------------------
EXTENDS Integers

Accounts == {"late", "soon", "middle", "other"}
AccountProvider == [a \in Accounts |-> IF a = "other" THEN "gemini" ELSE "claude"]
Reset == [a \in Accounts |-> CASE a = "late" -> 4
                               [] a = "soon" -> 1
                               [] a = "middle" -> 2
                               [] OTHER -> 0]
ResetProviders == {"claude", "codex"}
RequestProvider == "mixed"
TrulyKnown == {a \in Accounts : AccountProvider[a] \in ResetProviders}
EarliestReset == {a \in TrulyKnown : \A b \in TrulyKnown : Reset[a] <= Reset[b]}

VARIABLES sampled, picked, cold
vars == <<sampled, picked, cold>>

Init == /\ sampled = {}
        /\ picked = "none"
        /\ cold = FALSE

Pick == LET providerOf == AccountProvider
            known == {a \in Accounts : providerOf[a] \in ResetProviders}
            unknown == {a \in Accounts \ known : a \notin sampled}
            earliest == {a \in known : \A b \in known : Reset[a] <= Reset[b]}
            candidates == IF unknown # {} THEN unknown
                          ELSE IF earliest # {} THEN earliest
                          ELSE Accounts
        IN \E a \in candidates : /\ picked' = a
                                 /\ cold' = (a \in unknown)
                                 /\ sampled' = sampled \cup {a}

Next == Pick
Spec == Init /\ [][Next]_vars

RoutingFollowsResets == \/ picked = "none"
                        \/ picked \in EarliestReset
                        \/ (cold /\ picked \notin TrulyKnown)
                        \/ TrulyKnown = {}
=============================================================================
