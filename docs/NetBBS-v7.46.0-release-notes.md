# NetBBS v7.46.0

All three bundled games with saved data move on. Voidrunner v3.0.0 is the
overhaul that followed an external review: it is paced by the real day, gains a
late game, and adds the Regatta, one galaxy a month for every pilot. War Dialer
v2.1.0 makes war dialing the game. Lunar Lander v0.8.1 rebuilds its cockpit.
NetBBS backups learn Voidrunner's new save layout.

> [!IMPORTANT]
> **The Voidrunner upgrade is one-way.** Careers saved by earlier versions
> upgrade the first time they are opened, and an older NetBBS cannot read a
> career once v3.0.0 has written it. War Dialer worlds move to schema 13 in the
> same way. **Take a backup before upgrading, and do not roll the node back
> after callers have played.**

**No NetBBS migration:** the node database stays at schema 164.

**Versions:** the Link real-time protocol stays at 4, the door API at 5 and the
bot API at 1.

## Voidrunner v3.0.0 (PR #1613)

The bundled Voidrunner moves from v1.7.1 to v3.0.0, through v1.7.2 (a license
line in the file) and v2.0.0.

- **Paced by the real day (v3.0.0):**
  - **Twelve jumps a real day**, banked up to twenty-four. Everything else stays free.
  - **A lay-up page** under `[Z]` says what tomorrow brings.
  - **The daily dispatch** pays about a jump and a half.
- **The Regatta (v3.0.0):** one galaxy a month, the same for every pilot on
  every board, flown in a second career beside the caller's own (`[R]` on the
  deck, then `[E]`), with a table ranked by net worth.
- **Challenge (v3.0.0):**
  - A hard charter chosen at launch.
  - Elite raiders at danger 5, and hazard pay at dangerous stations.
  - Two flagships (Argosy and Frigate), and a trait for each hull line.
  - A rule for each of the six sectors.
  - A legacy passed on at retirement.
  - A third landmark site, dock voices and faction epilogues.
- **Removed (v3.0.0):** the futures exchange and economy events. Open futures
  orders are refunded in full when a career is first opened.
- **Trading and contracts (v2.0.0):**
  - Standing surpluses and shortages.
  - Contracts pay double, and a rank's premium counts.
  - Station stakes, and a shift on Freeport's docks for a broke pilot.
  - Contract chains, and work a faction posts for its own.
- **Fights (v2.0.0):**
  - The crew at stations.
  - Raiders that come back as rivals.
  - A beaten raider is a prize.
  - An exchange of fire in the window.
- **Presentation (v2.0.0):**
  - The deck and a fight fit at 80x24.
  - Every system is drawn as a world.
  - Wide, tall terminals stage the picture across the lower screen.

`netbbs.json` is unchanged since v1.5.0.

## War Dialer v2.1.0 (PR #1613)

The bundled War Dialer moves from v1.5.1 to v2.1.0.

- **War dialing is the game (v2.0.0):** carriers to find and crack, rigs to
  buy, a daily wire, and a rap sheet with badges.
- **Press your luck (v2.1.0):**
  - Digging deeper into a landed hack, for carried Rank that banks at hang-up.
  - A Trade that cools Heat.
  - Carrier operations, and strike-backs.
- **A season with a shape (v2.1.0):**
  - Sixteen daily conditions.
  - Five acts on fixed days.
  - Three times the carrier systems.
- **A first week (v2.1.0):** eight starter keys and six goals for a new caller.
- **For SysOps:** `--admin stats` sums every caller's sheet without naming
  anyone.

## Lunar Lander v0.8.1 (PR #1613)

The bundled Lunar Lander moves from v0.7.3 to v0.8.1.

- **A new cockpit (v0.8.0):**
  - 19 rows of view at 80x24, where there were 14.
  - Six gauges as rows of lamps, with the touchdown limits marked.
  - A close view below 30 m that shows where the feet really are.
- **A steadier approach (v0.8.1):** from 100 m down the window holds still on
  the pad. That sends less per frame than v0.7.3 did (1,746 bytes at 80x24
  truecolor, was 2,244).
- **Colours:**
  - 256 and 16 colours are drawn with shade blocks and read close to truecolor.
  - A drop-file caller's sixteen colours use the classic bold-for-bright codes.
- **Sessions end on time (v0.8.1):** the door counts its session limit from the
  launch and leaves a second early.
- **Unchanged:** records stay at schema 3.

## Retro Trivia v1.4.1 (PR #1609)

A copyright and license line in the file. Nothing plays differently.

## Backups

- **Voidrunner's Regatta careers are backed up.** Each month's Regatta careers
  and score records live in `regatta/<YYYY-MM>/` under the Voidrunner save
  directory.
  - **Before:** a backup accepted only the files it knew at the top of that
    directory, so the first caller to enter a Regatta would have made every
    node backup fail with "Unsupported Voidrunner data entry: regatta".
  - **Now:** the backup takes the month directories with the same rules as
    the top level, and still refuses anything else.
  - **Restore:** already copied whole entries, so it needed no change.

## For SysOps

- **New Voidrunner settings.** **MANUAL — inside NetBBS:** add these to the
  Voidrunner door's profile environment JSON:
  - `"DOOR_JUMPS":"N"` changes the daily allowance (default 12; `0` for no
    limit).
  - `"DOOR_REGATTA":"0"` switches the Regatta off.
  - Leave `DOOR_JUMPS_DAY` unset and never give `DOOR_REGATTA` a month. Those
    pins exist for the game's own tests.

  The door guide describes both settings.
- **Game events** reach NetBBS from a caller's own Voidrunner career only, never
  from a Regatta career.

## Upgrade and rollback

- **Upgrade:**
  1. Take a backup (`python -m netbbs.backup create`, see the SysOp handbook).
  2. Install the wheel.
  3. Restart.

  Nothing in the node database migrates. Voidrunner careers and War Dialer
  worlds upgrade the first time they are opened.
- **Rollback to v7.45.0 or earlier:** only before callers have played on
  v7.46.0. After that, an older version can't read the upgraded Voidrunner
  careers or War Dialer worlds. To go back anyway, restore the backup taken
  before the upgrade, and accept that play since the upgrade is lost.

## Known issue

- **Voidrunner's jump allowance at a month change** (Thiesi/Voidrunner#125).
  A caller who spent their jumps in a Regatta career can get up to a day's
  jumps back once: when the month turns, or when the SysOp switches the
  Regatta off. Only the allowance is affected; careers and backups are not.
  A later NetBBS release will bundle the fix.

## Verification boundaries

- **Full check on the release tree:** 13,661 passed, 139 skipped and one
  failed, plus the timing-sensitive test, on Windows. The POSIX-only tests are
  among the skipped. The failure,
  `test_doors_runtime.py::test_final_output_waits_for_slow_caller[18000-timeout]`,
  is a timing flake (#1614): neither the test nor the door runtime changed
  since v7.45.0, and it passed on rerun.

- **Saves:** a career written by Voidrunner v1.7.1, the version v7.45.0 bundles,
  resumes in v3.0.0. Regatta careers written by the door's own storage survive
  a backup and a restore.
- **Play:** each game is checked by its own test suite and by NetBBS's door
  tests. None of the new versions has had a human play session on a NetBBS node
  yet. Voidrunner's balance comes from its career simulator, and War Dialer's
  from its balance probes.
