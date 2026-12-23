# Recommendations

Finding numbers refer to `FINDINGS.md`. Cost is relative: **S** one small change, **M** several files or a design choice, **L** a project. Nothing here has been implemented or approved.

## 1. Repair before the next release

| # | Do this | Who benefits | Cost and risk | How to verify |
|---|---|---|---|---|
| 1 | **Make restored nodes use their own files** (F01) | Every SysOp who ever needs a backup | S. Check every reader of `storage_path` | `F01` test; `n03` with the original gone |
| 2 | **Replace the expired test dates** (T1), add `dnspython` to the test setup (T2) | Maintainers: no release check can pass until then | S. Run the suite once a month with the clock moved a year ahead | Full suite green at two dates |
| 3 | **Store received FTN files before acknowledging them** (F02), hold what cannot be parsed (F03) | FTN and QWKnet SysOps; lost mail cannot be asked for again | M. Touches the mailer's core order | `F02`, `F03` tests; `r1`–`r4`, `r7` |
| 4 | **Close the Find leak** (F04), then removed subjects and offline packets (F11, F12) | Callers in private channels | S | `F04`, `F11`, `F12` tests |
| 5 | **Re-read board and area settings when writing** (F05) | SysOps dealing with an incident | M. Several entry points share the pattern | `F05` tests; `s09` |
| 6 | **Keep the draft until the post succeeds** (F06) | Every caller on an unreliable line | S | `s01`, `s02`, `s10` |

## 2. Next

- **Moderation by permanent identifier** (F07). S.
- **Safe file writing, and backups that check their files** (F08, F22). S to M.
- **A member list for channels in the console** (F14). Today's workaround is not documented anywhere. S to M.
- **Read the schema version under the lock** (F15). S, but review it carefully: every upgrade runs through it.
- **Strict configuration checks in every section** (F25). S. An existing file with a tolerated mistake would stop loading, so announce it.
- **Clear FTN references on deletion** (F09), **validate Linked dates** (F10), **escape QWKnet header lines** (F16), **search only unexpired content** (F13). S each.
- **Link tests that check the reason for a refusal** (T4–T6), before Link is opened publicly. M.
- **Repair or retire the Link smoke script** (T3). S.

One habit explains F02, F03, F17 and F18: numbers and archives from outside are parsed with checks that do not cover every error. The code already has the right helpers (`digits.py`, and `ftn/nodelist_feed.py` for archives). A short sweep using them would close the group.

## 3. Usability

| Item | Problem | Smallest improvement | Priority |
|---|---|---|---|
| Main menu on 24 lines (U1) | The one-line heading and **Message boards** scroll away as soon as a node has a Community | Hide descriptions when the menu does not fit, as the SysOp console already does | High: this is the classic BBS terminal |
| Registration (U3) | A rejected password costs the caller everything typed | Check the length after the first entry and keep the user name | Medium |
| First SysOp password (U2) | Five characters are accepted for the most powerful account | Use the callers' 8-character minimum | Medium |
| Deleting a co-SysOp (U5) | Troublemakers they blocked can return | State the number of blocks that will be lifted, or keep them | Medium |
| Disabled callers (U4) | Cut off without a word | One line before disconnecting | Low |
| Handbooks | See the documentation table | Correct them together; add a chat command table | Medium |

## 4. Missing essentials

Judged against what a caller or SysOp needs to use NetBBS as a BBS. Few things are missing; the feature set is broad.

- **Evidence from the primary platform.** NetBSD could not be tested here. A recorded run on NetBSD of the full suite, install, backup, restore and all four doors would be worth more than any new feature.
- **A restore that proves itself.** After item 1, a `verify` command that opens a backup, checks every file and reports what is absent would replace a long manual drill.
- **A way in for existing communities.** Import from other BBS software is already tracked as #1386 and #505. This audit supports keeping both; it found no quick substitute.

## 5. Optional

- Send UTF-8 to QWKnet hubs that accept it; emoji and CJK currently become `?`.
- A size budget for QWKnet uploads (F19), and an upper limit for door account numbers (F18).
- Apply raised channel levels to people already inside (F24), or document that they stay.

## 6. Not recommended now

- New features before section 1. The freeze is the right call, and the defects sit where features meet: backup with files, search with privacy, live sessions with changed settings.
- A rewrite of storage or access control. Each defect has a local fix.
- Opening NetBBS Link to the public. The basics work well, but T4–T6 and #83, #131 come first.

## Strengths to protect

- **Refusals explain themselves.** Starting without a SysOp, writing to someone who blocked you, replying to a deleted sender: each says what happened and what to do.
- **The level preview** shows what a caller gains or loses before a change is made.
- **Character-set detection** by asking "which of these lines looks right?" is simple and worked in every terminal tried.
- **Interruptions while typing** never damaged a half-typed line in chat.
- **Upgrades hold.** A 6.0.0 database moved 101 schema steps with nothing lost.
- **Link recovers.** After an outage and two hard kills there were no gaps or duplicates.
- **Hostile input is contained** in chat, file names, MRC and door output.
