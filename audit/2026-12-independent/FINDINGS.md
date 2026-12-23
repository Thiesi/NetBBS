# Findings

Baseline: `03602a92` (version 7.46.0). Windows 11, Python 3.12.10. Nothing here was found in the open issue list
or, for the topics searched, among closed issues. None of the proposed corrections has been applied.

**How each finding was confirmed**

- **Live**: seen through a real Telnet, browser or command-line session against the released 7.46.0 wheel.
- **Component**: reproduced by calling the product's own functions, or its mailer against a local peer.
- **Forced**: a second connection was made to act at the vulnerable moment. This proves the wrong result is possible, not how often it happens.

"Test" means a test in `regression/test_audit_findings.py` that fails on the baseline. Paths are under `src/netbbs/`.
Unless stated, confidence is high and the result was the same on every run.

| ID | Severity | Finding | Confirmed | Test |
|---|---|---|---|---|
| F01 | High | A backup restored to another directory cannot serve its uploaded files | Live | yes |
| F02 | High | FTN mail is lost after the hub was told it arrived | Component | yes |
| F03 | High | One bad field stops a QWKnet network's incoming mail, silently | Component | yes |
| F04 | High | Find shows text from chat channels the caller may not enter | Live | yes |
| F05 | High | Tightened board and file-area settings do not apply to callers already there | Live | yes |
| F06 | High | Finished text is lost at the review screen | Live | no, scenarios s01, s02, s10 |
| F07 | Medium | Approving can publish a post or file the moderator never saw | Component | yes |
| F08 | Medium | A half-written file is accepted as complete, and later blocks a restore | Component | yes |
| F09 | Medium | An FTN netmail file can land in a public area or on another caller's letter | Component | yes |
| F10 | Medium | One Linked post with an unreadable date makes a board page unopenable | Component | yes |
| F11 | Medium | "Replies to you" shows the subject of posts a moderator removed | Component | yes |
| F12 | Medium | Offline mail packets name files and areas the caller may not see | Component | yes |
| F13 | Medium | Expired posts and files stay in Find until someone opens the board | Component | yes |
| F14 | Medium | A members-only channel created in the console admits nobody, including the SysOp | Live | no, scenario s08 |
| F15 | Medium | Two processes starting together after an upgrade can ruin the database | Component | no, repro |
| F25 | Medium | `[telnet] enabled = "false"` turns Telnet on | Component | no, repro |
| F16 | Medium | A caller can forge the origin of a QWKnet post | Component | no, repro |
| F17 | Low | A damaged QWK reply packet raises an error instead of being refused | Component | no, repro |
| F18 | Low | One oversized account number from a door breaks its replies and `!top` | Component | no, repro |
| F19 | Low | A QWKnet backlog over the hub's size limit can never be sent | Component | no, repro |
| F20 | Low | A vote can be recorded for an answer the voter did not choose | Forced | no, repro |
| F21 | Low | Mailbox limits, kept letters and moderator grants can be lost to races | Forced | no, repro |
| F22 | Low | A failed backup blocks its own retry; missing files are not reported | Component | no, repro |
| F23 | Low | File clean-up can delete a file that has just been reused | Forced | no, repro |
| F24 | Low | Raising a channel's level leaves unauthorised callers inside | Component | no, repro |

---

## F01. A restored backup cannot serve its uploaded files

- **Affects:** SysOps recovering to a new machine or directory. Backup and restore, file areas, attachments.
- **Steps:** upload a file; `python -m netbbs.backup create …`; restore with `--db` in another directory; make the original directory unavailable; start the restored node and download the file. Scenarios `n02`, then `n03`.
- **Expected:** the file downloads. `docs/NetBBS-disaster-recovery-drill.md` §3 restores to `/path/to/restored/netbbs.db` and §4 has the operator verify uploaded bytes.
- **Actual:** HTTP 403, "this node no longer has that file's content". The bytes are present in the restored tree (9 files). While the original directory still exists, **the restored node silently serves the original's files**, so a drill on the same machine passes.
- **Also:** restoring under a different database file name loses the SSH host key and custom banners, because they keep the old name (component test).
- **Cause:** `files.storage_path` holds an absolute path and `restore_backup` does not rewrite it.
- **Workaround:** restore to exactly the original path, or correct `files.storage_path` by SQL.
- **Correction:** work out the path from the database location and the file's hash; ignore the stored path. Extend the restore tests to download a file with the original gone.

## F02. FTN mail is lost after the hub was told it arrived

- **Affects:** FTN networks over a password-protected link. No hostility needed; one broken upstream program or a routine shutdown is enough.
- **Expected:** design §6.8: "Nothing a session received is dropped without being held or counted".
- **Actual**, in four variants. In each the hub had received its acknowledgement and will not resend:

| Trigger | Result | Script in `repro/gateways` |
|---|---|---|
| A damaged or encrypted ZIP bundle | Every file in the session is lost, nothing held | `r1_bad_bundle.py` |
| Byte `0xFD` or a 5,000-digit number in a SEEN-BY or PATH line | That message and everything after it are lost | `r2_seenby.py`, `r2b_path.py` |
| Normal node shutdown just after the acknowledgement | The received packet is lost | `r3_shutdown.py` |
| Releasing a held packet that contains such a line | The held packet is destroyed | `r7_release_loss.py` |

- **Cause:** `ftn/bundle.py` does not catch `RuntimeError` or `zlib.error`; `ftn/message.py:286-291` uses `isdigit()` before `int()`; `ftn/exchange.py` does not isolate one file from the next; `ftn/binkp.py:576` acknowledges files held only in memory; `ftn/tosser.py:218` deletes before tossing.
- **Correction:** write each received file to the held store *before* acknowledging it and remove it only after a successful toss. That one change covers all four variants. The parser fixes are also worth making.

## F03. One bad field stops a QWKnet network, silently

- **Steps:** a hub serves a packet with `WhenWritten: 00010101000000+1400`, or a `TOREADER.EXT` line `AREA \xfd a`. `r4_qwknet_poison.py`.
- **Expected:** design §6.11: an unreadable packet "is held whole", tossing "goes message by message", "Each call's outcome is stored".
- **Actual:** every call raises an error at the same place. Later messages never arrive, the hub keeps serving the same packet, nothing is held, and the console still shows no last call and no outcome. Only the log has a traceback.
- **Cause:** `qwknet/exchange.py:246` converts the date outside its `try`; `qwk/packet.py:357,362`; `poll` records an outcome only for `TransportError`.
- **Correction:** hold a message that raises any error, always record the outcome, and use the existing `is_ascii_number`.

## F04. Find shows chat the caller may not read

- **Steps:** someone talks in a channel; the SysOp makes it members-only; a non-member is refused entry, then searches for a word used there. Scenario `s08`, roles: SysOp, level-0 caller.
- **Expected:** design `06-local-domains.md` l.1985: "search can never be a side-channel that reveals a restricted resource's existence or content".
- **Actual:** Find lists the author, channel and the first 20 characters of each matching line. Searching for further words confirms whether they were said. The same applies to channels needing a verified name and channels the caller is banned from (component test). Hidden, age-gated and level-gated channels are **not** affected.
- **Cause:** Find filters by channels the caller can *see listed* (`net/chat_flow.py:444`), not ones they may *enter*.
- **Correction:** filter by the entry rule, without consuming an invitation.

## F05. Tightened settings do not reach callers already there

- **Steps:** a caller is writing on a board; the SysOp turns moderation on, or raises the write level to 200; the caller presses Post. Scenario `s09 moderated` and `s09 level`.
- **Expected:** the new setting decides. Design 13: "re-fetch current state" inside the write.
- **Actual:** "Posted.", and the post is public. The caller was level 0. Component tests show the same for age and verified-name requirements, for uploads, and for reading after the read level is raised.
- **Not affected:** closing or hiding a board, and browser file links, which are checked again when used (live: 403).
- **Impact:** this is what a SysOp does *during* an incident, and it appears to work.
- **Cause:** `boards/posts.py:140` and `files/entries.py` trust the board or area object loaded when the caller entered.
- **Correction:** re-read the board or area inside the write transaction and on each page load.

## F06. Finished text is lost at the review screen

- **Steps:** write a post or letter, finish it with `/done` or Ctrl-O, and lose the connection while "Review" is shown. Scenarios `s01 review hangup`, `s02`.
- **Expected:** SysOp Handbook l.1091: "Text they were composing is kept as a draft". User Handbook: "Both editors keep what you have typed if the connection drops".
- **Actual:** no draft on the next call. The same happens when the SysOp changes the caller's level during review. Both editors are affected. Before `/done`, drafts survive correctly.
- **Related, worse:** if the SysOp revokes a "Read and post" grant during review, pressing Post raises an uncaught `InsufficientLevelError`, **closes the caller's connection** and loses the text (`s10`).
- **Cause:** `net/composition.py:523-529` and `net/prose_editor.py:400` delete the draft when the editor closes, not when the text is posted.
- **Correction:** delete the draft only after a successful post, send or explicit discard; treat a permission error as an ordinary refusal.

## F07. Approving can publish something the moderator never saw

- **Steps:** moderator A opens a pending post; B rejects it; another caller submits; A presses Approve. `repro/persistence/r1_approve_reuse.py`.
- **Actual:** A sees "no such post", yet the *new* submission is published. The log names the old item and author. Files behave the same.
- **Frequency:** needs two moderators and the rejected item to be the newest row.
- **Cause:** SQLite reuses the row number, and `boards/posts.py:1424` and `files/entries.py:553` match on it. Rejection uses the same key (read, not run).
- **Correction:** match on `post_id` / `file_id`, as neighbouring functions already do.

## F08. A half-written file is accepted as complete

- **Steps:** the disk fills while an FTN file is stored; the same file arrives again. `r4_partial_blob.py` (disk-full simulated).
- **Actual:** the retry "succeeds" with 500 of 2,000 bytes. Later uploads of the same content also serve the short file. Backups report success, and **restore then refuses the whole backup**.
- **Not affected:** ordinary caller uploads do not cause the damage; they use a temporary file and rename.
- **Correction:** write to a temporary file and rename; check the size before trusting an existing file; verify files when creating a backup.

## F09. An FTN netmail file can reach the wrong people

- **Actual:** (a) the private area for netmail files is deleted, a public area is created and inherits its number, and private files are then published there; (b) a letter waiting for its file is deleted, the next letter inherits its number and gets the file. `r2_attach_reuse.py`.
- **Expected:** design §6.8: held "when the network has no attach area (or it is removed…)".
- **Frequency:** rare; the deleted item must be the newest.
- **Correction:** clear both references on deletion.

## F10. One Linked post can make a board page unopenable

- **Steps:** an established peer sends a correctly signed post whose `created_at` is "not a date". `r10_dates.py`.
- **Actual:** opening that page raises `ValueError`. In addition, dates with a time-zone offset expire hours early or late.
- **Limits:** needs a faulty or hostile peer; NetBBS writes valid dates. Not run over live HTTP.
- **Cause:** the date is validated for poll votes but not for posts (`link/protocol.py` ~4477).
- **Correction:** validate on receipt, display unknown dates safely, store dates in UTC.

## F11. "Replies to you" shows removed subjects

A reply taken down or edited by a moderator keeps its original subject in New scan and Replies (`activity.py:544`). The board itself is correct. The person most likely to see it is the one it was aimed at. `repro/access/t2_replies_removed.py`. **Correction:** use the current revision and skip removed posts.

## F12. Offline packets name files the caller may not see

On screen the caller reads "A file in a file area you can't open". The QWK packet gives the file name, size and area name (`qwk/offline.py:298`). `t1_qwk_fileref.py`. Files attached to letters are also left out without a word. **Correction:** use the same access check as the reader.

## F13. Expired posts and files stay in Find

With a 30-day limit, six-year-old content is still found, and an unused file link still works, until someone opens that board or area. Contract: design §5.3. `t6_expired_find.py`, `t9_transfer_link_expired.py`. **Impact:** quiet boards keep content the SysOp believes is gone. **Correction:** apply the age limit in the search query, or sweep on a schedule.

## F14. A members-only channel admits nobody

- **Steps:** SysOp console, Content, Live chat, Create, Members-only: yes, Save. Then enter it from Chat. Scenario `s08`.
- **Actual:** "You are not authorized to enter that channel", even for its SysOp. Members are added with `/grantaccess` or `/invite`, which only work from *inside* the channel. The console offers no way to add one.
- **Workaround:** switch members-only off, enter, `/grantaccess` yourself, switch it back on.
- **Correction:** let whoever may manage members enter, or add a member list to the channel's console screen.

## F15. Two starts at once after an upgrade can ruin the database

- **Steps:** two processes open a database from 7.14.0 at the same moment. Real processes, no patching. `r12c_v7140.py 106`.
- **Actual:** one process failed to start in 25 of 25 tries. In 2 of 25 (first run) and 4 of 25 (second run) the file could not be opened again: "duplicate column name".
- **Limits:** a forced sweep of every schema version found seven that can be ruined, including the ones shipped with 6.0.0 and 7.14.0. Upgrades from 7.18 or later produced start failures but no damage.
- **When it could happen:** the service restarts while `netbbs.admin` is opened. A pre-upgrade backup recovers it.
- **Cause:** `storage/database.py:91-121` reads the version before taking the lock. **Correction:** read it again once the lock is held.

## F16. A caller can forge the origin of a QWKnet post

A body that starts `@VIA: OTHER` is stored by the hub as written on system OTHER; `@VIA: <hub id>` makes the post vanish without notice. Leading `@MSGID:` and `@REPLY:` lines are removed. Shown between two NetBBS systems only. `r6_via_spoof.py`. **Correction:** always send the origin header for local posts, and escape such lines.

## F25. A quoted "false" turns Telnet on

`[telnet] enabled = "false"` in the configuration file is accepted and **enables** the unencrypted listener. `[link] enabled = "false"` is refused with a clear message. Likewise a misspelled key in `[database]` is ignored and the node quietly opens `./netbbs.db`, although `[node]` and `[link]` refuse unknown keys. `repro/tests/toml_typos.py`; `net/nodeconfig.py:878, 1044`. **Correction:** apply the existing strict checks to every section.

## F17–F24. Lower severity

- **F17** A reply packet with a bad ZIP directory or a non-UTF-8 name raises an error (`qwk/offline.py:747`). From the code, a Zmodem caller would lose the connection; that was not run. Nothing is posted. `r5_caller_rep.py`
- **F18** A door reporting an account number of 2⁶³ or more leaves later requests unanswered, and each `!top` restarts the bot. Needs a faulty door with events enabled. `r8_door_event.py`, `test_probe_bot.py`
- **F19** 300 posts of 60 KB build a 12.9 MB upload against the hub's default 4 MB limit, and every retry builds the same one. The refusal itself was read from the code. `r10_uplink_size.py`
- **F20** If the author edits a poll's answers while the first voter is looking at them, the screen confirms one answer and stores another. `r6_poll.py`
- **F21** With the console and the separate admin tool used at the same instant, one of two grants was lost in 36 of 60 stress rounds. Delivery during a mailbox action can exceed the limit or evict a letter just marked Kept. A grant made just after a board is deleted passes to the next board. `r9_mail.py`, `r9b_stress.py`, `r11_grants.py`
- **F22** A backup that fails part-way leaves its directory, so a retry to the same path is refused. A file already missing from disk is not reported at backup or restore. `r13_backup.py`
- **F23** Clean-up running while identical content is stored again can remove it. `r5_gc.py`
- **F24** Callers already in a channel stay and can talk after its level is raised or it is made members-only. Age limits *are* applied. No document states this case, so it is a judgement. `t7_chat_live_settings.py`

---

## Usability problems (confirmed live)

| ID | Problem | Who |
|---|---|---|
| U1 | At 80×24 the main menu fits exactly for a basic caller. One Community, or the SysOp entry, adds lines and pushes the heading, and for the SysOp also **Message boards**, off the top. At 40×24 the first entries are gone for everyone. Descriptions are not dropped automatically here, though the SysOp console does so. | Anyone on a classic terminal |
| U2 | The first SysOp password has no minimum length (5 characters accepted). Callers need 8. | New SysOps |
| U3 | Registration reports a too-short password only after asking for it twice, then discards the user name as well. Three slips end the call. | New callers |
| U4 | A disabled caller is cut off with no explanation. | Callers |
| U5 | Deleting a co-SysOp's account silently lifts every block that person placed. The confirmation mentions only entries "tied to this account". The behaviour is deliberate; the missing warning is the problem. `r8_delete_sysop.py` | SysOps |
| U6 | Cosmetic: console descriptions are cut in mid-phrase at 80 columns; long update errors are clipped; Profile shows a technical "Transport report" line. | All |

## Problems in the tests and release checks

| ID | Severity | Problem | How confirmed |
|---|---|---|---|
| T1 | High for releases | **The prescribed full test run fails today.** 19 tests contain dates that have now passed. With the clock set to 2026-11-28 the same 19 pass; set to 2026-12-23 they fail. Five more fail later: four from 2033, one from 2038. The product is not at fault. List: `evidence/baseline-failures.txt` | Run |
| T2 | Medium | Following the developer setup (`.[dev]`), the full run stops while collecting tests, because `dnspython` is missing (6 modules) | Run |
| T3 | Medium | `scripts/link_quickstart_smoke_test.py`, which the Developer Handbook offers as the end-to-end Link check, cannot pass. It waits for `identity 'node-a':`; the node now logs `identity for 'node-a':`. Later steps also expect old menus | Run; later steps read |
| T4 | Medium | **Forged home node on Link mail is untested.** With the guard at `link/protocol.py:5229` removed, all 204 tests in `test_link_protocol.py` pass and the forged letter is accepted. The product is correct today | Run twice |
| T5 | Medium | **Refusal of blocked live peers is untested.** With `link/transport.py:1854` disabled, `test_link_transport.py` shows no new failure. The test meant to cover it (`:743`) passes even without setting the quarantine | Run twice |
| T6 | Medium | Ten further trust-policy refusals in the Link server can be disabled together without a new failure. `test_link_inventory_auth.py:118` passes for an unrelated reason (a stale clock) | Run once |
| T7 | Low | Five console tests in `test_admin_flow.py` (:853, :6795, :6823, :6848, :7541) type into fields that never open, so they test nothing | Run once |
| T8 | Low | Several tests depend on a short temporary path: `test_backup_schedule.py:586`, `test_link_key_rotation.py:351, 487` | Run once |
| T9 | Low | `test_list_rule_width.py::test_a_narrow_file_lists_rows_fit_the_terminal` is flaky on Windows: 14 of 20 repeats had a failure. Files created in the same clock tick are listed in random order, and the test assumes upload order. With distinct times the order was always right | Run, cause confirmed |

**A common cause of T4 and T6** is `pytest.raises(LinkProtocolError)` without checking the message; it occurs 54 times in one file.

Automated guard removal gives a fair overall picture: of 1,056 checks switched off one at a time in 47 modules, tests noticed 900. 147 went unnoticed, and most of those examined were redundant or performance checks. This ran against part of the suite, so it is an indication, not a score.

**Untested refusals worth adding:** voting on a poll without the required age or verified name; posting to a closed or hidden board; a pending account signing in with a key; a blocked user using a private file link.

## Documentation errors

| Where (under `docs/`) | Problem |
|---|---|
| `NetBBS-Developer-Handbook.md:39` | Says door API 4; the code and the handbook's own table say 5 |
| `NetBBS-Developer-Handbook.md:641-652` | The HTTP route table omits three live Link routes |
| `NetBBS-Developer-Handbook.md:949`, design §13 l.979 | "Network & login limits" is now "Operating limits" |
| `NetBBS-SysOp-Handbook.md:1164, 3922` | "Moderation (n)" is called "[A]pprovals (n)" |
| `NetBBS-SysOp-Handbook.md:1676` | Says `/dm` between nodes is unavailable; it has shipped |
| `NetBBS-SysOp-Handbook.md:4404` | Documents N, P and S as paging and search keys; they are now `<`, `>` and `/` |
| `NetBBS-SysOp-Handbook.md:12-27` | Contents omit "Chat bot policy" |
| `NetBBS-door-guide.md:449` | Says backups cannot be scheduled; they can |
| `NetBBS-door-guide.md:39`, `examples/README.md` | Outdated Voidrunner save location; the examples also omit Lunar Lander |
| `NetBBS-door-guide.md:205, 208, 997, 1103` | Four old menu names |
| `NetBBS-door-guide.md:1886` | Sends readers to an operator guide that is now only a pointer page |
| Both handbooks | 12 chat commands appear only in `/help`, including `/kick`, `/whois` and `/grantaccess`, the one F14 depends on |

Apart from these, no link or anchor was broken and every TOML example loads.

## Not confirmed

From reading only; listed so they are not mistaken for results.

- A remote BinkP `M_GET` with a non-ASCII digit may drop the session's received files (`ftn/binkp.py:664`).
- A disk error while tossing FTN mail may lose the session as in F02.
- Over FTP, a QWKnet hub counts a packet as delivered once fetched, so a crash before tossing loses it.
- A group letter might be sent twice, because the duplicate check is outside the transaction.
- A crash while deleting a board could leave a "deleted" log entry for a board that still exists.
- `/join` words its refusal differently for hidden and unknown channels, which reveals that a hidden one exists.
