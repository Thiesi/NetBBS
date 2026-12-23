# Issue #1625 — settings reach callers who are inside — decided and built

A decision recorded in [§16](../16-decisions.md) of the [NetBBS design](../../NetBBS-design-doc.md).

A message board, a file area or a channel is entered once and may be visited
for hours. Its settings were taken on the way in and never asked again, so a
raised level, a revoked grant or moderation switched on left whoever was
already there reading and writing as before. The resulting rule is in §5.1.

**Decision 1: a caller who no longer meets the entry rules is put out at once
(locked in).** As `/revokeaccess` does: when the SysOp saves, not at the
caller's next key. They return to the list with the reason, and unfinished
text is kept as a draft.

**Decision 2: a caller who only loses writing stays as a reader (locked in).**
Nothing is interrupted. A post or upload already under way is refused when it
is finished, its text kept.

**Decision 3: the standalone admin CLI is not polled for.** It is another
process and cannot reach a session, so its changes take effect at the caller's
next action. A level change is the exception (§4): each session's account
watcher already re-reads the account every few seconds.

Rejected alternatives:
- **Waiting for the caller to leave.** A board closed to someone stayed open to
  them for as long as they kept the line.
- **Putting everyone out on any change.** Most changes concern nobody inside,
  and a reader who may no longer post still has every right to read.
- **Asking the database every few seconds for each caller.** It costs every
  node all the time, for changes made with a tool rarely used while the node
  runs.
