"""Every tunable of Spawnfather with its default, in one table. Seconds unless said otherwise.

Five of them are settings a person may change (settings.py: own.default_ttl, own.background_ttl, own.browser_ttl,
sweep.interval, reap.grace): their readers call `settings.value(KEY)` when they run, which layers the saved value
over the default here, and take None for "the setting" in their default arguments. The rest are imported by name
(`from .defaults import PS_TIMEOUT`) and bound when the module loads."""
from __future__ import annotations

# Owning
TTL = 7200.0  # `own`, `own-resource` and `adopt` without --ttl (setting own.default_ttl)
BACKGROUND_TTL = 7200.0  # a subagent's background Bash call's shell, which the hook owns (own.background_ttl)
BROWSER_IDLE_TTL = 1800.0  # a foreground agent-browser daemon's idle TTL (own.browser_ttl)
BROWSER_SETTLE = 20.0  # detached browser-watch waits this long for a foreground agent-browser daemon to appear
NO_TTL = 100 * 365 * 86400.0  # a main-session background call's: no TTL, it ends with the session (a far `expires`
#                                older readers take as not expired)
POLL_EVERY = 2.0  # a background shell's watcher looks this often where the kernel does not report exec and exit
WAKE = 120.0  # and wakes this often without an event: new members, and whether its entry still runs
HANDSHAKE = 5.0  # `spawnfather background` waits at most this long for its watcher to have its eye on the shell
TTL_MIN = 60.0  # the shortest default TTL the setting saves (one slip would reap everything at once)
TTL_MAX = 7 * 86400.0  # the longest default TTL the setting saves
DETACH_WAIT = 15.0  # `own --detach` waits this long for the supervisor to start the command
STARTING_STUCK = 60.0  # a sweep fails an entry still starting after this long ("never started")

# The supervisor
KNOWN_EVERY = 15.0  # between refreshes of an entry's known members
POLL = 0.5  # between checks of the child and the entry
SIGNAL_GRACE = 3.0  # a signalled spawnfather gives its command this long before SIGKILL
RETRY_FIRST = 1.0  # before a failed TTL reap is tried again; doubled per failure
RETRY_MAX = 60.0  # the longest wait between two tries
READ_BACKOFF = 1.0  # before retrying after an unreadable process table (prevents 0.0 s spin at expiry)

# Reaping
GRACE = 10.0  # between SIGTERM and SIGKILL (`reap --grace`; setting reap.grace)
GRACE_MIN = 1.0  # the shortest grace the setting saves (0 is SIGKILL right after SIGTERM, on every path)
GRACE_MAX = 600.0  # the longest grace the setting saves
PS_TIMEOUT = 10.0  # a ps or lsof call may take this long
OWNER_DEAD_DELAY = 2.0  # seconds `reap --if-owner-dead` waits before checking whether the session process exited

# The sweep
SWEEP_INTERVAL = 3600  # the launchd agent's interval (`sweep --plist --interval`; setting sweep.interval), seconds
SWEEP_INTERVAL_MIN = 60  # the shortest interval it accepts
SWEEP_INTERVAL_MAX = 86400  # the longest interval the setting saves
KEEP_FINISHED = 7 * 86400.0  # finished entries and their logs are pruned after this long
REAPING_STUCK = 300.0  # an entry in `reaping` this long, whose reaper is gone, runs again
CPU_TOP = 10  # the CPU report lists this many unattributed process trees
CPU_OWNERS = 20  # and this many owners, busiest first
BROWSER_LEFTOVER_AGE = 86400.0  # an agent-browser session's files unchanged this long, its daemon gone: removed
BROWSER_DAEMON_IDLE = 3600.0  # an agent-browser daemon no one owns, idle this long, is reported
BROWSER_IDLE_CPU = 1.0  # under this %cpu (its whole tree) a daemon is idle
WORKTREE_IDLE = 86400.0  # an unowned worktree unchanged this long (and clean, merged, empty) is removed
INTEGRATION_IDLE = 7 * 86400.0  # and an unowned integrate/* worktree only after this long (its branch stays)
THREAD_DIR_IDLE = 3600.0  # an empty T3 Code thread folder (`t3-<id>/`) unchanged this long is removed
SESSION_END_KEEP = 7 * 86400.0  # the SessionEnd records (leftovers.py) are pruned after this long
GONE_LOG_LINES = 10  # tail lines recorded when the sweep finds an owned entry already gone
GONE_LOG_BYTES = 4096  # max trailing bytes read from an entry's log file on gone
GONE_LOG_LINE_MAX = 200  # max characters per recorded log tail line

# Claims (owner.py)
CLAIM_WINDOW = 1800.0  # a claim may wait this long for its command (a permission prompt can take a while)
CLAIM_AMBIGUOUS = 60.0  # two agents' matching claims this close together: ambiguous
CLAIM_KEEP = 86400.0  # claims older than this are pruned

# Resources
RESOURCE_TIMEOUT = 20.0  # a resource liveness or listing call may take this long
STOP_TIMEOUT = 120.0  # a stop command may take this long (a simulator shutdown is slow)
SETTLE = 15.0  # `own --kind` waits this long for the resource its command made to show up
CREATE_TIMEOUT = 600.0  # `own --kind` lets its command run this long
