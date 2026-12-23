# Coverage matrix

Baseline `03602a92`, version 7.46.0, audited 2026-12-23.

**Dispositions**

- **Verified**: exercised in the stated scope and behaved as documented.
- **Defect**: exercised, with a confirmed problem. The rest of the row's scope worked.
- **Inspected**: code or documents read, not run by this audit.
- **Blocked**: could not be run here, with the reason.
- **Out of scope**: excluded by the assignment.

"Live" means a real session or command against the released wheel. "Suite" means the project's own tests, which passed on this baseline except where noted.

## Standalone BBS

| Area | Disposition | What was exercised | Evidence |
|---|---|---|---|
| Released package | Verified | Wheel digest matches the published one; code matches the baseline | — |
| Install and first SysOp | Verified, U2 | Clean environment, bootstrap, refusal to start without a SysOp | live |
| Sign-in and registration | Verified, U3 | Telnet, SSH, browser; wrong password; login throttle | live, `s12`, `s13` |
| Boards: read, post, reply, edit, take down | Defect F05, F06 | Two sessions editing one post; replying to a removed post | `s01`, `s06`, `s09` |
| Moderation queue | Defect F07 | Hold, approve, reject with reason, notices to the author | `s05` |
| Drafts and editors | Defect F06 | Disconnect and demotion, before and at review, both editors | `s01` |
| Mail | Defect F06, F21 | Send, notice, read receipt, block, reply to a deleted sender | `s02`, `s17` |
| Chat | Defect F04, F14, F24 | Join, private message, hidden channel, control codes, dropped caller | `s03`, `s08` |
| Files, browser transfer | Verified, F05 | 300 KB round trip, single use, hostile names, access removed after the link was made | `s04` |
| Files, Zmodem | Blocked | No `sz`/`rz` here. 7 interoperability tests skipped; the rest of the suite passes | suite |
| Find, New scan, history | Defect F04, F11, F13 | Return visit, unread counts, search | `s16` |
| Profile and preferences | Verified | Editor choice and redraw persisted across calls. Not every setting was tried | live |
| Levels, grants, staff | Defect F05, F06, F21 | Level preview, grant and revoke while in use | `s10`; staff roles inspected |
| Accounts: disable, delete | Verified, U4, U5 | Both while the caller was online with posts and mail | `s17` |
| Communities and categories | Verified, U1 | One Community created and a board placed in it | live |
| Polls | Defect F20 | Component test only | repro |
| Verified age and names, guest account, promotion | Inspected | Suite only | suite |
| Banners, welcome letter, one-liners, paging the SysOp | Inspected | Suite only; default screens seen live | suite |
| SysOp console | Verified, F14 | Users, content, channels, doors, grants, review, Link status, shutdown | live |
| Graceful shutdown | Verified | Four callers online, one writing; all warned, exit in 6.2 s | live |
| Crash and restart | Verified | Hard kill of standalone and Linked nodes; content intact | `n04`, mesh |
| Backup under activity | Verified, F22 | Command-line backup while a caller was posting; database intact | `n02` |
| Restore | Defect F01 | To a separate installation; users, posts, mail, permissions and a door career survived, files did not | `n02`, `n03` |
| Upgrade | Defect F15 | 6.0.0 filled through its own screens, then 7.46.0: schema 63 to 164 in 3.3 s, content and ownership intact. Four older releases at component level | `n01`, `n04` |
| Self-update and rollback | Inspected | The update server is an external host and was blocked on purpose | suite |
| Upgrade by hand, uninstall, service units | Inspected | — | docs |

## Terminals, transports and load

| Area | Disposition | What was exercised |
|---|---|---|
| Telnet | Verified, U1 | 80×24, 80×25 CP437, 132×50, 60×20, 40×24, `dumb` terminal; resize during a session; keys sent in bursts. The character-set question chose correctly |
| SSH | Verified | Windows OpenSSH client: password, wrong password, menus. **Not run:** key sign-in, resize, SFTP-like use |
| Browser | Verified | Chromium: sign-in, menu, narrow window, reload; no page errors. **Not run:** Firefox, Safari, a real phone, an HTTPS proxy |
| Slow reader | Verified | One caller stopped reading with 393,000 redraws requested; the other caller's response stayed at 1–5 ms |
| Load | Verified in this scope | See below |
| Windows as host | Verified | Development platform only |
| NetBSD, Linux | Blocked | Neither available here (no WSL, Docker or virtual machine). **NetBSD is the primary platform, so this is the largest gap** |
| Colour modes, screen readers | Inspected | Suite only |

**Load:** 20-core Windows 11 laptop, SQLite on local SSD, 35-second runs, each caller opening a board and posting about once every 6 seconds. Times run from key press to the finished screen, with the callers simulated on the same machine.

| Callers | Runs | Median | 95th percentile | Slowest | Errors, lost or duplicate posts |
|---|---|---|---|---|---|
| 10 | 2 | 16, 23 ms | 26, 53 ms | 30, 101 ms | none |
| 40 | 2 | 34, 22 ms | 121, 85 ms | 191, 186 ms | none |

This says nothing about small NetBSD hardware, longer runs, or a large existing database.

## Optional integrations

| Area | Disposition | What was exercised |
|---|---|---|
| Bundled doors | Verified (Windows) | Retro Trivia, Voidrunner, War Dialer, Lunar Lander: launch, leave, drop the line, return; no processes left after a drop in the runs where that could be counted |
| Door host | Defect F18 | Crash, timeout, output flood, slow reader, unread input: all contained |
| POSIX doors, DOSBox-X, VM doors | Blocked | Not available on Windows; 54 tests skipped |
| Door games themselves | Out of scope | Separate repositories |
| FTN | Defect F02, F09 | Local peer only. Encoding round trip and duplicate handling correct. Echo lists, hatching, downlinks and bounce handling barely covered |
| QWK offline mail | Defect F12, F17 | Packets built and read back |
| QWKnet | Defect F03, F16, F19 | Local hub only. Text is CP437, so emoji and CJK become `?` |
| MRC | Verified, component | 72,754 hostile lines, no failure or control character passed. **Not run:** a real MRC server |
| Chat bots | Defect F18 | `!top` with a real bot process; limits read against the API document. Model-backed answers not run |
| BBSLink, DoorParty, RLogin doors | Blocked | External services |

## NetBBS Link (experimental)

| Area | Disposition | What was exercised |
|---|---|---|
| Discovery, probation, Establish | Verified | Three private nodes on loopback |
| Linked board | Defect F10 | Carried to both peers; first posts from unknown authors held for approval; reply travelled back |
| Partition and restart | Verified | One node killed during a post, another killed before it returned; it caught up 1.3 s after restarting, no duplicates |
| Link mail | Verified | Delivered and acknowledged; the third node stored none of the text |
| Linked chat, file areas, Communities, moderator grants, relays | Inspected | Suite only |
| Trust, attestation, key change | Inspected | Suite only; no cryptographic research, as assigned |
| Managed DNS, node pages, reliable-node services | Inspected | Suite only; no registration was attempted |
| Public mesh, long-run operation, hostile peers | Blocked | Excluded by the assignment. Already tracked as #83 and #131 |

The project's own `scripts/link_quickstart_smoke_test.py` can no longer pass; see T3 in `FINDINGS.md`.
