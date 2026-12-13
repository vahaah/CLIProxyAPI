----------------------------- MODULE BootDaemons -----------------------------
VARIABLES proxy_domain, collector_domain, tailscale_mode, staged, disk_unlocked, logged_in

vars == <<proxy_domain, collector_domain, tailscale_mode, staged, disk_unlocked, logged_in>>

Init == /\ proxy_domain = "gui"
        /\ collector_domain = "gui"
        /\ tailscale_mode = "app_agent"
        /\ staged = FALSE
        /\ disk_unlocked = TRUE
        /\ logged_in = TRUE

SwitchTailscaleDaemon == /\ tailscale_mode = "app_agent"
                         /\ tailscale_mode' = "tailscaled"
                         /\ UNCHANGED <<proxy_domain, collector_domain, staged, disk_unlocked, logged_in>>

MigrateCollector == /\ collector_domain = "gui"
                    /\ collector_domain' = "system"
                    /\ UNCHANGED <<proxy_domain, tailscale_mode, staged, disk_unlocked, logged_in>>

PrepareSystemDaemon == /\ proxy_domain = "gui"
                       /\ staged = FALSE
                       /\ staged' = TRUE
                       /\ proxy_domain' = "gui"
                       /\ UNCHANGED <<collector_domain, tailscale_mode, disk_unlocked, logged_in>>

HandoffBootoutFail == /\ proxy_domain = "gui"
                      /\ staged = TRUE
                      /\ proxy_domain' = "gui"
                      /\ staged' = TRUE
                      /\ UNCHANGED <<collector_domain, tailscale_mode, disk_unlocked, logged_in>>

HandoffBootstrapFail == /\ proxy_domain = "gui"
                        /\ staged = TRUE
                        /\ proxy_domain' = "gui"
                        /\ staged' = TRUE
                        /\ UNCHANGED <<collector_domain, tailscale_mode, disk_unlocked, logged_in>>

CompleteHandoff == /\ proxy_domain = "gui"
                   /\ staged = TRUE
                   /\ proxy_domain' = "system"
                   /\ staged' = FALSE
                   /\ tailscale_mode' = IF tailscale_mode = "tailscaled" THEN "tailscaled" ELSE tailscale_mode
                   /\ UNCHANGED <<collector_domain, disk_unlocked, logged_in>>

InstallUpdate == /\ proxy_domain = "system"
                 /\ proxy_domain' = "system"
                 /\ staged' = FALSE
                 /\ UNCHANGED <<collector_domain, tailscale_mode, disk_unlocked, logged_in>>

PowerCut == /\ disk_unlocked = TRUE
            /\ disk_unlocked' = FALSE
            /\ logged_in' = FALSE
            /\ UNCHANGED <<proxy_domain, collector_domain, tailscale_mode, staged>>

UnlockDisk == /\ disk_unlocked = FALSE
              /\ disk_unlocked' = TRUE
              /\ UNCHANGED <<proxy_domain, collector_domain, tailscale_mode, staged, logged_in>>

UserLogin == /\ disk_unlocked = TRUE
             /\ logged_in = FALSE
             /\ logged_in' = TRUE
             /\ UNCHANGED <<proxy_domain, collector_domain, tailscale_mode, staged, disk_unlocked>>

Next == \/ SwitchTailscaleDaemon
        \/ MigrateCollector
        \/ PrepareSystemDaemon
        \/ HandoffBootoutFail
        \/ HandoffBootstrapFail
        \/ CompleteHandoff
        \/ InstallUpdate
        \/ PowerCut
        \/ UnlockDisk
        \/ UserLogin

Spec == Init /\ [][Next]_vars

SingleDomainActive == proxy_domain \in {"gui", "system"} /\ collector_domain \in {"gui", "system"}
TailscaleVariantExclusive == tailscale_mode \in {"app_agent", "tailscaled"}
BootReadyBeforeLogin == (proxy_domain = "system" /\ collector_domain = "system" /\ tailscale_mode = "tailscaled" /\ disk_unlocked) =>
                        (staged = FALSE)
=============================================================================
