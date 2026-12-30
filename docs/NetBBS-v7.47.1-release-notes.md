# NetBBS v7.47.1

SyncTERM can log in over SSH again with the newest AsyncSSH, and three fixes for
door games that run directly on a NetBSD or Linux host. Nothing else in NetBBS
changes.

**No migration:** the node database stays at schema 167, as in v7.47.0. The
configuration file doesn't change either.

**Versions:** the Link real-time protocol stays at 4, the door API at 5 and the
bot API at 1.

## What SysOps need to do

Most nodes: nothing. The bundled games, DOS doors, VM doors and remote doors are
started and stopped as before.

**MANUAL**, only if you run your own native doors with the **PTY** endpoint:

- **A door that saves on `SIGTERM` alone** has to handle `SIGHUP` too, because it
  now gets that first. `SIGHUP` ends a program that doesn't handle it.
- **A wrapper script around such a door** must survive `SIGHUP` until the game has
  exited. What is left of the door is killed once the wrapper is gone.
- **A wrapper that turns `SIGTERM` into `SIGHUP`** is probably no longer needed.
  Test the game without it before you remove it.

## Fixes

- **SyncTERM over SSH works with AsyncSSH 2.26** (#1695). AsyncSSH 2.26.0 came out
  on 2026-12-30, and every NetBBS installed since then uses it. With v7.47.0,
  SyncTERM 1.9 would fail there with "Error -30 activating session".
- **Terminal games are told that the caller hung up** (#1692). A door on a PTY
  used to get `SIGTERM` when its session ended early. Games built with OpenDoors
  save and sign off on `SIGHUP` instead, so they ended without doing either. The
  PIT! stayed marked as online after a dropped line and locked out every later
  caller. Such a door now gets `SIGHUP` and its **Stop grace** first. If it is
  still running then, `SIGTERM` follows, with the grace once more. A door that
  ignores `SIGHUP` can therefore take twice as long to end.
- **Telnet commands stay off the caller's screen** (#1688). Native doors with the
  **socketpair** endpoint are told in `DOOR32.SYS` that they are on a Telnet
  connection, but NetBBS passed their Telnet commands on to the caller as stray
  characters. NetBBS now answers these commands itself. Doors that send plain
  text work as before.
- **Doors can start programs of their own on Linux** (#1687). The process limit
  counts everything the user running NetBBS has open, on Linux every thread. At
  16, a door on a busy node could start nothing itself. The limit is now 256, for
  companion services as well. A lower hard limit on the host still applies.

**For developers:** several door and MRC tests no longer fail on slow or Linux
machines (#1684, #1686, #1690). Thanks to Nitjsefnie for the first two.

## Upgrade and rollback

- **Upgrade from v7.47.0:** install the wheel and restart. Nothing migrates.
- **Upgrade from v7.46.0 or earlier:** follow the
  [v7.47.0 notes](NetBBS-v7.47.0-release-notes.md#upgrade-and-rollback). They
  include a check of your configuration file before the restart.
- **Rollback to v7.47.0:** reinstall its wheel and restart. No backup is needed.
- **Rollback to v7.46.0 or earlier:** needs a backup from before v7.47.0, as
  described there.

## Verification boundaries

- **Full check on the release tree:** 14,384 passed and 156 skipped on Windows,
  and the same with the clock a year ahead. The timing-sensitive test and the
  Link smoke test passed too. The tests for POSIX features are among the skipped.
- **Full suite on Linux** (Ubuntu 24.04 on WSL 2): 14,492 passed, 46 skipped and 2
  failed, plus the timing-sensitive test. The two failures come from that
  machine's network setup, where a closed port doesn't refuse connections, and
  they fail there with v7.47.0 too.
- **AsyncSSH:** both suites ran with 2.26.0. The tests for the SyncTERM problem
  also pass with 2.24.0 and 2.25.0.
- **The door fixes** were tested on Linux with real processes and terminals, using
  stand-in doors.
- **Not tested:** this release on NetBSD, a real SyncTERM, and the new hang-up with
  The PIT! or another OpenDoors game.
