# NetBBS v7.47.0

This release makes NetBBS more dependable. An independent audit of v7.46.0 and
the first complete test run on NetBSD found faults in how NetBBS keeps mail,
files, backups and access rules. Every fault that was filed as an issue is fixed
here. Of the bundled games, only Voidrunner changes, with one fix.

> [!IMPORTANT]
> **Check your configuration file before you restart.** NetBBS now refuses
> unknown settings and wrong types in every section. A file with such a mistake
> loads in v7.46.0, but v7.47.0 won't start with it. The console update to this
> release is still run by the old version, which doesn't check for this. See
> [Upgrade and rollback](#upgrade-and-rollback).

**Migrations:** the node database moves from schema 164 to 167. v7.46.0 and
earlier refuse the upgraded database, so going back means restoring a backup.

**Versions:** the Link real-time protocol stays at 4, the door API at 5 and the
bot API at 1.

## What SysOps need to do

All of this is **MANUAL**. Only the first point applies to every node.

- **Every node:** check the configuration file, as described under
  [Upgrade and rollback](#upgrade-and-rollback).
- **NetBSD and Linux, old backups:** run `chmod 700` on every backup directory
  you keep from v7.46.0 or earlier. Other local users may be able to read them.
- **NetBSD and Linux, scripts that copy backups:** run them as the account that
  makes the backups, or as root. New backups can't be read by anyone else.
- **FTN networks:** check once that each network's attach area is still the one
  you chose. If you ever deleted it, a newer file area may have taken its place,
  and NetBBS can't detect that.
- **Login blocks:** if you ever deleted the account of a SysOp who had placed
  blocks, place them again. They were lost with the account and don't come back.
- **A database file you renamed by hand:** rename its `<name>_files` directory to
  match. Otherwise callers can't download the uploaded files.
- **NetBSD, archives:** install `archivers/7-zip` to read `FILE_ID.DIZ` from LHA,
  ARJ and RAR files (#1666). pkgsrc's `p7zip` can't read any of the three.

## Access and privacy

- **Tightened settings reach callers who are already inside** (#1625). If you
  raise a level, make a channel members-only or revoke a grant, anyone who may
  no longer be there is put out at once and told why. Unfinished text is kept as
  a draft. Changes made with `python -m netbbs.admin` or arriving over the Link
  take effect at the caller's next key or chat line.
- **Find, Replies, offline packets and file links** no longer show content the
  caller couldn't open, such as lines from a members-only channel or expired
  posts (#1623).
- **Deleting a SysOp or moderator keeps what they put in place** (#1642): login
  blocks, channel bans and mutes, memberships and moderator grants. The console
  names them as, for example, "kim (deleted)".
- **Moderation acts on the item you saw** (#1626). Approving a post that a
  colleague had just rejected could publish the next, unread post instead.
- **QWKnet posts can't forge their origin** (#1632). A caller's first line could
  be read as a routing line by the next BBS.
- **Backups are private to the account that makes them** (#1668), on NetBSD and
  Linux. Copies of installed door games keep their own permissions.
- **The first SysOp's password** needs at least eight characters, like every
  caller's (#1640). Existing passwords keep working.

## Mail and networks

- **Received FTN and QWKnet mail is on disk before it is confirmed** (#1621). A
  crash or shutdown at the wrong moment could lose it. A damaged file or message
  is now held with its reason, and the rest is tossed as usual.
- **Damaged numbers and archives** from other systems no longer stop an import
  (#1622).
- **A large QWKnet backlog goes out in parts** (#1633). A packet over the hub's
  limit used to block that network's outgoing mail for good.
- **QWKnet sends UTF-8 when it has to** (#1634): only for posts that CP437 can't
  carry, such as ones with an emoji. This is on for every network. If a system
  there shows such posts garbled, set **UTF-8** to *never* in the network's
  settings.
- **Link posts with unreadable dates are refused** (#1631). One such post made a
  board page fail for every caller. Dates with a time-zone offset now expire on
  time.

## Files, backups and upgrades

- **A restored node serves its own files** (#1618). After a restore to another
  path, uploaded files couldn't be downloaded, and a renamed database lost its
  SSH host key and artwork. The update repairs the file locations on nodes that
  were already restored.
- **Verify a backup without restoring it** (#1620):
  `python -m netbbs.backup verify --from <backup>`. It lists every problem and
  changes nothing.
- **One damaged file no longer stops a backup** (#1620). It is left out, and the
  result names it. The handbook says what to do then.
- **A full disk or a crash no longer leaves a half-written file** that counts as
  complete (#1619).
- **Two processes upgrading the database at the same time no longer ruin it**
  (#1628), for example the service and `python -m netbbs.admin`.
- **Later console updates check the configuration first** (#1630). If the new
  version refuses it, the node isn't restarted and keeps running.

## For callers

- **Uploads no longer hold everyone else up** (#1663). During a Zmodem upload on
  a fast line, the rest of the node could stall for up to 600 ms in our test. It
  is now 13 ms.
- **`sz` notices a refused upload at once** (#1667) instead of waiting a minute.
- **Finished text survives a dropped line** (#1624). It stays a draft on the
  review screen until it is posted, sent or discarded. Attached files and poll
  answers aren't kept.
- **The main menu fits the screen** (#1639). At 80x24 its heading and first
  entries could scroll off the top.
- **Signup forgives a mistyped password** (#1640) and keeps the user name.
- **A disconnected caller is told why** when their account is disabled, blocked
  or deleted (#1641).
- **Votes count for the answer the caller saw** (#1627), group letters can't be
  sent twice, and a full mailbox no longer takes one letter too many.
- **MRC:** a caller entering a channel keeps their color and private-message
  choice (#1669).
- **Voidrunner v3.0.1 counts Regatta jumps across a month change** (PR #1679).
  Jumps spent in a Regatta career were forgotten when the month turned, or when
  the SysOp switched the Regatta off, so a caller could get up to a day's jumps
  back once. This was a known issue in v7.46.0. Careers need no upgrade.

## For SysOps

- **Members-only channels can be filled from the console** (#1629). The channel's
  screen has an **Entry list** (<kbd>E</kbd>). SysOps and moderators who may
  manage the members can enter without being on it, and everyone inside sees
  them come in.
- **Remote doors that hang up end normally** (#1676). If the server of an RLogin
  or BBSLink door breaks off the connection, the caller sees "Left ..." instead
  of being sent to a SysOp. A server that crashes in the middle of a game looks
  the same. The log then has a line "the connection to the remote server broke
  off".
- **SSH that can't be loaded** is no longer reported as not installed (#1664).
  The log gives the real error.
- **Handbooks:** corrected menu names, routes and command tables (#1643), and
  complete installation steps for NetBSD (#1665).

## Upgrade and rollback

Allow time for a backup, and close any open `python -m netbbs.admin` first.

**From the console:**

1. Under **Settings ▸ Update**, set <kbd>R</kbd> **Restart after install** to
   **no**.
2. Install v7.47.0. NetBBS makes a backup first.
3. **MANUAL — on the host:** check the configuration file with the new version.
   Adjust both paths to your installation:

   ```sh
   sudo -u netbbs /var/lib/netbbs/.venv/bin/python -c "from netbbs.net.nodeconfig import load_config; load_config(['--config', '/etc/netbbs/netbbs.toml'])"
   ```

   It prints nothing when the file is fine. Otherwise the last line says what to
   correct.
4. **MANUAL — on the host:** restart the service promptly, because the old
   version is running with the new files on disk.
5. Set **Restart after install** back to what it was.

**By hand:** take a backup, stop the service, install the wheel, check the
configuration file as in step 3, and start the service.

**Rollback to v7.46.0 or earlier:** stop the service, install the old wheel,
restore the backup taken before the upgrade, and start the service. Everything
callers did since then is lost.

## Known issues

- **An FTP hub that is nearly full** takes small QWKnet messages and refuses
  large ones, which are then held. The posts stay on your board.
- **Old entries whose date can't be read** show "unknown date" and never expire.
  A SysOp can delete them.
- **A power cut** can still damage the most recent upload or Link download.

## Verification boundaries

- **Full check on the release tree:** 14,371 passed and 142 skipped on Windows,
  and the same with the clock a year ahead. The timing-sensitive test and the
  Link smoke test passed too. The tests for POSIX features are among the skipped.
- **NetBSD 11.1:** the full suite ran on `4aeec2c7`: 14,504 passed, 2 failed and
  2 skipped, plus the timing-sensitive test. Both failures were faults in the
  tests; they are fixed, and those two test files pass there. The change for
  remote doors (#1676) and Voidrunner v3.0.1 came later and have not run on
  NetBSD.
- **By hand on NetBSD:** installation, running as a service, backup and restore,
  upgrades from v7.0.0 and v7.46.0, all four bundled doors, file transfers, and
  10 and 40 callers at once. Most of this was tried before the last fixes. See
  #1644.
- **Not tested:** FOSSIL doors, VM doors with hardware acceleration, NetBSD on
  real hardware, remote doors against a real provider, and being put out of a
  file area during a Zmodem transfer on a real terminal.
- **One open question:** on NetBSD, one Zmodem upload under heavy load failed
  after 60 seconds, before the upload fixes. The cause isn't proven.
