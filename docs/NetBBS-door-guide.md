# Door games: SysOp setup and compatibility reference

This is the game-specific companion to the
[SysOp handbook](NetBBS-SysOp-Handbook.md#door-games). For getting around as a
caller, use the [user handbook](NetBBS-User-Handbook.md#play-a-door-game) and each
game's own help. For building a door, use the
[developer handbook](NetBBS-Developer-Handbook.md#developing-a-native-door).

NetBBS supplies integration and four bundled games: Retro Trivia, Voidrunner,
War Dialer and Lunar Lander. Third-party games and their execution environments are installed
by the SysOp. **MANUAL — outside NetBBS** identifies work on the host or in another
program. NetBBS does not download games, obtain licenses, or install emulators.
A single script of your own can be sent from inside NetBBS with **Content ▸ Doors
▸ Upload** and then registered with **From disk**; installations with runtimes,
several files or their own directory layout still go onto the host directly.

## Find the procedure you need

- [Supported profiles and verified limits](#what-is-supported-and-what-has-been-verified)
- [Trust and filesystem layout](#trust-and-filesystem-layout)
- [Register and test](#register-and-test-inside-netbbs)
- [Native doors](#native-doors) and [companion services](#doors-with-a-companion-service)
- [Allow a door to post or chat](#letting-a-door-post-to-boards-and-chat)
- [DOS prerequisites](#dos-prerequisites), [LORD](#lord-407-dos),
  [Global War](#global-war-27-dos), [TradeWars](#tradewars-2002-309-dos)
- [Foreign-platform doors in a VM](#foreign-platform-doors-in-a-vm)
- [Remote services](#remote-services-tunnel-first) and [BBSLink](#bbslink)
- [War Dialer maintenance and recovery](#war-dialer-shared-world-sessions)
- [Voidrunner saves and recovery](#voidrunner-careers-and-concurrent-sessions)
- [Lunar Lander pilot records](#lunar-lander-pilot-records)
- [Running a newer game release](#running-a-newer-game-release) than NetBBS bundles
- [Verification and troubleshooting](#verification-and-troubleshooting)

## Bundled games at a glance

| Game | State and operating concern |
| --- | --- |
| Retro Trivia | Fresh question round each launch; no persistent career to migrate |
| Voidrunner | Per-player career files and scores; one session per pilot; kept beside the node database unless changed |
| War Dialer | Shared SQLite world owned by one node; concurrent play; maintenance required for administrative season/reset operations |
| Lunar Lander | Real-time flight; per-node SQLite pilot records, best landing per mission; needs an 80x24 terminal |

The four games are developed in their own repositories,
[Thiesi/Voidrunner](https://github.com/Thiesi/Voidrunner),
[Thiesi/RetroTrivia](https://github.com/Thiesi/RetroTrivia),
[Thiesi/WarDialer](https://github.com/Thiesi/WarDialer) and
[Thiesi/LunarLander](https://github.com/Thiesi/LunarLander), and each NetBBS
release bundles one tagged release of each. Report game bugs there; the save,
world, backup and resize behaviour below is NetBBS's and is reported here.

Use the Gallery to register them from the installed package. To run a newer game
release before NetBBS bundles it, see
[Running a newer game release](#running-a-newer-game-release); never edit the
installed copy. Do not replace a career or world merely to bypass a compatibility
error. The detailed game strategy and screen walkthroughs formerly repeated here
are available in the games' help and the developer design reference; this guide
focuses on operating and recovering them.

Each bundled game opens with an animated title of about two and a half seconds,
which any key skips. Once it has finished it stays on the screen, under a
"press any key" prompt, until the caller presses a key. It plays only on a live terminal, never when the caller has
already typed ahead, and Voidrunner and War Dialer leave it out when the caller's
display settings turn motion off. War Dialer plays it only on hosts where it can
poll the terminal without reading from it, so not on Windows. **MANUAL — inside
NetBBS:** to open a game straight on its first screen for every caller, add
`{"DOOR_SPLASH":"0"}` to that door's profile environment JSON.

The games also play short full-screen scenes during play. Voidrunner has them for
jumps, docking, fights, encounters and career milestones, and War Dialer for
raids, jobs, busts, rank tiers and messages waiting at login. Retro Trivia plays
a finale after each round, picked by the score. A scene plays only after the
result it shows has been saved, never waits for a key, and is ended by any key,
which it uses up. Scenes follow the splash's rules: a live terminal, no
typed-ahead keys, and motion on in the caller's display settings. Retro Trivia's
finale is part of the splash, so `DOOR_SPLASH=0` turns it off too. **MANUAL —
inside NetBBS:** to turn Voidrunner's and War Dialer's scenes off for every
caller, add `"DOOR_SCENES":"0"` to that door's profile environment JSON. It is
separate from `DOOR_SPLASH`, so either can stay on.

Voidrunner's Viewport draws the caller's ship, station and last discovery as
full-screen pictures that idle until a key, and that key is the next command.
With `DOOR_SCENES=0` or the `fast` preset they are still pictures, and `mono`,
`plain` and terminals too small for one keep the older text portraits.

Voidrunner keeps 66 achievements per caller account, across retirements and
every career, on the game's Pilot Record screen under <kbd>A</kbd>. They live in the career
saves and the `scores/` records already under the save root, so backups and
restores need nothing new. An existing career unlocks what it has already done
the first time it is opened with this version.

Voidrunner allows each caller twelve jumps a real day, banked for up to two
days. The day turns at midnight on the node's calendar. Once a month it also
opens the Regatta: one galaxy for every pilot on the node, flown in a second
career beside the caller's own and ranked by net worth until the month turns.
Both careers draw on the same jump allowance. **MANUAL — inside NetBBS:** to
change the allowance, add `"DOOR_JUMPS":"N"` to the Voidrunner door's profile
environment JSON, where `0` means no limit. To switch the Regatta off, add
`"DOOR_REGATTA":"0"`. Leave `DOOR_JUMPS_DAY` unset, and never give
`DOOR_REGATTA` a month: those pins exist for the game's own tests. Each month's
Regatta careers and score records are kept in `regatta/<YYYY-MM>/` under the
save directory, and NetBBS backups and restores take them along with the
callers' own careers. Game events reach NetBBS from a caller's own career only,
never from a Regatta career.

**Upgrading to this version is one-way for Voidrunner.** Careers saved by older
versions upgrade the first time they are opened. Once a caller has played on
this version, an older NetBBS cannot read that career. Take a backup before
upgrading, and do not roll the node back after callers have played. Open
futures orders are refunded in full when a career is first opened, because the
futures exchange is gone.

## War Dialer shared-world sessions

The bundled War Dialer uses a world beside the node database: for `/srv/bbs/netbbs.db`,
the default is `/srv/bbs/netbbs.db.doors/war-dialer.db`. Different node database
paths have separate defaults, including two database files in the same directory.
Node/door display names do not affect the location. Renaming or relocating the node
database requires moving its companion world directory or retaining an explicit
override. The world contains node-local user IDs: never point independent nodes
at one world, even when their callers happen to have the same numeric IDs.

`WAR_DIALER_DB_PATH` is supported by the normal bundled-door runtime. A door profile's
environment entry takes precedence over the NetBBS process environment, then the
node default applies. Relative overrides resolve against the server's working
directory before launch, not the temporary door or installation directory; prefer
absolute paths in service configuration. Only this named setting is forwarded for
War Dialer, not the parent environment. Wrappers/custom copies must specify the
profile override explicitly. Standalone launches retain `~/.netbbs/wardialer.db`
unless overridden. The node backup includes existing configured worlds as a
dedicated checksummed component.

**MANUAL — inside NetBBS:** open the door's Compatibility setup and use **Check
setup** to see the effective War Dialer world path, including an unsaved profile
override. This check does not create or migrate a world. **MANUAL — outside
NetBBS:** configure a process override in the service environment. Alternatively,
**MANUAL — inside NetBBS:** save the specific door profile's environment JSON, for example
`{"WAR_DIALER_DB_PATH":"/srv/bbs/worlds/wardialer.db"}`.

**MANUAL — outside NetBBS, existing-world migration:**

1. End all War Dialer sessions before activating the new game/runtime. Identify
   which node's user IDs own the existing `~/.netbbs/wardialer.db` data.
2. Preserve a SQLite-consistent backup of that world using SQLite's backup API or
   its `.backup` command. Copying only a live `.db` can omit committed WAL data.
3. Either set an explicit override to retain that world in place, or place a
   verified backup copy at the effective node-specific destination. Check SQLite
   integrity and representative player IDs/handles before activation. Keep the
   original until the migrated world has been verified in play.
4. Use Check setup, then allow new sessions. Ensure only the owning node uses that
   destination; moving game data does not translate user IDs between nodes.

If the node default is absent but the old home-directory world exists, startup
refuses to silently create a replacement. Choose an explicit override or complete
the migration. An explicit path for a new independent node deliberately selects
its own world; it does not adopt the old world's users or records.

War Dialer records schema version 11 in SQLite `user_version`. It validates that
marker at startup, and the first permitted launch upgrades the world to schema 11
transactionally. A failed upgrade rolls back its schema/data changes and version
marker. Newer versions, incomplete or unrelated schemas, and corrupt files are
refused with a caller-facing error; startup does not replace them with an empty
world. Existing zero-byte files are also refused. First creation atomically
publishes a complete database and requires a filesystem supporting hard links; an
unsupported filesystem fails clearly.

Old binaries refuse schema 11: never mix game versions against one world. Stop
active sessions and take a verified backup including the world component before
activating a version that upgrades.

**MANUAL — outside NetBBS, failed upgrade or unreadable world:** stop game sessions
and preserve the original world and any WAL/SHM sidecars. Diagnose a copy. Use a
game version compatible with the recorded schema or restore a verified,
SQLite-consistent backup belonging to this node. Do not clear `user_version`,
delete the world, or copy only a live database file as a recovery shortcut.

### SysOp status, maintenance and competition controls

In the SysOp console, open the War Dialer door under **Content ▸ Doors** and
choose <kbd>W</kbd> **World**. The screen shows the world this door plays (the same path
the launcher and the backup use), its schema, node namespace, maintenance state,
stored season, row counts and ten recent operations, and switches maintenance
on and off. Only a door that launches War Dialer offers **World**; with several
War Dialer doors, each shows its own world. A world nobody has played yet does
not exist, and the screen says so rather than creating it.

The same status and switch are on the local CLI, with the owning node database
and its configured world path, in the same service environment:
`python -m netbbs.doors.war_dialer_admin --db /srv/bbs/netbbs.db --world /srv/bbs/netbbs.db.doors/war-dialer.db status`.
Status is read-only: it does not settle clocks, create a missing world or acquire
a session guard. Errors are bounded diagnostics.

Maintenance on (`maintenance on` on the CLI) closes the world to new callers.
Active sessions must be closed first; an idle session also blocks the change,
and the console shows that refusal instead of switching. The flag persists across
restart. Switch it off (`maintenance off`) to reopen the world after checking it.
The world's audit names the SysOp account for a console change and the local OS
account for a CLI one; the console change is also in the node's **Audit log**. A caller arriving during maintenance, or in the moment a live backup
holds the world, is told it is closed and to try again later, including while a
season change runs. The game then ends
normally: door-session history records an ordinary exit, not a crash, so the
crashes listed there are real ones.
No operator command starts, stops or redeploys the BBS service for you.

**Season advance or reset in the console.** On the **World** screen of a live
node, <kbd>N</kbd> **Next season** starts the next numbered season and <kbd>C</kbd> **Competition reset**
also clears receipts. Both need maintenance on first, then ask for a reason
(1-240 characters, recorded in the world's audit) and the exact world filename.
A complete node backup is taken in the backup destination (**Operations ▸ Full backups**,
`netbbs_backups/` beside the database unless changed) and verified before anything
changes; the result line names it. The node keeps
running: maintenance keeps callers out, and a caller still inside the world
stops the change with nothing altered. Maintenance stays on afterwards, so check
the world and then switch it off. The standalone `python -m netbbs.admin`
console cannot take that backup and points to the CLI instead.

**MANUAL — outside NetBBS, season advance or reset with the node stopped:**

1. Close game sessions, enable maintenance and stop the node service. Use `status`
   to review the selected path and competition before proceeding.
2. Run `season` or `reset` with `--identity-dir`, a fresh `--backup-to` directory,
   a `--reason` of 1-240 characters, and `--confirm` containing the exact world
   filename (for example `war-dialer.db`). The command refuses missing/wrong
   confirmation, a running node, active game sessions, or failed backup validation.
3. `season` starts the next numbered season using the normal competitive reset and
   keeps receipts. `reset` additionally clears receipts. Both preserve player IDs,
   handles, account age, world ownership and SysOp audit history. Neither grants
   a fresh 48-hour newcomer grace period.
4. A complete checksummed node backup is created and verified before changing the
   competition. Competitive changes, receipt deletion and the audit entry commit
   together. The world keeps the latest 100 SysOp operations, with timestamp,
   local OS operator label, reason, before/after season, backup path and manifest
   checksum for destructive controls. A failed mutation rolls back; the pre-action
   backup remains available. These records are operational history, not a security
   boundary against the service's own OS user.
5. Review status and the backup, then explicitly use `maintenance off` and start
   the service. Successful changes and failed backups both leave maintenance on.

A supplied unreadable or malformed host metadata file is an integration error,
not a standalone demo: the caller gets a clear failure, the SysOp receives a
bounded stderr diagnostic in door-session history, and no Guest world is created.
Host metadata must include the owning node's namespace; deploy the game and its
runtime together. Standalone Guest play is available only when `NETBBS_DOOR_INFO` is absent and the
world has not been bound to a node.

### Backup, ownership and restore

The first host launch binds a world to an opaque namespace stored in that node's
database. Display-name changes do not change ownership. Another node, or a
standalone launch without that node's metadata, cannot load the bound world.
**MANUAL — outside NetBBS:** before the first host launch of a legacy world,
verify its player IDs belong to that node as described above. Backups refuse
unbound legacy worlds until this adoption is complete. This guard prevents an
accidental wrong-node configuration; it is not isolation from the same OS user.

The normal Backup screen and `python -m netbbs.backup create` include existing
node-default worlds and all registered profile overrides, deduplicated by resolved
path. The CLI must run with the service's process override, if one is configured.
Unregistered custom wrappers need an explicit supported profile override to be
discovered. Missing never-played worlds add no component. Each captured world uses
SQLite's backup API, followed by integrity and ownership validation and SHA-256
coverage. Committed WAL data is included; transient sidecars are not archived.
The component supports at most 64 worlds, each at most 512 MiB.

**MANUAL — inside NetBBS:** close War Dialer sessions before taking a node backup.
An idle session still counts. Backup fails clearly if a world is active. The BBS
itself may remain running. Recurring backups and their retention can be set on
the Backup screen (**Schedule & destination**); a scheduled run that finds a
world active is skipped and recorded, and the next scheduled time is its retry.
If you drive backups from cron instead, use the same service environment and
account.

**MANUAL — outside NetBBS, verified restore:**

1. Stop the source and destination node services and all game sessions, including
   old game versions. Preserve a current node backup before replacing anything.
2. Use the world keys printed by `create` (also listed under `war_dialer.worlds`
   in `manifest.json`). Supply an explicit destination for every key, for example:
   `python -m netbbs.backup restore --from /backup/node --db /srv/bbs/netbbs.db --identity-dir /srv/bbs/netbbs_identity --war-dialer-to 1=/srv/bbs/netbbs.db.doors/war-dialer.db`.
   Repeat `--war-dialer-to KEY=PATH` for additional worlds. Destination files must
   not collide with another world's WAL/SHM/journal or session-guard paths. Add `--voidrunner-to`
   when that component is present. Restore brings back the paired node database
   and its user-ID namespace; it does not transplant a world into another node.
   An old archive without world coverage refuses to replace a node that has
   existing worlds. Preserve a current node/world backup, then move uncovered
   worlds and their sidecars aside before that legacy restore. Do not reattach
   them until the restored user-ID namespace has been verified; changing the
   owner token alone cannot make an old node snapshot compatible with newer players.
3. Restore validates checksums, schema, SQLite integrity and ownership before
   switching. It stages each world on its destination filesystem, excludes game
   sessions, removes old WAL/SHM/journal files as part of the rollback plan, and
   retains the previous generation. If an existing destination is itself corrupt
   or cannot be verified, preserve it and its sidecars under a recovery location
   first, then restore to a fresh explicit destination. A failed switch rolls back; an unresolved
   failure retains `.netbbs-restore-state.json` with explicit recovery paths.
4. Configure each restored door/profile or service override to the chosen world
   path before starting it. Restored profiles retain their archived configuration;
   restore does not guess a replacement service environment. Use Check setup,
   then verify a representative player's resources, holdings and history.
5. Keep the source service stopped: an old and restored copy are the same node.
   Keep the previous generation until satisfied. External world rollback locations
   are recorded in `war-dialer-rollback.json` inside the returned rollback directory.

The service account needs read/write/create access to each world and its parent
for SQLite journals, the stable `<world>.sessions` guard and local restore staging.
Never delete or replace the session guard while processes might hold it. SQLite
releases its locks when a process exits or is killed. Old binaries do not know
about this guard and must be stopped manually. Real NetBSD/filesystem and hands-on
restore activation checks remain separate from automated Windows tests.

## Voidrunner careers and concurrent sessions

Voidrunner stores careers outside its disposable session directory, in the
node's own `<database>.doors/voidrunner/` -- beside War Dialer's world, so
`netbbs.db` keeps them in `netbbs.db.doors/voidrunner/`. Pilot identity is the
numeric BBS user ID within this directory, and the directory belongs to one node:
two nodes run by one OS account no longer share careers.

**Upgrading from the home-directory default:** before this, careers lived in
`~/.netbbs/voidrunner_saves`, one directory for every node the OS account ran. On
its first start after the upgrade a node that was using that directory -- its
own record says so -- copies it into its own,
taking the careers, the `scores` subdirectory and the legacy `leaderboard.json`,
and logs where it copied from. It copies rather than moves, so a second node run
by the same account still finds the careers it had; each node then plays its own
copy. The copy waits for a quiet moment: if a pilot is playing from the old
directory at startup, the node keeps using the old directory and tries again at
its next start. A node set up after the upgrade starts with an empty directory
rather than adopting another node's careers. So does a node upgraded straight
from v7.4.0 or earlier, which never recorded the directory it used: before its
first start, either set `VOIDRUNNER_SAVE_DIR` to the old directory or, with the
node stopped, copy its contents into `<database>.doors/voidrunner/`. Once every node has started on the
new version, and no standalone Voidrunner run by the account uses it, the old
directory is no longer read and can be removed. If two nodes shared it, both copies hold
both nodes' careers under overlapping user IDs, exactly as the shared directory
did; inspect ownership before removing a career from either.

**Choosing another place:** set `VOIDRUNNER_SAVE_DIR` to an absolute directory in
the NetBBS service's environment, then restart it. NetBBS passes it through its
restricted door environment, no copy is made, and standalone Voidrunner honors it
too. A node already running with the override keeps using it. Merely pointing at
an empty directory starts a separate set of careers. Ordinary node backups include
the directory in use, as described below.

One session may own a pilot at a time. A second launch -- the same caller in a
second session, say -- is turned away with one line, `Your pilot is already flying
in another session. Leave that one first.`, and returns to the door list after the
usual single keypress; a launch while a backup, restore or other save maintenance
holds the directory says
`Voidrunner's saves are busy with maintenance. Try again shortly.` instead.
Either way the game exits normally, so session history does not record a crash,
and leaves the career unchanged; different pilots can play together. OS locks
release even if the game is killed. The small `.USER_ID.lock` files remain and
are not evidence of a stuck session; never delete them while games are running.
Use a local filesystem with OS locking and atomic file replacement. A directory
shared between hosts is not a supported multiplayer setup.

Each pilot's Hall of Fame record is retained in `scores/USER_ID.json`, including
pilots outside the displayed top 20. An older `leaderboard.json` is imported into
`scores/` at launch, in full and for every pilot in it, whether or not that pilot
ever launches again; the file itself is kept and never rewritten. The import
needs the same exclusive access a restore does, so a launch that arrives while
another session holds it simply skips the import and the next launch retries it
until every row is in. Scores are optional; a temporary score-write failure does
not lose the career, and a later checkpoint retries publication from its saved
high-water mark.

### Voidrunner recovery

Invalid or unreadable career files remain in place. The game shows a recovery
screen with **[B] Back**, and never silently starts a replacement career. A
career that is merely too old for this build gets a different screen: it is
refused, nothing is changed, and **[N] New career** on the last page offers a
replacement. If `USER_ID.previous.json` is valid, the recovery screen shows its
callsign, day, credits and pending-journey status. **[R] Restore** appears on the
final page and requires a confirmation: progress after that checkpoint will be
rolled back. Before
replacement, the current bytes are retained as `USER_ID.recovery-UNIQUE.json`.
Back, declined confirmation and disconnection leave the files unchanged.

Changed checkpoints retain the preceding valid save; identical writes leave the
previous copy alone. Validation covers file structure, schema/generator versions,
numeric types and ranges, references, ship/cargo capacity and resume state. The
file limit is 4 MiB; excessive or malformed data requires manual inspection.
A career saved before the current save version is refused rather than upgraded:
the game says so, changes nothing, and offers to begin a new career in its place.
Declining leaves the file exactly as it is, so an older build can still open it.
Accepting takes the slot and retains the refused career as a
`USER_ID.recovery-UNIQUE.json` copy, the same place a rollback puts the career it
replaces; when no copy can be written, nothing is replaced. An unsupported
generator version or structural field requires the matching game build or manual
repair; the game does not offer a downgrade to an older copy.

**Manual SysOp recovery:** stop all sessions using this pilot's save directory,
retain a separate copy of the whole directory, and inspect the reported file.
Fix access/storage problems first. For an unsupported version, restore the matching
NetBBS/game installation rather than changing version numbers in the JSON. If
restoring from an independently retained backup, replace the pilot's current JSON
with that verified copy while sessions are stopped, then relaunch to validate it.
Never delete the current career merely to bypass the recovery screen. Archive
older recovery copies manually if the eight-copy limit is reached; the game never
deletes them for you. A failed archive or replacement leaves the current save in
place. Include previous and recovery copies when moving or backing up this folder.
The local previous-checkpoint file does not provide off-machine backup protection.

### Backing up and restoring Voidrunner

The SysOp **Backup** screen shows the effective Voidrunner save directory. Node
backups include its retained careers, scores, previous checkpoints, recovery copies
and old `.corrupt-TIMESTAMP` files under a checksummed `voidrunner` component.
Malformed career bytes are retained for repair. Locks and unfinished temporary
files are excluded; unrelated files, symlinks and exceeded limits produce an error.
Limits are 10,000 files, 4 MiB per file and 512 MiB total. Close all Voidrunner
sessions before creating a backup; the BBS itself can keep running. A maintenance
lock inside the save directory prevents a game from starting during capture or
restore. Play and capture need no write access to its parent. Restore keeps that
directory and its lock files in place while replacing the retained data.
If game capture fails, its incomplete backup destination is removed so the same
path can be retried. If cleanup also fails, the error names the directory to
remove manually before retrying; source careers are retained.

**Manual CLI backup:** use the same environment as the running service, or supply
its exact save directory explicitly:

```text
python -m netbbs.backup create --db netbbs.db --identity-dir netbbs_identity --to backup-2026-09-08 --voidrunner-save-dir /srv/netbbs/voidrunner
```

**Manual restore:** stop the node and every game using the target directory. A
backup containing Voidrunner requires an explicit destination; the source path
recorded in the archive never chooses where restoration writes:

```text
python -m netbbs.backup restore --from backup-2026-09-08 --db netbbs.db --identity-dir netbbs_identity --voidrunner-to netbbs.db.doors/voidrunner
```

**Activation:** restoring into the node's own `<database>.doors/voidrunner/`
needs no setting; the restore says so. Any other destination needs the restored
service's `VOIDRUNNER_SAVE_DIR` set to it before restarting. The target must be a separate game directory;
restore refuses overlap with node/backup paths or unrelated files. Game data can
live on another filesystem: staging and rollback stay beside its target. The
ordinary retained rollback directory contains `voidrunner-rollback.json` naming
any external game rollback generation. If rollback fails, the restore state file
records those paths and staging is retained for manual recovery. Never delete
the journal or retained generations merely to bypass a failed restore.

Backups predating this component restore the node without touching external game
data. Restore a separately retained, matching game backup manually in that case.
Copy completed backups off-machine. A schedule
and how many backups to keep are set under **Operations ▸ Full backups**; the
copy to another machine stays yours to arrange.

## Lunar Lander pilot records

Lunar Lander keeps one SQLite file, `pilots.db`: each pilot's best landing on
each ranked mission and the recorded run behind it, which other pilots can fly
against as a ghost, plus achievements, programs and Grand Tours. Training,
crashes and aborted flights are never recorded. A flight has no save of its
own, so a caller who hangs up mid-flight loses that flight and nothing else.

The game also keeps a `live/` folder beside `pilots.db`, so each pilot sees
who else on the node is flying right now. Each running door keeps one small
file there, refreshed every few seconds and removed when the door exits; a door
that dies leaves its file to go stale. These files are not records, and backups
leave them out. `DOOR_LL_LIVE=0` in the door's profile environment turns this
off.

`DOOR_LL_TODAY=YYYY-MM-DD` pins the game's date, so the dailies, the weekend
specials and the Program season follow it. It is a testing and preview aid,
not a setting for a live node: dailies flown while it is set are filed under
the pinned date, in the bests, the board, the ghosts and the streaks. An
invalid value is ignored.

| | |
| --- | --- |
| **Location** | `<database>.doors/lunar_lander/pilots.db`, beside War Dialer's world |
| **Override** | `DOOR_LL_DATA_DIR` in the door's profile environment |
| **Terminal** | At least 80x24; the flight pauses below that until the caller enlarges it |
| **Guests** | A guest call flies against its own copy, thrown away at hang-up |
| **CPU** | 900 CPU seconds a launch when registered from the Gallery without a profile, instead of the usual 300: real-time flight spends CPU steadily. A profile's own `cpu_seconds` wins |

NetBBS sets the location for a door registered from the Gallery. The door's own
default, `data/` beside the script, would be inside the installed package, which
may be read-only and is replaced by every upgrade.

**Backup:** node backups include the records as a checksummed `lunar-lander`
component, snapshotted with SQLite's backup API. Callers can keep playing while
it runs. A records file that is not Lunar Lander's, is damaged, is a symbolic
link or is over 256 MiB stops the backup with an error naming it; move it aside
to back up the node.

**Restore:** stop the node. The records return to the restored database's own
`<database>.doors/lunar_lander/` with no option to set. Restoring an archive
taken without Lunar Lander moves any live records into the rollback directory,
so they never sit beside a database that did not issue their user IDs.

> [!NOTE]
> Records kept under a profile's own `DOOR_LL_DATA_DIR` are outside the node
> backup. Back them up with SQLite's backup API, as the game's own
> `OPERATIONS.md` describes.

## Running a newer game release

The bundled games release on their own schedule. A NetBBS release bundles
whichever release of each game is current when NetBBS is released, so a game can
have a newer release than the copy your NetBBS installed. You can run that newer
release now, as an ordinary native door, and go back to the bundled copy once a
NetBBS release catches up.

> [!IMPORTANT]
> **Check the game's release notes first.** Do this only when they say the
> game's saved data is unchanged, or that it needs no newer NetBBS. NetBBS's
> backups read the games' data: War Dialer's world schema, Lunar Lander's
> records schema and Voidrunner's save layout. A release that changes any of
> them can make backups refuse the data until a NetBBS release understands
> it. If the notes say a newer NetBBS is needed, wait for it.

### What changes compared to the bundled copy

NetBBS recognises its bundled copy by the installed path. A copy you install
anywhere else is a different door to NetBBS, so:

- **Data stays put only if you say where.** Voidrunner is the exception: every
  launch gets the node's save directory as `VOIDRUNNER_SAVE_DIR`. War Dialer
  and Lunar Lander need their data path in the profile (below).
- **Backups follow those paths.** War Dialer's world and Lunar Lander's records
  are backed up when the profile names the node's own paths. Voidrunner saves
  are backed up wherever the node keeps them.
- **Guests are not separated.** A bundled game gives each guest call its own
  throwaway save. Another copy is played under the shared guest account, so
  every guest shares one career, world entry or set of records. Set the door's
  minimum play level above your guest level while it runs.
- **Resize and CPU come from the profile.** Turn on **Signal door on terminal
  resize** for Voidrunner, War Dialer and Lunar Lander, which all handle
  `SIGUSR1`; leave it off for Retro Trivia. Use the CPU limit the game's
  release asks for (Lunar Lander: 900 seconds).
- **Game events work as before**, once you switch the outbound hook on for the
  new door (see [Letting it report game events](#letting-it-report-game-events)).

### Install and register it

**MANUAL — outside NetBBS:**

```sh
sudo install -d -m 755 -o netbbs -g netbbs /var/games/netbbs/<game>-<version>
cd /var/games/netbbs/<game>-<version>
# Download the release's script and SHA256SUMS, e.g. with `gh release download`
sha256sum -c SHA256SUMS --ignore-missing   # on NetBSD: cksum -a sha256 -c SHA256SUMS
```

**Inside NetBBS:** create a native door under **Content ▸ Doors**. If the
release ships a `netbbs.json`, import it with **[J] Import JSON** on the
Compatibility screen and correct its paths. Otherwise set:

- **Program:** NetBBS's own Python interpreter (the path the Gallery fills in).
- **Arguments:** the full path to the downloaded script.
- **Profile environment:** the data path, as an absolute path under the node
  database's own `.doors` directory, so it is the same data the bundled copy
  uses and node backups include it:

| Game | Profile environment | Path |
| --- | --- | --- |
| Voidrunner | Nothing; don't set `VOIDRUNNER_SAVE_DIR` | NetBBS passes the node's save directory |
| War Dialer | `WAR_DIALER_DB_PATH` | `<database>.doors/war-dialer.db` |
| Lunar Lander | `DOOR_LL_DATA_DIR` | `<database>.doors/lunar_lander` |
| Retro Trivia | Nothing | It keeps no data |

Start the new door at the SysOp's play level, use **Test as SysOp**, then open
it to callers. Remove the bundled entry, or raise its play level to SysOp, so
callers see one copy.
Never run two versions of War Dialer against the same world: older releases
refuse a world a newer one upgraded.

### Going back to the bundled copy

When a NetBBS release bundles that version or a later one, re-register the
game from the Gallery, then delete the hand-made door. The data is already in
the node's own paths, so nothing moves. The bundled copy is never older than
the data it finds there, because NetBBS bundles the newest release.

## What is supported, and what has been verified?

| Profile | Execution environment | Current verification |
| --- | --- | --- |
| Native stdio | Matching host binary/interpreter | Real processes, persistent scores, metadata and cleanup on NetBSD 11 and Debian 13 amd64; Windows development smoke |
| Native PTY | POSIX host build | NetBSD and Debian controlling terminal, `isatty`, TERM, 80x25 and process-group tests |
| Native DOOR32 socket | POSIX socket-aware host build | NetBSD and Debian inherited private descriptor and persistence tests |
| DOS UART/FOSSIL | External DOSBox-X | NetBSD 11 and Debian 13 amd64, upstream `2025.02.01 (SDL2)` with the repository socket/libpng patches; real COM1 input/output, CP437 block characters, BNU 1.70 |
| LORD 4.07 DOS demo | DOSBox-X + BNU 1.70 | NetBSD player creation; NetBSD/Debian persistent town-menu re-entry and normal quit |
| Global War 2.7 DOS demo | DOSBox-X built-in UART | NetBSD game creation; NetBSD/Debian saved waiting-game re-entry and normal quit; a full three-player match is not certified |
| TradeWars 2002 3.09 DOS demo | DOSBox-X + BNU 1.70 | NetBSD player/ship/planet creation; NetBSD/Debian persistent universe re-entry and normal quit |
| Remote RFC 1282 | Operator-run SSH/TLS tunnel, provider access | Real loopback handshake tests; live third-party accounts not certified |
| BBSLink | Provider codes; plaintext HTTP + Telnet | NetBBS's connector verified against the live service from a NetBSD 11 lab node over SSH, Telnet and the web terminal at 80x24 (issue #565): picker to game, identity, CP437 output, exit, provider down, refused codes and a second caller turned away. A session reaching the time limit, 8-bit caller input and several callers with `max_sessions` raised are not certified |
| Foreign-platform VM | External qemu 11.1 + the SysOp's guest image | NetBSD 11 amd64 (itself a VMware guest), `tcg`, recipe Alpine guest: capability probe, and Amiga Empire 0.13.1 (Linux x86_64, static) player creation, persistent re-entry, normal quit and caller hangup. `nvmm`/`kvm` and other guests are not certified; the runtime contract is tested against a fake qemu on every host |

On both NetBSD and Debian, native and DOS serial fixtures pass over real Telnet, SSH and
WebSocket connections, including return to the menu. The DOS fixture also
verifies two simultaneous nodes and scores persisting across two launches;
this does not certify a proprietary game's shared-data locking. Bundled doors
pass over real WebSockets, and the browser shim is executed by
Node.js for streaming decoder/mode tests. These are automated protocol checks,
not screenshots of every game on every terminal client.
Real-emulator crash, timeout, caller disconnect and node-shutdown tests also
verify reaping, released node leases and removal of scratch files without
deleting persistent installation data.
The three real-game saved-state/normal-quit checks pass with the patched
2025.02.01 runtime on both hosts. Initial player/game creation and setup recipes
were first verified on NetBSD with pkgsrc `dosbox-x-0.84.3nb10`
(`2022.09.0 SDL2`); the saved data remains usable with the patched replacement
on NetBSD and with disposable copies transferred to Debian.

**DOSBox-X build warning:** Debian 13's unmodified `2025.02.01+dfsg-3`
package aborts during inherited-socket cleanup. The upstream `0.84.3` source
has the same double-free despite the NetBSD launch/quit checks above passing.
Use a socket-ownership-fixed build, not merely a version which appears to
quit normally. See [the manual source fix](#dosbox-x-inherited-socket-source-fix).
The patched build passes the complete door/web certification suite on both
NetBSD 11 and Debian 13 amd64.
Run the tests below on the actual distribution/emulator before offering
it to callers. Windows is a development target for stdio/browser tests, not
a supported DOS/PTY/socket host. Templates are starting configurations, not
a promise that arbitrary versions or all historical doors work.

All legacy templates default to one session. Do not enable multiple sessions
until you have tested the specific game's licensing and shared-file locking.
Use a single registry entry per installation, on a local filesystem; multiple
NetBBS state directories do not share node leases. Back up persistent game
files while the game is stopped, not its disposable node/drop directory.

## Trust and filesystem layout

Native doors run as the NetBBS service account. They can access everything
that account can access, including NetBBS keys, configuration and database.
The environment and drop files do not disclose these secrets, but that is
not a security sandbox. Only install code you trust. Never accept executable
doors uploaded by callers. CPU/memory/time/process limits are resource
controls, not filesystem or network isolation.

A [VM door](#foreign-platform-doors-in-a-vm) is the exception: it runs in a
guest which sees only its installation and node directories, with no network.
That boundary is the qemu build and guest image you provide, not NetBBS's.

For DOS, only the game installation is mounted as `C:` and the private launch
directory as `D:`. Secure mode follows those mounts; audio and network devices
are disabled. This is a useful restriction on DOS programs, not a guarantee
against emulator vulnerabilities. Do not put BBS secrets or symlinks to other
host data in the game installation. Run NetBBS unprivileged, never as root.

- Installation directory: persistent, operator-owned game executables,
  configuration, player databases and scores. Example `/var/games/netbbs/lord`.
- Node directory: private temporary directory allocated by NetBBS, with JSON
  metadata and selected classic drop files. Removed after every launch.
- Lease directory: `door-nodes` beside the NetBBS database; small advisory-lock
  files persist, but the OS releases locks at process exit/reboot. Do not
  remove lock files while NetBBS is running.

### What a door is told: `door_info.json`

The complete developer contract has moved to the
[developer handbook](NetBBS-Developer-Handbook.md#door-launch-metadata).
Native doors receive launch metadata; DOS games use their classic drop files,
an RLogin service receives its configured handshake fields, and BBSLink the
caller's user number.


**MANUAL — outside NetBBS:** create the installation directories and give the
actual service account read/write/search access. For a service user/group both
named `netbbs`, for example (substitute your real account names):

```sh
sudo install -d -m 750 -o netbbs -g netbbs /var/games/netbbs
sudo install -d -m 750 -o netbbs -g netbbs /var/games/netbbs/lord
```

Install each game in its own directory. Do not recursively change ownership
of your home, NetBBS state directory or a shared game collection.
Run game extraction, setup and configuration-copy commands as that installation's
owner, normally the NetBBS service account. For example, prefix a command with
`sudo -u netbbs` when administering a separate `netbbs` account, using a checkout
and interpreter it can read and execute. Package installation may need root;
the emulator, game and NetBBS itself must not run as root.

## Register and test inside NetBBS

1. Open **Content ▸ Doors** in the SysOp console, register a door using the existing draft editor,
   and initially set its minimum play level to SysOp (255).
2. Open that door's **Compatibility** screen. Select a setup template or
   import an edited repository JSON file. Templates live in
   [`src/netbbs/doors/presets`](../src/netbbs/doors/presets) and are installed
   with the Python package. The import file may contain the full template
   (`executable_path`, `args`, `profile`) or just the profile object.
3. For local profiles, edit the executable and persistent installation paths. Native argv is a
   list, never a shell command. Supported substitutions are `{node_dir}`,
   `{install_dir}`, `{node}`, `{door_sys}`, `{door32}`. Quote argv entries
   with spaces; use forward slashes in Windows development paths.
   Check setup rejects malformed or unsupported native substitutions; use
   `{{` and `}}` for literal braces. Format specifications and conversions
   are not supported.
   Remote presets use the placeholder executable `remote`; no executable is
   launched. Configure their destination and credentials in adapter options.
4. Set the drop formats, casing, endpoint, encoding and geometry required by
   the game. The DOS templates use CP437, COM1, 38400 baud, 80x25 and 1 GiB
   address-space ceiling. This ceiling includes the emulator's host shared
   libraries, not just its 16 MiB emulated RAM. Native default: 256 MiB.

   **Time limit** (wall clock) and **CPU seconds** bound one caller's run.
   The defaults, 3600 and 300, are what every door got before these were
   configurable, so an existing profile behaves exactly as it did. Raise the
   CPU ceiling for a door which renders continuously rather than waiting on
   keystrokes — a classic door idles between keys and never approaches 300
   CPU-seconds, while a real-time client can exhaust them inside a normal
   session and be killed mid-play. Raise the time limit for a door a caller
   should be able to stay in for an evening.

   Setting either to `0` removes that ceiling entirely. This is a deliberate
   SysOp decision, not a misconfiguration, so **Check setup** reports it as a
   note rather than a problem — but understand what you are giving up. With no
   wall-clock limit a door ends only when it exits, the caller disconnects, or
   the node stops; until then it holds that caller's session and a node lease,
   so a hung door with `max_sessions: 1` makes the door unavailable to everyone
   else until you restart the node. With no CPU limit a runaway door is bounded
   only by the wall-clock limit. Do not remove both at once on a door you have
   not watched run.

   Removing the CPU ceiling raises the door's soft limit to the hard limit the
   service account is permitted, rather than simply leaving NetBBS's own. If
   your service runs under a login class or unit file which sets a hard CPU
   limit, that hard limit still applies and `0` cannot exceed it.

   Reaching the CPU ceiling is not like reaching the time limit. A door which
   uses up its CPU seconds is killed outright by the operating system
   (`SIGKILL`): it gets no warning signal first, stop grace does not apply
   because no `SIGTERM` is ever sent, and it cannot save. NetBBS sets the
   soft and hard CPU limits to the same number on purpose, so there is no
   `SIGXCPU` window in which a door could checkpoint. The wall-clock limit
   ends a run through these signals and the stop grace; the CPU limit ends it
   with nothing. If a door's players would lose an evening's progress at the
   ceiling, raise the ceiling or set it to `0` rather than expecting the door
   to react to it — and remember the paragraph above: `0` only lifts the
   door to the hard limit your service inherited, so a login class or unit
   file which pins CPU time still kills the door, just as silently, at that
   value. Raise or remove that limit on the host too if the door must never
   be cut.

   **Stop grace** is how long a door gets to exit after `SIGTERM` before it is
   killed. A door with the **PTY** endpoint is sent `SIGHUP` first, as when a
   terminal is lost, and gets the grace to finish; only if it is still running
   then does `SIGTERM` follow, with the grace once more. A PTY door that saves
   on `SIGTERM` alone has to handle `SIGHUP` too, since `SIGHUP` ends a program
   that doesn't handle it. The bundled doors get `SIGTERM` at once on a PTY too.

   The stop is reached far more often than the name suggests: on every
   caller disconnect and every timeout, not only at node shutdown. The default
   is 5 seconds, replacing a fixed half-second which was long enough for a
   process that exits on the signal and too short for one which flushes
   anything first — a DOS game writing its scores out through the emulator,
   for instance.

   Raising it costs nothing for a door which exits promptly: the wait ends the
   moment the process does, so only a door which refuses to exit ever waits
   the full period. Raise it for a game you have seen lose progress when a
   caller drops mid-session; lower it only if you know the door writes nothing
   on the way out.

   This buys time, not a guarantee. A door which handles `SIGTERM` gets the
   chance to finish; one which ignores it is killed at the deadline either
   way, and one which the operating system kills outright never saw the signal
   at all. If a particular game still loses data on an abrupt disconnect,
   establish whether it handles `SIGTERM` (or `SIGHUP`, on a PTY) before
   raising this further.
5. **Check setup** reports static problems. For DOS, run **Emulator capability
   probe** to verify headless startup, inherited COM1, CP437 echo and optional
   FOSSIL using NetBBS's own fixture, without launching the game. It requires
   confirmation and uses a temporary installation. **Test as SysOp** asks for one
   explicit confirmation, then starts the actual game/service. A test can
   modify game data even if you later leave the draft without saving.
   An unreadable game directory is reported without discarding your draft.
   **MANUAL — outside NetBBS:** correct its service-account permissions using
   the filesystem guidance above, then run **Check setup** again.
6. Read its test result/exit code and diagnostic excerpt. Save explicitly.
   Back discards configuration edits. The door detail's **Last diagnostic**
   retains at most 8 KiB from the latest run; callers do not receive stderr.
   Capability-probe diagnostics and the audit entry include the verified
   COM1/CP437 outcome, not just the emulator's exit code.
7. Test each enabled caller transport, including return to the door picker,
   and only then lower the minimum play level.

To remove a saved compatibility profile, open **Compatibility**, toggle
**[1] Restore original API on Save** to True, then **[S]ave**. This restores
the original JSON metadata/UTF-8 stdio API without deleting the registration,
changing its access level, or deleting game files. Executable and arguments
are retained: correct them in the same draft if they currently name an
emulator or remote service instead of a native NetBBS door. Profile-only
fields are ignored while reset is selected; toggle it off to resume editing
them. Back leaves the stored profile unchanged.

Native `socketpair` profiles must include `DOOR32.SYS`: that file tells the
game which inherited descriptor carries its terminal. **Check setup** also
validates effective provider identity values from private credential files,
using sample caller data; actual caller values are checked again at launch.
Remote connections try alternate resolved addresses after connection failure
(up to two seconds per address, within the ten-second overall startup limit).
A provider's handshake rejection is not retried at another address.

Also check existing caller handles against the particular game's own name
length and character rules. NetBBS supplies the caller ID and handle but does
not migrate, rename or reconcile an existing third-party player database.

Classic metadata formats are `DOOR.SYS` (52 lines), `DORINFO1.DEF` or numbered
`DORINFOx.DEF`, `CHAIN.TXT` and `DOOR32.SYS`. Output is CRLF, in the configured
encoding, without passwords or session credentials. For node 10, the
DORINFO suffix is `0`; nodes 11–36 use `a`–`z` subject to filename casing.
Use a single DOS-safe `drop_subdir` only if your game needs it; update the
game's configured `D:\` path accordingly. Never copy live drop files into
a shared persistent directory.

NetBBS terminals speak UTF-8: the adapter converts CP437 game output and
keyboard input. Configure native Telnet/SSH clients accordingly. `raw` means
no codec conversion and is not a browser profile. Web door mode preserves
escape sequences and uses an incremental UTF-8 decoder; classic fixed-size
screens return to browser-fit geometry after play. Telnet/SSH terminals must
already be at least the configured size; a smaller browser viewport is allowed
because web door mode sets the requested terminal geometry. NetBBS does not
resize Telnet/SSH windows. A caller whose terminal is too small is told both
sizes and asked to enlarge the window; it is not reported as a setup failure,
and the play log records it as `reason=terminal_too_small`.
A caller who resizes their terminal mid-game is followed, on POSIX hosts,
for native doors whose profile leaves columns and rows at 0. A PTY door's
own terminal is resized and its process group gets `SIGWINCH`, which is what
a full-screen program already expects. One resize may deliver `SIGWINCH` more
than once: the kernel signals the terminal's foreground group when the size
changes, and NetBBS also signals the door's process group explicitly so a door
which never made the PTY its controlling terminal still hears it. A handler
should read the current size and redraw, never count signals or do anything
with a side effect per signal; a handler that only repaints sees at worst one
extra repaint. A stdio or socket door is told only if
its profile enables **Signal door on terminal resize**: NetBBS then rewrites
`door_info.json` with the new `terminal_width`/`terminal_height` and sends
`SIGUSR1`. Leave that off unless the door's own documentation says it handles
`SIGUSR1` — the default action for that signal is to terminate the process,
so enabling it for a door which ignores it kills the caller's game.

NetBBS's own Voidrunner and War Dialer need no setting: both handle the signal,
and NetBBS signals them whenever the script a registration launches is this
install's own copy (or `-m netbbs.doors.bundled.<name>`), profile or no profile.
A copy of either script kept somewhere else is treated like any other door and
follows the profile switch. Voidrunner takes the new size at its next action bar
and redraws, re-cutting the pages of whatever screen the caller is on; only the
numbered list pickers keep the pages they were opened with until the caller
leaves them. War Dialer takes the new size at its
switchboard, so a screen opened before the resize keeps its size until the caller
leaves it. A profile that gives either door a PTY works the same way through
`SIGWINCH`. NetBBS ignores `SIGUSR1` in its own process so that everything it
launches starts out ignoring it too: a door cannot install a handler before its
interpreter is up, and a resize in that first second would otherwise end it. Neither
refuses a terminal that shrinks below 40 by 12 mid-visit; they keep drawing for
that floor. Retro Trivia does not follow a resize.

A profile which pins columns and rows asked for a fixed screen and is never
resized; neither are DOS doors, whose geometry is fixed by design, nor remote
services, which negotiate their own window size. Resizes are followed within
about half a second, not instantly.

## Native doors

**MANUAL — outside NetBBS:** obtain an appropriate host build from its author,
verify its provenance/license, install it and any interpreter/runtime, and
read its communications-mode instructions. A Linux ELF executable is not a
NetBSD executable. Build from source on NetBSD or obtain a NetBSD build;
NetBSD's optional Linux emulation is not a supported backend here. A door that
exists only for another platform can run in a
[VM door](#foreign-platform-doors-in-a-vm) instead.

Choose the matching native template:

- `native-stdio.json`: redirected input/output; executable plus drop-file argv.
- `native-pty.json`: programs requiring a controlling terminal and `TERM=ansi`.
  The door's terminal starts with raw input (no line editing, no echo, no
  CR-to-LF translation: Enter arrives as CR) and with output processing on, so
  a bare LF the program writes reaches the caller as CR LF. Curses and other
  full-screen programs set the modes they want themselves; a line-oriented
  program that wants cooked input sets it with `stty` in its wrapper.
- `native-door32.json`: POSIX socket-mode DOOR32; lowercase `door32.sys`, with
  a private inherited descriptor, not the caller's actual socket. The program
  must support POSIX descriptors, not Windows Winsock handles. The file says
  Telnet (comm type 2), and NetBBS answers the program's Telnet commands
  itself, also for SSH and web callers. A program that ignores the comm type
  and writes plain text works too.

For an interpreter, use its absolute executable and put the absolute script
path first in argv. Java example: executable `/usr/pkg/java/openjdk17/bin/java`,
argv `-jar /var/games/netbbs/game/game.jar {node_dir}`; adjust memory after
checking the JVM's reservation needs. Do not assume that JVM path/package
exists on your host. Install the runtime recommended by the game's author.

### Installing a packaged Python door

A door distributed as a Python package is the common third-party case, and
`native-python-module.json` is its starting template: the executable is a
virtualenv's own interpreter and argv runs a module rather than a script path.

**MANUAL — outside NetBBS,** as the installation's owner (normally the service
account, so prefix with `sudo -u netbbs` when that is a separate account):

```sh
sudo install -d -m 750 -o netbbs -g netbbs /var/games/netbbs/yourgame
sudo -u netbbs python3 -m venv /var/games/netbbs/yourgame/.venv
sudo -u netbbs /var/games/netbbs/yourgame/.venv/bin/pip install   /path/to/yourgame-1.0-py3-none-any.whl
```

Give the door its **own** virtualenv rather than NetBBS's: a door is
operator-chosen third-party code, and sharing an environment with the BBS
would let its dependencies decide NetBBS's. Point `executable_path` at that
venv's `bin/python`, set argv to `["-m", "yourgame.door"]`, and set the
installation directory to the package's own data root.

Persistent game data belongs in the installation directory. NetBBS backs up
its own state, not that directory, unless you turn on
[door-installation backups](#backing-up-door-installations).

Leave `max_sessions` at 1 until the game's own locking is proven; raising it
requires **Multi-node certified by SysOp**, which is your statement that you
tested concurrent play, not a switch that makes a door concurrent.

A door which also needs a long-lived world process adds a
[companion service](#doors-with-a-companion-service) to the same profile.

An author can ship that whole profile as a JSON file beside the wheel; the
Compatibility screen's **[J] Import JSON** accepts either a full template
(`executable_path`, `args`, `profile`) or a bare profile object, so a SysOp
imports one file instead of retyping fields. Check the paths in an imported
file before saving: they are the author's, not yours.

An optional `runner` is a fixed argv prefix, e.g. an operator-authored
`["/usr/local/libexec/netbbs-door-wrapper"]` which finally execs its argv.
**MANUAL — outside NetBBS:** write/audit that wrapper and configure any
container/chroot/dedicated-account/VM it uses. It must preserve required
descriptors, path mappings and process ownership; validate disconnects.
No privileged helper, containment tool or universal container recipe is
installed by NetBBS. Wine/Win32 remains experimental and untested.

## Doors with a companion service

Most doors are one process per caller, started when the caller enters and
reaped when they leave. A door which keeps a world running while nobody is
connected — a real-time multiplayer game, for instance — needs a process that
outlives any single caller. A profile may declare **one** such service, and
NetBBS supervises it:

```json
"service": {
  "argv": ["-m", "yourgame.server", "--install-dir", "{install_dir}"],
  "start": "with_node",
  "stop_grace_seconds": 10,
  "service_memory_mb": 512,
  "health": {"kind": "socket", "path": "{install_dir}/run/game.sock"}
}
```

The program is the door's own **executable path**, so a door and its service
share one interpreter; `argv` is everything after it, and `{install_dir}` is
the only substitution. The service runs under the service account, in the
installation directory, with the same narrow environment rules as a door
launch — never the full parent environment. A service therefore requires an
installation directory.

`start` is `with_node` (started before the node accepts callers) or
`on_first_caller` (started lazily by the first caller who opens the door).
`service_memory_mb` is its own address-space ceiling; unlike a caller's run
it gets no CPU-seconds limit, because a long-lived process legitimately
accumulates CPU time.

**Restarts and giving up.** A service which exits is restarted with a
lengthening delay — 1, 2, 4 seconds and so on to a minute. Five failures
within five minutes and NetBBS stops trying and reports the door's service as
failed, rather than respawning a misconfigured program forever. Starting or
restarting it from the SysOp screen clears that.

**Health.** `kind: "pid"` (the default) means the process is alive.
`kind: "socket"` also connects to a Unix socket the service listens on, which
catches a process that is running but wedged. A caller who opens a door whose
service is not up gets one line and returns to the door list; the refusal is
logged with the door's name. A freshly started service must stay up briefly
before callers are let in, so a service which exits during startup is never
mistaken for a working one.

**SysOp control.** The door's detail screen grows a Service line showing
state, uptime and restart count, with **[S]tart**, **[H]alt**,
**[R]estart** and **[V]iew service log** (the most recent 8 KiB of its
standard error). Each action that changes the process asks for one
confirmation and is audit-logged like every other door action.

**Shutdown.** Services are stopped first, before listeners and background
tasks: `SIGTERM`, the configured `stop_grace_seconds`, then `SIGKILL`. All
services stop concurrently, so the step costs the longest single grace rather
than their sum, and it can never delay node shutdown indefinitely.

**MANUAL — outside NetBBS:** installing the service's program and its
runtime. NetBBS supervises the process; it does not install or update what
that process owns.

### Backing up door installations

By default a NetBBS backup covers the node's own state — database, identity,
files, banners, and the bundled games' worlds — and leaves each door's
installation directory to you, because that directory is an operator-owned
game installation which can be far larger than everything else combined.

**Operations ▸ Full backups ▸ Door installations** turns that off or on
for this node. With it on, every registered door's installation directory is
copied into each backup. Understand what changes before enabling it:

- backups get larger and slower, in proportion to your game installations;
- a directory shared by two doors is copied once, and one nested inside
  another already being copied is not copied again;
- symlinks are copied as symlinks rather than followed, so a link pointing
  out of the installation does not pull unrelated host data into the backup —
  but check your installations for links you would rather not carry along;
- a door whose installation directory is missing or unreadable **fails the
  backup**, naming that door. Silently omitting data you asked to keep would
  be worse. Fix the directory, correct the door, or turn the option back off;
- these directories are recorded by file count and size rather than
  per-file checksums, unlike node state;
- **the copy is not quiesced.** A door being played, or a companion service
  running, can be writing to its installation while it is copied, and the
  result may be a torn generation — a database and its write-ahead log from
  different moments, or game files from opposite sides of an update. Halt the
  door's service and wait for callers to leave first, the same discipline the
  Voidrunner and War Dialer notes above already ask for. A backup which
  reports success is not a promise that a live game's state inside it is
  self-consistent.

**Restore never writes them back.** They are captured as a copy so you have
one; putting a game installation back is an ordinary file-copy operation you
perform deliberately, not something a node restore should do over a live
installation. Find them under `door-installs/` inside the backup, with each
directory's original path recorded in `manifest.json`.

## Letting a door post to boards and chat

A door can be allowed to post plain text to boards you choose — a season
summary, a tournament result, a high-score roundup — and to speak one-line
messages in chat channels you choose, as things happen in the game ("Sector 7
has fallen"). It is off for every door until you switch it on, and switching
it on grants exactly that: posting to the boards and speaking in the channels
on that door's own allowlist. A door can never read the BBS, send mail, look
up a caller, or post anywhere you did not allow.

> [!IMPORTANT]
> A door posts and chats only while **every caller may play it**: its
> minimum play level must be 0. What a door sends can name the game and its
> players, and a board or channel reaches callers who may not see a gated
> door at all. While the level is above 0, `[A]llow a board` and
> `[L]et it chat in a channel` are refused, and the door's requests are
> refused too, even to boards and channels you allowed before you raised the
> level. The allowlist is kept, and the outbound screen says why nothing the
> door sends reaches anyone. Set the level back to 0 and the door posts again.
> So when you test a new door at level 255 first, allow its boards and
> channels after you lower the level.

**Native and [VM](#foreign-platform-doors-in-a-vm) doors, not DOS yet.** A VM
door finds its request directory beside `door_info.json` in `/mnt/node`, and
its receipts in a copy NetBBS places there at launch. For a VM door, unlike a
native one, this *is* a new ability: the guest cannot otherwise reach the node's
database at all. A DOS door cannot read `door_info.json` at
all — `NETBBS_DOOR_INFO` names a host path the guest has no way to reach — so
it has no way to learn its posting name or where to write. The file-drop
transport was chosen precisely so a DOS door *can* be served later (a socket
never could, because of the emulator boundary), but publishing the
configuration where DOS can read it is still to be built. A remote (RLogin or
BBSLink) registration can never use this at all: NetBBS runs no program for it and
shares no files with it, so the screen says so instead of offering the
switch.

Be clear about what this is, because it is easy to over-read. A native door
already runs as the NetBBS service account with the node database on the disk
beside it, so this hook gives a door no *power* it did not already have. What
it gives you is a supported interface instead of a door reaching into the
database, an audit entry naming the door for every board post it makes, and
one switch you can turn off. (Chat lines are not logged one by one: a door
allowed thirty an hour would bury the log, and the line itself carries the
door's name. Allowing the channel is logged, and so is any moderator's mute.) The trust decision about the program itself is still
yours, exactly as it is for any door you register.

### Switching it on

On a door's screen in the SysOp area, press `[O]utbound`.

1. `[T]urn on`. The door is given a **posting name** derived from its own,
   ending in `.door` — `Karst41` posts as `Karst41.door`. This is a label,
   not an account: nobody can log in as it, it never appears in the user list,
   and it cannot receive mail. If something already answers to that name the
   door gets a numbered variant instead, and the screen shows you which.
2. `[A]llow a board`. Until you do this the door can post nowhere. Start with
   a **moderated** board: the door's posts land in your approval queue, so you
   read the first few before anyone else does. That is the recommended way to
   introduce any door's outbound, and it costs nothing to undo.
3. `[C]eiling`, if you want something other than six posts an hour.

`[R]evoke a board` stops it posting there. `[T]urn off` releases the posting
name, the whole allowlist (boards and channels) and the door's stored results; posts the door already
made keep the name they were written under, exactly as a post keeps the name of
a deleted account.

If the account that switched a door's outbound on is ever deleted, the door
stops posting — it runs on a named SysOp's authority, and that authority went
with the account. The screen says so and offers `[V]ouch for it`, which takes
responsibility without disturbing the posting name or the allowlist.

### If you allow a Linked board

A door's post on a Linked board reaches that board's peers like any other
post, which is usually the point of automating it. Two things follow:

- **Retracting it is a redaction, not an erasure.** Use <kbd>T</kbd> **Take down**
  on the post, which also reaches the peers. They keep a redacted placeholder
  where the post was; they do not forget it happened.
- Peers see the posting name as an ordinary author from your node. The `.door`
  suffix is a convention a reader can recognise, not something a remote node
  verifies.

### Letting it speak in a chat channel

`[L]et it chat in a channel` allows one more channel, and `[D]rop a channel`
takes one away. `[H]ourly chat lines` sets the chat ceiling, thirty lines an
hour unless you change it; it is separate from the board ceiling, so a chatty
door cannot use up its board posts or the reverse.

- **A door's line looks like a door's.** It shows under the posting name,
  muted and marked with `»` (or `>>` for a caller without Unicode styling), so
  nobody mistakes it for a person or answers it expecting a reply.
- **Channels bridged to MRC are never offered.** The bridge would present the
  door to the MRC hub as one of your callers. If you bridge a channel after
  allowing a door there, the door is refused in it from then on.
- **A Linked channel asks first.** Every line reaches every node carrying the
  channel, and chat has no way to take a line back — there is no tombstone
  for a chat line as there is for a post. The screen asks you to confirm
  before allowing one.
- **A channel's moderators can mute the door there.** `/mute Karst41.door
  [duration] [reason]` in the channel stops the door speaking there, for a
  time or until `/unmute Karst41.door`, without you having to touch the
  allowlist. The mute is announced in the channel and logged like any other,
  and the door's outbound screen shows it next to the channel.

### Letting it report game events

A door can also report what callers earn in it -- a rank, a top achievement,
a season's medals, a captured exchange, a perfect round, a new season -- and keep a top-ten
table. A chat bot such as Baud then announces those in a channel, and answers
`!top <door>` with the table:

```
[20:14] [BOT] Baud.bot: Nib reached Merchant Captain in Voidrunner.
[21:05] [BOT] Baud.bot: Season 4 of War Dialer closed: gold Vex,
        silver Quill, bronze Nib.
```

1. On the door's `[O]utbound` screen (the hook must be on), press
   `[E]vents on`. Off by default, and separate from posting: a door needs no
   board or channel to report events.
2. `[G]ame events per hour` sets its own ceiling, 12 an hour unless you change
   it.
3. Under **Content ▸ Open chat bots** in the SysOp console, edit the bot: add the door under
   **Door-event sources**, choose an **Announcement channel**, and switch on
   **Baud door announcements**. For `!top`, switch on **Grant door standings
   query**.

> [!NOTE]
> NetBBS words every line; a door supplies only what happened and to whom.
> A caller who switches **Game results announced in chat** off in their
> profile is never named and is left out of `!top`. Events are announced only
> while every caller may play the door (minimum play level 0), and a guest's
> or a rehearsal's play is never announced.

`[E]vents off` stops announcements and `!top` for the door at once, keeping
what it reported; `[T]urn off` releases the events and the table with the
rest of the hook.

**What a door reports (door API 5).** `door_info.json` carries
`outbound.events` while events are on: the six types, `events_per_hour`,
`title_max` (80) and `standings_rows` (10). A request in the drop directory is
`{"event": {"type": ..., "user_id": ..., "title": ...}}`, where `type` is
`rank`, `achievement`, `medal`, `capture`, `perfect` or `season`; a `medal` names up to
three callers as `user_ids`, gold first, and a `season` names nobody. A standings snapshot is
`{"standings": {"title": ..., "rows": [{"user_id": ..., "value": ...,
"label": ...}]}}`, at most 10 rows, each replacing the last. The full
contract, with each type's sentence, the limits and the receipts, is in the
[developer handbook](NetBBS-Developer-Handbook.md#game-events-and-standings).

### Writing a door that uses it

See the [developer handbook's outbound posting contract](NetBBS-Developer-Handbook.md#door-outbound-posting)
for request/result JSON (board posts, chat lines, game events and standings),
timing, failure behavior, and limits.


## DOS prerequisites

**MANUAL — outside NetBBS, NetBSD:** install DOSBox-X from pkgsrc (binary
package if available for your architecture/repository):

```sh
sudo pkgin install dosbox-x unzip unarj
command -v dosbox-x
/usr/pkg/bin/dosbox-x -version
```

If unavailable, use the normal pkgsrc build procedure for
[`emulators/dosbox-x`](https://cdn.netbsd.org/pub/pkgsrc/current/pkgsrc/emulators/dosbox-x/README.html).
Do not install NetBBS from pkgsrc; its official distribution remains GitHub.

**MANUAL — outside NetBBS, Linux:** obtain DOSBox-X using its
[official platform installation instructions](https://dosbox-x.com/wiki/Guide%3ALinux-installation),
and set the profile executable to `command -v dosbox-x`. Do not substitute
plain DOSBox or DOSBox Staging without certifying the inherited-socket
interface. The adapter requires `-socket FD`, `nullmodem inhsocket:1`,
transparent non-Telnet serial, dummy SDL video/audio and secure mode.
Debian 13 supplies a [DOSBox-X package](https://packages.debian.org/trixie/dosbox-x):
install it manually with `sudo apt-get install dosbox-x`. Other distributions
and sandboxed application packages may differ; run the capability probe.
The unmodified Debian package is not sufficient for inherited COM1: apply
the source fix below or obtain a downstream build containing an equivalent fix.

### DOSBox-X inherited-socket source fix

**MANUAL — outside NetBBS:** the repository includes
[`dosbox-x-inherited-socket.patch`](../examples/doors/dosbox-x-inherited-socket.patch)
for upstream `dosbox-x-v2025.02.01`. It makes SDL_net the sole owner of the
inherited socket structure, using its matching allocator, and retains cleanup
ownership when socket initialization fails. The original destructor deletes
the structure before passing it to
[`SDLNet_TCP_Close`](https://wiki.libsdl.org/SDL2_net/SDLNet_TCP_Close), which
also frees it. Do not disable allocator checks or turn emulator crashes into
successful game results. A passing capability probe cannot exclude an
allocator-dependent memory error on every platform.

This is an external emulator source change, not a NetBBS installation action.
The two external patch files are provided under GPL-2.0-or-later, matching
the DOSBox-X source they modify; NetBBS's own license is unchanged.
Review the patches and the upstream license before building. Keep the packaged
emulator installed until the replacement passes the checks below; give the
new binary its own installation prefix and select its absolute path in the
NetBBS profile. Do not overwrite the package-managed executable.

The runtime-only build is verified on NetBSD 11 and Debian 13 amd64.
The patch alone is not a certified executable.

1. **MANUAL — install build prerequisites.** On Debian 13:

   ```sh
   sudo apt-get install curl patch nasm g++ make autoconf automake libtool pkg-config libsdl2-dev libsdl2-net-dev zlib1g-dev libpng-dev
   ```

   On NetBSD, use the base compiler plus pkgsrc tools/libraries:

   ```sh
   sudo pkgin install curl bash nasm autoconf automake libtool gmake pkgconf SDL2 SDL2_net png
   export PATH=/usr/pkg/bin:$PATH
   ```

2. **MANUAL — download and review source.** Set `netbbs_checkout` to your
   repository checkout, not the installed Python package. Use a fresh build
   directory and keep its printed path until validation is complete:

   ```sh
   netbbs_checkout=/absolute/path/to/NetBBS
   door_build=$(mktemp -d)
   echo "$door_build"
   cd "$door_build"
   curl -fL https://codeload.github.com/joncampbell123/dosbox-x/tar.gz/refs/tags/dosbox-x-v2025.02.01 -o dosbox-x.tar.gz
   ```

   Check with `sha256 dosbox-x.tar.gz` (NetBSD) or
   `sha256sum dosbox-x.tar.gz` (Linux). The tested upstream archive is
   `3a6fdfd659bb05db82bf2d850af806f666562cce9a37609fd33b59f7e4bd8fa4`.
   Stop if it differs; do not apply this recipe to an unidentified revision.

   ```sh
   tar -xzf dosbox-x.tar.gz
   cd dosbox-x-dosbox-x-v2025.02.01
   patch -p1 < "$netbbs_checkout/examples/doors/dosbox-x-inherited-socket.patch"
   patch -p1 < "$netbbs_checkout/examples/doors/dosbox-x-png-configure.patch"
   bash ./autogen.sh
   ```

   The second patch permits pkgsrc's `libpng16` name without changing any
   system library links. Keep upstream's `vs/sdl` sources even for an SDL2
   build: they contain required CD-ROM compatibility headers.

3. **MANUAL — configure and compile unprivileged.** On NetBSD first set:

   ```sh
   export CPPFLAGS=-I/usr/pkg/include
   export LDFLAGS=-Wl,-rpath,/usr/pkg/lib
   export LIBS="-lcompat -lrt"
   ```

   Then, on either platform:

   ```sh
   ./configure --prefix=/opt/netbbs-dosbox-x --enable-sdl2 --disable-optimize \
     --disable-x11 --disable-opengl --disable-freetype --disable-printer \
     --disable-xbrz --disable-mt32 --disable-dynamic-core --disable-screenshots \
     --disable-libslirp --disable-libfluidsynth --disable-avcodec --disable-alsa-midi
   ```

   Build with `gmake -j1 res_DATA=` on NetBSD or `make -j1 res_DATA=` on
   Linux. `res_DATA=` selects the runtime-only build without optional desktop
   font assets, matching the tested headless configuration. Do not continue
   after a build error. Test the resulting absolute `src/dosbox-x` path
   before installation, using the capability probe and tests below.

4. **MANUAL — install only after verification.** For the English serial-door
   runtime, install the standalone binary into the separate prefix:

   ```sh
   sudo install -d /opt/netbbs-dosbox-x/bin
   sudo install -m 755 src/dosbox-x /opt/netbbs-dosbox-x/bin/dosbox-x
   ```

   This is a runtime-only installation, not a complete translated desktop
   DOSBox-X installation. The checked-in NetBBS configuration uses dummy
   video/audio and built-in VGA fonts, not the optional desktop font files.
   Set the door profile's executable to `/opt/netbbs-dosbox-x/bin/dosbox-x`,
   run the capability probe again as the actual NetBBS service account, then
   test the game. Keep the patches/build version with your operational notes;
   updating or rebuilding the emulator is also manual.

### One-time DOS game setup

Runtime needs no X display. One-time game setup utilities usually do need a
local DOS screen. **MANUAL — outside NetBBS:** copy and edit
[`dosbox-setup.conf`](../examples/doors/dosbox-setup.conf), replacing its one
mount path, then run on a graphical desktop:

```sh
dosbox-x -conf /absolute/path/to/your-setup.conf
```

On a headless server, perform setup on a trusted workstation using a copy of
the game directory, then copy the configured installation back while no game
is running. Keep game drop paths DOS-visible (`D:\`), not workstation host
paths. This GUI setup is separate from the generated headless runtime config.

### Optional FOSSIL driver (required by LORD/TradeWars templates)

**MANUAL — outside NetBBS:** obtain BNU 1.70 or another driver your game
supports, read its license, and install it in that game's directory. The
provided templates use `BNU.COM /L0=38400` (driver port 0 is COM1). The
[UUPC distributor archive](https://www.uupc.net/pub/uupc/tools/bnu170.zip)
contains BNU and its documentation. BNU permits noncommercial/nonprofit use
under its stated conditions; commercial use/distribution may need separate
permission. NetBBS does not ship the driver. Do not assume another driver's
switches match BNU's.

On NetBSD use **pkgsrc** `/usr/pkg/bin/unzip`, not `/usr/bin/unzip` or tar:
the BNU archive uses legacy ZIP Implode compression unsupported by those
base tools in the tested environment. Inspect the listing before extraction:

```sh
/usr/pkg/bin/unzip -l /path/to/bnu170.zip
/usr/pkg/bin/unzip /path/to/bnu170.zip -d /path/to/bnu-staging
```

Read `BNU.DOC`, then copy only the licensed runtime files required by the
game into its installation. Never put a downloaded emulator/driver in a
caller-writable upload directory and execute it from there.

## LORD 4.07 DOS

**MANUAL — outside NetBBS:** obtain the DOS demo from the
[publisher's LORD page](https://www.gameport.com/bbs/lord.html),
[lord407.zip](https://www.gameport.com/demos/lord407.zip). Respect evaluation
and registration terms. This is not LORD II or a Windows-native release.

1. Inspect and extract `lord407.zip`, then extract its inner `LORD.ZIP` into
   the installation directory. Install BNU.COM there as described above.
2. Run `LORDCFG.EXE` using the local setup configuration. On a fresh game,
   create the default LORD.DAT when asked; never reset an existing game.
   Quit/save. The current 4.07 utility's menu can differ from the old manual.
3. Install [`NODE1.DAT`](../examples/doors/lord/NODE1.DAT) with **CRLF**, not
   LF. A safe manual helper refuses to overwrite an existing file:

   ```sh
   .venv/bin/python scripts/copy_dos_config.py examples/doors/lord/NODE1.DAT /var/games/netbbs/lord/NODE1.DAT
   ```

   If NODE1.DAT already exists, back it up first. Do not overwrite a running
   game's node configuration. LORD can silently fall back to local/default
   settings when the file uses wrong line endings.
4. Verify in LORDCFG: node 1, BBS NetBBS, DOORSYS, drop path `D:\`, FOSSIL,
   COM1, locked speed 38400, no direct screen, no open/reset port commands.
   Save. Runtime mounts the drop directory as D:; D: need not exist during
   this local setup step.
5. Inside NetBBS select `dos-lord`, correct the executable/install paths,
   and test. The command is **`CALL START.BAT {node}`**, not LORD.EXE alone.
   Keep the publisher's START.BAT IGM/re-entry handling; do not add host `CD`
   paths. Its normal final return can be 255, which this template accepts.

Keep one session until you have independently certified a licensed multi-node
installation. Existing player data is persistent in the game directory.

## Global War 2.7 DOS

The tested product is **Global War** (singular), originally Joel Bergen's
game, now distributed by John Dailey Software. If you meant a different
game called Global Wars, this template does not certify that product.

**MANUAL — outside NetBBS:** download the evaluation from the
[publisher's Global War page](https://www.johndaileysoftware.com/products/bbsdoors/globalwar/).
`gwarv27.exe` is a self-extracting ARJ; inspect/extract it in a staging
directory with `unarj l gwarv27.exe` then `unarj e gwarv27.exe`. The NetBSD
extractor creates lowercase names; DOSBox resolves these case-insensitively.
Move the extracted game to its dedicated installation and read `gwar.doc`.

Install the repository's [WAR.CFG](../examples/doors/global-war/WAR.CFG) using
`scripts/copy_dos_config.py` for CRLF, backing up the publisher's file first.
After moving the old `war.cfg` aside while the game is stopped, run as the
installation owner from the NetBBS checkout:

```sh
.venv/bin/python scripts/copy_dos_config.py examples/doors/global-war/WAR.CFG /var/games/netbbs/globalwar/war.cfg
```

For a licensed installation, edit a staging copy with your existing registration
and registered BBS name on lines 1–2, and use that as the source instead.
It selects direct UART (`U`), direct local-screen writes, ANSI and
evaluation-compatible game limits. Its internal node-aware setting is `Y`;
NetBBS independently limits it to **one caller**. Keep the space-delimited
comments after values: the tested executable stalls with a bare-value-only
configuration. Bulletin entries also need their `key:description` suffix.
Preserve your own registration number if licensed; never change line ordering. For other versions use that
version's supplied configuration and documented line meanings instead. The
`dos-global-war` template generates DOOR.SYS and launches
`WAR.EXE /D D:\DOOR.SYS`. No FOSSIL is needed for this direct-UART template.
Do not enable GWTerm/RIP or graphics-only mode; the supported path is ANSI
serial output. Review game limits and licensing in WAR.CFG before publishing.
Test a new player, quit, reconnect, and confirm its persistent game state.
The normal game's default minimum is three players. Different NetBBS callers
can join and take turns on successive visits; the default **one concurrent
session** does not limit the total participants in a persistent game. Keep
sequential turns enabled until you have separately tested other modes.

## TradeWars 2002 3.09 DOS

**MANUAL — outside NetBBS:** obtain the DOS release, not the current Windows
TradeWars Game Server. The [WWIV project's setup documentation](https://docs.wwivbbs.org/en/wwiv53/chains/tradewars2002/)
links the [ClassicTW DOS 3.09 archive](https://wiki.classictw.com/filearchive/apps/2002V309.ZIP).
Read the included license and TWSYSOP.DOC. Do not bypass registration limits;
the evaluation's node limits apply independently of NetBBS.

1. Extract the outer ZIP in a dedicated installation. Run `INSTALL.BAT` in
   the local setup emulator to expand the program/support archives and
   initialize a fresh universe with BIGBANG. **This is new-game setup; do
   not run BIGBANG against an existing universe unless you intend a reset.**
   In BIGBANG's menu choose **Z — Begin Universe Creation**, Enter, then
   confirm with Y and Enter;
   merely opening BIGBANG does not initialize a playable universe. Decline
   registration if you do not own a license. Use the evaluation's limits.
2. After initialization, back up the installation's existing TWNODE.DAT.
   For **DOS 3.09 only**, install the supplied binary configuration (stored
   as reviewable hex text in the repo):

   ```sh
   .venv/bin/python scripts/copy_dos_config.py --hex examples/doors/tradewars/TWNODE.DAT.hex /var/games/netbbs/tw2002/TWNODE.DAT
   ```

   This provides local node 0 and remote node 1: default persistent data
   directory, drop directory `D:\`, WWIV/CHAIN.TXT, active node, COM1,
   hardware handshaking and FOSSIL. It contains no registration information.
   The helper refuses to overwrite; never replace another version's file or
   a configured multi-node installation with this two-record template.
   Verify in `TEDIT.EXE`: `O`, node `1`, Enter; `B` is `D:\`, `C` is
   `2` (WWIV), `E` is Yes, `F` is 1, `I` is `2` (FOSSIL). Exit with `X`,
   then quit TEDIT with `Q`. These letter actions are single keys; values
   such as the node number and I/O choice require Enter.
3. Install BNU.COM and select the `dos-tradewars-2002` NetBBS template. It
   creates CHAIN.TXT and launches `TW2002.EXE TWNODE={node}` at 38400 baud.
4. Test universe entry, quit, reconnection and daily maintenance before
   offering it to callers. Schedule the publisher's EXTERN maintenance
   **manually outside NetBBS**, according to TWSYSOP.DOC, while preventing
   conflicts with live games. NetBBS does not schedule game maintenance.

In DOS 3.09, `Q` at the universe command prompt and `Y` at **Confirmed?**
return to TradeWars' own title menu. Choose `X`, then Enter, there to return
to NetBBS. This final step is necessary; leaving the title menu open is still
a running door. The verified row above covers a single-player evaluation
smoke, not EXTERN scheduling, a licensed multi-node game or a long campaign.

## Foreign-platform doors in a VM

Some doors ship only for a platform your host is not: a Linux x86_64 binary
with no NetBSD build and no source, say. The `vm` adapter runs such a door in a
small virtual machine, one per caller, which qemu boots from a guest kernel and
initramfs you build. The door sees a normal terminal inside the guest; NetBBS
wires the caller to it through a single virtio console and nothing else.

What the adapter guarantees, because NetBBS builds the whole qemu command line
rather than taking one from the profile: no network (`-nic none`), no display,
no host devices, no user configuration files, and exactly two directory
exports -- the door's installation directory at `/mnt/game` and this caller's
private node directory at `/mnt/node`. The guest gets one caller's session and
is discarded when it ends.

**What the boundary buys, and what it does not.** A guest cannot read NetBBS's
database, keys or configuration, other doors' installations, or anything on the
host outside those two exports; a native door can read all of them. That is a
real isolation boundary *you provision and own*. It is not a NetBBS sandbox:

- the installation export is writable by the guest, as the game's own data
  must be. Keep it on its own directory tree with no symlinks out of it, and
  nothing else in it;
- qemu runs as the NetBBS service account, so a VM escape lands where a native
  door already starts;
- the guest kernel, userland and their patch level are yours. NetBBS ships a
  recipe and a probe, not an image, and does not update it;
- a hardware accelerator (`nvmm`, `kvm`) means granting the service account a
  kernel hypervisor device. That is a privilege grant on the whole host, not a
  per-door setting;
- the door binary is exactly as trustworthy as before. The VM is what stops it
  reaching the rest of the host.

### VM prerequisites

**MANUAL — outside NetBBS, NetBSD:** install qemu. Read the package plan before
agreeing to it: on a host that has not been upgraded recently, `pkgin` may
propose upgrading unrelated packages (databases, mail, DNS) along with qemu's
dependencies.

```sh
sudo pkgin -n install qemu     # read the plan first
sudo pkgin install qemu
qemu-system-x86_64 --version
```

`accel` selects how the guest's CPU runs:

- `tcg` (the default) is qemu's software emulation. It needs no kernel module
  and no privilege, and works on any host, including one which is itself a
  virtual machine. It is the slowest.
- `nvmm` is NetBSD's hypervisor. It needs `modload nvmm`, a CPU and hypervisor
  that expose the virtualization features it requires (it refuses to load as
  `cpu not supported` on some virtualized hosts), and read/write access to
  `/dev/nvmm` for the service account.
- `kvm` is Linux's, with `/dev/kvm` access for the service account.

Measured on a NetBSD 11 host that is itself a VMware guest (Xeon E5-2680 v4,
where `nvmm` will not load), with the recipe guest below and `tcg`: the
caller sees the door's first screen about 3.7-4.0 s after launch; an idle game
costs about 3 % of one CPU; a hangup powers the guest down in under half a
second for a door that exits on SIGHUP. Hardware acceleration is much faster.

**Memory.** `memory_mb` is qemu's address-space ceiling on the host, not the
guest's RAM (`guest_memory_mb`). qemu maps guest RAM twice and reserves more at
startup, so NetBBS requires `memory_mb` of at least twice `guest_memory_mb`
plus 512: 1024 for the default 256 MiB guest.

**CPU.** Booting costs a few CPU-seconds under `tcg`. The template raises
`cpu_seconds` to 600; raise it further for a game that computes heavily.

### Build the guest

**MANUAL — outside NetBBS:** `examples/doors/vm/build-alpine-guest.sh` builds a
minimal x86_64 Linux guest from Alpine Linux's own packages: its `virt`
kernel, a static BusyBox, the 9p modules and `examples/doors/vm/init` as the
guest's PID 1. It installs nothing on the host. It needs `curl`, `tar`, `gzip`,
Python 3 and `pax` or `cpio`; set `PYTHON` if it doesn't find your Python.

```sh
sudo -u netbbs sh examples/doors/vm/build-alpine-guest.sh /var/games/netbbs/vm
```

That writes `/var/games/netbbs/vm/vmlinux` (the uncompressed kernel, which
qemu boots directly -- noticeably faster under `tcg` than the compressed one)
and `initrd.cpio`. Rebuild it to take Alpine's kernel updates; the image is
yours to keep patched. A guest built any other way works if it honours the
contract below.

The recipe guest runs the door with a static BusyBox and nothing else, which
suits a statically linked binary (the Free Pascal door that motivated this
adapter is one). A door that needs a C library or other shared libraries needs
them in the guest image, or in its installation directory with the door
started through its own loader; that is part of building the guest.

### The guest image contract

Whatever you build, its init runs once per caller and must:

1. mount the 9p export tagged `game` at `/mnt/game` and the one tagged `node`
   at `/mnt/node` (`trans=virtio,version=9p2000.L`);
2. open `/dev/hvc0` -- the caller's terminal -- and keep it open for the whole
   session, set it raw with no echo, and size it from `/mnt/node/geometry`
   (`rows cols`);
3. create `/mnt/node/booted`. Until this file exists, NetBBS counts the
   launch against `boot_timeout_seconds`, not the caller's time limit;
4. run `sh /mnt/node/run.sh` with `/dev/hvc0` as its controlling terminal and
   standard input, output and error;
5. write the door's exit status, as a decimal number, to
   `/mnt/node/exit.status`;
6. sync, unmount and power off.

When the caller hangs up, the time limit runs out or the node stops, NetBBS
presses the guest's ACPI power button. The init must then send the door SIGHUP
-- as if its modem had dropped carrier -- give it up to the number of seconds in
`/mnt/node/stop_grace` (the profile's `stop_grace_seconds`, less a moment to
power off), and continue with steps 5 and 6. After `stop_grace_seconds` NetBBS
kills qemu regardless. A press that arrives before the door has started means
the door must not be started at all.

Step 5 is what makes a crash visible. A program's exit code never leaves the
guest on its own: qemu exits 0 whether the game finished or crashed. NetBBS
reports a missing or unreadable `exit.status` as a failure, and compares the
number against `success_exit_codes`.

The caller's time limit starts when the guest creates `booted`, not when qemu
starts: booting is bounded by `boot_timeout_seconds` alone.

If the SysOp has switched on the door's [outbound hook](#letting-a-door-post-to-boards-and-chat),
the guest's `door_info.json` names its receipts as `/mnt/node/outbound-results`:
a copy of the receipts NetBBS keeps for the door beside the node database,
taken at launch and topped up whenever a request is answered during the
session, so the guest sees what a native door would; it cannot change the
originals.
Requests go in the `outbound` directory beside `door_info.json`, as for any door.

`run.sh` is written by NetBBS for each session. It exports `TERM=ansi`, the
profile's `environment`, and `NETBBS_DOOR_INFO`, `NETBBS_DOOR_NODE` and
`NETBBS_DOOR_NODE_DIR` with their guest paths, changes to `/mnt/game`, and
execs the configured `command`.

### Register a VM door

Start from the `vm-linux.json` setup template and set:

- **Executable/runtime path:** qemu itself, for example
  `/usr/pkg/bin/qemu-system-x86_64`. The door binary lives in the
  installation directory, not here.
- **Persistent installation directory:** the game, installed with ordinary
  file tools and readable, writable and searchable by the service account.
- **Adapter options** (`options`):

  | Option | Meaning |
  | --- | --- |
  | `kernel`, `initrd` | Absolute host paths of the guest kernel and initramfs |
  | `command` | The door's command line *inside the guest*: one program and its arguments, no quotes, redirection or shell syntax. `{install_dir}` is `/mnt/game`; `{node_dir}`, `{door32}`, `{door_sys}` and `{node}` resolve to the guest's paths and node number |
  | `accel` | `tcg` (default), `nvmm` or `kvm` |
  | `guest_memory_mb` | Guest RAM, 128-768 (default 256) |
  | `boot_timeout_seconds` | How long the guest may take to reach its door, 5-300 (default 60) |
  | `kernel_args` | Extra guest kernel arguments, appended to NetBBS's own |
  | `success_exit_codes` | Exit statuses that count as a normal return (default `[0]`) |

A door built on a common door library usually has a local or stdio mode for
exactly this: the terminal it gets is the guest's console, not an inherited
socket, so `DOOR32.SYS` names comm type 0. For example `{install_dir}/empire
-D{door32} -X` runs a Free Pascal RMDoor game with its drop file and in stdio
mode. The guest's terminal size is fixed for the session; `width`/`height`
of 0 use the caller's size at launch.

Then run **Emulator capability probe**. It boots *your* guest image with
NetBBS's own test script in place of the game, in a temporary installation
directory, and checks the console in both directions with CP437 block
characters, a write through the installation export, and the exit-status
handshake. It cannot run in CI, because no guest image ships with NetBBS;
it is the check that says your image honours the contract. Then use
**Test as SysOp** with the real game.

### Troubleshooting a VM door

Last diagnostic shows qemu's own errors and the guest's console:

- `The VM did not start its door within N seconds`: the guest never created
  `/mnt/node/booted`. The console lines above it usually say why -- a missing
  9p module, a kernel that cannot find its init, a panic.
- `cannot set up guest memory ... Cannot allocate memory`: `memory_mb` is too
  low for qemu, whatever the guest needs; see Memory above.
- `The VM stopped before its door started`: the guest kernel panicked or
  reset during boot, which powers qemu off cleanly. Add `loglevel=8` to
  `kernel_args` to see its boot messages in Last diagnostic.
- `The guest did not report the door's exit status`: the guest powered off
  without writing `/mnt/node/exit.status`. Check the init against the contract.
- `The door exited with status N inside the guest`: the game's own failure;
  run it by hand inside the guest image to see its messages.
- A boot that hangs early on a busy or virtualized host under `tcg`: the guest
  kernel failed to calibrate its clock. NetBBS passes the host's TSC frequency
  (`tsc_early_khz`) on x86 hosts to avoid exactly this; a guest kernel that
  ignores it needs another clock source.

## Remote services: tunnel first

A remote operator controls availability, resets, game data, privacy and terms.
NetBBS displays that service's identity in the door picker even when menu
descriptions are hidden. The operator receives the configured caller identity.
Never reuse a caller's NetBBS password as an RLogin credential.

**MANUAL — outside NetBBS:** obtain a provider account and written connection
parameters: tunnel host/port, account/key, remote RLogin destination, exact
local-user and remote-user field format, and service name. There is no
universal RLogin credential convention; use the provider's current
instructions. A provider which requires a different protocol needs its own
adapter, not guessed credentials in this one -- [BBSLink](#bbslink) is such a
provider.

1. Copy [`remote/ssh_config`](../examples/doors/remote/ssh_config). Replace
   placeholders, including the destination in `LocalForward`. Obtain and
   independently verify the provider's SSH host key; add it to the tunnel
   account's known_hosts. Set the private key permissions to 600. Do not
   disable host-key checking or forward the NetBBS account's agent.
2. Start the tunnel as an unprivileged account:

   ```sh
   ssh -F /absolute/path/to/ssh_config -N netbbs-door-tunnel
   ```

   Arrange supervision/restart with your host's existing service manager
   and test a reboot. OpenSSH is in NetBSD base; install the OpenSSH client
   package manually on hosts which do not supply it. NetBBS does not start
   or supervise the tunnel.
3. Alternative only for a TLS-capable provider: install `stunnel` manually
   (`sudo pkgin install stunnel` on NetBSD), copy
   [`stunnel.conf`](../examples/doors/remote/stunnel.conf), set its actual
   host/port/CA path/name, and run `stunnel /path/to/stunnel.conf`. Use your
   host's actual CA bundle; certificate verification is mandatory. Do not
   run SSH and stunnel on the same loopback port.
4. Select `remote-tunnel` in NetBBS: host `127.0.0.1`, port `1513`, allowlist
   `["127.0.0.1:1513"]`, real `service_name`. Use `local_user`/`remote_user`
   templates with `{user_id}` and/or `{handle}` exactly as the provider requires.
5. For secret provider fields, manually copy
   [`credentials.example.json`](../examples/doors/remote/credentials.example.json)
   **outside the repository**, fill in the private values, chmod 600, and
   set `options.credential_file` to its absolute path. NetBBS reads only a
   regular file of at most 4 KiB; keep it out of game mounts and backups
   exposed to callers. Do not put secrets in a shared exported profile.
   `netbbs.backup` does not include this file: back it up yourself, next to
   the node backups.

RLogin is plaintext. A loopback destination is only a configuration guard;
the SysOp must actually provide the secure tunnel. Direct non-loopback access
requires `"insecure_acknowledged": true` and an exact destination allowlist.
Only use it on a consciously trusted network after reviewing credential and
caller privacy. No arbitrary-host proxy or privileged source port is offered;
traditional servers insisting on ports 512–1023 are incompatible.

RFC 1282 urgent window-size requests are answered on the RLogin socket.
Ordinary SSH port forwarding and TLS byte tunnels do not generally preserve
TCP urgent data. Use the provider-agreed fixed geometry for those tunnels;
do not assume live resize negotiation reaches the remote host. The remote
templates use 80x24, the size of an ordinary terminal. A fixed geometry refuses
every caller whose terminal is smaller, so raise it only for a provider that
really draws more rows; 80x25 belongs to the DOS templates.

A remote service keeps no game files on this node, so the legacy rule of one
session until shared-file locking is proven does not apply. `max_sessions: 1`
on a remote template only means one caller from this BBS at a time; raise it
to the number of simultaneous callers the provider allows.

When the remote server hangs up, the caller sees "Left ...", as after any
normal exit. That is also so if the connection breaks off, because a server
which closes while a keystroke is still under way looks the same as one which
crashed. The log then has a line "the connection to the remote server broke
off"; look for it if callers report a game ending by itself.

### One game per registration: `terminal_type`

The RLogin handshake carries a terminal-type field. NetBBS sends `ansi/<baud>`
there unless the profile sets `options.terminal_type`, which is then sent
**exactly as written**, with no speed appended. Door servers built on
Synchronet use this field to choose where a caller lands: `xtrn=<code>` starts
one door, and `xtrn_sec=<section>` opens one section of the server's menu. So
you can register the same server several times, once per game, and put
"LORD" or "Wordle" on your door menu as entries of their own. Use the codes
the provider publishes, for example `"terminal_type": "xtrn=LORD408"`. Without
the option, the caller gets the server's own menu.

The value is fixed per registration, never something a caller chooses: 1 to
64 printable ASCII characters, with no spaces and no `{...}` substitutions.
NetBBS refuses to save a profile with anything else, and **Check setup**
reports it. If a server needs a speed in the
field as well, write it in: `xtrn=LORD408/38400`.

### DoorParty provider template

The `remote-doorparty` preset uses the provider's documented RLogin identity
mapping: local-user is a stable door-only password, remote-user is
`[assigned-system-tag]handle`. It was verified against a live DoorParty
account on 2026-09-29 (NetBBS v7.13.0, NetBSD 11.0): the SSH endpoint
`dp.throwbackbbs.com:2022`, the forward from `127.0.0.1:1513` to
`dp.throwbackbbs.com:513`, the identity mapping and the tag format all work as
shipped, over Telnet/SSH. Provider endpoints can change; if the tunnel stops
connecting, check the provider's current instructions first. See the provider
connector author's
[protocol and account instructions](https://github.com/echicken/dpc2#usage).

**MANUAL — outside NetBBS:** obtain provider access first, confirm the current
SSH/RLogin endpoints, and edit
[`doorparty_ssh_config`](../examples/doors/remote/doorparty_ssh_config).
Start `ssh -F /path/to/doorparty_ssh_config -N netbbs-doorparty` from a private
operator terminal and enter the provider SSH password if requested. Leave
that tunnel running; a password-prompt tunnel does not automatically survive
logout/reboot. For unattended operation, arrange provider-approved key
authentication and host service supervision. Do not use `sshpass` or store
the provider's SSH password in NetBBS.

Copy [`doorparty.credentials.example.json`](../examples/doors/remote/doorparty.credentials.example.json)
to the preset's private credential path, replace the tag (do not double its
brackets), and generate a long random door-only secret prefix. Keep that
secret stable; changing it breaks existing provider accounts. A caller with
the wrong secret still connects, then DoorParty prints `Invalid password.
Inform the sysop of your BBS!` and closes, so NetBBS records a door that ended,
not one that failed to start. `netbbs.backup` does not include the credential
file, even when it sits in the state directory as the preset's default path
does: **back it up yourself**. Losing it orphans every caller's DoorParty account.
It is **not** the provider SSH password or a caller's NetBBS password.
Use chmod 600. Do not grant guest accounts access; initially restrict the
door to SysOp, then regular approved callers after a successful test.

### BBSLink

BBSLink does not speak RLogin, so it has its own adapter, `bbslink`, and the
`remote-bbslink` template. For each caller NetBBS asks
`games.bbslink.net:80` for a one-time token over HTTP, sends an authorisation
request, then opens a Telnet connection to `games.bbslink.net:23` and relays
it. The provider joins the Telnet session to the authorisation by the address
it comes from, so NetBBS makes all three connections to one resolved address,
and two callers' handshakes on the node run one after the other rather than
interleaved. Both destinations are in the template's `allowed_destinations`;
no caller chooses either.

**What BBSLink receives, in clear:** your system code, the caller's NetBBS
user number (it keys their player on BBSLink's side), the door code, the
screen rows and a one-time token. The authorisation and scheme codes are sent
only as MD5 hashes combined with that token. Nothing else about the caller --
handle, password, address -- is sent. BBSLink offers no SSH or TLS route, so
there is no tunnel to put in front of it; the template therefore sets
`insecure_acknowledged: true`, and a profile pointing at the real service
cannot be saved without it.

**MANUAL — outside NetBBS:** apply for access at
<https://www.bbslink.net/>; BBSLink e-mails a system code, an authorisation
code and a scheme code. Copy
[`bbslink.credentials.example.json`](../examples/doors/remote/bbslink.credentials.example.json)
**outside the repository** to the template's
`/var/lib/netbbs/bbslink.credentials.json` (or set `credential_file` to your
own absolute path), fill in the three codes and chmod 600. The file may hold
those three keys and nothing else; **Check setup** refuses it while a
placeholder remains. BBSLink's own connection scripts are not needed, and are
not to be redistributed.

In NetBBS, pick the `remote-bbslink` template. `door` is `menu` for BBSLink's
own door menu (34 games when this was written), or one game's code, such as
`lord`, to put that game on your menu directly -- one registration per code.
Keep `service_name` naming BBSLink: callers see it in the door picker and
before launch, as for any remote service.

- **Screen:** 80x24. BBSLink's own scripts send 24 rows, and NetBBS also
  reports 80x24 over Telnet (NAWS) and `ANSI` as the terminal type when the
  server asks. Terminal speed, X display and environment requests are
  refused. The door menu asks the caller's terminal where its cursor is and
  lays itself out only once answered; that request and its answer pass
  through untouched.
- **Callers at once:** the template admits one caller per registration.
  Raising `max_sessions` needs `multinode_certified`; try two callers on it
  first.
- **Guests:** the user number is the account's, so everybody signed in as the
  guest account would share one BBSLink player. Keep the door's play level
  above the guest account's, and start at SysOp only.
- **Test copies:** BBSLink keys players by system code plus user number, so a
  lab or staging copy of a node that uses the node's codes plays as the
  node's own callers. Give a test node codes of its own.
- **No files, no outbound hook:** BBSLink shares nothing with this node, so
  there is no drop file and [outbound posting](#letting-a-door-post-to-boards-and-chat)
  cannot apply.

**Failures** reach callers as "could not be started"; the reason is in the
door's **Last diagnostic**. `BBSLink refused the session: ...` is BBSLink's
own answer, most often a mistyped code. `BBSLink answered HTTP ...`,
`BBSLink did not answer at <address> port <port> ...` (port 80 is the
authorisation step, 23 the game session), another connection error, or
`did not complete its handshake within 15 seconds` means the service or the
network is down.

## Verification and troubleshooting

**MANUAL — outside NetBBS:** test on a disposable game copy; smoke tests may
create players, advance turns or run maintenance. The repository's opt-in
DOS fixture is our own serial/FOSSIL test program, not a third-party game.
Install `nasm` manually for it (`sudo pkgin install nasm` on NetBSD), then:

```sh
PATH=/absolute/directory/containing/patched/dosbox-x:$PATH \
PYTHONPATH=src NETBBS_TEST_FOSSIL=/absolute/path/to/BNU.COM \
  .venv/bin/python -m pytest tests/test_doors_runtime.py \
  tests/test_doors_compatibility.py tests/test_door_transports.py \
  tests/test_door_web_protocol.py tests/test_door_profile_flow.py tests/test_web.py -q
```

Set that directory to the build tree's `src` before installation, or the
verified private prefix's `bin` afterwards. The tests discover `dosbox-x`
through `PATH`; changing a saved NetBBS profile does not select their emulator.
Unset `NETBBS_TEST_FOSSIL` to skip the optional licensed driver check.
Without dosbox-x/nasm the DOS tests skip; a skipped test is not certification.
The test environment also needs NetBBS's `dev` extra (including the SSH/web
dependencies): install it manually with `.venv/bin/python -m pip install -e '.[dev]'`
in a development checkout. Install the [NetBSD build
prerequisites](NetBBS-SysOp-Handbook.md#installing-netbbs) first. The browser JavaScript fixture needs an operator-installed
Node.js (`sudo pkgin install nodejs` on NetBSD, `sudo apt-get install nodejs`
on Debian); without it that fixture skips. Node.js and NASM are test tools,
not NetBBS door-runtime requirements.
The game smoke harness installs nothing and uses a temporary NetBBS database:

```sh
PYTHONPATH=src .venv/bin/python scripts/door_compat_smoke.py \
  src/netbbs/doors/presets/dos-lord.json /path/to/disposable/lord \
  --emulator /absolute/path/to/patched/dosbox-x \
  --seconds 65 --auto-page --input-file examples/doors/lord-smoke.json
```

Inputs are `[delay_seconds, text]` pairs, or `["expected output", text]` to wait
for a prompt before typing (ANSI styling is ignored). The LORD example is
for an existing `DoorTester` character; use `lord-new-player-smoke.json`
on a fresh disposable game first. TradeWars equivalents are
[`tradewars-new-player-smoke.json`](../examples/doors/tradewars-new-player-smoke.json)
and [`tradewars-smoke.json`](../examples/doors/tradewars-smoke.json); substitute
the TradeWars preset and installation path in the command above. These assume
the documented default new universe, including a starting planet. A partially
created character or different universe settings need adjusted inputs.
Global War's [`global-war-new-game-smoke.json`](../examples/doors/global-war-new-game-smoke.json)
creates one waiting game on a fresh disposable installation; use
[`global-war-smoke.json`](../examples/doors/global-war-smoke.json) to reconnect
and quit. Do not repeatedly run the new-game recipe against an account already
at the evaluation's one-game limit.
`--auto-page` dismisses known art pauses,
including LORD's unlabelled initial title pause; it does not answer gameplay
questions. Adjust scripts for your game version. A clean exit with uncompleted
scripted steps is a smoke-test failure, not certification.
A timeout can mean incorrect inputs, not an emulator failure. Record game,
emulator and host versions; test normal quit, crash, timeout, caller disconnect,
node shutdown, CP437 ANSI and 80x25 over Telnet, SSH and web, and reconnect
to verify scores. Multi-node certification additionally needs two live
callers and a game demonstrably safe for shared-file access.

| Symptom | Check/action |
| --- | --- |
| Missing executable/driver/directory | Install the named dependency manually; correct the absolute path and service-account permissions |
| Loader says a library is missing although installed | Check the emulator address-space ceiling; the tested NetBSD DOSBox needs 1 GiB rather than native 256 MiB |
| LORD shows nothing, local node/defaults in LORDCFG | Install NODE1.DAT with CRLF, create LORD.DAT, confirm DOORSYS/FOSSIL/COM1 and D:\ |
| ANSI art but no response | Match UART vs FOSSIL, baud, drop-file path and game input conventions; some prompts require Enter |
| DOS exits but NetBBS reports crash | Read last diagnostic; game exit status and emulator status are separate; check command spelling and START.BAT |
| Door is busy | Default one-session policy; wait rather than deleting lease files |
| Web rejects raw mode | Use utf-8 or cp437; browser door mode sets the configured dimensions |
| Telnet/SSH screen too small | Enlarge the terminal to at least the configured dimensions |
| Remote connection refused/handshake rejected | Check tunnel, exact provider field convention, credentials permissions and allowlist; never disable verification to hide a TLS/SSH error |
| Native wrapper leaves children behind | Keep descendants in the owned group; daemonization, setsid, detached containers and untrusted code are outside the supervision guarantee |

No automatic host repairs are performed. A failing/unverified setup should
remain SysOp-only until its complete caller experience has been demonstrated.
