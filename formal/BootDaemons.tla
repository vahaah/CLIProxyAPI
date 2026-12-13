----------------------------- MODULE BootDaemons -----------------------------
VARIABLES proxy_files, proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled

vars == <<proxy_files, proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

Init == /\ proxy_files = {"gui"}
        /\ proxy_loaded = {"gui"}
        /\ collector_domain = "gui"
        /\ ts_daemon = FALSE
        /\ ts_agent_file = TRUE
        /\ disk_unlocked = TRUE
        /\ logged_in = TRUE
        /\ gui_disabled = FALSE

InstallTailscaleDaemon == /\ ts_daemon = FALSE
                          /\ ts_daemon' = TRUE
                          /\ UNCHANGED <<proxy_files, proxy_loaded, collector_domain, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

MigrateCollector == /\ collector_domain = "gui"
                    /\ collector_domain' = "system"
                    /\ UNCHANGED <<proxy_files, proxy_loaded, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

PrepareSystemDaemon == /\ "gui" \in proxy_files
                       /\ "staged" \notin proxy_files
                       /\ proxy_files' = proxy_files \cup {"staged"}
                       /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffDisableGui == /\ "staged" \in proxy_files
                     /\ "gui" \in proxy_files
                     /\ gui_disabled = FALSE
                     /\ disk_unlocked = TRUE
                     /\ gui_disabled' = TRUE
                     /\ UNCHANGED <<proxy_files, proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffBootoutFail == /\ "staged" \in proxy_files
                      /\ "gui" \in proxy_loaded
                      /\ gui_disabled = TRUE
                      /\ proxy_loaded' = proxy_loaded
                      /\ gui_disabled' = FALSE
                      /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffStopGui == /\ "staged" \in proxy_files
                  /\ "gui" \in proxy_files
                  /\ gui_disabled = TRUE
                  /\ "gui" \in proxy_loaded
                  /\ disk_unlocked = TRUE
                  /\ proxy_loaded' = {}
                  /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffParkGuiFail == /\ "staged" \in proxy_files
                      /\ "gui" \in proxy_files
                      /\ gui_disabled = TRUE
                      /\ proxy_loaded = {}
                      /\ disk_unlocked = TRUE
                      /\ proxy_files' = proxy_files
                      /\ gui_disabled' = FALSE
                      /\ proxy_loaded' = IF logged_in THEN {"gui"} ELSE {}
                      /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffParkGui == /\ "staged" \in proxy_files
                  /\ "gui" \in proxy_files
                  /\ gui_disabled = TRUE /\ proxy_loaded = {}
                  /\ disk_unlocked = TRUE
                  /\ proxy_files' = (proxy_files \ {"gui"}) \cup {"backup"}
                  /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffWriteSystem == /\ "staged" \in proxy_files
                      /\ "backup" \in proxy_files
                      /\ "system" \notin proxy_files
                      /\ disk_unlocked = TRUE
                      /\ proxy_files' = proxy_files \cup {"system"}
                      /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffBootstrapRegisteredFail == /\ "system" \in proxy_files
                                  /\ "backup" \in proxy_files
                                  /\ proxy_loaded = {}
                                  /\ disk_unlocked = TRUE
                                  /\ proxy_files' = proxy_files
                                  /\ proxy_loaded' = {"system"}
                                  /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffRollbackRemoveFail == /\ "system" \in proxy_files
                             /\ "backup" \in proxy_files
                             /\ proxy_loaded = {}
                             /\ disk_unlocked = TRUE
                             /\ proxy_files' = proxy_files
                             /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffRollbackRemoveSystem == /\ "system" \in proxy_files
                               /\ "backup" \in proxy_files
                               /\ proxy_loaded = {}
                               /\ disk_unlocked = TRUE
                               /\ proxy_files' = proxy_files \ {"system"}
                               /\ UNCHANGED <<proxy_loaded, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffRestoreGui == /\ "backup" \in proxy_files
                     /\ "system" \notin proxy_files
                     /\ proxy_loaded = {}
                     /\ disk_unlocked = TRUE
                     /\ proxy_files' = (proxy_files \ {"backup"}) \cup {"gui"}
                     /\ gui_disabled' = FALSE
                     /\ proxy_loaded' = IF logged_in THEN {"gui"} ELSE {}
                     /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in>>

HandoffTsCleanupFail == /\ "system" \in proxy_files
                        /\ "backup" \in proxy_files
                        /\ disk_unlocked = TRUE
                        /\ ts_daemon = TRUE
                        /\ ts_agent_file = TRUE
                        /\ proxy_files' = {"system"}
                        /\ proxy_loaded' = {"system"}
                        /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

HandoffStartSuccess == /\ "system" \in proxy_files
                       /\ "backup" \in proxy_files
                       /\ disk_unlocked = TRUE
                       /\ proxy_files' = {"system"}
                       /\ proxy_loaded' = {"system"}
                       /\ ts_agent_file' = IF ts_daemon THEN FALSE ELSE ts_agent_file
                       /\ UNCHANGED <<collector_domain, ts_daemon, disk_unlocked, logged_in, gui_disabled>>

RetryStartCleanup == /\ proxy_files = {"system"}
                     /\ "system" \in proxy_loaded
                     /\ disk_unlocked = TRUE
                     /\ ts_daemon = TRUE
                     /\ ts_agent_file = TRUE
                     /\ ts_agent_file' = FALSE
                     /\ UNCHANGED <<proxy_files, proxy_loaded, collector_domain, ts_daemon, disk_unlocked, logged_in, gui_disabled>>

PlainUpdateBlocked == /\ ("staged" \in proxy_files \/ "system" \in proxy_files)
                      /\ disk_unlocked = TRUE
                      /\ proxy_files' = proxy_files
                      /\ proxy_loaded' = proxy_loaded
                      /\ UNCHANGED <<collector_domain, ts_daemon, ts_agent_file, disk_unlocked, logged_in, gui_disabled>>

InstallUpdate == /\ proxy_files = {"system"}
                 /\ disk_unlocked = TRUE
                 /\ proxy_files' = {"system"}
                 /\ proxy_loaded' = {"system"}
                 /\ ts_agent_file' = IF ts_daemon THEN FALSE ELSE ts_agent_file
                 /\ UNCHANGED <<collector_domain, ts_daemon, disk_unlocked, logged_in, gui_disabled>>

PowerCut == /\ disk_unlocked = TRUE
            /\ disk_unlocked' = FALSE
            /\ logged_in' = FALSE
            /\ proxy_loaded' = {}
            /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, gui_disabled>>

UnlockDisk == /\ disk_unlocked = FALSE
              /\ disk_unlocked' = TRUE
              /\ proxy_loaded' = IF "system" \in proxy_files THEN {"system"} ELSE {}
              /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, logged_in, gui_disabled>>

UserLogin == /\ disk_unlocked = TRUE
             /\ logged_in = FALSE
             /\ logged_in' = TRUE
             /\ proxy_loaded' = proxy_loaded \cup (IF "gui" \in proxy_files /\ ~gui_disabled THEN {"gui"} ELSE {})
             /\ UNCHANGED <<proxy_files, collector_domain, ts_daemon, ts_agent_file, disk_unlocked, gui_disabled>>

Next == \/ InstallTailscaleDaemon
        \/ MigrateCollector
        \/ PrepareSystemDaemon
        \/ HandoffDisableGui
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
