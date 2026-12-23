# Deployment and integration examples

Start with the [SysOp handbook](../docs/NetBBS-SysOp-Handbook.md) for
installation and operation, or the
[developer handbook](../docs/NetBBS-Developer-Handbook.md) for integration.

## Service examples

- [netbbs.rc](netbbs.rc): NetBSD rc.d, the primary platform.
- [netbbs.service](netbbs.service): Linux systemd.

Both use a dedicated service account, state under `/var/lib/netbbs`, and
`/etc/netbbs/netbbs.toml`. Take these files from your release's **Source code**
archive on GitHub, or from its tag. Neither the wheel nor the
`netbbs-VERSION.tar.gz` file beside it contains `examples/`.

**MANUAL — on the host:** create the account/directories, install the official
GitHub-release wheel with the required extras, adjust the example, and install
it with your service manager. NetBBS itself is not distributed through PyPI or
pkgsrc. Follow the handbook's exact release-wheel installation commands.

The Linux unit restarts on failure, and on exit status 75, which a node uses
after installing a release from **Settings ▸ Update** so that it comes back as
the new version. NetBSD rc.d starts, stops, and reports status but does not
continuously supervise/restart a crashed node, so an install there stops after
the install step and you restart the service yourself. The NetBSD account
needs a Bourne-compatible login shell for the supplied `su` launch.
Confirm both service status and a real login after installation.

The bundled games keep their data beside the node database, so a backup
started from another account finds it too. If you moved Voidrunner's careers
with `VOIDRUNNER_SAVE_DIR`, the node records where, and a backup reads that.
On Linux, extend the unit's writable-path allowance if games/state live outside
the default directory.

## Artwork

Welcome, masthead, logoff, registration, and resource-screen presets are installed
package data under `netbbs.net.banner_presets`. Choose the corresponding
**Settings** screen and **Gallery**, preview a preset, then apply it.
Use the screen's **Open editor** to change it. There is no need to copy examples
out of this repository into a wheel installation.

## Doors

The installed Gallery contains **Retro Trivia**, **Voidrunner**, **War Dialer**,
and **Lunar Lander**. Open **Content ▸ Doors ▸ Gallery** in the SysOp console, choose a game, review the registration
draft, and Save. Callers find the registered door under **Games** on the
main menu, or in its Community.

For third-party applications, see the
[door setup guide](../docs/NetBBS-door-guide.md) and
[developer contract](../docs/NetBBS-Developer-Handbook.md#developing-a-native-door).
The compatibility templates are installed from
[src/netbbs/doors/presets](../src/netbbs/doors/presets); each registration must
use paths and settings appropriate to the host and game version.

Doors run under the service account. Resource ceilings and process cleanup
do not isolate them from that account's files or network. Install trusted code,
put persistent state outside the disposable launch directory, and document
the game's own backup and concurrency requirements.

- Retro Trivia creates a fresh question round each launch.
- Voidrunner retains per-player careers and scores beside the node database unless overridden.
- War Dialer retains a shared world beside the node database unless overridden.
- Lunar Lander retains each pilot's best landings beside the node database.

Use separate game data for independent BBS nodes, even when they share an OS
account. The [backup procedure](../docs/NetBBS-SysOp-Handbook.md#state-backup-and-recovery)
and game-specific guide describe what is captured automatically and what must
be preserved separately.
