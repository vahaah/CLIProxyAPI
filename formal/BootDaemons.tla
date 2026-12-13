----------------------------- MODULE BootDaemons -----------------------------
VARIABLES phase, proxy_domain, collector_domain, tailscale_mode, disk_unlocked, logged_in

vars == <<phase, proxy_domain, collector_domain, tailscale_mode, disk_unlocked, logged_in>>

Init == /\ phase = "user_agents"
        /\ proxy_domain = "gui"
        /\ collector_domain = "gui"
        /\ tailscale_mode = "app_agent"
        /\ disk_unlocked = TRUE
        /\ logged_in = TRUE

MigrateToSystemDaemons == /\ phase = "user_agents"
                          /\ phase' = "boot_daemons"
                          /\ proxy_domain' = "system"
                          /\ collector_domain' = "system"
                          /\ tailscale_mode' = "tailscaled"
                          /\ UNCHANGED <<disk_unlocked, logged_in>>

InstallUpdate == /\ phase = "boot_daemons"
                 /\ proxy_domain' = "system"
                 /\ tailscale_mode' = "tailscaled"
                 /\ UNCHANGED <<phase, collector_domain, disk_unlocked, logged_in>>

PowerCut == /\ phase = "boot_daemons"
            /\ disk_unlocked = TRUE
            /\ disk_unlocked' = FALSE
            /\ logged_in' = FALSE
            /\ UNCHANGED <<phase, proxy_domain, collector_domain, tailscale_mode>>

UnlockDisk == /\ phase = "boot_daemons"
              /\ disk_unlocked = FALSE
              /\ disk_unlocked' = TRUE
              /\ UNCHANGED <<phase, proxy_domain, collector_domain, tailscale_mode, logged_in>>

UserLogin == /\ disk_unlocked = TRUE
             /\ logged_in = FALSE
             /\ logged_in' = TRUE
             /\ UNCHANGED <<phase, proxy_domain, collector_domain, tailscale_mode, disk_unlocked>>

Next == MigrateToSystemDaemons \/ InstallUpdate \/ PowerCut \/ UnlockDisk \/ UserLogin
Spec == Init /\ [][Next]_vars

SingleDomainActive == proxy_domain \in {"gui", "system"} /\ collector_domain \in {"gui", "system"}
TailscaleVariantExclusive == tailscale_mode \in {"app_agent", "tailscaled"}
BootReadyBeforeLogin == (phase = "boot_daemons" /\ disk_unlocked) =>
                        (proxy_domain = "system" /\ collector_domain = "system" /\ tailscale_mode = "tailscaled")
=============================================================================
