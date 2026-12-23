# NetBBS independent audit, December 2026

**What can we rely on today, and what would most improve NetBBS as a BBS?**

NetBBS is a capable, pleasant BBS whose everyday journeys work: installing, calling, posting, mail, chat, files, doors, moderation and upgrading. **It should not be relied on yet for recovery to a new machine, for receiving FTN or QWKnet mail without loss, or for keeping private chat out of search.** Those faults have small to medium fixes. The most useful next step is a repair release, not new features.

## Readiness

| Part | Assessment |
|---|---|
| **Standalone BBS** | Good for daily use by a hobby community. Fix six things first: restored files, expired test dates, search privacy, live settings, lost drafts, and what gateways do with bad input if you use them |
| **Doors, bots, MRC, offline mail** | Sound in the tested scope; smaller defects only. Real external services were not contacted |
| **FTN and QWKnet** | Not dependable for incoming mail until F02 and F03 are fixed |
| **NetBBS Link** | A promising experiment. Boards, mail, outages and restarts worked between three private nodes. Its security refusals are partly untested. Not ready to open publicly |
| **NetBSD (primary platform)** | **Not assessed.** Everything ran on Windows 11 |

## The six that matter most

1. **F01** A backup restored elsewhere cannot serve uploaded files, and a drill on the same machine hides it.
2. **F02, F03** Received FTN mail can vanish after it was acknowledged; one bad field stops a QWKnet network without any sign on the console.
3. **F04** Find shows non-members the beginning of messages from members-only channels.
4. **F05** Turning on moderation or raising a level does not affect callers already on the board.
5. **F06** A finished post or letter is lost if the line drops on the review screen.
6. **T1** The prescribed release check fails today because 19 tests contain dates that have passed.

## Contents

| File | Purpose |
|---|---|
| [FINDINGS.md](FINDINGS.md) | 25 product defects, 6 usability problems, 9 test problems, documentation errors, and unconfirmed concerns |
| [RECOMMENDATIONS.md](RECOMMENDATIONS.md) | What to do, in order, with cost and verification |
| [COVERAGE.md](COVERAGE.md) | Every feature area with its disposition, and the load measurements |
| `regression/` | 17 tests, one or more per finding F01–F05 and F07–F13. All fail on the baseline |
| `scenarios/`, `harness/` | Caller, SysOp, upgrade, restore and load scripts that use real sessions |
| `repro/` | Component-level reproductions |
| `evidence/` | Baseline test failures and package versions |

## Running the material

```
python -m pytest audit/2026-12-independent/regression --basetemp .test-tmp/pytest   # create .test-tmp first
python -B audit/2026-12-independent/repro/gateways/r2_seenby.py                      # any repro script
```

Scenarios need `pyte`, `asyncssh`, `aiohttp`, and `pywinpty` for the console driver; the browser one also needs Playwright. Each file's first lines give its arguments. `harness/guard.py` refuses every name lookup outside the machine: **always start test nodes through it**, because first-run setup offers to join the live Link and Enter accepts. Some `repro/persistence` scripts need an older release's source, and `repro/tests/instrument.py` needs a scratch copy of the tree.

## Handover

| | |
|---|---|
| Baseline | `03602a92345dbaadc5dc9b75f55d6ad9a66c6a00` (`origin/main`), 7.46.0 |
| Branch | `audit/2026-12-independent`, local only, in `.worktrees/audit` |
| Product code changed | None. No diagnostic patch is included |
| Environment | Windows 11 build 26320, 20 cores, 64 GB, Python 3.12.10, SQLite 3.49.1 |
| Baseline test run | 13,643 passed, 19 failed (T1), 139 skipped; `timing_sensitive`: 1 passed |
| Final test run | On commit `f431088b`: 13,642 passed, 20 failed, 139 skipped; `timing_sensitive`: 1 passed. The failures are the same 19 plus one flaky test (T9), which passed in the baseline run. The 17 audit tests fail, as intended. Only Markdown and evidence files changed after that commit |

**How the work was checked.** Four parallel reviews covered access control, persistence, gateways, and tests. The main audit re-ran their reproductions for every finding, and repeated the most serious through real sessions. The real-bot half of F18 was run once. Test problems marked "run once" in `FINDINGS.md` were not repeated.

**Limits.** No NetBSD, Linux, POSIX or VM doors, Zmodem client, real FTN, QWKnet or MRC hub, public Link, or long-run operation. Times come from a fast laptop with simulated callers.

**One disclosure.** An early backup script read this machine's own Voidrunner save folder and copied files from it into the audit's temporary folder. The copies were deleted and the originals were not changed.

**Needs the owner's decision**

1. Which findings become issues. Nothing was published.
2. F05 and F24: should tightened settings also remove people already inside, or only stop new writing?
3. U5: should blocks outlive the SysOp who placed them?
4. F25: may stricter configuration checks reject files that load today?
5. Whether the regression tests move into `tests/` with their fixes.
