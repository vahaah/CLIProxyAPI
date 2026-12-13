----------------------------- MODULE BootDaemons -----------------------------
VARIABLES proxy_files, proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in

vars == <<proxy_files, proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

Init == /\ proxy_files = {"gui"}
        /\ proxy_loaded = {"gui"}
        /\ collector_domain = "gui"
        /\ ts_daemon = FALSE
        /\ ts_agent_file = TRUE
        /\ disk_unlocked = TRUE
        /\ logged_in = TRUE

InstallTailscaleDaemon == /\ ts_daemon = FALSE
                          /\ ts_daemon' = TRUE
                          /\ UNCHANGED <<proxy_files, proxy_loaded, collector_domain, ts_agent_file, disk_unlocked, logged_in>>

MigrateCollector == /\ collector_domain = "gui"
                    /\ collector_domain' = "system"
                    /\ UNCHANGED <<proxy_files, proxy_loaded, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

PrepareSystemDaemon == /\ "gui" \in proxy_files
                       /\ "staged" \notin proxy_files
                       /\ proxy_files' = proxy_files \cup {"staged"}
                       /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffBootoutFail == /\ "staged" \in proxy_files
                      /\ "gui" \in proxy_loaded
                      /\ proxy_loaded' = proxy_loaded
                      /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffStopGui == /\ "staged" \in proxy_files
                  /\ "gui" \in proxy_files
                  /\ "gui" \in proxy_loaded
                  /\ disk_unlocked = TRUE
                  /\ proxy_loaded' = {}
                  /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffParkGuiFail == /\ "staged" \in proxy_files
                      /\ "gui" \in proxy_files
                      /\ proxy_loaded = {}
                      /\ disk_unlocked = TRUE
                      /\ proxy_files' = proxy_files
                      /\ proxy_loaded' = IF logged_in THEN {"gui"} ELSE {}
                      /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffParkGui == /\ "staged" \in proxy_files
                  /\ "gui" \in proxy_files
                  /\ proxy_loaded = {}
                  /\ disk_unlocked = TRUE
                  /\ proxy_files' = (proxy_files \ {"gui"}) \cup {"backup"}
                  /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffWriteSystem == /\ "staged" \in proxy_files
                      /\ "backup" \in proxy_files
                      /\ "system" \notin proxy_files
                      /\ disk_unlocked = TRUE
                      /\ proxy_files' = proxy_files \cup {"system"}
                      /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffBootstrapRegisteredFail == /\ "system" \in proxy_files
                                  /\ "backup" \in proxy_files
                                  /\ proxy_loaded = {}
                                  /\ disk_unlocked = TRUE
                                  /\ proxy_files' = proxy_files
                                  /\ proxy_loaded' = {"system"}
                                  /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffRollbackRemoveFail == /\ "system" \in proxy_files
                             /\ "backup" \in proxy_files
                             /\ proxy_loaded = {}
                             /\ disk_unlocked = TRUE
                             /\ proxy_files' = proxy_files
                             /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffRollbackRemoveSystem == /\ "system" \in proxy_files
                               /\ "backup" \in proxy_files
                               /\ proxy_loaded = {}
                               /\ disk_unlocked = TRUE
                               /\ proxy_files' = proxy_files \ {"system"}
                               /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffRestoreGui == /\ "backup" \in proxy_files
                     /\ "system" \notin proxy_files
                     /\ proxy_loaded = {}
                     /\ disk_unlocked = TRUE
                     /\ proxy_files' = (proxy_files \ {"backup"}) \cup {"gui"}
                     /\ proxy_loaded' = IF logged_in THEN {"gui"} ELSE {}
                     /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffTsCleanupFail == /\ "system" \in proxy_files
                        /\ "backup" \in proxy_files
                        /\ disk_unlocked = TRUE
                        /\ ts_daemon = TRUE
                        /\ ts_agent_file = TRUE
                        /\ proxy_files' = {"system"}
                        /\ proxy_loaded' = {"system"}
                        /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffStartSuccess == /\ "system" \in proxy_files
                       /\ "backup" \in proxy_files
                       /\ disk_unlocked = TRUE
                       /\ proxy_files' = {"system"}
                       /\ proxy_loaded' = {"system"}
                       /\ ts_agent_file' = IF ts_daemon THEN FALSE ELSE ts_agent_file
                       /\ UNCHANGED <<collector_domain, ts_daemon, disk_unlocked, logged_in>>

RetryStartCleanup == /\ proxy_files = {"system"}
                     /\ "system" \in proxy_loaded
                     /\ disk_unlocked = TRUE
                     /\ ts_daemon = TRUE
                     /\ ts_agent_file = TRUE
                     /\ ts_agent_file' = FALSE
                     /\ UNCHANGED <<proxy_files, proxy_loaded, collector_domain, ts_daemon, disk_unlocked, logged_in>>

PlainUpdateBlocked == /\ ("staged" \in proxy_files \/ "system" \in proxy_files)
                      /\ disk_unlocked = TRUE
                      /\ proxy_files' = proxy_files
                      /\ proxy_loaded' = proxy_loaded
                      /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

InstallUpdate == /\ proxy_files = {"system"}
                 /\ disk_unlocked = TRUE
                 /\ proxy_files' = {"system"}
                 /\ proxy_loaded' = {"system"}
                 /\ ts_agent_file' = IF ts_daemon THEN FALSE ELSE ts_agent_file
                 /\ UNCHANGED <<collector_domain, ts_daemon, disk_unlocked, logged_in>>

PowerCut == /\ disk_unlocked = TRUE
            /\ disk_unlocked' = FALSE
            /\ logged_in' = FALSE
            /\ proxy_loaded' = {}
            /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file>>

UnlockDisk == /\ disk_unlocked = FALSE
              /\ disk_unlocked' = TRUE
              /\ proxy_loaded' = IF "system" \in proxy_files THEN {"system"} ELSE {}
              /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, logged_in>>

UserLogin == /\ disk_unlocked = TRUE
             /\ logged_in = FALSE
             /\ logged_in' = TRUE
             /\ proxy_loaded' = proxy_loaded \cup (IF "gui" \in proxy_files THEN {"gui"} ELSE {})
             /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, disk_unlocked>>

Next == \/ InstallTailscaleDaemon
        \/ MigrateCollector
        \/ PrepareSystemDaemon
        \/ HandoffBootoutFail
        \/ HandoffStopGui
        \/ HandoffParkGuiFail
        \/ HandoffParkGui
        \/ HandoffWriteSystem
        \/ HandoffBootstrapRegisteredFail
        \/ HandoffRollbackRemoveFail
        \/ HandoffRollbackRemoveSystem
        \/ HandoffRestoreGui
        \/ HandoffTsCleanupFail
        \/ HandoffStartSuccess
        \/ RetryStartCleanup
        \/ PlainUpdateBlocked
        \/ InstallUpdate
        \/ PowerCut
        \/ UnlockDisk
        \/ UserLogin

Spec == Init /\ [][Next]_vars

SingleDomainActive == /\ ~("gui" \in proxy_files /\ "system" \in proxy_files)
                      /\ ~("gui" \in proxy_loaded /\ "system" \in proxy_loaded)
                      /\ collector_domain \in {"gui", "system"}

LoadedHasPlist == /\ ("system" \in proxy_loaded) => ("system" \in proxy_files)
                  /\ ("gui" \in proxy_loaded) => ("gui" \in proxy_files)

BootReadyBeforeLogin == (proxy_files = {"system"} /\ collector_domain = "system" /\ ts_daemon /\ ~ts_agent_file /\ disk_unlocked) =>
                        (proxy_loaded = {"system"})
=============================================================================
