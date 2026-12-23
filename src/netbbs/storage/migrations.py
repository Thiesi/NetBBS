"""
Schema migrations, applied in order and tracked via `PRAGMA user_version`.

This follows the first attempt's actual approach (design doc
sign-off notes) rather than a separate migrations-tracking table — one
integer pragma is enough to know how far a given database has been
migrated, and SQLite persists it for free.

Rule: never edit an already-shipped migration's SQL after it has been
released to any deployed node. Add a new migration instead — the same
discipline as any other schema-versioned system (Rails, Django, etc.).
Editing a shipped migration in place means nodes that already ran it and
nodes that haven't yet disagree about what version N actually means.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    description: str
    sql: str


MIGRATIONS = [
    Migration(
        description="Initial schema: users table for local BBS accounts.",
        sql="""
        CREATE TABLE users (
            id              INTEGER PRIMARY KEY,
            username        TEXT NOT NULL UNIQUE,

            -- Design doc §5: both password and keypair login are
            -- supported, and either may be used alone or together.
            password_hash   TEXT,
            public_key      TEXT,   -- base64-encoded raw Ed25519 public key
            fingerprint     TEXT UNIQUE,  -- derived from public_key; see
                                           -- netbbs.identity.fingerprint_from_verify_key

            user_level      INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT NOT NULL,
            last_login_at   TEXT,

            CHECK (password_hash IS NOT NULL OR public_key IS NOT NULL),
            -- fingerprint must be present exactly when public_key is —
            -- it's a derived value, not independently settable.
            CHECK ((public_key IS NULL) = (fingerprint IS NULL))
        );

        CREATE INDEX idx_users_fingerprint ON users(fingerprint);
        """,
    ),
    Migration(
        description="Message boards and posts, with content-addressed IDs.",
        sql="""
        CREATE TABLE boards (
            id                       INTEGER PRIMARY KEY,
            -- Content-addressed (design doc §7) — see
            -- netbbs.boards.content_id. Computed now, ahead of any
            -- actual Link networking, specifically so a board doesn't
            -- need its ID scheme migrated when it later becomes Linked.
            board_id                 TEXT NOT NULL UNIQUE,
            name                     TEXT NOT NULL UNIQUE,
            description              TEXT,
            -- Nullable: no node identity is loaded/available at runtime
            -- yet (that's Phase 3 work). Populated once that exists.
            origin_node_fingerprint  TEXT,
            -- Simple coarse level-gate for Phase 1. The richer §13
            -- moderator/permission model (named read/write/edit/delete/
            -- approve grants) is Phase 2 scope and layers on top of
            -- this, rather than replacing it.
            min_read_level           INTEGER NOT NULL DEFAULT 0,
            min_write_level          INTEGER NOT NULL DEFAULT 0,
            created_at               TEXT NOT NULL
        );

        CREATE INDEX idx_boards_board_id ON boards(board_id);

        CREATE TABLE posts (
            id                  INTEGER PRIMARY KEY,
            post_id             TEXT NOT NULL UNIQUE,
            board_id            INTEGER NOT NULL REFERENCES boards(id),
            -- Content-addressed reference to the post being replied to,
            -- forming the DAG structure design doc §7 describes — even
            -- though there's no actual DAG sync yet, the parent-pointer
            -- shape is already correct.
            parent_post_id      TEXT REFERENCES posts(post_id),
            author_user_id      INTEGER NOT NULL REFERENCES users(id),
            -- Denormalized username at post time, so history still reads
            -- correctly even if the account is later renamed or removed.
            author_label        TEXT NOT NULL,
            -- Nullable: only present if the author has a keypair. A
            -- password-only user's posts are still fully valid — see
            -- the node-vouching decision in the design doc's phasing
            -- sign-off notes.
            author_fingerprint  TEXT,
            subject             TEXT NOT NULL,
            body                TEXT NOT NULL,
            created_at          TEXT NOT NULL
        );

        CREATE INDEX idx_posts_board_id ON posts(board_id);
        """,
    ),
    Migration(
        description="Node-wide configuration key-value store.",
        sql="""
        CREATE TABLE node_config (
            key    TEXT PRIMARY KEY,
            value  TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description="Chat channels (real-time messages are not persisted — "
        "see netbbs.chat.hub).",
        sql="""
        CREATE TABLE channels (
            id          INTEGER PRIMARY KEY,
            -- Content-addressed (design doc §7), same reasoning as
            -- boards.board_id — ready for NetBBS Link Channels later
            -- without needing an ID-scheme migration.
            channel_id  TEXT NOT NULL UNIQUE,
            name        TEXT NOT NULL UNIQUE,
            description TEXT,
            -- Single threshold, not a read/write pair like boards —
            -- chat access has no meaningful read/write split.
            min_level   INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description="Local blocklist — moderation stub, pre-dates the full "
        "reputation system (design doc §6/§13/§15).",
        sql="""
        CREATE TABLE blocklist (
            id                  INTEGER PRIMARY KEY,
            -- Exactly one of these two is set. Fingerprint-based entries
            -- are the form design doc §15's Phase 3 extends to remote
            -- nodes/users once the Link exists ("the local blocklist
            -- mechanism from Phase 1, extended to remote nodes/
            -- traffic"). local_user_id exists specifically for
            -- password-only local accounts, which have no fingerprint to
            -- block by.
            fingerprint         TEXT,
            local_user_id       INTEGER REFERENCES users(id),
            reason              TEXT,
            blocked_by_user_id  INTEGER NOT NULL REFERENCES users(id),
            created_at          TEXT NOT NULL,

            CHECK ((fingerprint IS NOT NULL) != (local_user_id IS NOT NULL))
        );

        CREATE UNIQUE INDEX idx_blocklist_fingerprint
            ON blocklist(fingerprint) WHERE fingerprint IS NOT NULL;
        CREATE UNIQUE INDEX idx_blocklist_local_user_id
            ON blocklist(local_user_id) WHERE local_user_id IS NOT NULL;
        """,
    ),
    Migration(
        description="Board categories — two levels max (a category with a "
        "parent cannot itself have children), enforced in application "
        "code in netbbs.boards.categories rather than here, since SQLite "
        "can't express a self-join depth constraint as a CHECK.",
        sql="""
        CREATE TABLE board_categories (
            id                  INTEGER PRIMARY KEY,
            name                TEXT NOT NULL UNIQUE,
            description         TEXT,
            parent_category_id  INTEGER REFERENCES board_categories(id),
            created_at          TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description="Board pinning and categorization — a board can "
        "optionally belong to a category, and be pinned to always sort "
        "first regardless of chosen sort order.",
        sql="""
        ALTER TABLE boards ADD COLUMN category_id INTEGER REFERENCES board_categories(id);
        ALTER TABLE boards ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description="Channel categories — same two-level design as board "
        "categories, kept as a separate table rather than one shared "
        "polymorphic table, consistent with boards and channels already "
        "being fully independent subsystems elsewhere in the schema.",
        sql="""
        CREATE TABLE channel_categories (
            id                  INTEGER PRIMARY KEY,
            name                TEXT NOT NULL UNIQUE,
            description         TEXT,
            parent_category_id  INTEGER REFERENCES channel_categories(id),
            created_at          TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description="Channel pinning and categorization, mirroring boards.",
        sql="""
        ALTER TABLE channels ADD COLUMN category_id INTEGER REFERENCES channel_categories(id);
        ALTER TABLE channels ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description="Bounded, disk-backed chat scrollback (design doc) "
        "— solves a channel looking empty after a local node "
        "restart, not the separate/harder Link catch-up question, which "
        "stays explicitly deferred. Join/leave events are stored "
        "alongside messages (kind discriminator) so a replayed scrollback "
        "reads coherently instead of showing messages from participants "
        "with no record of them ever being present.",
        sql="""
        CREATE TABLE channel_messages (
            id                  INTEGER PRIMARY KEY,
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            kind                TEXT NOT NULL CHECK (kind IN ('message', 'join', 'leave')),
            author_label        TEXT NOT NULL,
            -- Nullable: same reasoning as posts.author_fingerprint — only
            -- present if the author has a keypair.
            author_fingerprint  TEXT,
            -- Required for kind='message', NULL for 'join'/'leave' — the
            -- kind itself carries the whole meaning of a presence event
            -- (see netbbs.chat.scrollback), enforced in application code
            -- rather than a CHECK, since SQLite can't easily express
            -- "NULL iff kind != 'message'" alongside the kind allowlist
            -- above without a much messier combined CHECK.
            body                TEXT,
            created_at          TEXT NOT NULL
        );

        CREATE INDEX idx_channel_messages_channel_id ON channel_messages(channel_id, id);
        """,
    ),
    Migration(
        description="File areas (design doc §1 terminology: 'area' always "
        "means file area, never 'board'; §9). Categories/pinning/sort "
        "order are included from the start, unlike boards/channels (which "
        "got them retrofitted later) — same anti-retrofit reasoning "
        "as building level-gating plumbing early (§13).",
        sql="""
        CREATE TABLE file_area_categories (
            id                  INTEGER PRIMARY KEY,
            name                TEXT NOT NULL UNIQUE,
            description         TEXT,
            parent_category_id  INTEGER REFERENCES file_area_categories(id),
            created_at          TEXT NOT NULL
        );

        CREATE TABLE file_areas (
            id                       INTEGER PRIMARY KEY,
            -- Content-addressed (design doc §7), same reasoning as
            -- boards.board_id/channels.channel_id.
            area_id                  TEXT NOT NULL UNIQUE,
            name                     TEXT NOT NULL UNIQUE,
            description              TEXT,
            -- Nullable, populated once node identity exists at runtime
            -- (Phase 3) — same as boards.origin_node_fingerprint.
            origin_node_fingerprint  TEXT,
            min_read_level           INTEGER NOT NULL DEFAULT 0,
            min_write_level          INTEGER NOT NULL DEFAULT 0,
            category_id              INTEGER REFERENCES file_area_categories(id),
            pinned                   INTEGER NOT NULL DEFAULT 0,
            created_at               TEXT NOT NULL
        );

        CREATE INDEX idx_file_areas_area_id ON file_areas(area_id);

        CREATE TABLE files (
            id                    INTEGER PRIMARY KEY,
            -- Content-addressed (design doc §7) from metadata *and* the
            -- uploaded bytes' sha256 -- see netbbs.files.entries.
            file_id               TEXT NOT NULL UNIQUE,
            area_id               INTEGER NOT NULL REFERENCES file_areas(id),
            filename              TEXT NOT NULL,
            description           TEXT,
            size_bytes            INTEGER NOT NULL,
            sha256                TEXT NOT NULL,
            -- Filesystem path bytes are actually stored at (see
            -- netbbs.files.storage) -- not a DB blob, keeping the
            -- database itself small and letting the filesystem handle
            -- what it already does well.
            storage_path          TEXT NOT NULL,
            uploader_user_id      INTEGER NOT NULL REFERENCES users(id),
            -- Denormalized, same reasoning as posts.author_label: history
            -- still reads correctly even if the account is later renamed
            -- or removed.
            uploader_label        TEXT NOT NULL,
            uploader_fingerprint  TEXT,
            created_at            TEXT NOT NULL
        );

        CREATE INDEX idx_files_area_id ON files(area_id);
        """,
    ),
    Migration(
        description=(
            "Composite index matching the paginated post-listing query pattern "
            "(design doc, issue #10)."
        ),
        sql="""
        -- netbbs.boards.posts.list_posts_page orders/filters by exactly
        -- (board_id, created_at, post_id) -- this index lets SQLite
        -- satisfy that with an index range scan instead of a full table
        -- scan + sort. Deliberately left idx_posts_board_id (an earlier
        -- migration) in place rather than dropping it in this same
        -- migration: this composite index's leading column already
        -- makes the single-column one redundant for query planning, but
        -- dropping a shipped index is its own separate, non-urgent
        -- cleanup with no user-visible benefit at this project's
        -- declared scale (design doc §14) -- not worth bundling into a
        -- migration whose actual point is adding the new index.
        CREATE INDEX idx_posts_board_id_created_at_post_id
            ON posts(board_id, created_at, post_id);
        """,
    ),
    Migration(
        description=(
            "Composite index matching the paginated file-listing query pattern "
            "(design doc, issue #10's file-area follow-up)."
        ),
        sql="""
        -- Same reasoning as the posts composite index directly above:
        -- netbbs.files.entries.list_files_page orders/filters by
        -- exactly (area_id, created_at, file_id). idx_files_area_id
        -- (an earlier migration) deliberately left in place for the same
        -- reason idx_posts_board_id was -- redundant for query planning
        -- once this composite index exists, but dropping a shipped
        -- index is its own separate, non-urgent cleanup.
        CREATE INDEX idx_files_area_id_created_at_file_id
            ON files(area_id, created_at, file_id);
        """,
    ),
    Migration(
        description=(
            "Moderator grants (design doc §13): the "
            "read/write/edit/delete/approve (boards/file areas) and "
            "edit/moderate/manage_members (channels) permission model, "
            "plus a generic moderation-action audit log shared by grants "
            "now and mute/ban/kick/approve once those exist."
        ),
        sql="""
        CREATE TABLE moderator_grants (
            id                  INTEGER PRIMARY KEY,
            user_id             INTEGER NOT NULL REFERENCES users(id),
            object_type         TEXT NOT NULL CHECK (object_type IN ('board', 'file_area', 'channel')),
            -- NULL = local-blanket grant over every local object of
            -- object_type (design doc §13's three moderator scope
            -- tiers). Link-blanket ("global") is Phase 6 scope and
            -- deliberately not modeled by a third sentinel here --
            -- see netbbs.moderation.roles' module docstring.
            object_id           INTEGER,
            -- Bitmask over netbbs.moderation.roles.BoardPermission or
            -- ChannelPermission, chosen by object_type. A single
            -- integer column rather than one row per permission, per
            -- §13's own "settable individually or combined" phrasing
            -- (design doc).
            permissions         INTEGER NOT NULL,
            granted_by_user_id  INTEGER NOT NULL REFERENCES users(id),
            created_at          TEXT NOT NULL
        );

        -- Two partial unique indexes rather than one compound UNIQUE,
        -- same reasoning as the blocklist table above: SQLite's
        -- UNIQUE treats every NULL as distinct, so a single
        -- UNIQUE(user_id, object_type, object_id) would not stop the
        -- same user from getting two separate local-blanket
        -- (object_id IS NULL) grant rows for the same object_type.
        CREATE UNIQUE INDEX idx_moderator_grants_per_object
            ON moderator_grants(user_id, object_type, object_id)
            WHERE object_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_moderator_grants_blanket
            ON moderator_grants(user_id, object_type)
            WHERE object_id IS NULL;
        CREATE INDEX idx_moderator_grants_object
            ON moderator_grants(object_type, object_id);

        CREATE TABLE moderation_log (
            id                INTEGER PRIMARY KEY,
            actor_user_id     INTEGER NOT NULL REFERENCES users(id),
            -- Free-text action label ("grant", "revoke", and later
            -- "mute"/"ban"/"kick"/"approve"/etc.) rather than a
            -- CHECK-constrained allowlist -- this table is
            -- deliberately generic so future action types reuse it
            -- without a schema change, and a CHECK would need editing
            -- a shipped migration (disallowed per this file's own
            -- module docstring) every time a new action type is added.
            action            TEXT NOT NULL,
            object_type       TEXT,
            object_id         INTEGER,
            target_user_id    INTEGER REFERENCES users(id),
            detail            TEXT,
            created_at        TEXT NOT NULL
        );

        CREATE INDEX idx_moderation_log_object ON moderation_log(object_type, object_id, created_at);
        CREATE INDEX idx_moderation_log_target_user ON moderation_log(target_user_id, created_at);
        """,
    ),
    Migration(
        description=(
            "Moderated-board approval flow and the post maintenance/"
            "expiry state machine (design doc §13/§15). Boards "
            "gain a moderated flag and a per-board max post age; posts "
            "gain an approval/expiry status plus independent pin and "
            "exempt-from-expiry flags."
        ),
        sql="""
        -- Whether new posts on this board need moderator approval
        -- (netbbs.moderation.roles.BoardPermission.APPROVE) before
        -- other users can see them, and this board's own maximum post
        -- age (NULL = retain indefinitely, matching design doc §13's
        -- own "default: retain indefinitely" phrasing). The grace
        -- period between a post expiring and actually being deleted
        -- is deliberately a single node-wide default (see
        -- netbbs.config) rather than a per-board column -- nothing in
        -- the design doc asks for per-board control over it.
        ALTER TABLE boards ADD COLUMN moderated INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE boards ADD COLUMN max_post_age_days INTEGER;

        -- 'pending' posts are only visible to their author and to
        -- users holding APPROVE on this board (see
        -- netbbs.boards.posts.list_pending_posts); 'expired' posts are
        -- delisted from normal browsing (list_posts_page) but still
        -- individually reachable (reply-parent lookup, direct-by-ID)
        -- until the grace period elapses and the row is actually
        -- deleted -- there is no 'deleted' status value because that
        -- state is the row's absence, not a value it holds.
        --
        -- pinned here is a different concept from boards.pinned
        -- (which board sorts first in the board list) -- this is
        -- post-level, sorting a post first within its own board's
        -- listing. pinned and exempt_from_expiry are independent
        -- flags (design doc §13 lists "exempt... and pin..." as two
        -- separate moderator actions), both gated by the same `edit`
        -- permission bit per the existing pin/exempt sign-off note.
        ALTER TABLE posts ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'
            CHECK (status IN ('pending', 'approved', 'expired'));
        ALTER TABLE posts ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE posts ADD COLUMN exempt_from_expiry INTEGER NOT NULL DEFAULT 0;

        -- Supports list_posts_page's new `status = 'approved'` filter
        -- (a plain equality, not an OR, so this stays a clean index
        -- range scan) as well as the expiry sweep's own board-scoped
        -- UPDATE/DELETE statements.
        CREATE INDEX idx_posts_board_id_status_created_at_post_id
            ON posts(board_id, status, created_at, post_id);
        """,
    ),
    Migration(
        description=(
            "File-area mirror of the board/post moderation "
            "lifecycle (design doc §13/§15): moderated-area "
            "approval flow and the file maintenance/expiry state "
            "machine, structurally identical to boards/posts."
        ),
        sql="""
        -- Mirrors boards.moderated/boards.max_post_age_days exactly --
        -- see that migration's comments for the full reasoning, not
        -- repeated here. Named max_file_age_days rather than
        -- max_post_age_days for this table -- "post" doesn't fit a
        -- file the way it fits a board entry, even though design doc
        -- §13 itself loosely says "post age" for both.
        ALTER TABLE file_areas ADD COLUMN moderated INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE file_areas ADD COLUMN max_file_age_days INTEGER;

        -- Mirrors posts.status/posts.pinned/posts.exempt_from_expiry
        -- exactly -- see that migration's comments for the full
        -- reasoning, not repeated here. files.pinned is a distinct
        -- concept from file_areas.pinned, same as posts.pinned vs.
        -- boards.pinned.
        ALTER TABLE files ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'
            CHECK (status IN ('pending', 'approved', 'expired'));
        ALTER TABLE files ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE files ADD COLUMN exempt_from_expiry INTEGER NOT NULL DEFAULT 0;

        CREATE INDEX idx_files_area_id_status_created_at_file_id
            ON files(area_id, status, created_at, file_id);
        """,
    ),
    Migration(
        description=(
            "Chat channel moderation restrictions -- mute/ban (design "
            "doc §13), gated by "
            "netbbs.moderation.roles.ChannelPermission.MODERATE. Also "
            "widens channel_messages.kind's CHECK constraint to admit "
            "the five new scrollback event kinds mute/ban/kick land."
        ),
        sql="""
        -- SQLite has no ALTER TABLE to change a CHECK constraint in
        -- place, so this is the standard rebuild: new table with the
        -- widened CHECK, copy every row across, drop the old table,
        -- rename the new one into place, recreate its index. Nothing
        -- else has a foreign key pointing *into* channel_messages, so
        -- this is safe with PRAGMA foreign_keys = ON.
        CREATE TABLE channel_messages_new (
            id                  INTEGER PRIMARY KEY,
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            kind                TEXT NOT NULL CHECK (
                kind IN ('message', 'join', 'leave', 'mute', 'unmute', 'ban', 'unban', 'kick')
            ),
            author_label        TEXT NOT NULL,
            author_fingerprint  TEXT,
            body                TEXT,
            created_at          TEXT NOT NULL
        );

        INSERT INTO channel_messages_new
            SELECT id, channel_id, kind, author_label, author_fingerprint, body, created_at
            FROM channel_messages;

        DROP TABLE channel_messages;

        ALTER TABLE channel_messages_new RENAME TO channel_messages;

        CREATE INDEX idx_channel_messages_channel_id ON channel_messages(channel_id, id);

        -- One table for both mute and ban, discriminated by kind --
        -- mirrors the channel_messages kind-discriminator precedent:
        -- mute and ban are structurally identical (same duration/
        -- expiry shape, same "is there a live, non-expired row for
        -- (channel, user)" check). Unlike moderator_grants'
        -- object_id, none of these three key columns are nullable, so
        -- a single UNIQUE constraint is sufficient here -- no need
        -- for that table's two-partial-index workaround.
        CREATE TABLE channel_restrictions (
            id                   INTEGER PRIMARY KEY,
            channel_id           INTEGER NOT NULL REFERENCES channels(id),
            user_id              INTEGER NOT NULL REFERENCES users(id),
            kind                 TEXT NOT NULL CHECK (kind IN ('mute', 'ban')),
            -- NULL = indefinite (design doc §13: "no argument = indefinite").
            expires_at           TEXT,
            imposed_by_user_id   INTEGER NOT NULL REFERENCES users(id),
            reason               TEXT,
            created_at           TEXT NOT NULL,

            UNIQUE (channel_id, user_id, kind)
        );

        CREATE INDEX idx_channel_restrictions_lookup
            ON channel_restrictions(channel_id, user_id, kind);
        """,
    ),
    Migration(
        description=(
            "Generic per-user preference store (design doc §13) -- a "
            "per-user mirror of node_config, backing the "
            "vCard bio/visibility fields now and any future per-user "
            "setting (e.g. a per-user chat timestamp preference) "
            "without needing its own storage mechanism."
        ),
        sql="""
        CREATE TABLE user_preferences (
            user_id  INTEGER NOT NULL REFERENCES users(id),
            key      TEXT NOT NULL,
            value    TEXT NOT NULL,
            PRIMARY KEY (user_id, key)
        );
        """,
    ),
    Migration(
        description=(
            "Widens channel_messages.kind's CHECK constraint again to "
            "admit 'action' (/me, design doc) -- same "
            "standard SQLite table-rebuild as the previous widening, "
            "since there's still no ALTER TABLE for changing a CHECK "
            "in place. Deliberately widened only for what this "
            "migration needs, not speculatively for /nick's not-yet-designed "
            "event kind too."
        ),
        sql="""
        CREATE TABLE channel_messages_new (
            id                  INTEGER PRIMARY KEY,
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            kind                TEXT NOT NULL CHECK (
                kind IN ('message', 'join', 'leave', 'mute', 'unmute', 'ban', 'unban', 'kick', 'action')
            ),
            author_label        TEXT NOT NULL,
            author_fingerprint  TEXT,
            body                TEXT,
            created_at          TEXT NOT NULL
        );

        INSERT INTO channel_messages_new
            SELECT id, channel_id, kind, author_label, author_fingerprint, body, created_at
            FROM channel_messages;

        DROP TABLE channel_messages;

        ALTER TABLE channel_messages_new RENAME TO channel_messages;

        CREATE INDEX idx_channel_messages_channel_id ON channel_messages(channel_id, id);
        """,
    ),
    Migration(
        description=(
            "Widens channel_messages.kind's CHECK constraint again to "
            "admit 'nick' (/nick, design doc) -- same "
            "standard SQLite table-rebuild pattern as the earlier widenings."
        ),
        sql="""
        CREATE TABLE channel_messages_new (
            id                  INTEGER PRIMARY KEY,
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            kind                TEXT NOT NULL CHECK (
                kind IN (
                    'message', 'join', 'leave', 'mute', 'unmute', 'ban', 'unban', 'kick',
                    'action', 'nick'
                )
            ),
            author_label        TEXT NOT NULL,
            author_fingerprint  TEXT,
            body                TEXT,
            created_at          TEXT NOT NULL
        );

        INSERT INTO channel_messages_new
            SELECT id, channel_id, kind, author_label, author_fingerprint, body, created_at
            FROM channel_messages;

        DROP TABLE channel_messages;

        ALTER TABLE channel_messages_new RENAME TO channel_messages;

        CREATE INDEX idx_channel_messages_channel_id ON channel_messages(channel_id, id);
        """,
    ),
    Migration(
        description=(
            "Adds channels.topic (design doc §8) -- a moderator-editable /topic, distinct from "
            "the existing description column (a creation-time blurb "
            "shown in listings, never edited afterward). Nullable, no "
            "default: a channel starts with no topic set."
        ),
        sql="""
        ALTER TABLE channels ADD COLUMN topic TEXT;
        """,
    ),
    Migration(
        description=(
            "Adds invite-only/hidden channel support (design doc §8): channels.hidden "
            "and channels.members_only are independent axes (a "
            "members_only-but-not-hidden channel still appears in "
            "listings -- 'hidden + open is obscurity, not access "
            "control'), channels.allow_member_invites "
            "is the opt-in described in the design doc. All three "
            "default to 0 (off) -- an existing channel's behavior is "
            "unchanged unless a moderator explicitly opts in. "
            "channel_members is persistent membership -- deliberately "
            "its own table rather than folded into moderator_grants: "
            "membership is access/visibility eligibility, not a "
            "permission bit. channel_invitations tracks the invite-then-"
            "accept flow separately from that direct-grant path; expiry "
            "follows channel_restrictions' precedent (filter at check "
            "time via expires_at, no sweep-on-access needed) rather "
            "than posts/files' sweep-and-delete pattern -- an "
            "invitation row isn't storage anyone needs reclaimed the "
            "way expired content is, it just needs to stop granting "
            "access once past its expiry."
        ),
        sql="""
        ALTER TABLE channels ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE channels ADD COLUMN members_only INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE channels ADD COLUMN allow_member_invites INTEGER NOT NULL DEFAULT 0;

        CREATE TABLE channel_members (
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            user_id             INTEGER NOT NULL REFERENCES users(id),
            granted_by_user_id  INTEGER NOT NULL REFERENCES users(id),
            created_at          TEXT NOT NULL,

            PRIMARY KEY (channel_id, user_id)
        );

        CREATE TABLE channel_invitations (
            id                   INTEGER PRIMARY KEY,
            channel_id           INTEGER NOT NULL REFERENCES channels(id),
            invited_user_id      INTEGER NOT NULL REFERENCES users(id),
            invited_by_user_id   INTEGER NOT NULL REFERENCES users(id),
            status               TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'revoked')),
            created_at           TEXT NOT NULL,
            -- NULL = indefinite (same convention channel_restrictions
            -- already uses) -- nothing in the command surface sets this
            -- yet (no duration argument on /invite), but the schema
            -- supports it without a further migration once/if one is
            -- added.
            expires_at           TEXT,

            UNIQUE (channel_id, invited_user_id)
        );

        CREATE INDEX idx_channel_invitations_lookup
            ON channel_invitations(channel_id, invited_user_id, status);
        """,
    ),
    Migration(
        description=(
            "SysOp soft-disable (design doc -- SysOp foundation): "
            "a nullable ISO timestamp marking an account as reversibly "
            "login-blocked, following the created_at/last_login_at "
            "TEXT-ISO convention already used on this table. NULL means "
            "not disabled."
        ),
        sql="""
        ALTER TABLE users ADD COLUMN disabled_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Hard-delete support for user accounts (design doc -- SysOp "
            "foundation): every foreign key into users(id) "
            "currently uses SQLite's bare default (NO ACTION), so "
            "deleting a user row today just raises IntegrityError if "
            "anything still references it. This adds real ON DELETE "
            "behavior across every referencing table, via the same "
            "table-rebuild pattern already used for "
            "channel_messages (SQLite has no ALTER TABLE to add a "
            "foreign-key clause in place). Two shapes, chosen per "
            "table: content authorship (posts/files) goes ON DELETE SET "
            "NULL -- both tables already carry a denormalized "
            "author/uploader label+fingerprint specifically so display "
            "survives account removal, so only the live FK needs to go; "
            "everything else referencing users(id) is administrative "
            "data that's meaningless once the account is gone "
            "(moderator grants, channel membership/invitations, "
            "preferences, restrictions, and both blocklist columns), "
            "so those go ON DELETE CASCADE -- blocklist.local_user_id "
            "specifically cannot be SET NULL despite being nullable: "
            "its own CHECK requires exactly one of fingerprint/"
            "local_user_id to be set, and a locally-blocked row has no "
            "fingerprint to fall back on, so SET NULL would leave both "
            "columns NULL and violate that CHECK the moment the "
            "blocked account is deleted (caught by actually running "
            "the migration-cascade test against a seeded row, not by "
            "inspection). The "
            "audit log is its own case: both actor and target go ON "
            "DELETE SET NULL, since an audit trail should survive the "
            "account it names, not be truncated or blocked by its "
            "removal. posts.parent_post_id's self-reference is safe to "
            "rebuild the same way as every other table here -- SQLite "
            "only checks foreign-key constraints at the end of a "
            "statement, not per-row, so the implicit DELETE a DROP "
            "TABLE performs under a table that is its own parent still "
            "ends with zero rows and nothing left to violate. Nothing "
            "outside this migration's own nine tables holds a foreign "
            "key into any of them except that one self-reference."
        ),
        sql="""
        CREATE TABLE posts_new (
            id                  INTEGER PRIMARY KEY,
            post_id             TEXT NOT NULL UNIQUE,
            board_id            INTEGER NOT NULL REFERENCES boards(id),
            parent_post_id      TEXT REFERENCES posts(post_id),
            author_user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
            author_label        TEXT NOT NULL,
            author_fingerprint  TEXT,
            subject             TEXT NOT NULL,
            body                TEXT NOT NULL,
            created_at          TEXT NOT NULL,
            status              TEXT NOT NULL DEFAULT 'approved' CHECK (status IN ('pending', 'approved', 'expired')),
            pinned              INTEGER NOT NULL DEFAULT 0,
            exempt_from_expiry  INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO posts_new
            SELECT id, post_id, board_id, parent_post_id, author_user_id, author_label,
                author_fingerprint, subject, body, created_at, status, pinned, exempt_from_expiry
            FROM posts;
        DROP TABLE posts;
        ALTER TABLE posts_new RENAME TO posts;
        CREATE INDEX idx_posts_board_id ON posts(board_id);
        CREATE INDEX idx_posts_board_id_created_at_post_id ON posts(board_id, created_at, post_id);
        CREATE INDEX idx_posts_board_id_status_created_at_post_id ON posts(board_id, status, created_at, post_id);

        CREATE TABLE files_new (
            id                    INTEGER PRIMARY KEY,
            file_id               TEXT NOT NULL UNIQUE,
            area_id               INTEGER NOT NULL REFERENCES file_areas(id),
            filename              TEXT NOT NULL,
            description           TEXT,
            size_bytes            INTEGER NOT NULL,
            sha256                TEXT NOT NULL,
            storage_path          TEXT NOT NULL,
            uploader_user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
            uploader_label        TEXT NOT NULL,
            uploader_fingerprint  TEXT,
            created_at            TEXT NOT NULL,
            status                TEXT NOT NULL DEFAULT 'approved' CHECK (status IN ('pending', 'approved', 'expired')),
            pinned                INTEGER NOT NULL DEFAULT 0,
            exempt_from_expiry    INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO files_new
            SELECT id, file_id, area_id, filename, description, size_bytes, sha256, storage_path,
                uploader_user_id, uploader_label, uploader_fingerprint, created_at, status, pinned,
                exempt_from_expiry
            FROM files;
        DROP TABLE files;
        ALTER TABLE files_new RENAME TO files;
        CREATE INDEX idx_files_area_id ON files(area_id);
        CREATE INDEX idx_files_area_id_created_at_file_id ON files(area_id, created_at, file_id);
        CREATE INDEX idx_files_area_id_status_created_at_file_id ON files(area_id, status, created_at, file_id);

        CREATE TABLE moderator_grants_new (
            id                  INTEGER PRIMARY KEY,
            user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            object_type         TEXT NOT NULL CHECK (object_type IN ('board', 'file_area', 'channel')),
            object_id           INTEGER,
            permissions         INTEGER NOT NULL,
            granted_by_user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at          TEXT NOT NULL
        );
        INSERT INTO moderator_grants_new
            SELECT id, user_id, object_type, object_id, permissions, granted_by_user_id, created_at
            FROM moderator_grants;
        DROP TABLE moderator_grants;
        ALTER TABLE moderator_grants_new RENAME TO moderator_grants;
        CREATE UNIQUE INDEX idx_moderator_grants_per_object
            ON moderator_grants(user_id, object_type, object_id)
            WHERE object_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_moderator_grants_blanket
            ON moderator_grants(user_id, object_type)
            WHERE object_id IS NULL;
        CREATE INDEX idx_moderator_grants_object
            ON moderator_grants(object_type, object_id);

        CREATE TABLE channel_restrictions_new (
            id                   INTEGER PRIMARY KEY,
            channel_id           INTEGER NOT NULL REFERENCES channels(id),
            user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind                 TEXT NOT NULL CHECK (kind IN ('mute', 'ban')),
            expires_at           TEXT,
            imposed_by_user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            reason               TEXT,
            created_at           TEXT NOT NULL,
            UNIQUE (channel_id, user_id, kind)
        );
        INSERT INTO channel_restrictions_new
            SELECT id, channel_id, user_id, kind, expires_at, imposed_by_user_id, reason, created_at
            FROM channel_restrictions;
        DROP TABLE channel_restrictions;
        ALTER TABLE channel_restrictions_new RENAME TO channel_restrictions;
        CREATE INDEX idx_channel_restrictions_lookup
            ON channel_restrictions(channel_id, user_id, kind);

        CREATE TABLE channel_members_new (
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            granted_by_user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at          TEXT NOT NULL,
            PRIMARY KEY (channel_id, user_id)
        );
        INSERT INTO channel_members_new
            SELECT channel_id, user_id, granted_by_user_id, created_at
            FROM channel_members;
        DROP TABLE channel_members;
        ALTER TABLE channel_members_new RENAME TO channel_members;

        CREATE TABLE channel_invitations_new (
            id                   INTEGER PRIMARY KEY,
            channel_id           INTEGER NOT NULL REFERENCES channels(id),
            invited_user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            invited_by_user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            status               TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'revoked')),
            created_at           TEXT NOT NULL,
            expires_at           TEXT,
            UNIQUE (channel_id, invited_user_id)
        );
        INSERT INTO channel_invitations_new
            SELECT id, channel_id, invited_user_id, invited_by_user_id, status, created_at, expires_at
            FROM channel_invitations;
        DROP TABLE channel_invitations;
        ALTER TABLE channel_invitations_new RENAME TO channel_invitations;
        CREATE INDEX idx_channel_invitations_lookup
            ON channel_invitations(channel_id, invited_user_id, status);

        CREATE TABLE user_preferences_new (
            user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            key      TEXT NOT NULL,
            value    TEXT NOT NULL,
            PRIMARY KEY (user_id, key)
        );
        INSERT INTO user_preferences_new SELECT user_id, key, value FROM user_preferences;
        DROP TABLE user_preferences;
        ALTER TABLE user_preferences_new RENAME TO user_preferences;

        CREATE TABLE blocklist_new (
            id                  INTEGER PRIMARY KEY,
            fingerprint         TEXT,
            -- CASCADE, not SET NULL: this table's own CHECK requires
            -- exactly one of fingerprint/local_user_id to be set, and
            -- a locally-blocked row has no fingerprint to fall back on
            -- -- SET NULL would leave both columns NULL and violate
            -- the CHECK the moment the blocked account is deleted.
            -- With no persistent (fingerprint-based) identity left to
            -- keep blocking, removing the row entirely is correct.
            local_user_id       INTEGER REFERENCES users(id) ON DELETE CASCADE,
            reason              TEXT,
            blocked_by_user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at          TEXT NOT NULL,
            CHECK ((fingerprint IS NOT NULL) != (local_user_id IS NOT NULL))
        );
        INSERT INTO blocklist_new
            SELECT id, fingerprint, local_user_id, reason, blocked_by_user_id, created_at
            FROM blocklist;
        DROP TABLE blocklist;
        ALTER TABLE blocklist_new RENAME TO blocklist;
        CREATE UNIQUE INDEX idx_blocklist_fingerprint
            ON blocklist(fingerprint) WHERE fingerprint IS NOT NULL;
        CREATE UNIQUE INDEX idx_blocklist_local_user_id
            ON blocklist(local_user_id) WHERE local_user_id IS NOT NULL;

        CREATE TABLE moderation_log_new (
            id                INTEGER PRIMARY KEY,
            actor_user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
            action            TEXT NOT NULL,
            object_type       TEXT,
            object_id         INTEGER,
            target_user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
            detail            TEXT,
            created_at        TEXT NOT NULL
        );
        INSERT INTO moderation_log_new
            SELECT id, actor_user_id, action, object_type, object_id, target_user_id, detail, created_at
            FROM moderation_log;
        DROP TABLE moderation_log;
        ALTER TABLE moderation_log_new RENAME TO moderation_log;
        CREATE INDEX idx_moderation_log_object ON moderation_log(object_type, object_id, created_at);
        CREATE INDEX idx_moderation_log_target_user ON moderation_log(target_user_id, created_at);
        """,
    ),
    Migration(
        description=(
            "Case-insensitive usernames: login (get_user_by_username, "
            "password login, both keypair login paths) compared "
            "`username = ?` under SQLite's default BINARY collation, so "
            "logging in required typing the exact case a username was "
            "registered with, and `users.username`'s UNIQUE constraint "
            "was likewise case-sensitive, so 'Thiesi' and 'thiesi' could "
            "coexist as two distinct, mutually-invisible accounts. A "
            "plain `CREATE UNIQUE INDEX ... (username COLLATE NOCASE)` "
            "closes both, without the table-rebuild this project's "
            "'never edit a shipped migration' rule and the earlier "
            "CHECK-widening/hard-delete migrations would otherwise suggest: `users` "
            "is the referenced *parent* of nine tables' foreign keys "
            "(several with ON DELETE CASCADE/SET NULL from the "
            "hard-delete migration above), and SQLite's DROP TABLE performs an "
            "implicit DELETE FROM first when foreign_keys=ON (as this "
            "connection always runs) -- rebuilding `users` itself the "
            "same way would cascade-wipe every other user's moderator "
            "grants, channel membership, preferences, and blocklist "
            "entries, and null out post/file authorship, as a side "
            "effect of fixing a login bug. An index-only fix has no "
            "such risk. Existing case-variant duplicate usernames, if "
            "any, would make this migration fail loudly rather than "
            "silently pick a winner -- acceptable at this project's "
            "current single-sysop-node stage (see the auth-users "
            "sign-off note for the full reasoning)."
        ),
        sql="""
        CREATE UNIQUE INDEX idx_users_username_nocase ON users(username COLLATE NOCASE);
        """,
    ),
    Migration(
        description=(
            "Post editing (design doc -- prose editor, planning "
            "phase): `posts.root_post_id` groups every revision of the same "
            "logical post together (a post's own post_id for an original "
            "creation; the *original* post's post_id for every edit of it, "
            "not the immediately-preceding revision's), and "
            "`posts.edit_of_post_id` records the specific immediate "
            "predecessor each edit revises -- kept for a future edit-history "
            "view, not surfaced anywhere yet. Editing never mutates a row "
            "in place: post_id is a content hash of the body itself "
            "(netbbs.boards.content_id), so an in-place UPDATE would leave "
            "post_id silently mismatched against its own row's content, and "
            "existing replies reference a specific post_id directly -- "
            "mutating it out from under them would orphan every reply to a "
            "since-edited parent. An edit is instead a brand-new row with "
            "its own fresh content-addressed post_id, chained back via "
            "these two columns. Plain ADD COLUMN, not a table rebuild -- "
            "posts is a live parent of several other tables' foreign keys, "
            "and the design doc's own sign-off notes already found the hard way "
            "that SQLite's DROP TABLE (the rebuild pattern's first step) "
            "applies its own cascade/SET-NULL side effects to *any* row "
            "still referencing the dropped table, independent of that "
            "column's declared ON DELETE behavior -- avoided entirely by "
            "not dropping posts at all here. Every pre-existing post "
            "becomes the root of its own single-row group."
        ),
        sql="""
        ALTER TABLE posts ADD COLUMN root_post_id TEXT REFERENCES posts(post_id);
        ALTER TABLE posts ADD COLUMN edit_of_post_id TEXT REFERENCES posts(post_id);
        UPDATE posts SET root_post_id = post_id WHERE root_post_id IS NULL;
        CREATE INDEX idx_posts_root_post_id_board_id_status_created_at
            ON posts(root_post_id, board_id, status, created_at);
        """,
    ),
    Migration(
        description=(
            "Self-service registration + node-wide approval gate (design "
            "doc): users.pending_approval marks an account "
            "created via self-service Telnet/SSH/web registration as not "
            "yet allowed to log in, when the node-wide "
            "'require_registration_approval' SysOp setting (netbbs.config) "
            "is turned on -- default off, instant activation. A dedicated "
            "column rather than reusing disabled_at/set_user_disabled: "
            "that mechanism's changed_by/moderation-log semantics assume "
            "a human SysOp actively disabled an existing account for a "
            "reason worth recording, which doesn't fit a system-generated "
            "'brand new, awaiting first review' state with no actor yet -- "
            "and a SysOp reviewing the user list needs to tell 'awaiting "
            "approval' apart from 'disabled/banned' at a glance, not see "
            "them collapsed into one status. Plain ADD COLUMN, not a "
            "table rebuild -- same reasoning as the earlier "
            "posts.root_post_id migration above (users is itself a live parent "
            "of many other tables' foreign keys, and SQLite's DROP TABLE "
            "cascade side effect during a rebuild is exactly what that "
            "migration's own comment already warns against)."
        ),
        sql="""
        ALTER TABLE users ADD COLUMN pending_approval INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description=(
            "Widens channel_messages.kind's CHECK constraint again to "
            "admit 'daybreak' (design doc) -- a local, per-node "
            "system announcement broadcast to every channel that "
            "currently has at least one participant, once at local "
            "midnight (netbbs.chat.daybreak). Same standard SQLite "
            "table-rebuild pattern as the earlier CHECK widenings, since there's "
            "still no ALTER TABLE for changing a CHECK in place."
        ),
        sql="""
        CREATE TABLE channel_messages_new (
            id                  INTEGER PRIMARY KEY,
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            kind                TEXT NOT NULL CHECK (
                kind IN (
                    'message', 'join', 'leave', 'mute', 'unmute', 'ban', 'unban', 'kick',
                    'action', 'nick', 'daybreak'
                )
            ),
            author_label        TEXT NOT NULL,
            author_fingerprint  TEXT,
            body                TEXT,
            created_at          TEXT NOT NULL
        );

        INSERT INTO channel_messages_new
            SELECT id, channel_id, kind, author_label, author_fingerprint, body, created_at
            FROM channel_messages;

        DROP TABLE channel_messages;

        ALTER TABLE channel_messages_new RENAME TO channel_messages;

        CREATE INDEX idx_channel_messages_channel_id ON channel_messages(channel_id, id);
        """,
    ),
    Migration(
        description=(
            "Identity attestation (design doc, "
            "netbbs.attestation): users.can_verify_identity is a new, "
            "narrow, SysOp-grantable permission independent of the "
            "four moderator scope tiers -- a plain boolean, since "
            "verifying a real-world fact about a person isn't authority "
            "over a specific board/area/channel. user_attestations "
            "records a verifier's signed claim about a subject's age or "
            "real name -- attested_value is the actual determined value "
            "(a birthdate or a real name), not a threshold-specific "
            "pass/fail, so one attestation stays valid against any "
            "future gate. verifier_user_id/fingerprint/signature are "
            "all nullable: a verifier without a personal keypair has no "
            "node identity to sign with yet (node-vouching is Phase 3 "
            "scope, same nullable-until-Phase-3 shape already used for "
            "boards.origin_node_fingerprint) -- local accountability for "
            "an unsigned attestation still comes from moderation_log, "
            "which every verify action also writes to. min_age/"
            "name_requirement on boards/channels/file_areas are "
            "nullable -- NULL currently just means no gate, but the "
            "same nullable-means-inherit shape already used elsewhere "
            "will let a future Community cascade a default "
            "onto them without a second migration."
        ),
        sql="""
        ALTER TABLE users ADD COLUMN can_verify_identity INTEGER NOT NULL DEFAULT 0;

        CREATE TABLE user_attestations (
            id                   INTEGER PRIMARY KEY,
            subject_user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            attribute            TEXT NOT NULL CHECK (attribute IN ('age', 'name')),
            attested_value       TEXT NOT NULL,
            verifier_user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
            verifier_fingerprint TEXT,
            signature            TEXT,
            created_at           TEXT NOT NULL,
            link_visible         INTEGER NOT NULL DEFAULT 0,

            -- One current attestation per (subject, attribute) -- a new
            -- verification replaces the old one rather than
            -- accumulating a history nothing here needs yet.
            UNIQUE (subject_user_id, attribute)
        );

        CREATE INDEX idx_user_attestations_subject ON user_attestations(subject_user_id);

        ALTER TABLE boards ADD COLUMN min_age INTEGER;
        ALTER TABLE boards ADD COLUMN name_requirement TEXT
            CHECK (name_requirement IN ('verified', 'verified_and_displayed') OR name_requirement IS NULL);

        ALTER TABLE channels ADD COLUMN min_age INTEGER;
        ALTER TABLE channels ADD COLUMN name_requirement TEXT
            CHECK (name_requirement IN ('verified', 'verified_and_displayed') OR name_requirement IS NULL);

        ALTER TABLE file_areas ADD COLUMN min_age INTEGER;
        ALTER TABLE file_areas ADD COLUMN name_requirement TEXT
            CHECK (name_requirement IN ('verified', 'verified_and_displayed') OR name_requirement IS NULL);
        """,
    ),
    Migration(
        description=(
            "Local asynchronous personal mail (design doc, "
            "netbbs.mail) -- deliberately not the same mechanism as "
            "/msg (netbbs.chat.mailbox), which stays ephemeral and "
            "online-only. One row per message; sender_user_id is "
            "nullable (SET NULL on account deletion, same reasoning as "
            "posts.author_user_id) with sender_label denormalized "
            "alongside it so a message's provenance survives the "
            "sender's account being deleted, matching an existing "
            "precedent. recipient_user_id is NOT NULL and CASCADEs --  "
            "unlike a post, this row has no meaning independent of the "
            "one recipient's inbox it belongs to. sender_deleted_at/ "
            "recipient_deleted_at are independent: each side manages "
            "their own view of the same message, and the row is hard-"
            "deleted at the application level once both are set, "
            "rather than a background sweep -- there is no time-based "
            "expiry here, only two point-in-time user actions to check "
            "after either one fires."
        ),
        sql="""
        CREATE TABLE mail_messages (
            id                    INTEGER PRIMARY KEY,
            sender_user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
            sender_label          TEXT NOT NULL,
            recipient_user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            subject               TEXT NOT NULL,
            body                  TEXT NOT NULL,
            created_at            TEXT NOT NULL,
            read_at               TEXT,
            sender_deleted_at     TEXT,
            recipient_deleted_at  TEXT
        );

        CREATE INDEX idx_mail_messages_recipient
            ON mail_messages(recipient_user_id, recipient_deleted_at, created_at);
        CREATE INDEX idx_mail_messages_sender
            ON mail_messages(sender_user_id, sender_deleted_at, created_at);
        """,
    ),
    Migration(
        description=(
            "Communities (design doc §16): a "
            "topic-oriented navigation/container layer above boards/"
            "channels/file areas. Local Communities only in this "
            "migration -- Link Communities are a property "
            "layered onto the same `communities` row once Phase 6's "
            "signed-event machinery exists, not a separate table. "
            "community_id is a nullable FK on all three resource "
            "tables (zero-or-one, never several -- see the "
            "design doc for why many-to-many and a mandatory-with-"
            "default-'Uncategorized' shape were both rejected). "
            "boards.min_read_level/min_write_level and file_areas."
            "min_read_level/min_write_level become nullable here: "
            "NULL now means 'inherit this Community's "
            "default, or the hardcoded system default of 0 if the "
            "resource has no Community' -- an explicit stored value, "
            "including 0, always wins outright and is never overridden "
            "by a Community default. Existing rows keep their current "
            "explicit 0 unchanged by this migration (a plain column-"
            "relax, no data rewritten) -- a SysOp opts a given resource "
            "into inheriting by explicitly clearing it afterwards. "
            "Uses the same table-rebuild pattern as the "
            "user-deletion-cascade migration above (SQLite has no ALTER "
            "TABLE to relax a NOT NULL/remove a DEFAULT in place). "
            "channels.min_level is deliberately NOT touched by this "
            "migration -- the design doc's Community edit-"
            "screen spec names exactly four inheritable defaults "
            "(min_read_level, min_write_level, min_age, "
            "name_requirement), all sized for boards/file-areas' read/"
            "write-pair or all-three-types' age/name shape; it never "
            "names a channel-specific level default, and channels "
            "already deliberately have no read/write split "
            "that a hypothetical single inherited level would map onto "
            "cleanly. Filling that in as a new field the design doc "
            "never specified would be scope creep, not implementation "
            "-- channels.min_level stays exactly what it is today, "
            "not gated through Community, while min_age/"
            "name_requirement (already nullable on all three tables "
            "since the identity attestation migration above) gain Community inheritance for channels "
            "same as boards/file-areas. "
            "moderator_grants gains a nullable community_id column for "
            "the new Community-blanket grant tier ('the same "
            "shape local-blanket already has over the whole node,' "
            "narrowed to one Community's membership) -- the two "
            "existing partial unique indexes are replaced: local-"
            "blanket uniqueness now also requires community_id IS NULL "
            "(so a Community-blanket row for the same user/object_type "
            "no longer collides with it under SQLite's own NULL-"
            "distinctness rule), plus a new partial unique index for "
            "Community-blanket uniqueness itself."
        ),
        sql="""
        CREATE TABLE communities (
            id                         INTEGER PRIMARY KEY,
            name                       TEXT NOT NULL UNIQUE,
            description                TEXT,
            hidden                     INTEGER NOT NULL DEFAULT 0,
            default_min_read_level     INTEGER,
            default_min_write_level    INTEGER,
            default_min_age            INTEGER,
            default_name_requirement   TEXT
                CHECK (default_name_requirement IN ('verified', 'verified_and_displayed')
                       OR default_name_requirement IS NULL),
            created_at                 TEXT NOT NULL
        );

        ALTER TABLE channels ADD COLUMN community_id INTEGER REFERENCES communities(id);
        CREATE INDEX idx_channels_community_id ON channels(community_id);

        CREATE TABLE boards_new (
            id                       INTEGER PRIMARY KEY,
            board_id                 TEXT NOT NULL UNIQUE,
            name                     TEXT NOT NULL UNIQUE,
            description              TEXT,
            origin_node_fingerprint  TEXT,
            min_read_level           INTEGER,
            min_write_level          INTEGER,
            created_at               TEXT NOT NULL,
            category_id              INTEGER REFERENCES board_categories(id),
            pinned                   INTEGER NOT NULL DEFAULT 0,
            moderated                INTEGER NOT NULL DEFAULT 0,
            max_post_age_days        INTEGER,
            min_age                  INTEGER,
            name_requirement         TEXT
                CHECK (name_requirement IN ('verified', 'verified_and_displayed') OR name_requirement IS NULL),
            community_id             INTEGER REFERENCES communities(id)
        );
        INSERT INTO boards_new
            SELECT id, board_id, name, description, origin_node_fingerprint, min_read_level,
                   min_write_level, created_at, category_id, pinned, moderated, max_post_age_days,
                   min_age, name_requirement, NULL AS community_id
            FROM boards;
        DROP TABLE boards;
        ALTER TABLE boards_new RENAME TO boards;
        CREATE INDEX idx_boards_board_id ON boards(board_id);
        CREATE INDEX idx_boards_community_id ON boards(community_id);

        CREATE TABLE file_areas_new (
            id                       INTEGER PRIMARY KEY,
            area_id                  TEXT NOT NULL UNIQUE,
            name                     TEXT NOT NULL UNIQUE,
            description              TEXT,
            origin_node_fingerprint  TEXT,
            min_read_level           INTEGER,
            min_write_level          INTEGER,
            category_id              INTEGER REFERENCES file_area_categories(id),
            pinned                   INTEGER NOT NULL DEFAULT 0,
            created_at               TEXT NOT NULL,
            moderated                INTEGER NOT NULL DEFAULT 0,
            max_file_age_days        INTEGER,
            min_age                  INTEGER,
            name_requirement         TEXT
                CHECK (name_requirement IN ('verified', 'verified_and_displayed') OR name_requirement IS NULL),
            community_id             INTEGER REFERENCES communities(id)
        );
        INSERT INTO file_areas_new
            SELECT id, area_id, name, description, origin_node_fingerprint, min_read_level,
                   min_write_level, category_id, pinned, created_at, moderated, max_file_age_days,
                   min_age, name_requirement, NULL AS community_id
            FROM file_areas;
        DROP TABLE file_areas;
        ALTER TABLE file_areas_new RENAME TO file_areas;
        CREATE INDEX idx_file_areas_area_id ON file_areas(area_id);
        CREATE INDEX idx_file_areas_community_id ON file_areas(community_id);

        ALTER TABLE moderator_grants ADD COLUMN community_id INTEGER REFERENCES communities(id);

        DROP INDEX idx_moderator_grants_blanket;
        CREATE UNIQUE INDEX idx_moderator_grants_blanket
            ON moderator_grants(user_id, object_type)
            WHERE object_id IS NULL AND community_id IS NULL;
        CREATE UNIQUE INDEX idx_moderator_grants_community_blanket
            ON moderator_grants(user_id, object_type, community_id)
            WHERE object_id IS NULL AND community_id IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "NetBBS Link persistent storage (design doc): peer table and "
            "seen-event/event-body store, replacing netbbs.link.protocol.LinkNode's "
            "previously in-memory-only peers/known_event_ids/events."
        ),
        sql="""
        CREATE TABLE link_peers (
            fingerprint       TEXT PRIMARY KEY,
            root_public_key   TEXT NOT NULL,  -- base64
            transitions_json  TEXT NOT NULL,  -- JSON list of KeyTransition.to_dict()
            descriptor_json   TEXT NOT NULL,  -- JSON EndpointDescriptor.to_dict()
            updated_at        TEXT NOT NULL
        );

        -- Doubles as both the seen-event dedup table and the event-body
        -- store (§7 already describes them as one concept, not two). No retention-
        -- window purging yet -- blocked on the real chain-
        -- idempotency gap that has to close first.
        CREATE TABLE link_events (
            content_id          TEXT PRIMARY KEY,
            sender_fingerprint  TEXT NOT NULL,
            object_type         TEXT NOT NULL,
            envelope_json       TEXT NOT NULL,  -- the raw event dict as received
            received_at         TEXT NOT NULL
        );
        CREATE INDEX idx_link_events_sender ON link_events(sender_fingerprint);
        """,
    ),
    Migration(
        description=(
            "Local-origination columns for linked boards (design doc): "
            "NULL means 'not Linked yet' / 'no board_"
            "post built yet' -- an explicit value means this row's own signed "
            "board_genesis/board_post envelope (netbbs.link.events.BoardGenesis/"
            "BoardPost .to_dict()), built and stored once, then pushed to peers "
            "every sync pass same as a key_transition ('harmless "
            "no-op resend' model) rather than tracked as delivered per-peer."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN link_genesis_json TEXT;
        ALTER TABLE posts ADD COLUMN link_event_json TEXT;
        """,
    ),
    Migration(
        description=(
            "Link messages (design doc): mail_messages rebuilt so one "
            "row can also represent an outbound message addressed to a remote "
            "Link user, or a message actually received via Link -- confirmed "
            "with Thiesi to unify into this table rather than a separate "
            "outbox, so Sent-folder listing stays one query regardless of "
            "destination, at the cost of a rebuild rather than a plain ADD "
            "COLUMN (SQLite has no ALTER TABLE to relax an existing NOT NULL "
            "in place; same table-rebuild technique as the 'Hard-delete "
            "support for user accounts' migration above). "
            "recipient_user_id becomes nullable; recipient_remote_address is "
            "populated instead for an outbound Link-addressed row -- the new "
            "CHECK constraint enforces exactly one of the two is ever set, "
            "for every row including every pre-existing local-mail one. "
            "link_event_json is this node's own signed LinkMessage for an "
            "outbound row, re-pushed every sync pass until link_delivery_"
            "status leaves 'pending' (same 'push everything, dedup handles "
            "idempotency' model board_post/board_post_edit already use); "
            "'expired' is included in that CHECK now even though nothing "
            "produces it yet (link_message_expired isn't built yet) "
            "since the design doc already names it and widening this CHECK later "
            "would mean yet another rebuild for one enum value. "
            "link_source_event_id marks a row as arrived via Link (the "
            "original message's own content_id) -- an explicit marker, not "
            "inferred from sender_user_id IS NULL, since that already means "
            "something else on this table (the local sender's account was "
            "deleted) and the two must never be confused. Tier 1 "
            "(tier1_home_node_key) only (design doc's "
            "tier-2 finding: the server can never hold a tier-2 user's "
            "decryption key, so nothing here assumes or names a tier at all). "
            "The new link_mail_acknowledgements table holds pending outbound "
            "accepted/bounced acknowledgements -- deliberately not columns on "
            "mail_messages, since a bounced incoming message never gets a "
            "mail_messages row at all (nothing was actually delivered), so "
            "the two concerns can't share one row's lifecycle. "
            "link_event_content_id is an outbound row's own link_event_json's "
            "content_id, stored redundantly (content_id is otherwise only a "
            "computed hash of the envelope) so an incoming acknowledgement can "
            "find the row it's about with an indexed lookup, not by "
            "recomputing that hash for every pending row."
        ),
        sql="""
        CREATE TABLE mail_messages_new (
            id                        INTEGER PRIMARY KEY,
            sender_user_id            INTEGER REFERENCES users(id) ON DELETE SET NULL,
            sender_label              TEXT NOT NULL,
            recipient_user_id         INTEGER REFERENCES users(id) ON DELETE CASCADE,
            recipient_remote_address  TEXT,
            subject                   TEXT NOT NULL,
            body                      TEXT NOT NULL,
            created_at                TEXT NOT NULL,
            read_at                   TEXT,
            sender_deleted_at         TEXT,
            recipient_deleted_at      TEXT,
            link_event_json           TEXT,
            link_event_content_id     TEXT,
            link_delivery_status      TEXT CHECK (
                link_delivery_status IN ('pending', 'delivered', 'bounced', 'expired')
                OR link_delivery_status IS NULL
            ),
            link_source_event_id      TEXT,
            CHECK ((recipient_user_id IS NOT NULL) <> (recipient_remote_address IS NOT NULL))
        );
        INSERT INTO mail_messages_new
            (id, sender_user_id, sender_label, recipient_user_id, subject, body,
             created_at, read_at, sender_deleted_at, recipient_deleted_at)
            SELECT id, sender_user_id, sender_label, recipient_user_id, subject, body,
                created_at, read_at, sender_deleted_at, recipient_deleted_at
            FROM mail_messages;
        DROP TABLE mail_messages;
        ALTER TABLE mail_messages_new RENAME TO mail_messages;
        CREATE INDEX idx_mail_messages_recipient
            ON mail_messages(recipient_user_id, recipient_deleted_at, created_at);
        CREATE INDEX idx_mail_messages_sender
            ON mail_messages(sender_user_id, sender_deleted_at, created_at);
        CREATE INDEX idx_mail_messages_link_event_content_id
            ON mail_messages(link_event_content_id)
            WHERE link_event_content_id IS NOT NULL;
        CREATE INDEX idx_mail_messages_link_pending
            ON mail_messages(link_delivery_status)
            WHERE link_delivery_status = 'pending';

        CREATE TABLE link_mail_acknowledgements (
            id                       INTEGER PRIMARY KEY,
            message_content_id       TEXT NOT NULL,
            target_node_fingerprint  TEXT NOT NULL,
            ack_event_json           TEXT NOT NULL,
            created_at               TEXT NOT NULL,
            sent_at                  TEXT
        );
        CREATE INDEX idx_link_mail_acknowledgements_pending
            ON link_mail_acknowledgements(target_node_fingerprint)
            WHERE sent_at IS NULL;
        """,
    ),
    Migration(
        description=(
            "Peer-list exchange (design doc): unverified candidate "
            "endpoint descriptors learned secondhand from an already-verified "
            "peer -- deliberately a separate table from link_peers, never "
            "promoted into it until a real hello with that fingerprint "
            "actually completes (netbbs.link.protocol.LinkNode.handle_hello "
            "already deletes the matching row here when that happens, in "
            "memory; the corresponding on-disk delete is "
            "netbbs.link.store function's job, not a trigger)."
        ),
        sql="""
        CREATE TABLE link_peer_candidates (
            fingerprint      TEXT PRIMARY KEY,
            descriptor_json  TEXT NOT NULL,
            updated_at       TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Origin succession/transfer (design doc, issue #53): "
            "two new nullable columns on boards, both NULL for every "
            "existing row including already-Linked ones -- deliberately no "
            "backfill (this codebase parses link_genesis_json in Python "
            "everywhere else, never json_extract() in SQL; introducing that "
            "pattern for a one-time backfill wasn't worth it). "
            "link_origin_fingerprint is an *override*: NULL means 'no "
            "transfer has ever completed for this board, the origin is "
            "still link_genesis_json's own origin_fingerprint' -- callers "
            "resolve the current origin by checking this column first and "
            "falling back to the genesis's own field, never reading either "
            "alone. Only ever written once a board_origin_transfer_accepted "
            "is actually verified and accepted. link_lifecycle_json holds "
            "this node's own latest self-originated lifecycle event (an "
            "offer this node made as current origin, or an acceptance this "
            "node made as a newly-accepted origin) -- re-pushed every sync "
            "pass alongside link_genesis_json, same 'push everything, dedup "
            "handles idempotency' model board_post/board_post_edit already "
            "use. NULL means this node has never originated a lifecycle "
            "event for this board (the overwhelmingly common case)."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN link_origin_fingerprint TEXT;
        ALTER TABLE boards ADD COLUMN link_lifecycle_json TEXT;
        """,
    ),
    Migration(
        description=(
            "WAN reachability / relay selection (design doc §12, "
            "issue #58). link_reliability: this node's own direct-observation "
            "dial-outcome tally per fingerprint (netbbs.link.reliability) -- "
            "the from-scratch tracker built because §6's own reputation "
            "system, which the design doc assumed relay scoring would reuse, "
            "turned out not to exist anywhere in this codebase. "
            "link_relay_consents: relays this node has accepted to serve for "
            "(as the relay), or that have accepted to serve for this node "
            "(as the outgoing-only party) -- direction distinguished by "
            "`role`. link_relay_mailbox: opaque envelopes a relay is "
            "temporarily holding for a specific recipient fingerprint, "
            "bounded per recipient (netbbs.link.relay) -- picked up and "
            "deleted the next time that recipient dials this relay as part "
            "of its own outbound sync pass, never decrypted or inspected "
            "here (a relay only ever custodies ciphertext, design doc's own "
            "confidentiality-tier guarantee applying unchanged)."
        ),
        sql="""
        CREATE TABLE link_reliability (
            fingerprint  TEXT PRIMARY KEY,
            attempts     INTEGER NOT NULL DEFAULT 0,
            successes    INTEGER NOT NULL DEFAULT 0,
            updated_at   TEXT NOT NULL
        );

        CREATE TABLE link_relay_consents (
            id            INTEGER PRIMARY KEY,
            fingerprint   TEXT NOT NULL,
            role          TEXT NOT NULL CHECK (role IN ('relay_for_me', 'i_relay_for')),
            accepted_at   TEXT NOT NULL,
            UNIQUE(fingerprint, role)
        );

        CREATE TABLE link_relay_mailbox (
            content_id            TEXT PRIMARY KEY,
            recipient_fingerprint TEXT NOT NULL,
            sender_fingerprint    TEXT NOT NULL,
            object_type           TEXT NOT NULL,
            envelope_json         TEXT NOT NULL,
            received_at           TEXT NOT NULL
        );
        CREATE INDEX idx_link_relay_mailbox_recipient
            ON link_relay_mailbox(recipient_fingerprint, received_at);
        """,
    ),
    Migration(
        description=(
            "Issue #56: per-user read cursors and follow/favourite state "
            "(design doc §6.6). user_read_cursors is the newest item a user "
            "has been shown per board/channel/file_area -- object_id is "
            "polymorphic (that resource's own local integer id), so it gets "
            "no FK, the same shape moderator_grants already uses for the "
            "identical reason. last_seen_stable_id is the content-addressed "
            "post_id/file_id for boards/file_areas, or a channel message's "
            "plain integer id stored as text (netbbs.activity encapsulates "
            "the comparison difference so no caller has to know). "
            "user_follows is a separate, independent table (never folded "
            "into channel_members/moderator_grants or any node-carry "
            "concept) -- object_type also allows 'community', for a future "
            "follow-a-whole-Community convenience layered on top of these "
            "same per-resource rows."
        ),
        sql="""
        CREATE TABLE user_read_cursors (
            user_id               INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            object_type           TEXT NOT NULL CHECK (object_type IN ('board', 'channel', 'file_area')),
            object_id             INTEGER NOT NULL,
            last_seen_created_at  TEXT NOT NULL,
            last_seen_stable_id   TEXT NOT NULL,
            updated_at            TEXT NOT NULL,
            PRIMARY KEY (user_id, object_type, object_id)
        );

        CREATE TABLE user_follows (
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            object_type  TEXT NOT NULL CHECK (object_type IN ('community', 'board', 'channel', 'file_area')),
            object_id    INTEGER NOT NULL,
            created_at   TEXT NOT NULL,
            PRIMARY KEY (user_id, object_type, object_id)
        );
        """,
    ),
    Migration(
        description=(
            "Local search (design doc §6.6, issue #56's last piece): FTS5 "
            "virtual tables for board posts, files, and channel messages."
        ),
        sql="""
        -- Fails loudly with sqlite3.OperationalError("no such module: fts5")
        -- on a SQLite build lacking FTS5, rather than degrading silently
        -- (CLAUDE.md "fail clearly") -- traced, not just hoped, for this
        -- project's actual NetBSD/pkgsrc target: lang/python312's Makefile
        -- buildlinks against databases/sqlite3 (not an amalgamation bundled
        -- into Python itself), and that package's own Makefile passes
        -- --fts5 unconditionally in CONFIGURE_ARGS -- so pkgsrc's Python
        -- sqlite3 module should always have it, not just this dev machine.
        --
        -- One row per currently-authoritative piece of content, kept in
        -- sync by explicit application-level calls from
        -- netbbs.boards.posts/netbbs.files.entries/netbbs.chat.scrollback
        -- at every write path (create/edit/approve/delete/expire/trim) --
        -- deliberately not SQL triggers, matching this schema's existing
        -- convention of zero triggers anywhere else and keeping the sync
        -- logic visible in Python rather than hidden in SQL. See
        -- netbbs.search for the reindex functions and the query-time
        -- authorization that reuses the exact same level/age/visibility
        -- gates normal browsing already enforces.
        --
        -- A post has an edit chain (root_post_id); only the resolved
        -- *current* approved revision for a root is ever indexed, matching
        -- netbbs.boards.posts._resolve_current_version and
        -- list_posts_page's own visibility -- never a superseded or
        -- not-yet-approved revision. Files have no edit chain, so
        -- file_search mirrors the files table one-to-one. Channel messages
        -- are trimmed by netbbs.chat.scrollback's own bounded ring buffer;
        -- channel_message_search is pruned the same way, so a message
        -- search can never surface content already trimmed out of
        -- scrollback.
        CREATE VIRTUAL TABLE post_search USING fts5(
            subject, body, board_id UNINDEXED, root_post_id UNINDEXED
        );

        CREATE VIRTUAL TABLE file_search USING fts5(
            filename, description, area_id UNINDEXED, file_id UNINDEXED
        );

        CREATE VIRTUAL TABLE channel_message_search USING fts5(
            body, channel_id UNINDEXED, message_id UNINDEXED
        );
        """,
    ),
    Migration(
        description=(
            "Outbound work items (design doc §13.7, issue #60's second "
            "operational slice): a generic pending/retrying/pushed/"
            "dead_lettered/cancelled tracker, scoped to exactly the two "
            "existing Link mechanisms that fit this shape -- Link mail "
            "delivery and Link mail acknowledgement delivery -- which "
            "retry forever today with no cap."
        ),
        sql="""
        -- reference_id is a pointer (mail_messages.link_event_content_id
        -- for kind='link_mail_delivery', or link_mail_acknowledgements.id
        -- as text for kind='link_mail_ack'), never a payload copy --
        -- netbbs.link.work_items never stores or looks at the actual
        -- signed event bytes, only the caller (netbbs.link.sync) does.
        --
        -- 'pushed' means the payload was successfully handed to the
        -- recipient's transport/relay, never that the recipient confirmed
        -- receipt -- that remains mail_messages.link_delivery_status's own
        -- independent accepted/bounced-event-driven vocabulary. This is a
        -- deliberate distinction (design doc §13.7): conflating "pushed"
        -- with "delivered" would have been a real, if subtle, bug.
        --
        -- UNIQUE(kind, reference_id, target_fingerprint) makes
        -- enqueue_work_item naturally idempotent -- composing the same
        -- message/queuing the same acknowledgement twice (should never
        -- happen, but costs nothing to make impossible) can't create a
        -- second competing work item for the same delivery.
        CREATE TABLE link_work_items (
            id                  INTEGER PRIMARY KEY,
            kind                TEXT NOT NULL,
            reference_id        TEXT NOT NULL,
            target_fingerprint  TEXT NOT NULL,
            status              TEXT NOT NULL
                                CHECK (status IN ('pending', 'retrying', 'pushed', 'dead_lettered', 'cancelled')),
            attempts            INTEGER NOT NULL DEFAULT 0,
            next_attempt_at     TEXT NOT NULL,
            created_at          TEXT NOT NULL,
            last_attempt_at     TEXT,
            last_error          TEXT,
            resolved_at         TEXT,
            UNIQUE(kind, reference_id, target_fingerprint)
        );

        -- Matches list_posts_page's own precedent for "pending work"
        -- tables: a partial index over exactly the
        -- predicate load_due_work_items filters on, not a full-table scan
        -- of every resolved row too.
        CREATE INDEX idx_link_work_items_due
            ON link_work_items(next_attempt_at) WHERE status IN ('pending', 'retrying');
        """,
    ),
    Migration(
        description=(
            "Bounded Link diagnostic log (design doc §13.11, issue #60): "
            "distinct from moderation_log, which is a permanent audit trail "
            "-- this one is deliberately non-permanent, pruned by "
            "netbbs.link.diagnostics.LinkDiagnosticLogHandler on every "
            "write against operator-configured age/row bounds "
            "(LinkConfig.diagnostic_log_max_age_days/max_rows). Populated "
            "by attaching a logging.Handler to the netbbs.link logger "
            "namespace at WARNING level and above -- catches every "
            "existing _logger.warning/.error call already scattered across "
            "netbbs.link.sync/.transport/.seedlist via ordinary logger "
            "propagation, no per-call-site instrumentation needed. Every "
            "one of those existing calls is already about protocol/dial/ "
            "sync events (a URL, a fingerprint, an exception message), "
            "never a Link message's decrypted body or a board post's "
            "content -- 'metadata only' is a property of which call sites "
            "exist today, confirmed by audit, not a filter this table "
            "enforces itself."
        ),
        sql="""
        CREATE TABLE link_diagnostic_log (
            id           INTEGER PRIMARY KEY,
            level        TEXT NOT NULL,
            logger_name  TEXT NOT NULL,
            message      TEXT NOT NULL,
            created_at   TEXT NOT NULL
        );
        CREATE INDEX idx_link_diagnostic_log_created_at ON link_diagnostic_log(created_at);
        """,
    ),
    Migration(
        description=(
            "Issue #72: node-local arrival order for unread state, distinct "
            "from a post/file's own authored created_at. A remote post's "
            "claimed created_at can predate a user's existing read cursor "
            "even though the post only just arrived after a partition/catch- "
            "up, silently hiding it from unread counts and [N]ew scan -- "
            "authored chronology and 'became available on this node' "
            "chronology are different things. user_read_cursors gains "
            "last_seen_arrival_id (nullable INTEGER): the posts/files row's "
            "own INTEGER PRIMARY KEY rowid at the moment it became locally "
            "visible, whether created locally (netbbs.boards.posts."
            "create_post) or materialized from a carried Link event "
            "(netbbs.link.boards.materialize_carried_post inserts a fresh "
            "row the exact same way) -- no new column on posts/files "
            "themselves, since SQLite already assigns their rowid in strict "
            "insertion order for both origins (the same property GitHub "
            "issue #68 already relies on for edit-chain tie-breaking). "
            "Backfilled for every existing cursor row from the post/file it "
            "already names via last_seen_stable_id, so existing read state "
            "is preserved exactly, never reset to unread by this migration "
            "itself. Channels are unaffected: channel_messages.id already "
            "serves this role for that container (last_seen_stable_id "
            "already stores it directly for channel cursors), which is why "
            "channels never had this bug in the first place."
        ),
        sql="""
        ALTER TABLE user_read_cursors ADD COLUMN last_seen_arrival_id INTEGER;

        UPDATE user_read_cursors
        SET last_seen_arrival_id = (
            SELECT posts.id FROM posts WHERE posts.post_id = user_read_cursors.last_seen_stable_id
        )
        WHERE object_type = 'board';

        UPDATE user_read_cursors
        SET last_seen_arrival_id = (
            SELECT files.id FROM files WHERE files.file_id = user_read_cursors.last_seen_stable_id
        )
        WHERE object_type = 'file_area';

        UPDATE user_read_cursors
        SET last_seen_arrival_id = CAST(last_seen_stable_id AS INTEGER)
        WHERE object_type = 'channel';
        """,
    ),
    Migration(
        description=(
            "Issue #85: link_events gains a nullable board_id column, "
            "populated for the five board-scoped object types (board_genesis, "
            "board_post, board_post_edit, board_origin_transfer_offer, "
            "board_origin_transfer_accepted) that already carry "
            "payload.board_id directly -- everything else (key_transition, "
            "link_message and its acknowledgements) stays NULL, since neither "
            "belongs to a board. Backfilled via json_extract against the "
            "already-stored envelope rather than re-verifying anything. "
            "Serves the new inventory/pull-based catch-up diff query (design "
            "doc §8.8): 'everything this node has for board X' was not a "
            "query this table needed to answer efficiently before this issue "
            "-- previously only sender_fingerprint was indexed, since nothing "
            "asked 'by board' rather than 'by sender.' The covering index "
            "keeps that query cheap as link_events grows."
        ),
        sql="""
        ALTER TABLE link_events ADD COLUMN board_id TEXT;

        UPDATE link_events
        SET board_id = json_extract(envelope_json, '$.envelope.payload.board_id')
        WHERE object_type IN (
            'board_genesis', 'board_post', 'board_post_edit',
            'board_origin_transfer_offer', 'board_origin_transfer_accepted'
        );

        CREATE INDEX idx_link_events_board_id ON link_events(board_id, object_type);
        """,
    ),
    Migration(
        description=(
            "Issue #87: linked channels. channels.link_genesis_json mirrors "
            "boards.link_genesis_json exactly -- the restart-safe source for "
            "a self-originated or carried channel_genesis (netbbs.link."
            "channels.link_channel/materialize_carried_channel). channel_"
            "messages.link_event_json mirrors posts.link_event_json -- a "
            "self-authored message queued for push, read fresh each sync "
            "pass. No link_lifecycle_json on channels -- origin succession "
            "isn't implemented for channels in this issue (design doc §9.6: "
            "reused by reference, not built), so there's nothing yet for it "
            "to hold; add it alongside channel_origin_transfer_offer/"
            "_accepted themselves if a future issue actually needs them. "
            "link_events gains a nullable channel_id column, the exact "
            "channel-scoped counterpart to board_id above, serving the same "
            "inventory-diff query (design doc §8.8) extended to channels. "
            "channel_messages.link_content_id is a *received* message's own "
            "event content_id, stored redundantly for an indexed idempotency "
            "lookup -- the same 'store the hash rather than recompute it' "
            "reasoning link_mail_acknowledgements.link_event_content_id "
            "already established, needed here because channel_messages.id "
            "is a plain autoincrement (unlike posts.post_id, there is no "
            "existing content-addressed column on this table to reuse for "
            "dedup -- channel_messages.id must stay a plain autoincrement "
            "since netbbs.chat.scrollback's own trim-to-limit ordering "
            "depends on it)."
        ),
        sql="""
        ALTER TABLE channels ADD COLUMN link_genesis_json TEXT;
        ALTER TABLE channel_messages ADD COLUMN link_event_json TEXT;
        ALTER TABLE channel_messages ADD COLUMN link_content_id TEXT;
        ALTER TABLE link_events ADD COLUMN channel_id TEXT;

        CREATE UNIQUE INDEX idx_channel_messages_link_content_id
            ON channel_messages(link_content_id) WHERE link_content_id IS NOT NULL;
        CREATE INDEX idx_link_events_channel_id ON link_events(channel_id, object_type);
        """,
    ),
    Migration(
        description=(
            "Issue #88: board closure and origin-authorized post changes. "
            "boards.link_closed_at is a nullable ISO timestamp, set once a "
            "verified board_closure is accepted (netbbs.link.boards.close_"
            "board_if_linked, or netbbs.link.protocol.LinkNode.handle_events "
            "for a bystander witnessing someone else's board being closed) "
            "-- enforced by netbbs.boards.posts.create_post refusing new "
            "posts once set, the same 'additive nullable column on boards' "
            "shape link_genesis_json/link_origin_fingerprint/"
            "link_lifecycle_json already established. posts.tombstoned_at "
            "is the terminal-revision marker netbbs.boards.posts."
            "tombstone_post sets, deliberately a plain ADD COLUMN rather "
            "than widening posts.status's CHECK constraint (which would "
            "need the usual drop/rebuild pattern) -- the post-root_post_id "
            "migration above already found and documented that rebuilding "
            "posts specifically risks SQLite's DROP TABLE applying FK "
            "cascade/SET-NULL side effects to rows still referencing it via "
            "posts' own self-referencing parent_post_id/root_post_id/"
            "edit_of_post_id columns, independent of any column's declared "
            "ON DELETE behavior -- avoided entirely by never dropping posts "
            "again rather than re-verifying that risk is actually safe "
            "this time too."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN link_closed_at TEXT;
        ALTER TABLE posts ADD COLUMN tombstoned_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #89: remote file catalogue exchange and on-demand chunk "
            "transfer. file_areas.link_genesis_json/link_origin_fingerprint "
            "mirror boards' own pair exactly (file_areas.origin_node_"
            "fingerprint is unrelated dead Phase-1/2 scaffolding, left "
            "untouched, same precedent boards.origin_node_fingerprint "
            "already set). files.link_event_json mirrors posts."
            "link_event_json -- a self-originated file's queued file_"
            "descriptor, read fresh each sync pass. "
            "remote_files is new: a carried (non-origin) file's catalogue "
            "entry, deliberately *not* a row in files -- that table's own "
            "invariant ('a file row is only ever created after its bytes "
            "are already safely written to storage') stays true "
            "unconditionally, and a catalogued-but-not-yet-fetched file is "
            "a genuinely different state files was never designed to "
            "represent. fetched_file_id is set only once a chunk transfer "
            "completes and verifies, at which point the content is "
            "promoted into a real files row. link_file_transfers/"
            "link_file_transfer_chunks track this node's own outbound "
            "fetches only (never anything about serving one out -- the "
            "serving side is stateless per chunk request, bounded by an "
            "in-memory per-peer concurrent-transfer count, nothing to "
            "persist); transfer_id is deterministic (content hash of "
            "file_id + this node's own fingerprint) so a resumed fetch "
            "naturally reuses the same row rather than restarting; "
            "link_file_transfer_chunks' (transfer_id, chunk_index) primary "
            "key is the exact-dedup mechanism a resent/duplicate chunk "
            "request is checked against."
        ),
        sql="""
        ALTER TABLE file_areas ADD COLUMN link_genesis_json TEXT;
        ALTER TABLE file_areas ADD COLUMN link_origin_fingerprint TEXT;
        ALTER TABLE files ADD COLUMN link_event_json TEXT;

        CREATE TABLE remote_files (
            id                  INTEGER PRIMARY KEY,
            file_id             TEXT NOT NULL UNIQUE,
            area_id             INTEGER NOT NULL REFERENCES file_areas(id),
            origin_fingerprint  TEXT NOT NULL,
            filename            TEXT NOT NULL,
            description         TEXT,
            size_bytes          INTEGER NOT NULL,
            sha256              TEXT NOT NULL,
            created_at          TEXT NOT NULL,
            link_event_json     TEXT NOT NULL,
            fetched_file_id     TEXT REFERENCES files(file_id)
        );
        CREATE INDEX idx_remote_files_area_id ON remote_files(area_id);

        CREATE TABLE link_file_transfers (
            id                   INTEGER PRIMARY KEY,
            transfer_id          TEXT NOT NULL UNIQUE,
            remote_file_id       TEXT NOT NULL REFERENCES remote_files(file_id),
            total_size           INTEGER NOT NULL,
            chunk_size           INTEGER NOT NULL,
            bytes_received       INTEGER NOT NULL DEFAULT 0,
            status               TEXT NOT NULL CHECK (status IN ('in_progress', 'completed', 'failed')),
            temp_path            TEXT,
            created_at           TEXT NOT NULL,
            updated_at           TEXT NOT NULL
        );

        CREATE TABLE link_file_transfer_chunks (
            transfer_id   TEXT NOT NULL REFERENCES link_file_transfers(transfer_id),
            chunk_index   INTEGER NOT NULL,
            chunk_id      TEXT NOT NULL,
            received_at   TEXT NOT NULL,
            PRIMARY KEY (transfer_id, chunk_index)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #93: link_events gains a nullable file_area_id column, "
            "the file-area-scoped counterpart to board_id/channel_id above "
            "-- populated for the two file-area-scoped object types "
            "(file_area_genesis, file_descriptor) that carry payload.area_id "
            "directly. Unlike board_id (populated only by save_event, since "
            "every board-scoped type that skips save_event's generic path "
            "does its own link_events insert with its own board_id) and "
            "channel_id (populated only for channel_genesis, since channel_"
            "message also does its own insert), file_area_id needs both: "
            "save_event still handles file_area_genesis generically, but "
            "file_descriptor already skips save_event entirely (netbbs.link."
            "files.materialize_carried_file_descriptor inserts its own "
            "link_events row directly, same shape as board_post/channel_"
            "message) -- that insert gains its own file_area_id column too. "
            "Backfilled via json_extract against the already-stored "
            "envelope for both types, then indexed the same way -- serves "
            "the new file-area inventory/pull-catch-up diff query (design "
            "doc §11, extending issue #85's own mechanism to file areas)."
        ),
        sql="""
        ALTER TABLE link_events ADD COLUMN file_area_id TEXT;

        UPDATE link_events
        SET file_area_id = json_extract(envelope_json, '$.envelope.payload.area_id')
        WHERE object_type IN ('file_area_genesis', 'file_descriptor');

        CREATE INDEX idx_link_events_file_area_id ON link_events(file_area_id, object_type);
        """,
    ),
    Migration(
        description=(
            "Issue #100: session_history, backing the caller-facing "
            "'last N sessions' screen. One row per authenticated login "
            "(netbbs.net.login_flow.run_authenticated_session, the shared "
            "entry point every transport funnels through), not every raw "
            "connection -- an unauthenticated visit to the login prompt "
            "isn't a 'session' in the sense callers asked to see. "
            "user_id is ON DELETE SET NULL with a denormalized "
            "username_label (the posts.author_user_id / author_label "
            "precedent) so a row -- and the fact *someone* connected -- "
            "survives the account itself being deleted later; "
            "disconnected_at starts NULL and is filled in once the "
            "session's authenticated portion ends, so a still-connected "
            "session's row is visible immediately, not only in "
            "retrospect. Row-count-bounded on every insert (see "
            "netbbs.session_history), the same reasoning link_diagnostic_"
            "log's own pruning already established: an unbounded table "
            "fed by every login over a node's lifetime needs an explicit "
            "cap, and this feature only ever wants the most recent slice "
            "anyway."
        ),
        sql="""
        CREATE TABLE session_history (
            id               INTEGER PRIMARY KEY,
            user_id          INTEGER REFERENCES users(id) ON DELETE SET NULL,
            username_label   TEXT NOT NULL,
            connected_at     TEXT NOT NULL,
            disconnected_at  TEXT
        );

        CREATE INDEX idx_session_history_connected_at ON session_history(connected_at);
        """,
    ),
    Migration(
        description=(
            "Issue #110: session_history.interrupted_at, distinguishing a "
            "session that ended cleanly (disconnected_at set, exactly as "
            "issue #100 already recorded it) from one still NULL only "
            "because the process that owned it never reached its own "
            "run_authenticated_session finally: block at all -- a hard "
            "kill, power loss, or crash, the same class of gap issue #34 "
            "already named for stale upload-staging files. Every pre-"
            "existing NULL disconnected_at row predates this column and is "
            "therefore, by construction, left over from some earlier "
            "process instance -- netbbs.__main__.run() reconciles exactly "
            "those (interrupted_at set to this startup's time, "
            "disconnected_at deliberately left NULL so it's never confused "
            "with a real recorded disconnect moment) once, at startup, "
            "before any listener can accept a new session and create a "
            "genuinely live NULL/NULL row of its own."
        ),
        sql="""
        ALTER TABLE session_history ADD COLUMN interrupted_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #111: session_history.name_visible_fallback, closing a "
            "privacy reversal issue #100's own denormalization otherwise "
            "left open. _session_history_display_name re-checks the "
            "account's *current* session_history_name_visible preference "
            "live, which is exactly right while the account still exists "
            "(an opt-out takes effect immediately, retroactively, for "
            "every one of that user's still-existing rows) -- but once "
            "the account is deleted, that preference row is gone too, "
            "and the pre-#111 code unconditionally fell back to showing "
            "the denormalized username_label regardless of what the user "
            "had chosen. A user who opted out, then had their account "
            "deleted, would have that hidden name revealed in every "
            "historical row the moment deletion completed. This column "
            "is kept in sync with the account's session_history_name_"
            "visible preference for as long as the account exists -- set "
            "from that same current preference on every new row "
            "(default 1, matching that preference's own opt-out-not-opt-"
            "in default) and updated across every one of that user's "
            "existing rows whenever the preference itself changes "
            "(netbbs.session_history.set_session_history_name_visible) -- "
            "so it always reflects the exact value that was in effect "
            "immediately before deletion, not whatever happened to be "
            "true back when a given row was first created. Consulted "
            "only as the fallback once user_id is NULL and there is no "
            "longer a live preference to re-check at all; while the "
            "account exists, the live re-check in _session_history_"
            "display_name remains the source of truth exactly as issue "
            "#100 already established."
        ),
        sql="""
        ALTER TABLE session_history ADD COLUMN name_visible_fallback INTEGER NOT NULL DEFAULT 1;
        """,
    ),
    Migration(
        description=(
            "Issue #126: Phase-4 local trust persistence. The tables keep "
            "node/user subjects and the integrity/resource/content dimensions "
            "separate; routing reliability remains in link_reliability and is "
            "intentionally not referenced here. Inputs are immutable or "
            "reversibly cleared/revoked, while link_trust_effective_states is "
            "the restart-safe derived projection and link_trust_decision_audit "
            "preserves every state transition. Reporter independence is an "
            "explicit local trust-domain assignment rather than fingerprint "
            "counting. Signed wire objects are deliberately not defined by "
            "this migration -- issue #127 will validate their envelopes before "
            "calling the local domain API introduced with this schema."
        ),
        sql="""
        CREATE TABLE link_trust_domains (
            domain_id      TEXT PRIMARY KEY,
            display_name   TEXT NOT NULL,
            weight         REAL NOT NULL DEFAULT 1.0 CHECK (weight >= 0.0 AND weight <= 1.0),
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        );

        CREATE TABLE link_trust_anchors (
            fingerprint    TEXT PRIMARY KEY,
            reason         TEXT NOT NULL,
            actor_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at     TEXT NOT NULL
        );

        CREATE TABLE link_trust_reporters (
            fingerprint       TEXT PRIMARY KEY,
            domain_id         TEXT NOT NULL REFERENCES link_trust_domains(domain_id),
            can_vouch_nodes   INTEGER NOT NULL DEFAULT 0 CHECK (can_vouch_nodes IN (0, 1)),
            can_vouch_users   INTEGER NOT NULL DEFAULT 0 CHECK (can_vouch_users IN (0, 1)),
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        );

        CREATE TABLE link_trust_reporter_scopes (
            reporter_fingerprint TEXT NOT NULL REFERENCES link_trust_reporters(fingerprint) ON DELETE CASCADE,
            dimension            TEXT NOT NULL CHECK (dimension IN ('identity_integrity', 'resource_behavior', 'content_conduct')),
            category             TEXT NOT NULL,
            PRIMARY KEY (reporter_fingerprint, dimension, category)
        );

        CREATE TABLE link_trust_subjects (
            subject_id             TEXT PRIMARY KEY,
            subject_kind           TEXT NOT NULL CHECK (subject_kind IN ('node', 'user')),
            node_fingerprint       TEXT NOT NULL,
            opaque_user_id         TEXT,
            first_accepted_at      TEXT NOT NULL,
            first_verified_hello_at TEXT,
            CHECK (
                (subject_kind = 'node' AND opaque_user_id IS NULL AND first_verified_hello_at IS NOT NULL)
                OR (subject_kind = 'user' AND opaque_user_id IS NOT NULL AND first_verified_hello_at IS NULL)
            ),
            UNIQUE (subject_kind, node_fingerprint, opaque_user_id)
        );

        CREATE TABLE link_trust_activity_days (
            subject_id    TEXT NOT NULL REFERENCES link_trust_subjects(subject_id) ON DELETE CASCADE,
            activity_date TEXT NOT NULL,
            direct        INTEGER NOT NULL CHECK (direct IN (0, 1)),
            PRIMARY KEY (subject_id, activity_date)
        );

        CREATE TABLE link_trust_signals (
            content_id            TEXT PRIMARY KEY,
            issuer_fingerprint    TEXT NOT NULL,
            subject_id            TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            dimension             TEXT NOT NULL CHECK (dimension IN ('identity_integrity', 'resource_behavior', 'content_conduct')),
            category              TEXT NOT NULL,
            evidence_class        TEXT NOT NULL CHECK (evidence_class IN ('self_verifying', 'observer_attested', 'subjective')),
            observed_at           TEXT NOT NULL,
            issued_at             TEXT NOT NULL,
            declared_expires_at   TEXT NOT NULL,
            effective_expires_at  TEXT NOT NULL,
            received_at           TEXT NOT NULL,
            evidence_json         TEXT,
            explanation           TEXT,
            revoked_by_content_id TEXT,
            revoked_at            TEXT,
            retention_hold        INTEGER NOT NULL DEFAULT 0 CHECK (retention_hold IN (0, 1))
        );
        CREATE INDEX idx_link_trust_signals_active
            ON link_trust_signals(subject_id, dimension, effective_expires_at);
        CREATE INDEX idx_link_trust_signals_issuer
            ON link_trust_signals(issuer_fingerprint, received_at);

        CREATE TABLE link_trust_local_observations (
            observation_id      TEXT PRIMARY KEY,
            subject_id          TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            dimension           TEXT NOT NULL CHECK (dimension IN ('identity_integrity', 'resource_behavior', 'content_conduct')),
            category            TEXT NOT NULL,
            evidence_class      TEXT NOT NULL CHECK (evidence_class IN ('self_verifying', 'observer_attested', 'subjective')),
            observed_at         TEXT NOT NULL,
            expires_at          TEXT NOT NULL,
            evidence_json       TEXT,
            explanation         TEXT,
            cleared_at          TEXT,
            retention_hold      INTEGER NOT NULL DEFAULT 0 CHECK (retention_hold IN (0, 1))
        );
        CREATE INDEX idx_link_trust_observations_active
            ON link_trust_local_observations(subject_id, dimension, expires_at);

        CREATE TABLE link_trust_vouches (
            content_id            TEXT PRIMARY KEY,
            issuer_fingerprint    TEXT NOT NULL,
            subject_id            TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            issued_at             TEXT NOT NULL,
            declared_expires_at   TEXT NOT NULL,
            effective_expires_at  TEXT NOT NULL,
            received_at           TEXT NOT NULL,
            explanation           TEXT,
            revoked_by_content_id TEXT,
            revoked_at            TEXT,
            retention_hold        INTEGER NOT NULL DEFAULT 0 CHECK (retention_hold IN (0, 1))
        );
        CREATE INDEX idx_link_trust_vouches_active
            ON link_trust_vouches(subject_id, effective_expires_at);

        CREATE TABLE link_trust_overrides (
            override_id    INTEGER PRIMARY KEY,
            subject_id     TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            dimension      TEXT NOT NULL CHECK (dimension IN ('identity_integrity', 'resource_behavior', 'content_conduct')),
            state          TEXT NOT NULL CHECK (state IN ('probationary', 'established', 'quarantined', 'blocked')),
            reason         TEXT NOT NULL,
            actor_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at     TEXT NOT NULL,
            expires_at     TEXT,
            cleared_at     TEXT
        );
        CREATE INDEX idx_link_trust_overrides_active
            ON link_trust_overrides(subject_id, dimension, created_at);

        CREATE TABLE link_trust_effective_states (
            subject_id             TEXT NOT NULL REFERENCES link_trust_subjects(subject_id) ON DELETE CASCADE,
            dimension              TEXT NOT NULL CHECK (dimension IN ('identity_integrity', 'resource_behavior', 'content_conduct')),
            state                  TEXT NOT NULL CHECK (state IN ('probationary', 'established', 'quarantined', 'blocked')),
            reason_code            TEXT NOT NULL,
            recovery_started_at    TEXT,
            explanation_json       TEXT NOT NULL,
            evaluated_at           TEXT NOT NULL,
            PRIMARY KEY (subject_id, dimension)
        );

        CREATE TABLE link_trust_decision_audit (
            audit_id         INTEGER PRIMARY KEY,
            subject_id       TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            dimension        TEXT NOT NULL CHECK (dimension IN ('identity_integrity', 'resource_behavior', 'content_conduct')),
            previous_state   TEXT,
            new_state        TEXT NOT NULL CHECK (new_state IN ('probationary', 'established', 'quarantined', 'blocked')),
            reason_code      TEXT NOT NULL,
            explanation_json TEXT NOT NULL,
            actor_user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at       TEXT NOT NULL
        );
        CREATE INDEX idx_link_trust_decision_audit_subject
            ON link_trust_decision_audit(subject_id, dimension, audit_id);

        CREATE TABLE link_trust_config_audit (
            audit_id       INTEGER PRIMARY KEY,
            object_kind    TEXT NOT NULL CHECK (object_kind IN ('anchor', 'domain', 'reporter')),
            object_id      TEXT NOT NULL,
            action         TEXT NOT NULL,
            details_json   TEXT NOT NULL,
            actor_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at     TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #127: immutable signed trust-object carrier storage. "
            "Trust objects remain outside link_events/content flood gossip; "
            "the original canonical envelope and detached issuer signature "
            "are retained so a carrier can serve the unchanged object."
        ),
        sql="""
        CREATE TABLE link_trust_wire_objects (
            content_id         TEXT PRIMARY KEY,
            issuer_fingerprint TEXT NOT NULL,
            object_type        TEXT NOT NULL CHECK (
                object_type IN (
                    'trust_signal', 'trust_revocation',
                    'trust_vouch', 'trust_vouch_revocation'
                )
            ),
            envelope_json      TEXT NOT NULL,
            signature_b64      TEXT NOT NULL,
            subject_id         TEXT,
            dimension          TEXT,
            category           TEXT,
            expires_at         TEXT,
            revoked_by_content_id TEXT,
            revoked_at         TEXT,
            received_at        TEXT NOT NULL
        );
        CREATE INDEX idx_link_trust_wire_issuer_page
            ON link_trust_wire_objects(issuer_fingerprint, received_at, content_id);
        CREATE INDEX idx_link_trust_wire_active_quota
            ON link_trust_wire_objects(
                issuer_fingerprint, object_type, revoked_at, expires_at, subject_id, category
            );
        CREATE TABLE link_trust_pull_cursors (
            responder_fingerprint TEXT NOT NULL,
            issuer_fingerprint    TEXT NOT NULL,
            after_content_id      TEXT NOT NULL,
            updated_at            TEXT NOT NULL,
            PRIMARY KEY (responder_fingerprint, issuer_fingerprint)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #129: explicit category-scoped sole-authority trust exceptions. "
            "These are intentionally separate from trust-domain weight so weakening "
            "the two-domain rule is visible, reasoned, reversible, and auditable."
        ),
        sql="""
        CREATE TABLE link_trust_sole_authorities (
            reporter_fingerprint TEXT NOT NULL
                REFERENCES link_trust_reporters(fingerprint) ON DELETE CASCADE,
            dimension            TEXT NOT NULL CHECK (
                dimension IN ('identity_integrity', 'resource_behavior', 'content_conduct')
            ),
            category             TEXT NOT NULL,
            reason               TEXT NOT NULL,
            actor_user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at           TEXT NOT NULL,
            PRIMARY KEY (reporter_fingerprint, dimension, category),
            FOREIGN KEY (reporter_fingerprint, dimension, category)
                REFERENCES link_trust_reporter_scopes(
                    reporter_fingerprint, dimension, category
                ) ON DELETE CASCADE
        );

        CREATE TABLE link_trust_policy_audit (
            audit_id             INTEGER PRIMARY KEY,
            object_kind          TEXT NOT NULL CHECK (object_kind = 'sole_authority'),
            object_id            TEXT NOT NULL,
            action               TEXT NOT NULL,
            details_json         TEXT NOT NULL,
            actor_user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at           TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #130: separate local authority and acceptance policy for signed "
            "remote age/name attestations. Remote subjects remain stable Link user "
            "identities and never become local users."
        ),
        sql="""
        CREATE TABLE link_attestation_authorities (
            fingerprint    TEXT PRIMARY KEY,
            reason         TEXT NOT NULL,
            actor_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        );
        CREATE TABLE link_attestation_authority_scopes (
            authority_fingerprint TEXT NOT NULL
                REFERENCES link_attestation_authorities(fingerprint) ON DELETE CASCADE,
            attribute             TEXT NOT NULL CHECK (attribute IN ('age', 'name')),
            PRIMARY KEY (authority_fingerprint, attribute)
        );
        CREATE TABLE link_remote_attestations (
            content_id             TEXT PRIMARY KEY,
            issuer_fingerprint     TEXT NOT NULL,
            subject_id             TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            attribute              TEXT NOT NULL CHECK (attribute IN ('age', 'name')),
            attested_value         TEXT NOT NULL,
            subject_opt_in         INTEGER NOT NULL CHECK (subject_opt_in = 1),
            issued_at              TEXT NOT NULL,
            expires_at             TEXT NOT NULL,
            envelope_json          TEXT NOT NULL,
            signature_b64          TEXT NOT NULL,
            received_at            TEXT NOT NULL,
            revoked_by_content_id  TEXT,
            revoked_at             TEXT
        );
        CREATE INDEX idx_link_remote_attestations_subject
            ON link_remote_attestations(subject_id, attribute, issued_at);
        CREATE TABLE link_remote_attestation_revocations (
            content_id             TEXT PRIMARY KEY,
            issuer_fingerprint     TEXT NOT NULL,
            revoked_content_id     TEXT NOT NULL REFERENCES link_remote_attestations(content_id),
            envelope_json          TEXT NOT NULL,
            signature_b64          TEXT NOT NULL,
            issued_at              TEXT NOT NULL,
            received_at            TEXT NOT NULL
        );
        CREATE TABLE link_remote_attestation_overrides (
            override_id    INTEGER PRIMARY KEY,
            subject_id     TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            attribute      TEXT NOT NULL CHECK (attribute IN ('age', 'name')),
            accepted       INTEGER NOT NULL CHECK (accepted IN (0, 1)),
            reason         TEXT NOT NULL,
            actor_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at     TEXT NOT NULL,
            cleared_at     TEXT
        );
        CREATE TABLE link_remote_attestation_effective (
            subject_id             TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            attribute              TEXT NOT NULL CHECK (attribute IN ('age', 'name')),
            accepted               INTEGER NOT NULL CHECK (accepted IN (0, 1)),
            reason_code            TEXT NOT NULL,
            attestation_content_id TEXT REFERENCES link_remote_attestations(content_id),
            explanation_json       TEXT NOT NULL,
            evaluated_at           TEXT NOT NULL,
            PRIMARY KEY (subject_id, attribute)
        );
        CREATE TABLE link_remote_attestation_audit (
            audit_id       INTEGER PRIMARY KEY,
            subject_id     TEXT,
            object_kind    TEXT NOT NULL,
            object_id      TEXT NOT NULL,
            action         TEXT NOT NULL,
            details_json   TEXT NOT NULL,
            actor_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at     TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Dogfood feature request: per-user, per-resource-kind sort "
            "preference for the channel/board/file-area pickers, with "
            "Community- and category-scoped overrides (design doc). "
            "Three specificity levels in one table rather than three: "
            "category_id set means a category-scoped row, community_id "
            "set (with category_id NULL) means Community-scoped, both "
            "NULL means the bare per-kind global default. category_id "
            "is deliberately not a single FK -- board_categories/"
            "channel_categories/file_area_categories are three separate "
            "tables with independent id sequences, so resource_kind is "
            "what disambiguates a given category_id, the same polymorphic "
            "shape moderator_grants/user_follows already use for "
            "object_type/object_id."
        ),
        sql="""
        CREATE TABLE user_sort_preferences (
            id             INTEGER PRIMARY KEY,
            user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            resource_kind  TEXT NOT NULL CHECK (resource_kind IN ('channel', 'board', 'file_area')),
            community_id   INTEGER REFERENCES communities(id),
            category_id    INTEGER,
            sort_mode      TEXT NOT NULL CHECK (sort_mode IN ('activity', 'alphabetical', 'recent', 'volume')),
            created_at     TEXT NOT NULL,
            -- A category-scoped row's Community is implied by the
            -- category itself, not stored redundantly here -- keeps
            -- exactly one specificity dimension set at a time (global:
            -- neither; Community: community_id only; category:
            -- category_id only), which the three partial unique
            -- indexes below each assume.
            CHECK (community_id IS NULL OR category_id IS NULL)
        );

        -- SQLite treats every NULL as distinct for uniqueness purposes,
        -- so a plain UNIQUE(user_id, resource_kind, community_id,
        -- category_id) would not stop a user from getting two separate
        -- global (both NULL) rows for the same resource_kind -- three
        -- partial indexes, one per specificity level, same pattern
        -- moderator_grants' own idx_moderator_grants_per_object/
        -- idx_moderator_grants_blanket pair already established for an
        -- identical NULL-means-"blanket" shape.
        CREATE UNIQUE INDEX idx_user_sort_preferences_global
            ON user_sort_preferences(user_id, resource_kind)
            WHERE community_id IS NULL AND category_id IS NULL;
        CREATE UNIQUE INDEX idx_user_sort_preferences_community
            ON user_sort_preferences(user_id, resource_kind, community_id)
            WHERE community_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_user_sort_preferences_category
            ON user_sort_preferences(user_id, resource_kind, category_id)
            WHERE category_id IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Dogfood follow-up (SysOp reporting scouting): the admin "
            "dashboard's Backup/Update check lines only ever showed a "
            "single last-known point in time (netbbs.backup/"
            "netbbs.selfupdate's own single-value config keys, "
            "overwritten on every run) -- a SysOp could not tell 'this "
            "runs on a healthy schedule' from 'it happened to succeed "
            "once'. One shared table for both kinds of operational run, "
            "mirroring moderation_log's own 'one shared table rather "
            "than a bespoke log per feature' precedent -- 'backup' and "
            "'update_check' are simply two different `kind` values, not "
            "two separate tables to keep in sync. Bounded (pruned to the "
            "most recent rows per kind on every write, the same "
            "prune-on-insert discipline link_diagnostic_log already "
            "established) rather than growing forever, since this is "
            "reporting context for a SysOp, not a permanent audit trail."
        ),
        sql="""
        CREATE TABLE operational_run_history (
            id          INTEGER PRIMARY KEY,
            kind        TEXT NOT NULL CHECK (kind IN ('backup', 'update_check')),
            outcome     TEXT NOT NULL,
            detail      TEXT,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX idx_operational_run_history_kind
            ON operational_run_history(kind, id DESC);
        """,
    ),
    Migration(
        description=(
            "Issue #172: the door registry -- a SysOp-registered external "
            "program a caller can launch and play, attached to a board/"
            "community with the same coarse permission model as boards/ "
            "file areas. No `door_id` content-addressing (unlike boards/ "
            "file areas -- see their own comments): doors are local-only, "
            "single-player, session-scoped execution with no stated Link "
            "future in the locked design (issue #63/#167), so there is no "
            "later-federation reason to pay for a content-addressed ID "
            "here. `min_play_level` is a single gate (not a read/write "
            "split like boards/file areas) -- 'launch this door' is one "
            "action, not two. `executable_path`/`args` are stored "
            "separately, `args` as a JSON-encoded list of strings, so a "
            "door is always launched via `asyncio.create_subprocess_exec`'s "
            "argv-list form -- never through a shell, which would reopen "
            "shell-metacharacter injection from whatever a SysOp happens "
            "to type into the args field. No `working_dir` column: each "
            "launch gets a freshly created, per-session scratch directory "
            "(see netbbs.doors.runtime) rather than one shared static "
            "path, since two callers could launch the same door "
            "concurrently and each needs its own isolated drop-file."
        ),
        sql="""
        CREATE TABLE doors (
            id                INTEGER PRIMARY KEY,
            name              TEXT NOT NULL UNIQUE,
            description       TEXT,
            executable_path   TEXT NOT NULL,
            args              TEXT,
            min_play_level    INTEGER NOT NULL DEFAULT 0,
            pinned            INTEGER NOT NULL DEFAULT 0,
            created_at        TEXT NOT NULL,
            community_id      INTEGER REFERENCES communities(id)
        );

        CREATE INDEX idx_doors_community_id ON doors(community_id);
        """,
    ),
    Migration(
        description=(
            "Multiple SSH/public keys per account (dogfood report: a "
            "second device -- a phone, which can't have an existing "
            "private key copied onto it, so it generates its own -- had "
            "no way to gain SSH login without silently revoking every "
            "other device's key, since `users.public_key`/`fingerprint` "
            "could only ever hold one). Additive only, deliberately not "
            "a rebuild of `users` itself: `users` is a foreign-key "
            "parent for nine-plus other tables (see the 'Hard-delete "
            "support' migration above), and SQLite's implicit DELETE-"
            "before-DROP for a table with foreign_keys=ON would cascade "
            "through every one of them -- rebuilding the parent side of "
            "that graph is not safe the way rebuilding a child table is. "
            "`users.public_key`/`fingerprint` therefore stay exactly as "
            "they are, columns and CHECK constraints untouched, and are "
            "repurposed as a denormalized pointer to whichever key is "
            "this account's *primary* one (first registered, or "
            "promoted on removal) -- kept in sync by "
            "`netbbs.auth.users.add_ssh_key`/`remove_ssh_key`, the same "
            "columns every existing reader (`User.fingerprint`, chat "
            "message authorship, the SysOp user-list/detail display) "
            "already reads, so none of them need to change. Actual login "
            "now checks every row here, not just the primary. Backfill "
            "copies each account's existing single key into its first "
            "row, labeled 'default'."
        ),
        sql="""
        CREATE TABLE user_ssh_keys (
            id           INTEGER PRIMARY KEY,
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            label        TEXT NOT NULL,
            public_key   TEXT NOT NULL,
            fingerprint  TEXT NOT NULL UNIQUE,
            created_at   TEXT NOT NULL
        );

        CREATE INDEX idx_user_ssh_keys_user_id ON user_ssh_keys(user_id);

        INSERT INTO user_ssh_keys (user_id, label, public_key, fingerprint, created_at)
            SELECT id, 'default', public_key, fingerprint, created_at
            FROM users WHERE public_key IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Authenticated Link node-profile observation history. Fingerprints remain identity "
            "keys; friendly and DNS names are mutable presentation claims."
        ),
        sql="""
        CREATE TABLE link_node_identity_observations (
            id                     INTEGER PRIMARY KEY,
            node_fingerprint       TEXT NOT NULL,
            previous_fingerprint   TEXT,
            friendly_name          TEXT,
            previous_friendly_name TEXT,
            canonical_dns_name     TEXT,
            previous_dns_name      TEXT,
            severity               TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'security')),
            kind                   TEXT NOT NULL CHECK (kind IN ('first_seen', 'friendly_name_changed', 'dns_name_changed', 'cryptographic_identity_changed')),
            observed_at            TEXT NOT NULL,
            dismissed_at           TEXT
        );
        CREATE INDEX idx_link_node_identity_observations_fingerprint
            ON link_node_identity_observations(node_fingerprint, id DESC);
        CREATE INDEX idx_link_node_identity_observations_dns
            ON link_node_identity_observations(canonical_dns_name, id DESC);
        """,
    ),
    Migration(
        description=(
            "Issue #275 (the #165 MRC gateway scoping's implementation): per-channel "
            "MRC room mapping. channels.mrc_room names the MRC hub room a local "
            "channel is bridged to (NULL = not bridged -- design doc §16 Decision 2: "
            "bridging is per-channel, explicit, off by default); channels.mrc_paused "
            "is the per-bridge disable that keeps the mapping while sending and "
            "recording nothing. Same 'additive nullable column on channels, read by "
            "a helper in a Link-adjacent package, never on the Channel dataclass' "
            "shape as link_genesis_json above (netbbs.mrc.settings). One room maps "
            "to at most one channel (partial unique index; netbbs.mrc.settings also "
            "checks case-insensitively before writing, since MRC room names are not "
            "case-sensitive on the hub). The node-wide hub settings live in "
            "node_config key/value rows (mrc_*), no new table."
        ),
        sql="""
        ALTER TABLE channels ADD COLUMN mrc_room TEXT;
        ALTER TABLE channels ADD COLUMN mrc_paused INTEGER NOT NULL DEFAULT 0;
        CREATE UNIQUE INDEX idx_channels_mrc_room ON channels(mrc_room) WHERE mrc_room IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #275 review follow-up: channel_messages.external_source names the outside "
            "network a recorded line came from ('mrc'; NULL = local or Link-carried), so "
            "trusted-scrollback snapshots and Link queueing can refuse to attest it as this "
            "node's own content. Also rebuilds idx_channels_mrc_room on lower(mrc_room): MRC "
            "room names are case-insensitive on the hub, and netbbs.mrc.settings' own "
            "lower() check before writing is not a constraint against a second writer."
        ),
        sql="""
        ALTER TABLE channel_messages ADD COLUMN external_source TEXT;
        DROP INDEX idx_channels_mrc_room;
        CREATE UNIQUE INDEX idx_channels_mrc_room ON channels(lower(mrc_room)) WHERE mrc_room IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #300 (MRC open rooms): channels.mrc_origin tells a SysOp-mapped bridge "
            "(NULL) from an MRC room a caller opened on demand ('caller' -- a real channel "
            "row named mrc:<room>, materialized the way a carried Link channel is, never "
            "Link-able, retired by the bridge's sweeper when idle); channels.mrc_last_active_at "
            "is what that sweeper reads. Additive nullable columns, same shape as mrc_room. "
            "The open-room switch, defaults, cap, retention and blocklist live in node_config "
            "(mrc_open_rooms*), no new table. The mrc: name prefix becomes reserved for open "
            "rooms with this release; a local channel created earlier under such a name "
            "(nothing stopped a SysOp typing one) is renamed local-mrc:<rest> so it can "
            "neither block a room from opening nor impersonate one, and its live membership "
            "is unaffected because a migration only ever runs before the node starts."
        ),
        sql="""
        ALTER TABLE channels ADD COLUMN mrc_origin TEXT;
        ALTER TABLE channels ADD COLUMN mrc_last_active_at TEXT;
        UPDATE channels SET name = CASE
            WHEN NOT EXISTS (SELECT 1 FROM channels o WHERE lower(o.name) = lower('local-' || channels.name))
            THEN 'local-' || name
            WHEN NOT EXISTS (SELECT 1 FROM channels o WHERE lower(o.name) = lower('local-' || channels.name || '-' || channels.id))
            THEN 'local-' || name || '-' || id
            ELSE 'local-' || name || '-' || substr(channel_id, 1, 16)
        END
        WHERE lower(name) LIKE 'mrc:%';
        """,
    ),
    Migration(
        description="Versioned door compatibility profiles and bounded last-run diagnostics (issue #296)",
        sql="""
        ALTER TABLE doors ADD COLUMN profile_json TEXT;
        ALTER TABLE doors ADD COLUMN last_diagnostic TEXT;
        """,
    ),
    Migration(
        description=(
            "MRC room names longer than the protocol's 20 characters (issue #376): a channel a "
            "SysOp mapped to such a room is unmapped (the hub never knew the room by that name; "
            "the SysOp remaps it), and a room a caller opened is renamed to its first 20 "
            "characters when no other row's first 20 characters match, else unmapped too -- and "
            "an unmapped caller row also loses its open-room origin, so it neither counts against "
            "the cap nor waits for a sweeper that cannot see it. Rows unmapped this way keep their "
            "name and scrollback."
        ),
        sql="""
        UPDATE channels SET mrc_room = substr(mrc_room, 1, 20)
        WHERE mrc_room IS NOT NULL AND length(mrc_room) > 20 AND mrc_origin = 'caller'
          AND NOT EXISTS (
            SELECT 1 FROM channels o WHERE o.id != channels.id AND o.mrc_room IS NOT NULL
              AND lower(substr(o.mrc_room, 1, 20)) = lower(substr(channels.mrc_room, 1, 20))
          );
        UPDATE channels SET mrc_room = NULL, mrc_paused = 0, mrc_origin = NULL, mrc_last_active_at = NULL
        WHERE mrc_room IS NOT NULL AND length(mrc_room) > 20;
        """,
    ),
    Migration(
        description=(
            "Issue #520 (from #470): a door's outbound hook -- a per-door, SysOp-enabled "
            "allowlist of boards it may post to. `label` is the door's posting identity and "
            "is deliberately NOT a `users` row: `users` carries a CHECK constraint requiring "
            "at least one credential, so a credential-less service account cannot exist "
            "without weakening it, and `posts.author_user_id` is already nullable for exactly "
            "this shape (see netbbs.link.boards' own import path, which authors a post with "
            "no local account behind it). UNIQUE and NOCASE because "
            "`netbbs.net.chat_flow._resolve_message_author` resolves a stored author by "
            "*username*, not by id, so a label colliding with an account would make the door "
            "speak in that account's nick and verified-name styling. "
            "`door_outbound_history` is a separate table rather than a COUNT over `posts` so "
            "that deleting a door's output cannot silently raise its own ceiling; it is "
            "pruned to the rate window on every check, so it stays bounded by "
            "`posts_per_hour` per door."
        ),
        sql="""
        CREATE TABLE door_outbound (
            door_id                  INTEGER PRIMARY KEY
                                     REFERENCES doors(id) ON DELETE CASCADE,
            label                    TEXT NOT NULL UNIQUE COLLATE NOCASE,
            posts_per_hour           INTEGER NOT NULL DEFAULT 6,
            enabled_by_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
            last_refusal_logged_at   TEXT,
            created_at               TEXT NOT NULL
        );

        CREATE TABLE door_outbound_targets (
            id          INTEGER PRIMARY KEY,
            door_id     INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
            board_id    INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            created_at  TEXT NOT NULL,
            UNIQUE (door_id, board_id)
        );

        CREATE TABLE door_outbound_history (
            id          INTEGER PRIMARY KEY,
            door_id     INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
            created_at  TEXT NOT NULL
        );

        CREATE INDEX idx_door_outbound_history_door
            ON door_outbound_history(door_id, created_at);
        """,
    ),
    Migration(
        description="Retain an MRC author's foreground color without changing stored message text or identity.",
        sql="""
        ALTER TABLE channel_messages ADD COLUMN mrc_nick_color INTEGER
            CHECK (mrc_nick_color IS NULL OR (external_source IS 'mrc' AND mrc_nick_color BETWEEN 0 AND 15));
        """,
    ),
    Migration(
        description=(
            "Issue #584: the issuing half of remote identity attestations. Objects this "
            "node signs for its own Link-visible attestations, the revocations that "
            "retire them, and the per-authority pull cursor a subscriber advances. "
            "`user_id` is SET NULL rather than CASCADE so a deleted account leaves its "
            "signed rows behind to be revoked, instead of stranding live copies on "
            "every subscriber until they expire."
        ),
        sql="""
        CREATE TABLE link_issued_remote_attestations (
            content_id             TEXT PRIMARY KEY,
            object_type            TEXT NOT NULL CHECK (object_type IN (
                                       'remote_identity_attestation',
                                       'remote_identity_attestation_revocation')),
            user_id                INTEGER REFERENCES users(id) ON DELETE SET NULL,
            attribute              TEXT CHECK (attribute IS NULL OR attribute IN ('age', 'name')),
            attested_value         TEXT,
            envelope_json          TEXT NOT NULL,
            signature_b64          TEXT NOT NULL,
            issued_at              TEXT NOT NULL,
            expires_at             TEXT,
            signing_key_fingerprint TEXT,
            revoked_by_content_id  TEXT,
            revoked_at             TEXT,
            created_at             TEXT NOT NULL
        );

        CREATE INDEX idx_link_issued_remote_attestations_active
            ON link_issued_remote_attestations(user_id, attribute, revoked_at);

        CREATE TABLE link_attestation_pull_cursors (
            responder_fingerprint  TEXT NOT NULL,
            issuer_fingerprint     TEXT NOT NULL,
            after_content_id       TEXT NOT NULL,
            updated_at             TEXT NOT NULL,
            PRIMARY KEY (responder_fingerprint, issuer_fingerprint)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #596: the issuer-side attestation recipient list, and redaction of a "
            "retired attestation's value. `link_attestation_recipients` is the set of "
            "nodes this node serves its signed attestations to; it starts empty and is "
            "seeded from nothing, so an upgraded node shares with nobody until its SysOp "
            "names someone. `redacted_at` marks a row whose value-bearing columns have been "
            "blanked: the row itself stays, on the issuer so a pull cursor naming it "
            "still resolves to a position, on the receiver because its revocation, "
            "effective-projection and audit rows reference it. The envelope and signature "
            "columns are NOT NULL in both tables, so a redacted row holds empty strings "
            "there rather than NULL. Rows already revoked are redacted here; rows that "
            "have merely expired are left to the first sync pass, which knows what time "
            "it is, and are not served in the meantime because the page query filters on "
            "liveness when it is read."
        ),
        sql="""
        CREATE TABLE link_attestation_recipients (
            fingerprint    TEXT PRIMARY KEY,
            reason         TEXT NOT NULL,
            actor_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        );

        ALTER TABLE link_issued_remote_attestations ADD COLUMN redacted_at TEXT;
        ALTER TABLE link_remote_attestations ADD COLUMN redacted_at TEXT;

        UPDATE link_issued_remote_attestations
           SET attested_value = NULL, envelope_json = '', signature_b64 = '',
               redacted_at = revoked_at
         WHERE object_type = 'remote_identity_attestation' AND revoked_at IS NOT NULL;

        UPDATE link_remote_attestations
           SET attested_value = '', envelope_json = '', signature_b64 = '',
               redacted_at = revoked_at
         WHERE revoked_at IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #594: usernames of deleted accounts, held so the next registrant "
            "cannot inherit the previous holder's Link identity. `local_user_id` on the "
            "wire is the username, and `users.username` is unique only among live rows, "
            "so a freed name carried its Link mail address, post authorship, trust state "
            "and any live attestation to whoever took it next. Written by `delete_user` "
            "on a node that has ever run Link; a node that never has records nothing and "
            "keeps reusable names. `COLLATE NOCASE` on the key matches "
            "`idx_users_username_nocase`, so 'Bob' is held exactly as 'bob' is unique. "
            "Starts empty: past deletions are named only in the moderation log's free "
            "text, and reconstructing reservations from a log line would retire the "
            "wrong names. "
            "The second statement seeds `link_has_run`, the sticky marker that says this "
            "node has ever run Link, for a node that did so before the marker existed. It "
            "has to be inferred once, here, from what Link leaves behind, because after "
            "this migration the marker is only ever set by a startup with Link on, and a "
            "node upgraded with Link switched off would otherwise read as never having "
            "run it. Any one artifact is enough: a stored peer, a retained event, a "
            "board, channel or file area with a Link genesis, a piece of Link mail, or a "
            "recorded decision to run Link. Stored peers alone are not, since a node can "
            "originate a linked board and republish it later without ever having stored "
            "one (Codex review of #620). Over-inclusion is harmless: the cost is a held "
            "name a SysOp can release."
        ),
        sql="""
        CREATE TABLE retired_usernames (
            username    TEXT PRIMARY KEY COLLATE NOCASE,
            retired_at  TEXT NOT NULL
        );

        INSERT OR IGNORE INTO node_config (key, value)
        SELECT 'link_has_run', 'true'
         WHERE EXISTS (SELECT 1 FROM link_peers)
            OR EXISTS (SELECT 1 FROM link_events)
            OR EXISTS (SELECT 1 FROM boards WHERE link_genesis_json IS NOT NULL)
            OR EXISTS (SELECT 1 FROM channels WHERE link_genesis_json IS NOT NULL)
            OR EXISTS (SELECT 1 FROM file_areas WHERE link_genesis_json IS NOT NULL)
            OR EXISTS (SELECT 1 FROM mail_messages
                        WHERE link_event_json IS NOT NULL OR link_source_event_id IS NOT NULL)
            OR EXISTS (SELECT 1 FROM node_config
                        WHERE key = 'link_configured_enabled' AND value = 'true')
            OR EXISTS (SELECT 1 FROM node_config
                        WHERE key = 'link_onboarding_participation' AND value = 'accepted');
        """,
    ),
    Migration(
        description=(
            "Issue #589, slice 1: the subjects this node's SysOp has chosen to vouch for. "
            "An intent, not a signed object: the screen that records it holds no signing "
            "key, and the offline admin console has no node identity at all, so the sync "
            "pass signs. The signed vouch itself lives in `link_trust_wire_objects` under "
            "this node's own fingerprint, which is what the trust pull already serves. "
            "A withdrawn intent keeps its row, with who withdrew it and when: "
            "`link_trust_config_audit` constrains `object_kind` to anchor, domain and "
            "reporter, so this table is its own history. The partial unique index is what "
            "makes 'the standing intent for a subject' one row."
        ),
        sql="""
        CREATE TABLE link_trust_vouch_intents (
            intent_id             INTEGER PRIMARY KEY,
            subject_id            TEXT NOT NULL REFERENCES link_trust_subjects(subject_id),
            explanation           TEXT NOT NULL,
            actor_user_id         INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at            TEXT NOT NULL,
            withdrawn_at          TEXT,
            withdrawn_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL
        );
        CREATE UNIQUE INDEX idx_link_trust_vouch_intents_standing
            ON link_trust_vouch_intents(subject_id) WHERE withdrawn_at IS NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #630: identities learned from a carrier rather than from a hello. Same "
            "columns as `link_peers`, and deliberately a separate table: a row in "
            "`link_peers` means a completed hello, which is what mail, relay and every "
            "pull route check, and a flag column would have made every present and future "
            "reader of that table responsible for remembering it. `introduced_by` is the "
            "carrier that served the bundle, kept for the SysOp's benefit only; the bundle "
            "verifies against itself, so nothing is trusted on the carrier's word. "
            "`link_known_identities` is the union the display layer reads, so that a "
            "friendly name and, more to the point, the warning about a familiar name under "
            "a different key apply to an introduced node exactly as to a peer. A peer's row "
            "wins where both exist."
        ),
        sql="""
        CREATE TABLE link_introduced_identities (
            fingerprint       TEXT PRIMARY KEY,
            root_public_key   TEXT NOT NULL,
            transitions_json  TEXT NOT NULL,
            descriptor_json   TEXT NOT NULL,
            introduced_by     TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        );

        CREATE VIEW link_known_identities AS
            SELECT fingerprint, descriptor_json FROM link_peers
            UNION ALL
            SELECT fingerprint, descriptor_json FROM link_introduced_identities
             WHERE fingerprint NOT IN (SELECT fingerprint FROM link_peers);
        """,
    ),
    Migration(
        description=(
            "Issue #627: the signed trust objects of nodes nobody can dial, deposited here "
            "by their issuers so that subscribers can fetch them. Deliberately not rows in "
            "`link_trust_wire_objects`: that table is what this node has admitted and acts "
            "on, where an object already present counts as replayed and is never applied, "
            "so a deposit stored there would be swallowed if the SysOp later named its "
            "issuer a reporter, and until then would make a vouch this node merely carries "
            "look like one it counts. Served in `rowid` order for the reason the admitted "
            "store is. `link_trust_carriage_marks` is the last object each depositor handed "
            "over, whether or not it was kept: a depositor names it on its next deposit, and a "
            "relay that does not recognize it has lost something, to a restore for instance, "
            "and says so. `link_trust_deposit_cursors` is the other side: how far into its own "
            "objects this node has got at each relay that serves it, and what that relay said "
            "the last time it refused."
        ),
        sql="""
        CREATE TABLE link_trust_carried_objects (
            content_id         TEXT PRIMARY KEY,
            issuer_fingerprint TEXT NOT NULL,
            object_type        TEXT NOT NULL,
            envelope_json      TEXT NOT NULL,
            signature_b64      TEXT NOT NULL,
            expires_at         TEXT,
            received_at        TEXT NOT NULL
        );
        CREATE INDEX idx_link_trust_carried_issuer ON link_trust_carried_objects(issuer_fingerprint);

        CREATE TABLE link_trust_carriage_marks (
            issuer_fingerprint TEXT PRIMARY KEY,
            last_content_id    TEXT NOT NULL,
            updated_at         TEXT NOT NULL
        );

        CREATE TABLE link_trust_deposit_cursors (
            relay_fingerprint  TEXT PRIMARY KEY,
            last_rowid         INTEGER NOT NULL,
            last_refusal       TEXT,
            updated_at         TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #683: what this node decided about each Link resource it holds a "
            "genesis for and does not carry. Before this, 'declined' was inferred from a "
            "genesis in `link_events` with no local row, which a carry-cap refusal, a "
            "SysOp's deletion and a crash between saving and materializing all produced "
            "alike. `offered` waits for the SysOp to accept it; `excluded` stays out until "
            "the SysOp reverses it; a carried resource has a local row and no entry here. "
            "`reason` says how it got here (`cap`, `refused`, `deleted`, `sysop`, `migrated`) "
            "and `actor_user_id` is the SysOp who decided, NULL when the node did. Every "
            "genesis already without a local copy becomes `offered`: its history cannot be "
            "recovered, and offered is the state that loses nothing and forces nothing."
        ),
        sql="""
        CREATE TABLE link_carry_decisions (
            kind          TEXT NOT NULL CHECK (kind IN ('boards', 'channels', 'file_areas')),
            resource_id   TEXT NOT NULL,
            state         TEXT NOT NULL CHECK (state IN ('offered', 'excluded')),
            reason        TEXT NOT NULL,
            decided_at    TEXT NOT NULL,
            actor_user_id INTEGER,
            PRIMARY KEY (kind, resource_id)
        );

        INSERT OR IGNORE INTO link_carry_decisions (kind, resource_id, state, reason, decided_at)
            SELECT DISTINCT 'boards', board_id, 'offered', 'migrated', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
              FROM link_events
             WHERE object_type = 'board_genesis' AND board_id IS NOT NULL
               AND board_id NOT IN (SELECT board_id FROM boards WHERE link_genesis_json IS NOT NULL);
        INSERT OR IGNORE INTO link_carry_decisions (kind, resource_id, state, reason, decided_at)
            SELECT DISTINCT 'channels', channel_id, 'offered', 'migrated', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
              FROM link_events
             WHERE object_type = 'channel_genesis' AND channel_id IS NOT NULL
               AND channel_id NOT IN (SELECT channel_id FROM channels WHERE link_genesis_json IS NOT NULL);
        INSERT OR IGNORE INTO link_carry_decisions (kind, resource_id, state, reason, decided_at)
            SELECT DISTINCT 'file_areas', file_area_id, 'offered', 'migrated', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
              FROM link_events
             WHERE object_type = 'file_area_genesis' AND file_area_id IS NOT NULL
               AND file_area_id NOT IN (SELECT area_id FROM file_areas WHERE link_genesis_json IS NOT NULL);
        """,
    ),
    Migration(
        description=(
            "Issue #683: `link_hidden_at` on boards, channels and file areas. Set when the "
            "SysOp deletes a carried Link resource whose origin is another node: the row and "
            "everything in it are kept, but it is invisible to callers and content "
            "administration, not carried, and takes no new content, until Restore clears it "
            "again or Purge deletes it for real. Its name stays taken meanwhile."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN link_hidden_at TEXT;
        ALTER TABLE channels ADD COLUMN link_hidden_at TEXT;
        ALTER TABLE file_areas ADD COLUMN link_hidden_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #520 slice 2: a door's outbound hook may also speak one-line messages in "
            "chat channels a SysOp allows. `door_outbound_channel_targets` is the channel "
            "allowlist, beside the board one; `suspended_at` is set when a channel moderator "
            "mutes the door there (`/mute <label>`), with `suspended_until` NULL for an "
            "indefinite mute, the same shape `channel_restrictions` gives a caller -- a door "
            "is not an account, so it cannot have a row there. Chat lines get their own "
            "ceiling (`chat_lines_per_hour`, default 30) and `door_outbound_history.kind` "
            "keeps the two debits apart, so a chatty door cannot spend its board budget "
            "or the reverse."
        ),
        sql="""
        ALTER TABLE door_outbound ADD COLUMN chat_lines_per_hour INTEGER NOT NULL DEFAULT 30;

        ALTER TABLE door_outbound_history ADD COLUMN kind TEXT NOT NULL DEFAULT 'board'
            CHECK (kind IN ('board', 'chat'));

        CREATE TABLE door_outbound_channel_targets (
            id                    INTEGER PRIMARY KEY,
            door_id               INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
            channel_id            INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            suspended_at          TEXT,
            suspended_until       TEXT,
            suspended_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            suspension_reason     TEXT,
            created_at            TEXT NOT NULL,
            UNIQUE (door_id, channel_id)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #727: `scheduled_backups` records every backup the node's own backup "
            "schedule created, so retention can delete old ones without ever touching a "
            "manual backup or anything else in the destination directory. A row is written "
            "only after its backup succeeded, and removed when retention deletes the "
            "directory (or finds it already gone)."
        ),
        sql="""
        CREATE TABLE scheduled_backups (
            id          INTEGER PRIMARY KEY,
            path        TEXT NOT NULL UNIQUE,
            created_at  TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #710: a board post counts as read only once it is opened. A board "
            "cursor's `last_seen_arrival_id` becomes a floor -- every post at or below it "
            "is read -- and `user_board_opened_posts` holds the posts opened above it, by "
            "their arrival id (`posts.id`). The floor advances over an unbroken run of "
            "opened posts and their rows go; past 500 rows per user and board the floor "
            "moves up to the oldest kept one. Existing cursors are the floors, so nobody's "
            "history is reset. A board cursor still without an arrival id (issue #72's "
            "backfill found its post already deleted) read by feed position; its floor is "
            "the arrival id just below the first root past that position, and the roots "
            "above the floor it had read become opened rows, so its read state carries "
            "over exactly. A trigger drops a post's opened rows when the post is deleted: "
            "`posts.id` can be reused once the newest row is gone, and a stale row would "
            "mark the next post read."
        ),
        sql="""
        CREATE TABLE user_board_opened_posts (
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            board_id     INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            post_row_id  INTEGER NOT NULL,
            PRIMARY KEY (user_id, board_id, post_row_id)
        ) WITHOUT ROWID;
        CREATE INDEX idx_user_board_opened_posts_post ON user_board_opened_posts(board_id, post_row_id);

        CREATE TRIGGER trg_posts_delete_opened AFTER DELETE ON posts
        BEGIN
            DELETE FROM user_board_opened_posts WHERE board_id = OLD.board_id AND post_row_id = OLD.id;
        END;

        INSERT INTO user_board_opened_posts (user_id, board_id, post_row_id)
        SELECT c.user_id, c.object_id, p.id FROM user_read_cursors c
        JOIN posts p ON p.board_id = c.object_id AND p.post_id = p.root_post_id
        WHERE c.object_type = 'board' AND c.last_seen_arrival_id IS NULL
          AND (p.created_at, p.post_id) <= (c.last_seen_created_at, c.last_seen_stable_id)
          AND p.id > (
              SELECT MIN(q.id) FROM posts q
              WHERE q.board_id = c.object_id AND q.post_id = q.root_post_id
                AND (q.created_at, q.post_id) > (c.last_seen_created_at, c.last_seen_stable_id)
          );

        UPDATE user_read_cursors
        SET last_seen_arrival_id = COALESCE(
            (
                SELECT MIN(q.id) - 1 FROM posts q
                WHERE q.board_id = user_read_cursors.object_id AND q.post_id = q.root_post_id
                  AND (q.created_at, q.post_id)
                      > (user_read_cursors.last_seen_created_at, user_read_cursors.last_seen_stable_id)
            ),
            (
                SELECT MAX(q.id) FROM posts q
                WHERE q.board_id = user_read_cursors.object_id AND q.post_id = q.root_post_id
            ),
            0
        )
        WHERE object_type = 'board' AND last_seen_arrival_id IS NULL;

        -- The same cap the runtime keeps (`OPENED_POSTS_CAP`, 500): past it
        -- the floor moves up to the oldest of the newest 500 rows.
        UPDATE user_read_cursors
        SET last_seen_arrival_id = (
            SELECT o.post_row_id FROM user_board_opened_posts o
            WHERE o.user_id = user_read_cursors.user_id AND o.board_id = user_read_cursors.object_id
            ORDER BY o.post_row_id DESC LIMIT 1 OFFSET 499
        )
        WHERE object_type = 'board' AND (
            SELECT COUNT(*) FROM user_board_opened_posts o
            WHERE o.user_id = user_read_cursors.user_id AND o.board_id = user_read_cursors.object_id
        ) > 500;

        DELETE FROM user_board_opened_posts
        WHERE post_row_id <= (
            SELECT c.last_seen_arrival_id FROM user_read_cursors c
            WHERE c.user_id = user_board_opened_posts.user_id AND c.object_type = 'board'
              AND c.object_id = user_board_opened_posts.board_id
        );
        """,
    ),
    Migration(
        description=(
            "Issue #711: `allow_color` on boards -- whether this node shows the color an "
            "author put in a post (pipe codes, SGR limited to colors, bold, underline and "
            "blink; `netbbs.rendering.post_body`). Off by default, so no board changes on "
            "upgrade. A carried board follows this node's own setting."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN allow_color INTEGER NOT NULL DEFAULT 0;

        -- Search indexes a body's plain text from now on (`netbbs.search.
        -- reindex_post`); what is already indexed is rewritten the same way,
        -- one current version per edit chain, as `reindex_post` picks it.
        DELETE FROM post_search;
        INSERT INTO post_search (subject, body, board_id, root_post_id)
        SELECT p.subject, netbbs_plain_post_body(p.body), p.board_id, p.root_post_id
          FROM posts p
         WHERE p.status = 'approved'
           AND p.id = (
               SELECT q.id FROM posts q
                WHERE q.root_post_id = p.root_post_id AND q.board_id = p.board_id AND q.status = 'approved'
                ORDER BY q.created_at DESC, q.id DESC
                LIMIT 1
           );
        """,
    ),
    Migration(
        description=(
            "Issue #766: `last_direct_contact_at` on link_peers -- when this node last "
            "heard from a peer itself (a hello or an events exchange), which the SysOp's "
            "Link status and trust node picker show as last contact. `updated_at` also "
            "moves when a peer's descriptor arrives secondhand in another node's peer "
            "list, so a dead peer looked live. Existing rows start from `updated_at`, "
            "the best information there is."
        ),
        sql="""
        ALTER TABLE link_peers ADD COLUMN last_direct_contact_at TEXT;
        UPDATE link_peers SET last_direct_contact_at = updated_at;
        """,
    ),
    Migration(
        description=(
            "Issue #711: `layout` on posts -- `prose` (reflowed to the reader's width) or "
            "`art` (written in the ANSI art editor: every line stays a line). Set by the "
            "editor that wrote the post, on its root row; its edits follow the root. A "
            "carried post takes it from the optional `layout` field of its `board_post` "
            "event, and is prose without one."
        ),
        sql="""
        ALTER TABLE posts ADD COLUMN layout TEXT NOT NULL DEFAULT 'prose' CHECK (layout IN ('prose', 'art'));

        -- A revision -- an edit, a moderator edit, a tombstone, local or
        -- carried -- takes its root's layout, so a pending edit of an art
        -- post shows as art in the moderator's preview too.
        CREATE TRIGGER trg_posts_revision_layout AFTER INSERT ON posts
        WHEN NEW.post_id != NEW.root_post_id
        BEGIN
            UPDATE posts SET layout = COALESCE(
                (SELECT r.layout FROM posts r WHERE r.post_id = NEW.root_post_id AND r.board_id = NEW.board_id),
                'prose'
            )
            WHERE id = NEW.id;
        END;

        -- A node upgraded after it already carried art posts materialized
        -- them as prose; their retained signed events still say "art".
        UPDATE posts SET layout = 'art'
         WHERE post_id = root_post_id
           AND post_id IN (
               SELECT content_id FROM link_events
                WHERE object_type = 'board_post'
                  AND json_extract(envelope_json, '$.envelope.payload.layout') = 'art'
           );
        UPDATE posts SET layout = (
            SELECT r.layout FROM posts r WHERE r.post_id = posts.root_post_id AND r.board_id = posts.board_id
        )
         WHERE post_id != root_post_id
           AND EXISTS (
               SELECT 1 FROM posts r
                WHERE r.post_id = posts.root_post_id AND r.board_id = posts.board_id AND r.layout = 'art'
           );
        """,
    ),
    Migration(
        description=(
            "Issue #692: `post_rejections` records every post a moderator rejected here -- "
            "local or carried, a new post or an edit -- by its `post_id` (for a carried post, "
            "its event's content id), with who, when and an optional reason. Rejecting still "
            "deletes the post row; this record is what makes the decision last. A carried "
            "post's signed event is kept (§9.3), so without it `[R]epair carried posts` "
            "re-materialized, and published, the post the moderator refused. Earlier "
            "rejections are taken from the moderation log."
        ),
        sql="""
        CREATE TABLE post_rejections (
            post_id              TEXT PRIMARY KEY,
            board_id             INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            rejected_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            rejected_at          TEXT NOT NULL,
            reason               TEXT
        );

        -- Rejections made before this table existed are in the moderation
        -- log (`delete_post` logged each with the post id as its detail).
        -- Without them the first repair after upgrading would republish
        -- every post already refused.
        INSERT OR IGNORE INTO post_rejections (post_id, board_id, rejected_by_user_id, rejected_at)
        SELECT m.detail, m.object_id, m.actor_user_id, m.created_at
          FROM moderation_log m
         WHERE m.action = 'reject' AND m.object_type = 'board' AND m.detail IS NOT NULL
           AND m.object_id IN (SELECT id FROM boards)
         ORDER BY m.id;

        -- A refused carried post an earlier repair already brought back is
        -- taken down again, where nothing depends on it: a root with no
        -- replies and no revisions (anything else keeps its row, for a
        -- moderator to remove). Its search entry goes with it.
        -- An edit with no later edit built on it is taken down the same way,
        -- and its post's search entry falls back to the version before it.
        CREATE TEMP TABLE resurrected_rejections AS
        SELECT p.post_id, p.root_post_id, p.board_id FROM posts p JOIN post_rejections r ON r.post_id = p.post_id
         WHERE EXISTS (SELECT 1 FROM link_events e WHERE e.content_id = p.post_id)
           AND NOT EXISTS (SELECT 1 FROM posts c WHERE c.parent_post_id = p.post_id)
           AND NOT EXISTS (SELECT 1 FROM posts c WHERE c.edit_of_post_id = p.post_id)
           AND (p.post_id != p.root_post_id
                OR NOT EXISTS (SELECT 1 FROM posts c WHERE c.root_post_id = p.post_id AND c.post_id != p.post_id));
        DELETE FROM post_search WHERE root_post_id IN (SELECT root_post_id FROM resurrected_rejections);
        DELETE FROM posts WHERE post_id IN (SELECT post_id FROM resurrected_rejections);
        INSERT INTO post_search (subject, body, board_id, root_post_id)
        SELECT p.subject, netbbs_plain_post_body(p.body), p.board_id, p.root_post_id
          FROM posts p
         WHERE p.root_post_id IN (SELECT root_post_id FROM resurrected_rejections)
           AND p.status = 'approved'
           AND p.id = (
               SELECT q.id FROM posts q
                WHERE q.root_post_id = p.root_post_id AND q.board_id = p.board_id AND q.status = 'approved'
                ORDER BY q.created_at DESC, q.id DESC
                LIMIT 1
           );
        DROP TABLE resurrected_rejections;
        """,
    ),
    Migration(
        description=(
            "Issue #675: a post's pin and expiry exemption belong to the post, not to one "
            "revision. Both were stored per row, and an edit started unpinned and "
            "unexempt, so an exempt post's edit expired and the post fell back to its "
            "pre-edit text. Every revision now carries its root's flags: a flag already "
            "set on any revision moves to the root, the root's flags are copied to its "
            "revisions, and a trigger gives every new revision -- local or carried -- its "
            "root's flags. A removed (tombstoned) post is neither pinned nor kept: removal "
            "clears both, so the placeholder neither stays at the top of the board nor "
            "outlives the board's expiry."
        ),
        sql="""
        UPDATE posts SET pinned = 1
         WHERE post_id = root_post_id AND pinned = 0
           AND EXISTS (
               SELECT 1 FROM posts v
                WHERE v.root_post_id = posts.post_id AND v.board_id = posts.board_id AND v.pinned = 1
           );
        UPDATE posts SET exempt_from_expiry = 1
         WHERE post_id = root_post_id AND exempt_from_expiry = 0
           AND EXISTS (
               SELECT 1 FROM posts v
                WHERE v.root_post_id = posts.post_id AND v.board_id = posts.board_id
                  AND v.exempt_from_expiry = 1
           );
        UPDATE posts SET
            pinned = (SELECT r.pinned FROM posts r WHERE r.post_id = posts.root_post_id AND r.board_id = posts.board_id),
            exempt_from_expiry = (
                SELECT r.exempt_from_expiry FROM posts r
                 WHERE r.post_id = posts.root_post_id AND r.board_id = posts.board_id
            )
         WHERE post_id != root_post_id
           AND EXISTS (SELECT 1 FROM posts r WHERE r.post_id = posts.root_post_id AND r.board_id = posts.board_id);
        UPDATE posts SET pinned = 0, exempt_from_expiry = 0
         WHERE EXISTS (
             SELECT 1 FROM posts t
              WHERE t.root_post_id = posts.root_post_id AND t.board_id = posts.board_id
                AND t.tombstoned_at IS NOT NULL
         );

        CREATE TRIGGER trg_posts_revision_flags AFTER INSERT ON posts
        WHEN NEW.post_id != NEW.root_post_id
        BEGIN
            UPDATE posts SET
                pinned = COALESCE(
                    (SELECT r.pinned FROM posts r WHERE r.post_id = NEW.root_post_id AND r.board_id = NEW.board_id), 0
                ),
                exempt_from_expiry = COALESCE(
                    (SELECT r.exempt_from_expiry FROM posts r
                      WHERE r.post_id = NEW.root_post_id AND r.board_id = NEW.board_id), 0
                )
            WHERE id = NEW.id;
        END;

        -- The pinned block is looked up on every board and area opening; a
        -- partial index keeps that from scanning a board's whole history.
        -- Roots only: every revision carries its root's flag, and a long edit
        -- history must not cost the lookup a row per revision.
        CREATE INDEX idx_posts_pinned ON posts(board_id, created_at, post_id)
            WHERE pinned = 1 AND post_id = root_post_id;
        CREATE INDEX idx_files_pinned ON files(area_id, status, created_at, file_id) WHERE pinned = 1;

        CREATE TRIGGER trg_posts_tombstone_clears_flags AFTER INSERT ON posts
        WHEN NEW.tombstoned_at IS NOT NULL
        BEGIN
            UPDATE posts SET pinned = 0, exempt_from_expiry = 0
            WHERE root_post_id = NEW.root_post_id AND board_id = NEW.board_id;
        END;
        """,
    ),
    Migration(
        description=(
            "Issue #777: `descriptor_first_stored_at` on link_peers, link_introduced_identities "
            "and link_peer_candidates -- when this node first stored the descriptor the row now "
            "holds, moved only when the descriptor itself changes. The node map (design doc "
            "§8.12) caps a descriptor's signed `created_at` at it, so that a descriptor dated in "
            "the future cannot keep a node fresh. `first_named_at` on link_peer_candidates is "
            "when a peer list first named the candidate, which the SysOp's node map shows. "
            "Existing rows start from `updated_at`, the best information there is: it is no "
            "earlier than the descriptor was first stored. `link_node_numbers` gives each node "
            "the map lists a small permanent number, assigned the first time the map meets it "
            "and never reused, so that #3 means the same node to every caller and the SysOp. "
            "`last_direct_contact_at` on link_introduced_identities: an introduced node the "
            "SysOp has established may hold an authenticated real-time session with this one "
            "without ever completing a hello, and that session is contact; it starts empty."
        ),
        sql="""
        ALTER TABLE link_peers ADD COLUMN descriptor_first_stored_at TEXT;
        UPDATE link_peers SET descriptor_first_stored_at = updated_at;
        ALTER TABLE link_introduced_identities ADD COLUMN descriptor_first_stored_at TEXT;
        UPDATE link_introduced_identities SET descriptor_first_stored_at = updated_at;
        ALTER TABLE link_introduced_identities ADD COLUMN last_direct_contact_at TEXT;
        ALTER TABLE link_peer_candidates ADD COLUMN descriptor_first_stored_at TEXT;
        ALTER TABLE link_peer_candidates ADD COLUMN first_named_at TEXT;
        UPDATE link_peer_candidates SET descriptor_first_stored_at = updated_at, first_named_at = updated_at;

        CREATE TABLE link_node_numbers (
            fingerprint  TEXT PRIMARY KEY,
            number       INTEGER NOT NULL UNIQUE
        );
        """,
    ),
    Migration(
        description=(
            "Issue #675: `withdrawn` on posts -- the revision is an author's withdrawal, "
            "the text replaced with \"[withdrawn by author]\". Set on a local withdrawal and "
            "on a carried `board_post_edit` that carries `\"withdrawn\": true` (design doc "
            "§16). A withdrawal clears the post's pin and expiry exemption, as a removal "
            "does: a withdrawn post neither stays at the top of the board nor outlives its "
            "expiry. Unlike a removal it is not final; the author may edit again."
        ),
        sql="""
        ALTER TABLE posts ADD COLUMN withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1));

        -- Only the rows that still hold a flag: a withdrawal is not final,
        -- so a remote author can alternate edits and withdrawals, and each
        -- one must not rewrite the whole chain.
        CREATE TRIGGER trg_posts_withdrawal_clears_flags AFTER INSERT ON posts
        WHEN NEW.withdrawn = 1
        BEGIN
            UPDATE posts SET pinned = 0, exempt_from_expiry = 0
            WHERE root_post_id = NEW.root_post_id AND board_id = NEW.board_id
              AND (pinned = 1 OR exempt_from_expiry = 1);
        END;

        -- A post's current revision is its newest approved one in receipt
        -- order (`id`), looked up once per listed post: without this index a
        -- long carried chain is read and sorted whole on every board opening.
        CREATE INDEX idx_posts_root_board_status_id ON posts(root_post_id, board_id, status, id);
        -- Its created_at twin no longer serves any query: every lookup by root
        -- now orders by id, and this index's prefix covers the rest.
        DROP INDEX IF EXISTS idx_posts_root_post_id_board_id_status_created_at;
        """,
    ),
    Migration(
        description=(
            "Issue #678: `moderation_notices` -- what an author is told once, at the main "
            "menu, when a moderator approves or rejects their held post or edit, with the "
            "rejection's reason. A notice is deleted once shown. Gone with the author or the board."
        ),
        sql="""
        CREATE TABLE moderation_notices (
            id          INTEGER PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            board_id    INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            post_id     TEXT NOT NULL,
            subject     TEXT NOT NULL,
            is_edit     INTEGER NOT NULL DEFAULT 0,
            outcome     TEXT NOT NULL CHECK (outcome IN ('approved', 'rejected')),
            reason      TEXT,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX idx_moderation_notices_user ON moderation_notices(user_id);
        """,
    ),
    Migration(
        description=(
            "Issue #681: `position` on board, file-area and chat categories -- the SysOp's "
            "order among a category's siblings, which every listing follows. Existing "
            "categories keep today's alphabetical order."
        ),
        sql="""
        ALTER TABLE board_categories ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
        UPDATE board_categories SET position = (
            SELECT COUNT(*) FROM board_categories sibling
            WHERE sibling.parent_category_id IS board_categories.parent_category_id
              AND sibling.name < board_categories.name
        );
        ALTER TABLE file_area_categories ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
        UPDATE file_area_categories SET position = (
            SELECT COUNT(*) FROM file_area_categories sibling
            WHERE sibling.parent_category_id IS file_area_categories.parent_category_id
              AND sibling.name < file_area_categories.name
        );
        ALTER TABLE channel_categories ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
        UPDATE channel_categories SET position = (
            SELECT COUNT(*) FROM channel_categories sibling
            WHERE sibling.parent_category_id IS channel_categories.parent_category_id
              AND sibling.name < channel_categories.name
        );
        """,
    ),
    Migration(
        description=(
            "Issue #681: `link_carried_to_review` -- boards, channels and file areas carried "
            "automatically over NetBBS Link that the SysOp has not opened yet. Keyed by the "
            "resource's Link id, which is never reused; a row goes when the SysOp opens the "
            "resource's screen. The dashboard counts them."
        ),
        sql="""
        CREATE TABLE link_carried_to_review (
            kind        TEXT NOT NULL CHECK (kind IN ('boards', 'channels', 'file_areas')),
            resource_id TEXT NOT NULL,
            carried_at  TEXT NOT NULL,
            PRIMARY KEY (kind, resource_id)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #835: `signup_answers` -- a caller's answer to the SysOp's optional signup "
            "question, kept on the pending account for the approver and deleted on approval. "
            "The question is stored beside it, since the SysOp may reword it later. Goes "
            "with the account (ON DELETE CASCADE), so declining a signup removes it too."
        ),
        sql="""
        CREATE TABLE signup_answers (
            user_id     INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            question    TEXT NOT NULL,
            answer      TEXT NOT NULL,
            answered_at TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #838: `position` on communities -- the SysOp's order, which the Communities "
            "list follows. Existing Communities keep today's alphabetical (case-insensitive) order."
        ),
        sql="""
        ALTER TABLE communities ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
        UPDATE communities SET position = (
            SELECT COUNT(*) FROM communities other
            WHERE other.name COLLATE NOCASE < communities.name COLLATE NOCASE
               OR (other.name COLLATE NOCASE = communities.name COLLATE NOCASE AND other.name < communities.name)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #839: `position` on boards and file_areas -- the SysOp's order, which caller "
            "lists now follow by default instead of re-sorting by activity on every visit. "
            "Existing rows keep the order they were created in; a trigger puts every new row, "
            "local or carried over the Link, last. user_sort_preferences is rebuilt so its "
            "CHECK accepts the new 'sysop' sort mode (nothing references that table)."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
        UPDATE boards SET position = (SELECT COUNT(*) FROM boards other WHERE other.id <= boards.id);
        CREATE TRIGGER boards_position_last AFTER INSERT ON boards
        BEGIN
            UPDATE boards SET position = (SELECT COALESCE(MAX(position), 0) + 1 FROM boards WHERE id != NEW.id)
            WHERE id = NEW.id;
        END;

        ALTER TABLE file_areas ADD COLUMN position INTEGER NOT NULL DEFAULT 0;
        UPDATE file_areas SET position = (SELECT COUNT(*) FROM file_areas other WHERE other.id <= file_areas.id);
        CREATE TRIGGER file_areas_position_last AFTER INSERT ON file_areas
        BEGIN
            UPDATE file_areas SET position = (SELECT COALESCE(MAX(position), 0) + 1 FROM file_areas WHERE id != NEW.id)
            WHERE id = NEW.id;
        END;

        CREATE TABLE user_sort_preferences_new (
            id             INTEGER PRIMARY KEY,
            user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            resource_kind  TEXT NOT NULL CHECK (resource_kind IN ('channel', 'board', 'file_area')),
            community_id   INTEGER REFERENCES communities(id),
            category_id    INTEGER,
            sort_mode      TEXT NOT NULL CHECK (sort_mode IN ('sysop', 'activity', 'alphabetical', 'recent', 'volume')),
            created_at     TEXT NOT NULL,
            CHECK (community_id IS NULL OR category_id IS NULL)
        );
        INSERT INTO user_sort_preferences_new
            (id, user_id, resource_kind, community_id, category_id, sort_mode, created_at)
        SELECT id, user_id, resource_kind, community_id, category_id, sort_mode, created_at
        FROM user_sort_preferences;
        DROP TABLE user_sort_preferences;
        ALTER TABLE user_sort_preferences_new RENAME TO user_sort_preferences;
        CREATE UNIQUE INDEX idx_user_sort_preferences_global
            ON user_sort_preferences(user_id, resource_kind)
            WHERE community_id IS NULL AND category_id IS NULL;
        CREATE UNIQUE INDEX idx_user_sort_preferences_community
            ON user_sort_preferences(user_id, resource_kind, community_id)
            WHERE community_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_user_sort_preferences_category
            ON user_sort_preferences(user_id, resource_kind, category_id)
            WHERE category_id IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #836: `users.staff_permissions` -- the staff permissions a SysOp gives an "
            "account below 255 (approve accounts, manage accounts, moderate everything; design "
            "doc §5.6), as a bitmask. 0 for every existing account, so nothing changes on upgrade."
        ),
        sql="""
        ALTER TABLE users ADD COLUMN staff_permissions INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description=(
            "Issue #836: `staff_away` -- a SysOp's or staff member's away notice (design doc "
            "§5.6): one line of plain text, when it was set, and an optional node-local return "
            "date after which it stops showing. One per person; goes with the account."
        ),
        sql="""
        CREATE TABLE staff_away (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            message TEXT NOT NULL,
            since   TEXT NOT NULL,
            until   TEXT
        );
        """,
    ),
    Migration(
        description=(
            "Issue #806: why Link mail was not delivered, and whether its sender has been told. "
            "`link_delivery_reason` keeps the recipient node's bounce reason (a signed bounce's "
            "reason, or the `link_policy_*` code of its trust-policy refusal); "
            "`link_delivery_notice_pending` is 1 from the moment a sent message bounces or expires "
            "until its sender has been told, at the main menu or in Sent. Mail that bounced "
            "before this migration is not flagged."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN link_delivery_reason TEXT;
        ALTER TABLE mail_messages ADD COLUMN link_delivery_notice_pending INTEGER NOT NULL DEFAULT 0;
        CREATE INDEX idx_mail_messages_link_delivery_notice
            ON mail_messages(sender_user_id)
            WHERE link_delivery_notice_pending = 1;
        """,
    ),
    Migration(
        description=(
            "Issue #819: `mail_messages.from_system` -- 1 for mail the BBS itself sent (a "
            "moderation rejection), which has no sender account (`sender_user_id` NULL). The "
            "flag, not the stored label, is what the mailbox shows as the system and what "
            "refuses a reply, so no account name can pass for it. 0 for every existing row: "
            "rejection mail sent before this came from the moderator's account and stays so."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN from_system INTEGER NOT NULL DEFAULT 0
            CHECK (from_system IN (0, 1));
        """,
    ),
    Migration(
        description=(
            "Issue #820: `link_mail_refusals` -- the Link mail this node refused (trust policy, "
            "or a delivery bounce), for the SysOp console: the sender's home node and user name, "
            "the reason, how it arrived, when, and how often. One row per letter "
            "(`message_content_id`), bounded by `netbbs.link.mail_refusals`. Never the recipient, "
            "subject or body. Empty on upgrade: refusals before it were not kept."
        ),
        sql="""
        CREATE TABLE link_mail_refusals (
            id                      INTEGER PRIMARY KEY,
            message_content_id      TEXT NOT NULL UNIQUE,
            sender_node_fingerprint TEXT NOT NULL,
            sender_user             TEXT,
            reason                  TEXT NOT NULL,
            via                     TEXT NOT NULL CHECK (via IN ('direct', 'relay')),
            first_refused_at        TEXT NOT NULL,
            last_refused_at         TEXT NOT NULL,
            attempts                INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX idx_link_mail_refusals_last ON link_mail_refusals(last_refused_at);
        """,
    ),
    Migration(
        description=(
            "Issue #817: `mail_blocks` -- the senders an account refuses mail from. A row names "
            "either a local account (`blocked_user_id`, so the block survives a rename) or a "
            "Link sender by its `user@<home-node-fingerprint>` address (never by the node's "
            "display name, which can change). Both sides go with their account: deleting the "
            "blocker or the blocked local account removes the row."
        ),
        sql="""
        CREATE TABLE mail_blocks (
            id               INTEGER PRIMARY KEY,
            user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            blocked_user_id  INTEGER REFERENCES users(id) ON DELETE CASCADE,
            blocked_address  TEXT COLLATE NOCASE,
            created_at       TEXT NOT NULL,
            CHECK ((blocked_user_id IS NULL) != (blocked_address IS NULL))
        );
        CREATE UNIQUE INDEX idx_mail_blocks_local
            ON mail_blocks(user_id, blocked_user_id) WHERE blocked_user_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_mail_blocks_link
            ON mail_blocks(user_id, blocked_address) WHERE blocked_address IS NOT NULL;
        CREATE INDEX idx_mail_blocks_blocked_user ON mail_blocks(blocked_user_id);
        """,
    ),
    Migration(
        description=(
            "Issue #818: deleting an account no longer deletes the Sent copies of the mail it "
            "received. `mail_messages` is rebuilt (SQLite cannot change a foreign key in place; "
            "the same child-table rebuild as the 'Link messages' migration, safe because no "
            "table references mail_messages) with `recipient_user_id` ON DELETE SET NULL, like "
            "`sender_user_id`, and a new `recipient_label`: the deleted recipient's name, which "
            "the sender's Sent copy shows. `netbbs.mail.release_mail_of_deleted_account_"
            "without_commit` marks the deleted account's side first, so the relaxed CHECK still "
            "refuses a row with no recipient of either kind unless its recipient side is "
            "deleted. Every column and index migrations 93-94 added is carried over. "
            "Rows no one could see any more are cleaned up: mail with no local sender "
            "(received over Link, or from an account already deleted) gets its sender side "
            "marked deleted, so the recipient's delete removes it, and such rows the recipient "
            "already deleted are removed now. Also `mail_eviction_notices`: how many read "
            "messages the mailbox cap removed from an account since its owner was last told."
        ),
        sql="""
        CREATE TABLE mail_messages_new (
            id                            INTEGER PRIMARY KEY,
            sender_user_id                INTEGER REFERENCES users(id) ON DELETE SET NULL,
            sender_label                  TEXT NOT NULL,
            recipient_user_id             INTEGER REFERENCES users(id) ON DELETE SET NULL,
            recipient_remote_address      TEXT,
            subject                       TEXT NOT NULL,
            body                          TEXT NOT NULL,
            created_at                    TEXT NOT NULL,
            read_at                       TEXT,
            sender_deleted_at             TEXT,
            recipient_deleted_at          TEXT,
            link_event_json               TEXT,
            link_event_content_id         TEXT,
            link_delivery_status          TEXT CHECK (
                link_delivery_status IN ('pending', 'delivered', 'bounced', 'expired')
                OR link_delivery_status IS NULL
            ),
            link_source_event_id          TEXT,
            link_delivery_reason          TEXT,
            link_delivery_notice_pending  INTEGER NOT NULL DEFAULT 0,
            from_system                   INTEGER NOT NULL DEFAULT 0 CHECK (from_system IN (0, 1)),
            recipient_label               TEXT,
            CHECK (recipient_user_id IS NULL OR recipient_remote_address IS NULL),
            CHECK (
                recipient_user_id IS NOT NULL
                OR recipient_remote_address IS NOT NULL
                OR recipient_deleted_at IS NOT NULL
            )
        );
        INSERT INTO mail_messages_new
            (id, sender_user_id, sender_label, recipient_user_id, recipient_remote_address,
             subject, body, created_at, read_at, sender_deleted_at, recipient_deleted_at,
             link_event_json, link_event_content_id, link_delivery_status, link_source_event_id,
             link_delivery_reason, link_delivery_notice_pending, from_system)
            SELECT id, sender_user_id, sender_label, recipient_user_id, recipient_remote_address,
                subject, body, created_at, read_at, sender_deleted_at, recipient_deleted_at,
                link_event_json, link_event_content_id, link_delivery_status, link_source_event_id,
                link_delivery_reason, link_delivery_notice_pending, from_system
            FROM mail_messages;
        DROP TABLE mail_messages;
        ALTER TABLE mail_messages_new RENAME TO mail_messages;
        CREATE INDEX idx_mail_messages_recipient
            ON mail_messages(recipient_user_id, recipient_deleted_at, created_at);
        CREATE INDEX idx_mail_messages_sender
            ON mail_messages(sender_user_id, sender_deleted_at, created_at);
        CREATE INDEX idx_mail_messages_link_event_content_id
            ON mail_messages(link_event_content_id)
            WHERE link_event_content_id IS NOT NULL;
        CREATE INDEX idx_mail_messages_link_pending
            ON mail_messages(link_delivery_status)
            WHERE link_delivery_status = 'pending';
        CREATE INDEX idx_mail_messages_link_delivery_notice
            ON mail_messages(sender_user_id)
            WHERE link_delivery_notice_pending = 1;

        UPDATE mail_messages
           SET sender_deleted_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
         WHERE sender_user_id IS NULL AND recipient_remote_address IS NULL AND sender_deleted_at IS NULL;
        DELETE FROM mail_messages
         WHERE sender_deleted_at IS NOT NULL AND recipient_deleted_at IS NOT NULL;

        CREATE TABLE mail_eviction_notices (
            user_id  INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            evicted  INTEGER NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #874: `mail_messages.link_relay_handoff_at` -- when this node left a "
            "still-pending Link letter in a relay mailbox for its recipient's node to collect. "
            "The letter stays `pending`; Sent shows it as with a relay, and the sync pass "
            "expires it with reason `no_answer` once 14 days pass with no answer. NULL for "
            "every existing row: a pending letter cannot be told apart from one pushed "
            "directly, so mail handed to a relay before this migration keeps waiting as before."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN link_relay_handoff_at TEXT;
        CREATE INDEX idx_mail_messages_link_relay_handoff
            ON mail_messages(link_relay_handoff_at)
            WHERE link_delivery_status = 'pending' AND link_relay_handoff_at IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #824: `mail_search`, an FTS5 table of every letter's subject and plain-text "
            "body, so the main menu's Find searches the caller's own mail the way it searches "
            "posts. One entry per `mail_messages` row, its rowid the letter's id, written and "
            "removed with the row by `netbbs.mail`/`netbbs.link.mail` (`netbbs.search."
            "index_mail_without_commit`/`unindex_mail_without_commit`). Whose mailbox a letter "
            "is in is not indexed: Find reads that from the row. Every letter already stored "
            "is indexed now."
        ),
        sql="""
        CREATE VIRTUAL TABLE mail_search USING fts5(subject, body);
        INSERT INTO mail_search (rowid, subject, body)
        SELECT id, subject, netbbs_plain_post_body(body) FROM mail_messages;
        """,
    ),
    Migration(
        description=(
            "Issue #828: `mail_messages.kept_at` -- when the recipient moved the letter to their "
            "Kept folder; NULL for every other letter, and for every existing one. It is the "
            "recipient's alone: Sent is never evicted, so it has nothing to keep. The mailbox "
            "cap (`netbbs.mail.make_room`) never evicts a kept letter, and a kept letter still "
            "counts toward `MAX_MAIL_PER_RECIPIENT`, so keeping cannot grow a mailbox past it."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN kept_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #827: a letter to several people is one ordinary letter per recipient, each "
            "with its own delivery state, linked by `mail_messages.mail_group_id`; "
            "`mail_group_to` is the JSON list of everyone it went to (or `{\"all\": true}` for "
            "SysOp mail to all callers), which each copy shows as its To. Both NULL for a letter "
            "to one person, and for every existing letter."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN mail_group_id TEXT;
        ALTER TABLE mail_messages ADD COLUMN mail_group_to TEXT;
        CREATE INDEX idx_mail_messages_group ON mail_messages(mail_group_id) WHERE mail_group_id IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #829: `mail_messages.first_read_at` -- when the recipient first opened the "
            "letter, the time a read receipt shows its sender. Unlike `read_at` it survives "
            "Mark unread, so a receipt, once given, stays. Every letter already read takes its "
            "`read_at`: receipts are on by default, and whether one shows is decided when it is "
            "shown, by both sides' current Profile preference, so a caller who turns receipts "
            "off hides these too."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN first_read_at TEXT;
        UPDATE mail_messages SET first_read_at = read_at WHERE read_at IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #830: `mail_file_refs` -- the files in this node's file areas a letter points "
            "at, one row per file, in the order attached (`position`). A file is named by its "
            "content-addressed `file_id`, which no later upload reuses, with its name, area and "
            "size as they were when it was attached, so a letter still names a file removed "
            "since. No foreign keys, deliberately: one to `mail_messages` would make that table a "
            "foreign-key parent, and a later rebuild of it would cascade through this one on "
            "DROP TABLE's implicit DELETE; rows go with their letter through `netbbs.mail`'s one "
            "delete helper instead, as `mail_search` entries do. Empty on upgrade. Link mail "
            "never has rows here: a Link copy names its files in its body."
        ),
        sql="""
        CREATE TABLE mail_file_refs (
            mail_id     INTEGER NOT NULL,
            position    INTEGER NOT NULL,
            file_id     TEXT NOT NULL,
            filename    TEXT NOT NULL,
            area_name   TEXT NOT NULL,
            size_bytes  INTEGER NOT NULL,
            PRIMARY KEY (mail_id, position)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #842 (F086): `post_file_refs` -- the files in this node's file areas a board "
            "post points at, one row per file per post revision (`posts.post_id`), in the order "
            "attached. The same columns as `mail_file_refs` and for the same reasons: a file is "
            "named by its content-addressed `file_id`, with its name, area and size as they were "
            "when attached. No foreign keys, deliberately, as for mail: rows go with their "
            "revision through `netbbs.file_refs.forget_orphaned_post_refs_without_commit`, which "
            "every hard delete of posts rows calls. Empty on upgrade. A post carried from another "
            "node never has rows here: it names its files in its body."
        ),
        sql="""
        CREATE TABLE post_file_refs (
            post_id     TEXT NOT NULL,
            position    INTEGER NOT NULL,
            file_id     TEXT NOT NULL,
            filename    TEXT NOT NULL,
            area_name   TEXT NOT NULL,
            size_bytes  INTEGER NOT NULL,
            PRIMARY KEY (post_id, position)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #922: `mail_messages.first_read_shared` -- 1 when the sender and the recipient "
            "both shared read receipts at the letter's first reading (`first_read_at`), else 0. A "
            "receipt shows only if both shared then and both share now, so neither side can turn "
            "receipts on for a moment to see what was read while they were off. A letter already "
            "read gets 1 unless its sender or its recipient has receipts off now: no released "
            "version had the switch (receipts on for everyone), so on an upgrade from a release "
            "every past reading counts as shared; a database that ran the unreleased #829 code "
            "has no record of when a caller switched, and their current setting is the closest "
            "proxy, erring toward not showing."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN first_read_shared INTEGER NOT NULL DEFAULT 0;
        UPDATE mail_messages SET first_read_shared = 1
        WHERE first_read_at IS NOT NULL
          AND sender_user_id IS NOT NULL
          AND recipient_user_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_preferences p
              WHERE p.key = 'mail_read_receipts' AND p.value = '0'
                AND p.user_id IN (mail_messages.sender_user_id, mail_messages.recipient_user_id)
          );
        """,
    ),
    Migration(
        description=(
            "Issue #919: `mail_messages.resent_at` -- when the sender last sent a Link letter "
            "that bounced or expired again with Resend, so Sent can show it as `resent` rather "
            "than as a failure still waiting on them. Set on the sender's copy the resend went "
            "to (for a letter to several people, on each copy resent); the new letter is a row "
            "of its own. NULL for every other letter, and for every existing one: nothing "
            "recorded which failed letters were resent before."
        ),
        sql="""
        ALTER TABLE mail_messages ADD COLUMN resent_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #745: a trusted reporter's scope saved as `dimension:*` was stored literally and "
            "matched no signal. Replace each such row with one row per category of that dimension "
            "(the categories `netbbs.link.trust` knew when this migration was written), as saving "
            "the grant now does, and drop that reporter's pull cursors so the next pass re-reads "
            "what was skipped, as `configure_trusted_reporter` does when a grant changes. Effective "
            "trust is recomputed at startup."
        ),
        sql="""
        WITH categories(dimension, category) AS (VALUES
            ('identity_integrity', 'signed_equivocation'),
            ('identity_integrity', 'revoked_key_use'),
            ('identity_integrity', 'invalid_authority'),
            ('identity_integrity', 'invalid_signature_delivery'),
            ('resource_behavior', 'malformed_traffic'),
            ('resource_behavior', 'request_flood'),
            ('resource_behavior', 'quota_evasion'),
            ('resource_behavior', 'inventory_nondelivery'),
            ('resource_behavior', 'relay_abuse'),
            ('content_conduct', 'spam'),
            ('content_conduct', 'harassment'),
            ('content_conduct', 'illegal_content'),
            ('content_conduct', 'off_topic'),
            ('content_conduct', 'other')
        )
        INSERT OR IGNORE INTO link_trust_reporter_scopes (reporter_fingerprint, dimension, category)
        SELECT scope.reporter_fingerprint, scope.dimension, categories.category
        FROM link_trust_reporter_scopes AS scope
        JOIN categories ON categories.dimension = scope.dimension
        WHERE scope.category = '*';
        DELETE FROM link_trust_pull_cursors WHERE issuer_fingerprint IN (
            SELECT reporter_fingerprint FROM link_trust_reporter_scopes WHERE category = '*'
        );
        DELETE FROM link_trust_reporter_scopes WHERE category = '*';
        """,
    ),
    Migration(
        description=(
            "Issue #992: automatic level promotion. `users.login_count` counts an account's logins, "
            "since `session_history` keeps only a few rows per account; it starts from the rows "
            "still there. `users.level_set_by_hand` marks an account whose level a person set, "
            "which keeps the promotion rules away from it. Before this, only a demotion is known "
            "to have been a person's choice that a rule must not undo, so accounts the moderation "
            "log shows demoted start marked; promotions made before rules existed are left free "
            "to climb further."
        ),
        sql="""
        ALTER TABLE users ADD COLUMN login_count INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE users ADD COLUMN level_set_by_hand INTEGER NOT NULL DEFAULT 0;
        UPDATE users SET login_count = (
            SELECT COUNT(*) FROM session_history WHERE session_history.user_id = users.id
        );
        UPDATE users SET level_set_by_hand = 1 WHERE id IN (
            SELECT target_user_id FROM moderation_log WHERE action = 'demote' AND target_user_id IS NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #993: who may post on a Linked board, set by its current origin with a signed "
            "`board_posting` event. `boards.link_posting` is the mode in force (NULL = anyone), "
            "`link_posting_at` the `created_at` of the setting it came from (the latest wins), "
            "and `link_posting_json` the origin's own latest `board_posting`, which it re-pushes "
            "and serves like its lifecycle event."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN link_posting TEXT;
        ALTER TABLE boards ADD COLUMN link_posting_at TEXT;
        ALTER TABLE boards ADD COLUMN link_posting_json TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #1022 (design doc §7.5): Link events of a type this node does not understand, "
            "kept opaquely instead of refusing the batch they came in. Never projected; served in "
            "a carried board's inventory when the payload names one; re-judged at startup once "
            "the node understands the type. Bounded per sending peer and by age, since they "
            "cannot be verified: who must sign depends on the type."
        ),
        sql="""
        CREATE TABLE opaque_events (
            content_id         TEXT PRIMARY KEY,
            sender_fingerprint TEXT NOT NULL,
            object_type        TEXT NOT NULL,
            board_id           TEXT,
            envelope_json      TEXT NOT NULL,
            received_at        TEXT NOT NULL
        );
        CREATE INDEX idx_opaque_events_sender ON opaque_events(sender_fingerprint, received_at);
        CREATE INDEX idx_opaque_events_board ON opaque_events(board_id);
        """,
    ),
    Migration(
        description=(
            "Issue #672: `link_events.stale_signer` -- set on a stored copy that verifies only under "
            "a key its signer has since marked compromised, naming that signer. Such a copy is not "
            "declared in inventory and not served, so it is asked for again and replaced in place "
            "by the signer's re-signed copy, which clears the column. The projection (post, line, "
            "file) is untouched throughout. NULL for every existing row: the running node marks "
            "what it finds stale at its next sync pass."
        ),
        sql="""
        ALTER TABLE link_events ADD COLUMN stale_signer TEXT;
        CREATE INDEX idx_link_events_stale ON link_events(stale_signer) WHERE stale_signer IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #1036: `link_trust_signals.evidence_verified_at` -- when this node itself "
            "reproduced a self-verifying signal's embedded evidence (design doc §12.6). Only a "
            "verified self-verifying signal counts toward automatic policy; one this node could "
            "not reproduce is kept for diagnostics and shown as unverified. NULL for every existing "
            "row: nothing before this checked the evidence, so a signal that counted only on its "
            "label stops counting until its evidence reproduces here. "
            "`reverify_attempted_at` is when the per-pass re-check last tried and failed, so that "
            "check rotates through unverified signals instead of retrying the same oldest ones."
        ),
        sql="""
        ALTER TABLE link_trust_signals ADD COLUMN evidence_verified_at TEXT;
        ALTER TABLE link_trust_signals ADD COLUMN reverify_attempted_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #589: `link_trust_local_observations.publication_withdrawn_at` -- when the "
            "SysOp withdrew the automatic trust signal this node published about an observed "
            "equivocation, while keeping the observation itself. NULL for every existing row: "
            "no node published signals before this."
        ),
        sql="""
        ALTER TABLE link_trust_local_observations ADD COLUMN publication_withdrawn_at TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #632 (design doc §16): sealed attestation bundles a relay holds for a recipient "
            "it relays for. One slot per (issuer, recipient): a newer bundle from the same issuer "
            "replaces the older one, since a bundle is a complete snapshot. Kept apart from "
            "`link_relay_mailbox`, so bundles never take one of a recipient's 50 mail slots. "
            "Empty on upgrade."
        ),
        sql="""
        CREATE TABLE link_relay_attestation_bundles (
            issuer_fingerprint    TEXT NOT NULL,
            recipient_fingerprint TEXT NOT NULL,
            sequence              INTEGER NOT NULL,
            bundle_json           TEXT NOT NULL,
            received_at           TEXT NOT NULL,
            PRIMARY KEY (issuer_fingerprint, recipient_fingerprint)
        );
        CREATE INDEX idx_link_relay_attestation_bundles_recipient
            ON link_relay_attestation_bundles(recipient_fingerprint);
        """,
    ),
    Migration(
        description=(
            "Issue #632: both ends of sealed attestation snapshots. "
            "`link_attestation_bundle_ledger` is the issuer's record per recipient -- the last "
            "sequence used, what was last delivered (digest, time, route, and the content ids "
            "of the objects it holds, so a caller can be told whether their own value got there), "
            "why the last attempt failed, and for a removed recipient when it was removed, since "
            "it is owed one final, empty snapshot. `link_attestation_bundles_received` is the recipient's per issuer: "
            "the last applied sequence, which replaces the pull cursor, and objects waiting for a "
            "subject this node has not met yet. Both empty on upgrade."
        ),
        sql="""
        CREATE TABLE link_attestation_bundle_ledger (
            recipient_fingerprint TEXT PRIMARY KEY,
            sequence              INTEGER NOT NULL DEFAULT 0,
            sent_digest           TEXT,
            sent_at               TEXT,
            route                 TEXT,
            last_attempt_at       TEXT,
            last_error            TEXT,
            removed_at            TEXT,
            delivered_ids_json    TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE link_attestation_bundles_received (
            issuer_fingerprint TEXT PRIMARY KEY,
            sequence           INTEGER NOT NULL,
            applied_at         TEXT NOT NULL,
            pending_json       TEXT NOT NULL DEFAULT '[]'
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1046: the attestation pull is removed (the maintainer's decision of "
            "2026-10-02, in the same release as sealed snapshots, #632). Drops "
            "`link_attestation_pull_cursors`, which only the pull read and wrote. A recipient that "
            "an unreleased build recorded as reached by pull is reset to not reached, since "
            "nothing reaches it that way any more."
        ),
        sql="""
        DROP TABLE IF EXISTS link_attestation_pull_cursors;
        UPDATE link_attestation_bundle_ledger
           SET route = NULL, sent_at = NULL, sent_digest = NULL, delivered_ids_json = '[]'
         WHERE route = 'pull';
        """,
    ),
    Migration(
        description=(
            "Issue #1082: a minimum age can require a verified age. `age_requirement` on "
            "boards, channels and file areas, and `default_age_requirement` on Communities, "
            "shaped like `name_requirement`: NULL inherits the Community's default and, with "
            "nothing to inherit, keeps today's rule (a self-entered birthdate is accepted when "
            "there is no age attestation); 'verified' accepts only an age attestation. Every "
            "existing gate is NULL on upgrade, so none changes meaning."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN age_requirement TEXT
            CHECK (age_requirement IN ('verified') OR age_requirement IS NULL);
        ALTER TABLE channels ADD COLUMN age_requirement TEXT
            CHECK (age_requirement IN ('verified') OR age_requirement IS NULL);
        ALTER TABLE file_areas ADD COLUMN age_requirement TEXT
            CHECK (age_requirement IN ('verified') OR age_requirement IS NULL);
        ALTER TABLE communities ADD COLUMN default_age_requirement TEXT
            CHECK (default_age_requirement IN ('verified') OR default_age_requirement IS NULL);
        """,
    ),
    Migration(
        description=(
            "Issue #1131: an account id is never handed out twice. `users.id` is an INTEGER "
            "PRIMARY KEY without AUTOINCREMENT, so deleting the newest account gave its id to the "
            "next one, and a door or BBSLink keyed on `user_id` passed the deleted player's data "
            "on. `user_id_high_water` holds the highest id ever used; account creation picks the "
            "next id above it, and a trigger raises it on every insert. Seeded from the current "
            "highest id and from the ids the moderation log recorded for deleted and declined "
            "accounts (`(id N` in the detail, written since 2026-07); an id freed without that "
            "record cannot be known any more."
        ),
        sql="""
        CREATE TABLE user_id_high_water (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            id        INTEGER NOT NULL
        );
        INSERT INTO user_id_high_water (singleton, id) SELECT 1, MAX(
            COALESCE((SELECT MAX(id) FROM users), 0),
            COALESCE((SELECT MAX(CAST(substr(detail, instr(detail, '(id ') + 4) AS INTEGER))
                        FROM moderation_log
                       WHERE action IN ('delete_user', 'decline_registration')
                         AND instr(detail, '(id ') > 0), 0));
        CREATE TRIGGER users_raise_id_high_water AFTER INSERT ON users
        BEGIN
            UPDATE user_id_high_water SET id = MAX(id, NEW.id) WHERE singleton = 1;
        END;
        """,
    ),
    Migration(
        description=(
            "Issue #1135 (design doc §6.8): storage for the FTN gateway. `ftn_networks` holds "
            "one record per FidoNet-technology network: this node's address in it, the uplink, "
            "the passwords, polling and answering, the default character set, the Origin line "
            "and the minimum level for sending netmail (SysOp only until lowered). A board "
            "carries one echo area through `boards.ftn_network_id`/`ftn_area_tag`, unique per "
            "network; a post records its `ftn_msgid` and whether it arrived from FTN "
            "(`ftn_inbound`, never exported again). `ftn_seen_msgids` is the dupe history, "
            "`ftn_outbound` the queue of encoded messages waiting for a session, and "
            "`ftn_held_inbound` the packets held for the SysOp (an unsecure session's, or one "
            "that would not toss). Nothing is configured on upgrade, so nothing changes."
        ),
        sql="""
        CREATE TABLE ftn_networks (
            id                 INTEGER PRIMARY KEY,
            name               TEXT NOT NULL UNIQUE COLLATE NOCASE,
            domain             TEXT NOT NULL,
            our_address        TEXT NOT NULL,
            uplink_address     TEXT NOT NULL,
            uplink_host        TEXT NOT NULL DEFAULT '',
            uplink_port        INTEGER NOT NULL DEFAULT 24554 CHECK (uplink_port BETWEEN 1 AND 65535),
            session_password   TEXT NOT NULL DEFAULT '',
            packet_password    TEXT NOT NULL DEFAULT '',
            areafix_password   TEXT NOT NULL DEFAULT '',
            poll_minutes       INTEGER NOT NULL DEFAULT 60 CHECK (poll_minutes BETWEEN 5 AND 1440),
            answers_calls      INTEGER NOT NULL DEFAULT 0,
            enabled            INTEGER NOT NULL DEFAULT 0,
            default_charset    TEXT NOT NULL DEFAULT 'cp437',
            origin_text        TEXT NOT NULL DEFAULT '',
            netmail_min_level  INTEGER NOT NULL DEFAULT 255,
            created_at         TEXT NOT NULL
        );

        ALTER TABLE boards ADD COLUMN ftn_network_id INTEGER REFERENCES ftn_networks(id) ON DELETE SET NULL;
        ALTER TABLE boards ADD COLUMN ftn_area_tag TEXT;
        CREATE UNIQUE INDEX idx_boards_ftn_area
            ON boards(ftn_network_id, ftn_area_tag COLLATE NOCASE) WHERE ftn_network_id IS NOT NULL;

        ALTER TABLE posts ADD COLUMN ftn_msgid TEXT;
        ALTER TABLE posts ADD COLUMN ftn_inbound INTEGER NOT NULL DEFAULT 0;
        CREATE INDEX idx_posts_ftn_msgid ON posts(board_id, ftn_msgid) WHERE ftn_msgid IS NOT NULL;

        CREATE TABLE ftn_seen_msgids (
            network_id  INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            area_tag    TEXT NOT NULL COLLATE NOCASE,
            msgid       TEXT NOT NULL,
            seen_at     TEXT NOT NULL,
            PRIMARY KEY (network_id, area_tag, msgid)
        );
        CREATE INDEX idx_ftn_seen_msgids_age ON ftn_seen_msgids(seen_at);

        CREATE TABLE ftn_outbound (
            id              INTEGER PRIMARY KEY,
            network_id      INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            kind            TEXT NOT NULL CHECK (kind IN ('echomail', 'netmail')),
            reference_id    TEXT NOT NULL,
            destination     TEXT NOT NULL,
            route           TEXT NOT NULL DEFAULT 'uplink' CHECK (route IN ('uplink', 'direct')),
            packed          BLOB NOT NULL,
            status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent')),
            created_at      TEXT NOT NULL,
            sent_at         TEXT,
            UNIQUE (network_id, kind, reference_id)
        );
        CREATE INDEX idx_ftn_outbound_pending ON ftn_outbound(network_id, status, route);

        CREATE TABLE ftn_held_inbound (
            id              INTEGER PRIMARY KEY,
            network_id      INTEGER REFERENCES ftn_networks(id) ON DELETE SET NULL,
            remote_address  TEXT NOT NULL,
            file_name       TEXT NOT NULL,
            content         BLOB NOT NULL,
            reason          TEXT NOT NULL,
            received_at     TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1135 (design doc §6.8, Decision 5): each FTN network's nodelist, as far as "
            "direct netmail needs it -- every listed node's address and, when it lists one, "
            "the BinkP host and port it answers on (IBN/INA flags). Replaced whole by each "
            "import; empty on upgrade, so every netmail goes via the uplink until one is."
        ),
        sql="""
        CREATE TABLE ftn_nodelist (
            network_id  INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            zone        INTEGER NOT NULL,
            net         INTEGER NOT NULL,
            node        INTEGER NOT NULL,
            name        TEXT NOT NULL,
            binkp_host  TEXT,
            binkp_port  INTEGER,
            PRIMARY KEY (network_id, zone, net, node)
        );
        ALTER TABLE ftn_networks ADD COLUMN nodelist_imported_at TEXT;
        ALTER TABLE ftn_networks ADD COLUMN nodelist_entries INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description=(
            "Issue #1156: the decorated handle an MRC sender's client put in front of the "
            "line (`+Nick+[TAG]`), kept as sent so each viewer chooses how it is shown. "
            "NULL for every older line and for a plain handle."
        ),
        sql="""
        ALTER TABLE channel_messages ADD COLUMN mrc_handle TEXT
            CHECK (mrc_handle IS NULL OR external_source IS 'mrc');
        """,
    ),
    Migration(
        description=(
            "Issue #1158: paging moved from letters to < > on every screen. Every account "
            "that exists now learned the old keys, so each is marked to see the one-time "
            "'keys that work everywhere' screen at its next login "
            "(netbbs.net.keys_notice). Accounts made later have no mark and never see it."
        ),
        sql="""
        INSERT OR IGNORE INTO user_preferences (user_id, key, value)
            SELECT id, 'keys_notice_1158', 'pending' FROM users;
        """,
    ),
    Migration(
        description=(
            "Issue #1165: `first_contact_at` on link_peers -- when this node first heard from "
            "a peer itself, which the www.netbbs.org node pages show as 'known since' "
            "(design doc §8.13). Set once and never moved. Existing rows start from the "
            "earliest time already on file for them, a date by which this node certainly "
            "knew the peer."
        ),
        sql="""
        ALTER TABLE link_peers ADD COLUMN first_contact_at TEXT;
        UPDATE link_peers SET first_contact_at = MIN(
            updated_at,
            COALESCE(last_direct_contact_at, updated_at),
            COALESCE(descriptor_first_stored_at, updated_at)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1210: local-only channel bot presentation policy and retained author kind. "
            "Receiving bot labels does not enable a bot process or grant publishing access."
        ),
        sql="""
        ALTER TABLE channels ADD COLUMN bot_policy TEXT NOT NULL DEFAULT 'all'
            CHECK (bot_policy IN ('all', 'local', 'none'));
        ALTER TABLE channel_messages ADD COLUMN author_kind TEXT NOT NULL DEFAULT 'user'
            CHECK (author_kind IN ('user', 'bot'));
        """,
    ),
    Migration(
        description="Issue #1210: supervised local bots, addressed grants, mutes and persistent output limits.",
        sql="""
        CREATE TABLE chat_bots (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            storage_name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
            command_json TEXT NOT NULL DEFAULT '[]',
            temperament TEXT NOT NULL DEFAULT 'friendly',
            lines_per_hour INTEGER NOT NULL DEFAULT 60 CHECK (lines_per_hour BETWEEN 1 AND 120),
            runtime_state TEXT NOT NULL DEFAULT 'stopped',
            last_error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE bot_channels (
            bot_id INTEGER NOT NULL REFERENCES chat_bots(id) ON DELETE CASCADE,
            channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
            muted_until TEXT,
            PRIMARY KEY (bot_id, channel_id)
        );
        CREATE UNIQUE INDEX idx_bot_channel_default ON bot_channels(channel_id) WHERE is_default=1;
        CREATE TABLE bot_output_history (
            bot_id INTEGER NOT NULL REFERENCES chat_bots(id) ON DELETE CASCADE,
            channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL
        );
        CREATE INDEX idx_bot_output_rate ON bot_output_history(bot_id, channel_id, created_at);
        """,
    ),
    Migration(
        description="Issue #1210: explicit per-channel approval for Linked bot participation.",
        sql="""
        ALTER TABLE bot_channels ADD COLUMN linked_approved INTEGER NOT NULL DEFAULT 0
            CHECK (linked_approved IN (0, 1));
        CREATE TABLE remote_bot_mutes (
            channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            node_fingerprint TEXT NOT NULL,
            label TEXT NOT NULL COLLATE NOCASE,
            muted_until TEXT NOT NULL,
            PRIMARY KEY (channel_id, node_fingerprint, label)
        );
        """,
    ),
    Migration(
        description="Issue #1210: explicit optional bot statistics and last-seen query grants.",
        sql="ALTER TABLE chat_bots ADD COLUMN queries_json TEXT NOT NULL DEFAULT '[]';",
    ),
    Migration(
        description="Issue #1210: per-channel bot reading and presence grants, optional greetings.",
        sql="""
        ALTER TABLE bot_channels ADD COLUMN channel_read INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE bot_channels ADD COLUMN presence_events INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE chat_bots ADD COLUMN greetings INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description="Issue #1210: explicit bot announcement sources and bounded content event journal.",
        sql="""
        ALTER TABLE chat_bots ADD COLUMN announcement_channel_id INTEGER REFERENCES channels(id) ON DELETE SET NULL;
        ALTER TABLE chat_bots ADD COLUMN announce_posts INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE chat_bots ADD COLUMN announce_files INTEGER NOT NULL DEFAULT 0;
        CREATE TABLE bot_board_sources (
            bot_id INTEGER NOT NULL REFERENCES chat_bots(id) ON DELETE CASCADE,
            board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            PRIMARY KEY (bot_id, board_id)
        );
        CREATE TABLE bot_file_sources (
            bot_id INTEGER NOT NULL REFERENCES chat_bots(id) ON DELETE CASCADE,
            area_id INTEGER NOT NULL REFERENCES file_areas(id) ON DELETE CASCADE,
            PRIMARY KEY (bot_id, area_id)
        );
        CREATE TABLE bot_source_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK (kind IN ('post', 'file')),
            source_id INTEGER NOT NULL,
            item_id TEXT NOT NULL,
            UNIQUE (kind, item_id)
        );
        CREATE TRIGGER bot_source_events_bound AFTER INSERT ON bot_source_events BEGIN
            DELETE FROM bot_source_events WHERE id <= NEW.id - 1024;
        END;
        CREATE TRIGGER bot_new_post AFTER INSERT ON posts
        WHEN NEW.status = 'approved' AND NEW.post_id = NEW.root_post_id BEGIN
            INSERT OR IGNORE INTO bot_source_events(kind, source_id, item_id)
                VALUES ('post', NEW.board_id, NEW.post_id);
        END;
        CREATE TRIGGER bot_approved_post AFTER UPDATE OF status ON posts
        WHEN OLD.status = 'pending' AND NEW.status = 'approved' AND NEW.post_id = NEW.root_post_id BEGIN
            INSERT OR IGNORE INTO bot_source_events(kind, source_id, item_id)
                VALUES ('post', NEW.board_id, NEW.post_id);
        END;
        CREATE TRIGGER bot_new_file AFTER INSERT ON files
        WHEN NEW.status = 'approved' AND NOT EXISTS (SELECT 1 FROM remote_files WHERE file_id = NEW.file_id) BEGIN
            INSERT OR IGNORE INTO bot_source_events(kind, source_id, item_id)
                VALUES ('file', NEW.area_id, NEW.file_id);
        END;
        CREATE TRIGGER bot_approved_file AFTER UPDATE OF status ON files
        WHEN OLD.status = 'pending' AND NEW.status = 'approved' BEGIN
            INSERT OR IGNORE INTO bot_source_events(kind, source_id, item_id)
                VALUES ('file', NEW.area_id, NEW.file_id);
        END;
        CREATE TRIGGER bot_new_remote_file AFTER INSERT ON remote_files
        WHEN NOT EXISTS (SELECT 1 FROM files WHERE file_id = NEW.file_id) BEGIN
            INSERT OR IGNORE INTO bot_source_events(kind, source_id, item_id)
                VALUES ('file', NEW.area_id, NEW.file_id);
        END;
        """,
    ),
    Migration(
        description="Issue #1210: opt-in model grants and bounded host-owned usage accounting.",
        sql="""
        ALTER TABLE chat_bots ADD COLUMN model_conversation INTEGER NOT NULL DEFAULT 0;
        CREATE TABLE bot_model_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at REAL NOT NULL,
            caller TEXT NOT NULL,
            channel_id INTEGER NOT NULL,
            tokens INTEGER NOT NULL,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cost_micros INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'reserved',
            prompt TEXT
        );
        CREATE INDEX idx_bot_model_usage_at ON bot_model_usage(at);
        CREATE INDEX idx_bot_model_usage_caller ON bot_model_usage(caller, at);
        CREATE TABLE bot_model_limits (
            reason TEXT PRIMARY KEY,
            hits INTEGER NOT NULL,
            last_at REAL NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1306 (design #1111): renaming a username. "
            "`retired_usernames.user_id` names the account a held name now belongs to: a "
            "rename retires the old name under #594's rule and records the renamed "
            "account, so Link mail, FTN netmail and /msg to the old name reach it. A name "
            "held for a deleted account records none (and a rename-held name loses its "
            "account if that account is deleted later), and bounces as before. "
            "`username_change_requests` holds a caller's request, one open per account, and "
            "a refusal until the caller has been told its reason at login. "
            "`username_changes` is every rename that happened, for the 30-day limit, the "
            "account's former names and the `user_renames` list the endpoint descriptor "
            "announces; its user id goes NULL with the account and the row stays, because "
            "the rename still happened. "
            "`channel_messages.author_user_id` is the one chat table's account id: written "
            "for every new local line, and backfilled by name only where the account that "
            "holds the name now already existed when the line was written. A line older "
            "than its account was written by a former holder of a freed name: it gets 0, "
            "which resolves to nobody. NULL is left on lines no account wrote (bots, doors, "
            "MRC, Link speakers), which keep resolving by label as before. "
            "`link_user_aliases` is what a peer learned from another node's `user_renames`: "
            "keyed by that node and the old name, never re-read from the descriptor, since "
            "entries age out of it."
        ),
        sql="""
        ALTER TABLE retired_usernames ADD COLUMN user_id INTEGER
            REFERENCES users(id) ON DELETE SET NULL;

        CREATE TABLE username_change_requests (
            id                  INTEGER PRIMARY KEY,
            user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            requested_username  TEXT NOT NULL,
            requested_at        TEXT NOT NULL,
            status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'refused')),
            reason              TEXT,
            decided_at          TEXT,
            CHECK ((status = 'open') = (decided_at IS NULL))
        );
        CREATE UNIQUE INDEX idx_username_change_requests_open
            ON username_change_requests(user_id) WHERE status = 'open';

        CREATE TABLE username_changes (
            id            INTEGER PRIMARY KEY,
            user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
            old_username  TEXT NOT NULL,
            new_username  TEXT NOT NULL,
            renamed_at    TEXT NOT NULL,
            requested     INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_username_changes_user ON username_changes(user_id, renamed_at);
        CREATE INDEX idx_username_changes_renamed_at ON username_changes(renamed_at);

        ALTER TABLE channel_messages ADD COLUMN author_user_id INTEGER;
        UPDATE channel_messages
           SET author_user_id = COALESCE((
               SELECT u.id FROM users AS u
                WHERE u.username = channel_messages.author_label COLLATE NOCASE
                  AND u.created_at <= channel_messages.created_at
           ), 0)
         WHERE external_source IS NULL
           AND author_kind = 'user'
           AND kind <> 'daybreak'
           AND instr(author_label, '@') = 0
           AND (link_content_id IS NULL OR link_event_json IS NOT NULL);

        CREATE TABLE link_user_aliases (
            node_fingerprint  TEXT NOT NULL,
            old_user_id       TEXT NOT NULL,
            new_user_id       TEXT NOT NULL,
            renamed_at        TEXT NOT NULL,
            learned_at        TEXT NOT NULL,
            PRIMARY KEY (node_fingerprint, old_user_id)
        );
        CREATE INDEX idx_link_user_aliases_new ON link_user_aliases(node_fingerprint, new_user_id);
        """,
    ),
    Migration(
        description=(
            "Issue #1310 (design #1308): Link Communities. On `communities`: `link_id`, the "
            "content-addressed Community id on the wire; `link_genesis_json`, its signed "
            "`community_genesis` (the Link marker: promoted here, or a carried copy); "
            "`link_origin_fingerprint`, the origin that signed it; `link_members_json`, the "
            "origin's own latest `community_members` (NULL on a copy); `link_closure_json`, the "
            "`community_closure` once there is one (a closed copy is a plain local Community "
            "marked closed at its origin). `link_events.community_id` files the three community "
            "event types as `board_id` files a board's. `community_placed_locally` on boards, "
            "channels and file areas records that a SysOp chose the resource's Community, so a "
            "membership list never moves it again. `link_carry_decisions` is rebuilt to accept "
            "the `communities` kind (its CHECK cannot be altered in place); nothing references "
            "it, and every row is copied."
        ),
        sql="""
        ALTER TABLE communities ADD COLUMN link_id TEXT;
        ALTER TABLE communities ADD COLUMN link_genesis_json TEXT;
        ALTER TABLE communities ADD COLUMN link_origin_fingerprint TEXT;
        ALTER TABLE communities ADD COLUMN link_members_json TEXT;
        ALTER TABLE communities ADD COLUMN link_closure_json TEXT;
        CREATE UNIQUE INDEX idx_communities_link_id ON communities(link_id) WHERE link_id IS NOT NULL;

        ALTER TABLE link_events ADD COLUMN community_id TEXT;
        CREATE INDEX idx_link_events_community_id ON link_events(community_id);

        ALTER TABLE boards ADD COLUMN community_placed_locally INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE channels ADD COLUMN community_placed_locally INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE file_areas ADD COLUMN community_placed_locally INTEGER NOT NULL DEFAULT 0;

        CREATE TABLE link_carry_decisions_1310 (
            kind          TEXT NOT NULL CHECK (kind IN ('boards', 'channels', 'file_areas', 'communities')),
            resource_id   TEXT NOT NULL,
            state         TEXT NOT NULL CHECK (state IN ('offered', 'excluded')),
            reason        TEXT NOT NULL,
            decided_at    TEXT NOT NULL,
            actor_user_id INTEGER,
            PRIMARY KEY (kind, resource_id)
        );
        INSERT INTO link_carry_decisions_1310 (kind, resource_id, state, reason, decided_at, actor_user_id)
            SELECT kind, resource_id, state, reason, decided_at, actor_user_id FROM link_carry_decisions;
        DROP TABLE link_carry_decisions;
        ALTER TABLE link_carry_decisions_1310 RENAME TO link_carry_decisions;
        """,
    ),
    Migration(
        description=(
            "Issue #1298: cross-posting -- posts.crosspost_group ties the copies of one post on "
            "several boards (a carried copy's group is '<id>@<home node fingerprint>')."
        ),
        sql="""
        ALTER TABLE posts ADD COLUMN crosspost_group TEXT;
        CREATE INDEX idx_posts_crosspost_group ON posts(crosspost_group) WHERE crosspost_group IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #1299/#1332: board polls -- a post with side tables, keyed by its root post "
            "(`posts.root_post_id`), as #842's `post_file_refs` are keyed by a revision. "
            "`board_polls` holds the choice mode (`max_choices`, 1 for one answer), the closing "
            "time, when results show, an early close (`closed_at`: [C]lose poll, a withdrawal or a "
            "takedown), the root post's Link content id where the poll travels (`link_root_id`), "
            "and how many carried votes the per-poll row cap turned away (`dropped_votes`). "
            "`board_poll_options` are its 2 to 10 answers in order. `board_poll_votes` holds one "
            "vote per voter: a local account (`user_id`, removed with the account), or a voter "
            "carried over the Link (`home_node_fingerprint` + `remote_user_id`, with the signed "
            "event's id; a local vote on a Linked poll keeps its own signed event in `event_json`). `choices` is a JSON list of answer positions. No foreign keys to "
            "`posts`, which migrations rebuild, as for `post_file_refs`: rows go with their post "
            "through `netbbs.boards.polls.forget_orphaned_polls_without_commit`, which every hard "
            "delete of posts rows calls. Empty on upgrade."
        ),
        sql="""
        CREATE TABLE board_polls (
            root_post_id   TEXT PRIMARY KEY,
            max_choices    INTEGER NOT NULL CHECK (max_choices >= 1),
            closes_at      TEXT NOT NULL,
            results        TEXT NOT NULL CHECK (results IN ('after_vote', 'after_close')),
            closed_at      TEXT,
            link_root_id   TEXT UNIQUE,
            dropped_votes  INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE board_poll_options (
            root_post_id  TEXT NOT NULL,
            position      INTEGER NOT NULL,
            label         TEXT NOT NULL,
            PRIMARY KEY (root_post_id, position)
        );
        CREATE TABLE board_poll_votes (
            id                     INTEGER PRIMARY KEY,
            root_post_id           TEXT NOT NULL,
            user_id                INTEGER REFERENCES users(id) ON DELETE CASCADE,
            home_node_fingerprint  TEXT,
            remote_user_id         TEXT,
            choices                TEXT NOT NULL,
            voted_at               TEXT NOT NULL,
            event_id               TEXT,
            event_json             TEXT,
            CHECK ((user_id IS NULL) != (home_node_fingerprint IS NULL)),
            CHECK ((home_node_fingerprint IS NULL) = (remote_user_id IS NULL))
        );
        CREATE UNIQUE INDEX idx_board_poll_votes_local
            ON board_poll_votes(root_post_id, user_id) WHERE user_id IS NOT NULL;
        CREATE UNIQUE INDEX idx_board_poll_votes_remote
            ON board_poll_votes(root_post_id, home_node_fingerprint, remote_user_id)
            WHERE home_node_fingerprint IS NOT NULL;
        """,
    ),
    Migration(
        description=(
            "Issue #1357/#1359 (design doc §16, Link moderation, Decision 1): "
            "`link_moderator_grants`, the moderation of this node's linked boards and channels "
            "it delegates to users of other nodes (one row per moderator and scope: a board, a "
            "channel, a Link Community or the whole origin), signed whole as this node's "
            "`link_moderators` roster; and `link_moderator_rosters`, the one roster in force per "
            "origin, this node's own and others' received, replaced only by a newer one by "
            "effective time (Decision 8). Empty on upgrade."
        ),
        sql="""
        CREATE TABLE link_moderator_grants (
            id                     INTEGER PRIMARY KEY,
            home_node_fingerprint  TEXT NOT NULL,
            local_user_id          TEXT NOT NULL,
            scope_kind             TEXT NOT NULL CHECK (scope_kind IN ('board', 'channel', 'community', 'origin')),
            scope_id               TEXT,
            permissions            TEXT NOT NULL,
            granted_at             TEXT NOT NULL,
            CHECK ((scope_kind = 'origin') = (scope_id IS NULL))
        );
        CREATE UNIQUE INDEX idx_link_moderator_grants_one
            ON link_moderator_grants(home_node_fingerprint, local_user_id, scope_kind, IFNULL(scope_id, ''));
        CREATE TABLE link_moderator_rosters (
            origin_fingerprint  TEXT PRIMARY KEY,
            content_id          TEXT NOT NULL,
            envelope_json       TEXT NOT NULL,
            effective_at        TEXT NOT NULL,
            received_at         TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1359 (design doc §16, Link moderation, Decision 2): `link_moderator_held`, "
            "the entries of other origins' rosters in force here that name this node's own users "
            "-- what lets such a user moderate a carried board or channel on this node and have "
            "it signed for everyone. Refreshed from each roster as it is stored. Empty on "
            "upgrade."
        ),
        sql="""
        CREATE TABLE link_moderator_held (
            origin_fingerprint  TEXT NOT NULL,
            local_user_id       TEXT NOT NULL,
            scope_kind          TEXT NOT NULL,
            scope_id            TEXT,
            permissions         TEXT NOT NULL
        );
        CREATE INDEX idx_link_moderator_held_user ON link_moderator_held(local_user_id COLLATE NOCASE);
        """,
    ),
    Migration(
        description=(
            "Issue #1359 (design doc §16, Link moderation, Decision 3): "
            "`link_channel_restrictions`, mutes and bans of participants from any node in linked "
            "channels -- scope `link`, the signed `channel_restriction` in force per channel, "
            "participant and kind (the origin's above a delegate's, then the newest by effective "
            "time), and scope `local`, a carrier's own addition, never signed. `target_local` marks "
            "a restriction on one of this node's own users, which this node enforces on them. "
            "Empty on upgrade."
        ),
        sql="""
        CREATE TABLE link_channel_restrictions (
            channel_id             TEXT NOT NULL,
            home_node_fingerprint  TEXT NOT NULL,
            local_user_id          TEXT NOT NULL,
            kind                   TEXT NOT NULL CHECK (kind IN ('mute', 'ban')),
            scope                  TEXT NOT NULL CHECK (scope IN ('link', 'local')),
            active                 INTEGER NOT NULL,
            until                  TEXT,
            reason                 TEXT,
            is_origin              INTEGER NOT NULL,
            effective_at           TEXT NOT NULL,
            content_id             TEXT,
            envelope_json          TEXT,
            target_local           INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (channel_id, home_node_fingerprint, local_user_id, kind, scope)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1359 (design doc §16, Link moderation, Decision 4): `link_channel_topics`, the "
            "signed `channel_topic` in force per linked channel -- the newest by effective time, set "
            "by the channel's origin or a delegated moderator, the origin's winning a tie "
            "(`is_origin`). Empty on upgrade."
        ),
        sql="""
        CREATE TABLE link_channel_topics (
            channel_id     TEXT PRIMARY KEY,
            effective_at   TEXT NOT NULL,
            is_origin      INTEGER NOT NULL,
            content_id     TEXT NOT NULL,
            envelope_json  TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1359 (design doc §16, Link moderation, Decision 5): origin succession for "
            "linked channels, as §9.4 has for boards -- `channels.link_origin_fingerprint`, the "
            "current origin once a `channel_origin_transfer_accepted` is verified (NULL: still "
            "the genesis's), and `channels.link_lifecycle_json`, this node's own latest offer or "
            "acceptance. NULL on upgrade."
        ),
        sql="""
        ALTER TABLE channels ADD COLUMN link_origin_fingerprint TEXT;
        ALTER TABLE channels ADD COLUMN link_lifecycle_json TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #1381: `chat_bots.phrases_json`, the SysOp's per-instance overrides of the "
            "temperament's fixed phrases (greeting, help opening, busy and reminder-limit "
            "messages), passed to the bot in its hello. Only overrides are stored; '{}' on "
            "upgrade, so every instance keeps its preset."
        ),
        sql="""
        ALTER TABLE chat_bots ADD COLUMN phrases_json TEXT NOT NULL DEFAULT '{}';
        """,
    ),
    Migration(
        description=(
            "Issue #1377 (design doc §5.6, Pages): `staff_pages`, the shared queue of callers' "
            "`/sysop` pages. One open page per member (`guest_session` NULL), a guest's keyed on "
            "the session it came from; `place` is where the caller was, `channel` the chat channel "
            "they paged from. `paged_at` moves when a new /sysop replaces the reason. "
            "Handled pages keep who handled them and how (`done`, `chat`, `mail`). Empty on "
            "upgrade."
        ),
        sql="""
        CREATE TABLE staff_pages (
            id                  INTEGER PRIMARY KEY,
            user_id             INTEGER REFERENCES users(id) ON DELETE SET NULL,
            caller_label        TEXT NOT NULL,
            guest_session       TEXT,
            place               TEXT NOT NULL,
            channel             TEXT,
            reason              TEXT NOT NULL,
            created_at          TEXT NOT NULL,
            paged_at            TEXT NOT NULL,
            handled_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            handled_by_label    TEXT,
            handled_at          TEXT,
            outcome             TEXT CHECK (outcome IN ('done', 'chat', 'mail')),
            CHECK ((handled_at IS NULL) = (outcome IS NULL))
        );
        CREATE INDEX idx_staff_pages_open ON staff_pages(handled_at, paged_at);
        CREATE INDEX idx_staff_pages_user ON staff_pages(user_id, paged_at);
        CREATE INDEX idx_staff_pages_guest ON staff_pages(guest_session, paged_at);
        """,
    ),
    Migration(
        description=(
            "Issue #1391 (design doc §3.3, the oneliner wall): `oneliners`, the short lines callers "
            "leave under Recent callers, newest first. The author is kept by label beside "
            "`author_user_id ON DELETE SET NULL`, so a line outlives its account as a post does. "
            "`oneliner_additions` logs each line added for a day, so the per-account daily limit "
            "counts lines added rather than lines still on the wall: deleting one's own line gives "
            "no quota back. Empty on upgrade."
        ),
        sql="""
        CREATE TABLE oneliners (
            id              INTEGER PRIMARY KEY,
            author_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            author_label    TEXT NOT NULL,
            text            TEXT NOT NULL,
            created_at      TEXT NOT NULL
        );
        CREATE TABLE oneliner_additions (
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX idx_oneliner_additions_user ON oneliner_additions(user_id, created_at);
        """,
    ),
    Migration(
        description=(
            "Issue #1372 (design doc §16, private bot replies, Decision 4): "
            "`bot_private_history`, one row per private answer a bot instance gave one caller, "
            "for the fixed limit of 30 private answers per caller per hour per bot. A caller is "
            "the bot API's caller id as text: a local account id, or "
            "`link:<home-fingerprint>:<username>`. Rows older than an hour are pruned on write. "
            "Empty on upgrade."
        ),
        sql="""
        CREATE TABLE bot_private_history (
            bot_id INTEGER NOT NULL REFERENCES chat_bots(id) ON DELETE CASCADE,
            caller TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX idx_bot_private_rate ON bot_private_history(bot_id, caller, created_at);
        """,
    ),
    Migration(
        description=(
            "Issue #1380 (design doc §16, scheduled SysOp announcements in chat): "
            "`chat_announcements`, the rules a SysOp schedules into a channel -- once on a date, "
            "daily, weekly on a set of weekdays (`weekdays`, a bit mask, Monday = 1), or monthly on "
            "the first to fourth of a weekday. `time` is HH:MM in the node's display timezone, "
            "`handled_until` the moment up to which every slot is said or skipped, and `saved_by` "
            "the SysOp who saved the rule, by whose account it is carried on Link. "
            "`chat_announcement_approvals`, the Linked channels a SysOp approved for "
            "announcements. `channel_messages.announcement`, set on a line that is one -- this "
            "node's own in an approved Linked channel, or one received with the signed event's "
            "`announcement` marker. Empty on upgrade."
        ),
        sql="""
        CREATE TABLE chat_announcements (
            id                INTEGER PRIMARY KEY,
            channel_id        INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            body              TEXT NOT NULL,
            repeat            TEXT NOT NULL CHECK (repeat IN ('once', 'daily', 'weekly', 'monthly')),
            time              TEXT NOT NULL,
            once_date         TEXT,
            weekdays          INTEGER NOT NULL DEFAULT 0,
            month_week        INTEGER CHECK (month_week IS NULL OR month_week BETWEEN 1 AND 4),
            month_weekday     INTEGER CHECK (month_weekday IS NULL OR month_weekday BETWEEN 0 AND 6),
            saved_by          INTEGER REFERENCES users(id) ON DELETE SET NULL,
            handled_until     TEXT NOT NULL,
            created_at        TEXT NOT NULL
        );
        CREATE INDEX idx_chat_announcements_channel ON chat_announcements(channel_id);
        CREATE TABLE chat_announcement_approvals (
            channel_id   INTEGER PRIMARY KEY REFERENCES channels(id) ON DELETE CASCADE,
            approved_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            approved_at  TEXT NOT NULL
        );
        ALTER TABLE channel_messages ADD COLUMN announcement INTEGER;
        """,
    ),
    Migration(
        description=(
            "Issues #1375/#1376 (design doc §6.3, Chat bots): `bot_held_lines`, the host-held "
            "lines a bot asked to say for one caller (`kind` 'line', a reminder) or a caller's tell "
            "to a local account (`kind` 'tell', bound to the request token). A row names its "
            "caller by local account (`caller_user_id`) or Link identity (`caller_link`, "
            "'link:<fingerprint>:<user>'), never both, and is published in its channel on that "
            "caller's next join, then deleted; expired rows are pruned. A tell keeps its sender "
            "the same way, so blocks are checked again at delivery. `private` (issue #1372) shows "
            "a line to its local caller alone, as a `(to you)` answer. Empty on upgrade."
        ),
        sql="""
        CREATE TABLE bot_held_lines (
            id              INTEGER PRIMARY KEY,
            bot_id          INTEGER NOT NULL REFERENCES chat_bots(id) ON DELETE CASCADE,
            channel_id      INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
            kind            TEXT NOT NULL CHECK (kind IN ('line', 'tell')),
            caller_user_id  INTEGER REFERENCES users(id) ON DELETE CASCADE,
            caller_link     TEXT,
            sender_user_id  INTEGER REFERENCES users(id) ON DELETE CASCADE,
            sender_link     TEXT,
            sender_label    TEXT,
            text            TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            expires_at      TEXT NOT NULL,
            private         INTEGER NOT NULL DEFAULT 0 CHECK (private IN (0, 1)),
            CHECK ((caller_user_id IS NULL) <> (caller_link IS NULL)),
            CHECK (private = 0 OR (kind = 'line' AND caller_user_id IS NOT NULL)),
            CHECK (kind = 'line' OR (caller_user_id IS NOT NULL
                                     AND (sender_user_id IS NULL) <> (sender_link IS NULL)))
        );
        CREATE INDEX idx_bot_held_local ON bot_held_lines(channel_id, caller_user_id);
        CREATE INDEX idx_bot_held_link ON bot_held_lines(channel_id, caller_link);
        CREATE INDEX idx_bot_held_bot ON bot_held_lines(bot_id, kind);
        CREATE INDEX idx_bot_held_expiry ON bot_held_lines(expires_at);
        """,
    ),
    Migration(
        description=(
            "Issue #1373 (design doc §16, titled block replies for bots): `channel_messages.block_json`, "
            "a bot's titled block as JSON (its title and up to 12 rows of an optional label and a "
            "text). A block is one row: `body` holds the host-built fallback line, which search, older "
            "nodes and the hourly limit use, and this column the block a newer renderer draws. NULL "
            "for every other line, and for every existing row on upgrade."
        ),
        sql="""
        ALTER TABLE channel_messages ADD COLUMN block_json TEXT;
        """,
    ),
    Migration(
        description=(
            "Issue #1379 (design doc §16, Baud social commands, Decision 4): `chat_bots.quotes` and "
            "`chat_bots.polls`, the per-instance switches for Baud's per-channel quotes and quick "
            "polls. Off by default and on upgrade; dice and the coin have no switch. The quotes and "
            "polls themselves live in the bot's own state, not in the database."
        ),
        sql="""
        ALTER TABLE chat_bots ADD COLUMN quotes INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE chat_bots ADD COLUMN polls INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description=(
            "Issue #1408 (design doc §16, issue #1378: door events as a bot announcement source): "
            "a door's game events and standings. `door_outbound.events_enabled` is the per-door "
            "SysOp switch, off by default, with its own hourly ceiling `events_per_hour`, debited "
            "in `door_event_history` (pruned to the window on every check, as "
            "`door_outbound_history` is). `door_events` is the bounded journal, 1,024 rows, holding "
            "references only: the door, a fixed event type and the door's short title; the host "
            "composes the chat text when a bot announces it. Its subjects are "
            "`door_event_subjects` rows, one per named caller in placement order, cascading with "
            "the account. `door_standings` is one snapshot per door for the `top` node query. "
            "`bot_door_sources` and `chat_bots.announce_doors` are the bot side: a third source kind "
            "with its own grants and ability, read through its own cursor over `door_events` rather "
            "than a rebuild of `bot_source_events`. Empty on upgrade; every switch starts off."
        ),
        sql="""
        ALTER TABLE door_outbound ADD COLUMN events_enabled INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE door_outbound ADD COLUMN events_per_hour INTEGER NOT NULL DEFAULT 12;
        CREATE TABLE door_event_history (
            id          INTEGER PRIMARY KEY,
            door_id     INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX idx_door_event_history_door ON door_event_history(door_id, created_at);
        CREATE TABLE door_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            door_id     INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
            type        TEXT NOT NULL CHECK (type IN ('rank', 'achievement', 'medal', 'capture', 'perfect')),
            title       TEXT NOT NULL,
            created_at  TEXT NOT NULL
        );
        CREATE TABLE door_event_subjects (
            event_id  INTEGER NOT NULL REFERENCES door_events(id) ON DELETE CASCADE,
            position  INTEGER NOT NULL,
            user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            PRIMARY KEY (event_id, position)
        );
        CREATE TRIGGER door_events_bound AFTER INSERT ON door_events BEGIN
            DELETE FROM door_events WHERE id <= NEW.id - 1024;
        END;
        CREATE TABLE door_standings (
            door_id     INTEGER PRIMARY KEY REFERENCES doors(id) ON DELETE CASCADE,
            title       TEXT NOT NULL,
            rows_json   TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        );
        ALTER TABLE chat_bots ADD COLUMN announce_doors INTEGER NOT NULL DEFAULT 0;
        CREATE TABLE bot_door_sources (
            bot_id   INTEGER NOT NULL REFERENCES chat_bots(id) ON DELETE CASCADE,
            door_id  INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
            PRIMARY KEY (bot_id, door_id)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1453 (design doc §5.5: verified names are frozen when a record is written): what a "
            "record written in a resource that displays verified names was shown under then. "
            "`posts.author_shown_name` is the primary name (a local author's display name or "
            "username, a carried post's `user@<node>` label) and `posts.author_verified_name` the "
            "attested real name, if any; `files.uploader_shown_name`/`uploader_verified_name` the "
            "same for an upload; `channel_messages.author_verified_name` the attested name on a "
            "chat line, whose alias stays live. NULL shown name: written where names were not "
            "displayed, shown under its plain label. Backfilled on boards, file areas and channels "
            "that display names now (own requirement, else their Community's): the primary name "
            "is the author's current one, which is what such a record showed before; the "
            "attested name is kept only where the author's current attestation is no newer than "
            "the record (a carried post: the accepted remote attestation, by its issue time), "
            "else none. An edit, withdrawal or tombstone carries its post's root values."
        ),
        sql="""
        ALTER TABLE posts ADD COLUMN author_shown_name TEXT;
        ALTER TABLE posts ADD COLUMN author_verified_name TEXT;
        ALTER TABLE files ADD COLUMN uploader_shown_name TEXT;
        ALTER TABLE files ADD COLUMN uploader_verified_name TEXT;
        ALTER TABLE channel_messages ADD COLUMN author_verified_name TEXT;

        UPDATE posts SET
            author_shown_name = COALESCE(
                (SELECT NULLIF(pref.value, '') FROM user_preferences pref
                 WHERE pref.user_id = posts.author_user_id AND pref.key = 'display_name'),
                (SELECT u.username FROM users u WHERE u.id = posts.author_user_id)
            ),
            author_verified_name = (
                SELECT a.attested_value FROM user_attestations a
                WHERE a.subject_user_id = posts.author_user_id AND a.attribute = 'name'
                  AND a.created_at <= posts.created_at
            )
        WHERE post_id = root_post_id
          AND author_user_id IN (SELECT id FROM users)
          AND board_id IN (
              SELECT b.id FROM boards b
              WHERE COALESCE(
                  b.name_requirement,
                  (SELECT c.default_name_requirement FROM communities c WHERE c.id = b.community_id)
              ) = 'verified_and_displayed'
          );

        UPDATE posts SET
            author_shown_name = author_label,
            author_verified_name = (
                SELECT r.attested_value
                FROM link_remote_attestation_effective e
                JOIN link_remote_attestations r ON r.content_id = e.attestation_content_id
                WHERE e.subject_id = netbbs_link_user_subject_id(posts.author_label)
                  AND e.attribute = 'name' AND e.accepted = 1 AND r.revoked_at IS NULL
                  AND r.issued_at <= posts.created_at
            )
        WHERE post_id = root_post_id
          AND author_user_id IS NULL
          AND ftn_inbound = 0
          AND netbbs_link_user_subject_id(author_label) IS NOT NULL
          AND board_id IN (
              SELECT b.id FROM boards b
              WHERE COALESCE(
                  b.name_requirement,
                  (SELECT c.default_name_requirement FROM communities c WHERE c.id = b.community_id)
              ) = 'verified_and_displayed'
          );

        UPDATE posts SET (author_shown_name, author_verified_name) = (
            SELECT root.author_shown_name, root.author_verified_name FROM posts root
            WHERE root.post_id = posts.root_post_id AND root.board_id = posts.board_id
        )
        WHERE post_id <> root_post_id
          AND EXISTS (
              SELECT 1 FROM posts root
              WHERE root.post_id = posts.root_post_id AND root.board_id = posts.board_id
                AND root.author_shown_name IS NOT NULL
          );

        UPDATE files SET
            uploader_shown_name = COALESCE(
                (SELECT NULLIF(pref.value, '') FROM user_preferences pref
                 WHERE pref.user_id = files.uploader_user_id AND pref.key = 'display_name'),
                (SELECT u.username FROM users u WHERE u.id = files.uploader_user_id)
            ),
            uploader_verified_name = (
                SELECT a.attested_value FROM user_attestations a
                WHERE a.subject_user_id = files.uploader_user_id AND a.attribute = 'name'
                  AND a.created_at <= files.created_at
            )
        WHERE uploader_user_id IN (SELECT id FROM users)
          AND area_id IN (
              SELECT f.id FROM file_areas f
              WHERE COALESCE(
                  f.name_requirement,
                  (SELECT c.default_name_requirement FROM communities c WHERE c.id = f.community_id)
              ) = 'verified_and_displayed'
          );

        UPDATE channel_messages SET
            author_verified_name = (
                SELECT a.attested_value FROM user_attestations a
                WHERE a.subject_user_id = channel_messages.author_user_id AND a.attribute = 'name'
                  AND a.created_at <= channel_messages.created_at
            )
        WHERE author_user_id > 0
          AND channel_id IN (
              SELECT ch.id FROM channels ch
              WHERE COALESCE(
                  ch.name_requirement,
                  (SELECT c.default_name_requirement FROM communities c WHERE c.id = ch.community_id)
              ) = 'verified_and_displayed'
          );
        """,
    ),
    Migration(
        description=(
            "Issue #1463 (design doc §6.8, §16 \"Issue #1154\", Decision 6): the FTN robots' names "
            "and FileFix's password. `ftn_networks.areafix_robot` and `filefix_robot` are the names "
            "AreaFix and FileFix requests are addressed to, `AreaFix` and `FileFix` by default and on "
            "upgrade. `filefix_password` is FileFix's own password; empty, as on upgrade, means the "
            "AreaFix password is used, so nothing changes."
        ),
        sql="""
        ALTER TABLE ftn_networks ADD COLUMN areafix_robot TEXT NOT NULL DEFAULT 'AreaFix';
        ALTER TABLE ftn_networks ADD COLUMN filefix_robot TEXT NOT NULL DEFAULT 'FileFix';
        ALTER TABLE ftn_networks ADD COLUMN filefix_password TEXT NOT NULL DEFAULT '';
        """,
    ),
    Migration(
        description=(
            "Issue #1464 (design doc §6.8, §16 Issue #1154 Decision 5): the nodelist arrives in a "
            "file echo. Per network: `nodelist_echo` (the echo's tag), `nodelist_name` and "
            "`nodediff_name` (the base names of the full list and of its diffs; empty = none); "
            "for the status screen, the stored list's `nodelist_day`, `nodelist_how` (full, diff "
            "or manual) and verified `nodelist_crc`, the last failure and `nodelist_waiting_full` "
            "(a diff could not be applied: diffs wait for a full list). `ftn_nodelist_raw` keeps "
            "the last list's raw text per network, so a NODEDIFF can be applied to it. A list "
            "imported before this was imported by hand, and has no raw text kept."
        ),
        sql="""
        ALTER TABLE ftn_networks ADD COLUMN nodelist_echo TEXT NOT NULL DEFAULT '';
        ALTER TABLE ftn_networks ADD COLUMN nodelist_name TEXT NOT NULL DEFAULT '';
        ALTER TABLE ftn_networks ADD COLUMN nodediff_name TEXT NOT NULL DEFAULT '';
        ALTER TABLE ftn_networks ADD COLUMN nodelist_day INTEGER;
        ALTER TABLE ftn_networks ADD COLUMN nodelist_how TEXT
            CHECK (nodelist_how IS NULL OR nodelist_how IN ('full', 'diff', 'manual'));
        ALTER TABLE ftn_networks ADD COLUMN nodelist_crc INTEGER;
        ALTER TABLE ftn_networks ADD COLUMN nodelist_failure TEXT;
        ALTER TABLE ftn_networks ADD COLUMN nodelist_failed_at TEXT;
        ALTER TABLE ftn_networks ADD COLUMN nodelist_waiting_full INTEGER NOT NULL DEFAULT 0;
        UPDATE ftn_networks SET nodelist_how = 'manual' WHERE nodelist_imported_at IS NOT NULL;
        CREATE TABLE ftn_nodelist_raw (
            network_id  INTEGER PRIMARY KEY REFERENCES ftn_networks(id) ON DELETE CASCADE,
            content     BLOB NOT NULL,
            kept_at     TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issues #1462 and #1466 (design doc §6.8, §16 \"Issue #1154\"): FTN file echoes and bad "
            "echoes. A network gets a `tic_password` (empty: every TIC is held). A file area carries "
            "one file echo through `file_areas.ftn_network_id`/`ftn_file_echo`, unique per network, "
            "as a board carries an echo. A file that arrived by TIC records its network, tag, origin "
            "address and CRC-32 (`files.ftn_*`; a non-NULL `ftn_file_echo` is what `Replaces` may "
            "match), and `ftn_replaces` keeps a moderated file's `Replaces` values until approval. "
            "The held store tells packets, files and TICs apart (`kind`, backfilled from the "
            "content), keeps a held file's TIC with it (`tic`), marks an unpaired half (`waiting`, "
            "with the names it `wants`) and an unknown file echo (`bad_echo`). Echomail for an area "
            "no board carries waits in `ftn_bad_echoes`, one message per row, and "
            "`ftn_networks.bad_echo_dropped` counts what its bounds dropped. Nothing is mapped on "
            "upgrade, so nothing changes until the SysOp maps an area."
        ),
        sql="""
        ALTER TABLE ftn_networks ADD COLUMN tic_password TEXT NOT NULL DEFAULT '';
        ALTER TABLE ftn_networks ADD COLUMN bad_echo_dropped INTEGER NOT NULL DEFAULT 0;

        ALTER TABLE file_areas ADD COLUMN ftn_network_id INTEGER REFERENCES ftn_networks(id) ON DELETE SET NULL;
        ALTER TABLE file_areas ADD COLUMN ftn_file_echo TEXT;
        CREATE UNIQUE INDEX idx_file_areas_ftn_echo
            ON file_areas(ftn_network_id, ftn_file_echo COLLATE NOCASE) WHERE ftn_network_id IS NOT NULL;

        ALTER TABLE files ADD COLUMN ftn_network_id INTEGER REFERENCES ftn_networks(id) ON DELETE SET NULL;
        ALTER TABLE files ADD COLUMN ftn_file_echo TEXT;
        ALTER TABLE files ADD COLUMN ftn_origin TEXT;
        ALTER TABLE files ADD COLUMN ftn_crc32 TEXT;
        ALTER TABLE files ADD COLUMN ftn_replaces TEXT;
        CREATE INDEX idx_files_ftn_tic ON files(area_id, filename COLLATE NOCASE) WHERE ftn_file_echo IS NOT NULL;

        ALTER TABLE ftn_held_inbound ADD COLUMN kind TEXT NOT NULL DEFAULT 'packet'
            CHECK (kind IN ('packet', 'file', 'tic'));
        ALTER TABLE ftn_held_inbound ADD COLUMN tic BLOB;
        ALTER TABLE ftn_held_inbound ADD COLUMN waiting INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE ftn_held_inbound ADD COLUMN wants TEXT;
        ALTER TABLE ftn_held_inbound ADD COLUMN bad_echo TEXT;
        UPDATE ftn_held_inbound SET kind = 'tic' WHERE lower(file_name) LIKE '%.tic';
        UPDATE ftn_held_inbound SET kind = 'file'
         WHERE kind = 'packet' AND NOT (length(content) >= 20 AND substr(content, 19, 2) = X'0200');

        CREATE TABLE ftn_bad_echoes (
            id              INTEGER PRIMARY KEY,
            network_id      INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            tag             TEXT NOT NULL COLLATE NOCASE,
            remote_address  TEXT NOT NULL,
            packet          BLOB NOT NULL,
            received_at     TEXT NOT NULL
        );
        CREATE INDEX idx_ftn_bad_echoes_tag ON ftn_bad_echoes(network_id, tag, id);
        """,
    ),
    Migration(
        description=(
            "Issue #1474 (design doc §6.8, §16 \"Issue #1154\", Decision 10): a board carrying an "
            "FTN echo can have its own Origin line text, `boards.ftn_origin_text`. Empty, the default "
            "for every board on upgrade, uses the network's Origin, so nothing changes until the "
            "SysOp sets one."
        ),
        sql="""
        ALTER TABLE boards ADD COLUMN ftn_origin_text TEXT NOT NULL DEFAULT '';
        """,
    ),
    Migration(
        description=(
            "Issue #1468: BinkP over TLS for calls out. `ftn_networks.uplink_tls` says how a "
            "network's uplink is called: '' plain, 'pin' over TLS with the hub's certificate "
            "pinned on first use, 'ca' over TLS checked against the system's certificate "
            "authorities and the host name. `uplink_tls_pin` holds the pinned certificate's "
            "SHA-256 in hex. Every network stays plain on upgrade."
        ),
        sql="""
        ALTER TABLE ftn_networks ADD COLUMN uplink_tls TEXT NOT NULL DEFAULT ''
            CHECK (uplink_tls IN ('', 'pin', 'ca'));
        ALTER TABLE ftn_networks ADD COLUMN uplink_tls_pin TEXT NOT NULL DEFAULT '';
        """,
    ),
    Migration(
        description=(
            "Issues #1470, #1471 and #1472 (design doc §6.8, §16 \"Issue #1154\", Decisions 12 and 26): "
            "netmail extras. A network bounces netmail no account can take (`bounce_unknown`, on by "
            "default and on upgrade: Decision 26 amends #166 Decision 7) and names the file area "
            "inbound file attaches are stored in (`attach_area_id`; NULL, as on upgrade, holds them). "
            "A queued message has a flavour (`normal`, `crash` or `hold`; every existing row is "
            "normal) and counts its failed `attempts`. `ftn_outbound_files` is the general queue of "
            "files waiting for a session with one node -- a netmail's attaches now, file requests "
            "and hatched TIC files later -- each a file area entry (`file_id`) or a file on disk "
            "(`path`), with what happens to a spooled file once it is sent. A row is deleted once "
            "sent. `ftn_attach_waits` remembers a delivered netmail's attached file names until the "
            "files arrive. `give_held_unproven` (off by default and on upgrade) lets a caller that "
            "only presents a node's address, without a password, collect that node's held mail. No "
            "foreign key points at `file_areas` or `mail_messages`, which later migrations may "
            "rebuild: a gone area or letter is checked where it is used."
        ),
        sql="""
        ALTER TABLE ftn_networks ADD COLUMN bounce_unknown INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE ftn_networks ADD COLUMN attach_area_id INTEGER;
        ALTER TABLE ftn_networks ADD COLUMN give_held_unproven INTEGER NOT NULL DEFAULT 0;

        ALTER TABLE ftn_outbound ADD COLUMN flavour TEXT NOT NULL DEFAULT 'normal'
            CHECK (flavour IN ('normal', 'crash', 'hold'));
        ALTER TABLE ftn_outbound ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;

        CREATE TABLE ftn_outbound_files (
            id              INTEGER PRIMARY KEY,
            network_id      INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            destination     TEXT NOT NULL,
            route           TEXT NOT NULL DEFAULT 'uplink' CHECK (route IN ('uplink', 'direct')),
            flavour         TEXT NOT NULL DEFAULT 'normal' CHECK (flavour IN ('normal', 'crash', 'hold')),
            file_id         TEXT,
            path            TEXT,
            send_name       TEXT NOT NULL,
            size_bytes      INTEGER NOT NULL,
            after_sent      TEXT NOT NULL DEFAULT 'keep' CHECK (after_sent IN ('keep', 'kill', 'truncate')),
            reference_kind  TEXT NOT NULL,
            reference_id    TEXT NOT NULL,
            attempts        INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT NOT NULL,
            CHECK ((file_id IS NULL) <> (path IS NULL)),
            CHECK (file_id IS NULL OR after_sent = 'keep')
        );
        CREATE INDEX idx_ftn_outbound_files_route ON ftn_outbound_files(network_id, route, destination);
        CREATE INDEX idx_ftn_outbound_files_reference ON ftn_outbound_files(reference_kind, reference_id);

        CREATE TABLE ftn_attach_waits (
            id              INTEGER PRIMARY KEY,
            network_id      INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            mail_id         INTEGER NOT NULL,
            file_key        TEXT NOT NULL,
            file_name       TEXT NOT NULL,
            sender_label    TEXT NOT NULL,
            origin          TEXT NOT NULL,
            created_at      TEXT NOT NULL
        );
        CREATE INDEX idx_ftn_attach_waits_key ON ftn_attach_waits(network_id, file_key);
        """,
    ),
    Migration(
        description=(
            "Issue #1477 (design doc §6.8, §16 \"Issue #1154\", Decision 16): optional outbound mail "
            "bundles. A network may send its packets as one ZIP bundle per session, named for the day "
            "of the week (FTS-5005), instead of a bare packet: `bundle_outgoing` is `off` (the default, "
            "and on upgrade: bare packets work with every hub) or `zip`. `bundle_sequence` is the "
            "bundle name's last character (0-9 then a-z), moved on for each bundle so two sessions in "
            "a day don't send the same name."
        ),
        sql="""
        ALTER TABLE ftn_networks ADD COLUMN bundle_outgoing TEXT NOT NULL DEFAULT 'off'
            CHECK (bundle_outgoing IN ('off', 'zip'));
        ALTER TABLE ftn_networks ADD COLUMN bundle_sequence INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description=(
            "Issue #1476 (design doc §6.8, §16 \"Issue #1154\", Decision 14): TIC hatching. "
            "`ftn_hatches` records each file this node hatched into a file echo -- the file "
            "(`file_id`, the content id), its network, area and tag, the names it went under, its "
            "CRC-32 and size, who hatched it (NULL for an automatic hatch) and the Replaces values "
            "a deliberate second hatch carried -- so a file is hatched once unless the SysOp hatches "
            "it again on purpose. A file area hatches its approved uploads automatically when "
            "`file_areas.ftn_auto_hatch` is set: off by default and on upgrade. No foreign key "
            "points at `files` or `file_areas`, which later migrations may rebuild."
        ),
        sql="""
        ALTER TABLE file_areas ADD COLUMN ftn_auto_hatch INTEGER NOT NULL DEFAULT 0;

        CREATE TABLE ftn_hatches (
            id              INTEGER PRIMARY KEY,
            network_id      INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            file_id         TEXT NOT NULL,
            area_id         INTEGER NOT NULL,
            tag             TEXT NOT NULL,
            file_name       TEXT NOT NULL,
            send_name       TEXT NOT NULL,
            tic_name        TEXT NOT NULL,
            crc32           TEXT NOT NULL,
            size_bytes      INTEGER NOT NULL,
            replaces        TEXT,
            automatic       INTEGER NOT NULL DEFAULT 0,
            hatched_by      INTEGER,
            hatched_at      TEXT NOT NULL
        );
        CREATE INDEX idx_ftn_hatches_file ON ftn_hatches(file_id, network_id);
        """,
    ),
    Migration(
        description=(
            "Issue #1475 (design doc §6.8, §16 \"Issue #1154\", Decision 13): FTN file requests. "
            "`ftn_freq_settings` holds a network's answering settings -- off by default, and with no "
            "row a network answers nothing -- with who may request (secure links only, or anyone), "
            "the per-session and per-node-per-day limits and the files behind the ABOUT and NODELIST "
            "magic names. `ftn_freq_areas` lists the file areas the SysOp offers to file requests, "
            "by their content-addressed `area_id`, never the reusable row id; no foreign key points "
            "at `file_areas`, which later migrations may rebuild, so a gone area is checked where it "
            "is used. `ftn_freq_requests` records every request made (`out`) and every request "
            "received (`in`), answered or refused, for the daily limits and the status screen. "
            "`ftn_held_inbound.requested` marks a held file that answers a request made here: it "
            "waits for a TIC like any file but never expires (0 for every item on upgrade)."
        ),
        sql="""
        CREATE TABLE ftn_freq_settings (
            network_id      INTEGER PRIMARY KEY REFERENCES ftn_networks(id) ON DELETE CASCADE,
            answer          INTEGER NOT NULL DEFAULT 0,
            secure_only     INTEGER NOT NULL DEFAULT 1,
            session_files   INTEGER NOT NULL DEFAULT 10,
            session_bytes   INTEGER NOT NULL DEFAULT 52428800,
            day_files       INTEGER NOT NULL DEFAULT 25,
            day_bytes       INTEGER NOT NULL DEFAULT 104857600,
            about_path      TEXT NOT NULL DEFAULT '',
            serve_nodelist  INTEGER NOT NULL DEFAULT 1,
            nodelist_path   TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE ftn_freq_areas (
            area_id         TEXT PRIMARY KEY,
            offered_at      TEXT NOT NULL
        );

        CREATE TABLE ftn_freq_requests (
            id              INTEGER PRIMARY KEY,
            network_id      INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            direction       TEXT NOT NULL CHECK (direction IN ('in', 'out')),
            node            TEXT NOT NULL,
            names           TEXT NOT NULL,
            secure          INTEGER NOT NULL DEFAULT 0,
            send_name       TEXT,
            outcome         TEXT NOT NULL DEFAULT '',
            files           INTEGER NOT NULL DEFAULT 0,
            bytes           INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT NOT NULL
        );
        CREATE INDEX idx_ftn_freq_requests_node ON ftn_freq_requests(network_id, direction, node, created_at);

        ALTER TABLE ftn_held_inbound ADD COLUMN requested INTEGER NOT NULL DEFAULT 0;
        """,
    ),
    Migration(
        description=(
            "Issues #1478 and #1479 (design doc §6.8, §16 \"Issue #1154\", Decisions 15 and 17): points "
            "and downlinks. `ftn_links` holds the systems a network's SysOp adds under this node: a "
            "`point` (this node's address with a point number) or a `downlink` (a node this node "
            "feeds), each with a session password every session must prove, optional packet, AreaFix, "
            "FileFix and TIC passwords, whether this node calls it (`poll`, a downlink with a host) or "
            "holds its mail until it calls (`hold`), its bundle preference, its status (`active`, "
            "`paused` by its own AreaFix request, `disabled` by the SysOp) and its last call. "
            "`ftn_link_areas` is the echoes and file echoes each link carries, for the echomail "
            "fan-out, AreaFix/FileFix server and TIC forwarding that build on these records. A queued "
            "message or file for a link names it in `link_id` and goes only in a session that link's "
            "password proved. `ftn_point_waiting` keeps a point's echomail for the uplink while its "
            "post waits for a moderator. Nothing is configured on upgrade, so nothing changes."
        ),
        sql="""
        CREATE TABLE ftn_links (
            id                 INTEGER PRIMARY KEY,
            network_id         INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            kind               TEXT NOT NULL CHECK (kind IN ('point', 'downlink')),
            address            TEXT NOT NULL,
            name               TEXT NOT NULL DEFAULT '',
            session_password   TEXT NOT NULL,
            packet_password    TEXT NOT NULL DEFAULT '',
            areafix_password   TEXT NOT NULL DEFAULT '',
            filefix_password   TEXT NOT NULL DEFAULT '',
            tic_password       TEXT NOT NULL DEFAULT '',
            flavour            TEXT NOT NULL DEFAULT 'hold' CHECK (flavour IN ('hold', 'poll')),
            host               TEXT NOT NULL DEFAULT '',
            port               INTEGER NOT NULL DEFAULT 24554 CHECK (port BETWEEN 1 AND 65535),
            bundle             TEXT NOT NULL DEFAULT 'off' CHECK (bundle IN ('off', 'zip')),
            bundle_sequence    INTEGER NOT NULL DEFAULT 0,
            status             TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'disabled')),
            last_call_at       TEXT,
            last_call_outcome  TEXT NOT NULL DEFAULT '',
            created_at         TEXT NOT NULL,
            UNIQUE (network_id, address)
        );

        CREATE TABLE ftn_link_areas (
            link_id     INTEGER NOT NULL REFERENCES ftn_links(id) ON DELETE CASCADE,
            kind        TEXT NOT NULL CHECK (kind IN ('echo', 'file')),
            tag         TEXT NOT NULL COLLATE NOCASE,
            mode        TEXT NOT NULL DEFAULT 'rw' CHECK (mode IN ('rw', 'read')),
            created_at  TEXT NOT NULL,
            PRIMARY KEY (link_id, kind, tag)
        );
        CREATE INDEX idx_ftn_link_areas_tag ON ftn_link_areas(kind, tag);

        ALTER TABLE ftn_outbound ADD COLUMN link_id INTEGER REFERENCES ftn_links(id) ON DELETE CASCADE;
        ALTER TABLE ftn_outbound_files ADD COLUMN link_id INTEGER REFERENCES ftn_links(id) ON DELETE CASCADE;
        CREATE INDEX idx_ftn_outbound_link ON ftn_outbound(link_id, status) WHERE link_id IS NOT NULL;
        CREATE INDEX idx_ftn_outbound_files_link ON ftn_outbound_files(link_id) WHERE link_id IS NOT NULL;

        CREATE TABLE ftn_point_waiting (
            post_id     TEXT PRIMARY KEY,
            network_id  INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            link_id     INTEGER REFERENCES ftn_links(id) ON DELETE SET NULL,
            packed      BLOB NOT NULL,
            created_at  TEXT NOT NULL
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1389 (design doc §6.10, §16 \"Issue #1154\", Decisions 21-23): QWK offline mail "
            "for callers. `qwk_conferences` gives each board a caller has taken in a packet a "
            "conference number that stays theirs (0, their mail, has no row), keyed by the board's "
            "content id so a reused `boards.id` never inherits it, with the caller's choice: "
            "`follow` (in packets while followed), `add` or `remove`. `qwk_sent` lists the posts "
            "and letters a packet carried that are not marked read yet; the next reply packet or "
            "[M]ark read marks them and empties it. `qwk_rep_seen` remembers what each reply packet "
            "posted, by digest, so the same packet uploaded twice posts once. No foreign key points "
            "at `boards`, `posts` or `mail_messages`, which migrations rebuild: a gone row is "
            "checked where it is used. Empty on upgrade."
        ),
        sql="""
        CREATE TABLE qwk_conferences (
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            number      INTEGER NOT NULL CHECK (number BETWEEN 1 AND 65535),
            board_key   TEXT NOT NULL,
            choice      TEXT NOT NULL DEFAULT 'follow' CHECK (choice IN ('follow', 'add', 'remove')),
            PRIMARY KEY (user_id, number),
            UNIQUE (user_id, board_key)
        );

        CREATE TABLE qwk_sent (
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind        TEXT NOT NULL CHECK (kind IN ('post', 'mail')),
            ref_id      INTEGER NOT NULL,
            ref_key     TEXT NOT NULL,
            sent_at     TEXT NOT NULL,
            PRIMARY KEY (user_id, kind, ref_id)
        );

        CREATE TABLE qwk_rep_seen (
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            digest      TEXT NOT NULL,
            seen_at     TEXT NOT NULL,
            PRIMARY KEY (user_id, digest)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1480 (design doc §6.8, §16 \"Issue #1154\", Decision 18): publishing a pointlist "
            "(FTS-5002, Boss format) of this node's points and a nodelist segment (FTS-5000) for the net "
            "it coordinates. `ftn_publish_settings` holds a network's publishing settings -- which lists "
            "are on (both off by default, and with no row nothing is published), their base file names "
            "and the file echoes they are hatched into, the segment's Host line, the folder, whether a "
            "ZIP is written, the schedule -- and what was last published: day, CRC-16 and file per list, "
            "and the last failure. `ftn_publish_points` holds a point's pointlist line beside its "
            "`ftn_links` record, so the link table is not changed. `ftn_segment_nodes` holds the "
            "segment's node lines, which the SysOp maintains. Nothing is configured on upgrade."
        ),
        sql="""
        CREATE TABLE ftn_publish_settings (
            network_id          INTEGER PRIMARY KEY REFERENCES ftn_networks(id) ON DELETE CASCADE,
            pointlist_on        INTEGER NOT NULL DEFAULT 0,
            pointlist_name      TEXT NOT NULL DEFAULT 'POINTS',
            pointlist_echo      TEXT NOT NULL DEFAULT '',
            segment_on          INTEGER NOT NULL DEFAULT 0,
            segment_name        TEXT NOT NULL DEFAULT '',
            segment_echo        TEXT NOT NULL DEFAULT '',
            host_name           TEXT NOT NULL DEFAULT '',
            host_location       TEXT NOT NULL DEFAULT '',
            host_sysop          TEXT NOT NULL DEFAULT '',
            host_phone          TEXT NOT NULL DEFAULT '-Unpublished-',
            host_speed          TEXT NOT NULL DEFAULT '300',
            host_flags          TEXT NOT NULL DEFAULT '',
            folder              TEXT NOT NULL DEFAULT '',
            archive             INTEGER NOT NULL DEFAULT 0,
            schedule            TEXT NOT NULL DEFAULT 'off' CHECK (schedule IN ('off', 'daily', 'weekly')),
            weekday             INTEGER NOT NULL DEFAULT 4 CHECK (weekday BETWEEN 0 AND 6),
            scheduled_on        TEXT,
            pointlist_at        TEXT,
            pointlist_day       INTEGER,
            pointlist_crc       INTEGER,
            pointlist_file      TEXT NOT NULL DEFAULT '',
            segment_at          TEXT,
            segment_day         INTEGER,
            segment_crc         INTEGER,
            segment_file        TEXT NOT NULL DEFAULT '',
            failure             TEXT NOT NULL DEFAULT '',
            failed_at           TEXT
        );

        CREATE TABLE ftn_publish_points (
            link_id     INTEGER PRIMARY KEY REFERENCES ftn_links(id) ON DELETE CASCADE,
            listed      INTEGER NOT NULL DEFAULT 1,
            name        TEXT NOT NULL DEFAULT '',
            location    TEXT NOT NULL DEFAULT '',
            sysop       TEXT NOT NULL DEFAULT '',
            phone       TEXT NOT NULL DEFAULT '-Unpublished-',
            speed       TEXT NOT NULL DEFAULT '300',
            flags       TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE ftn_segment_nodes (
            id          INTEGER PRIMARY KEY,
            network_id  INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            keyword     TEXT NOT NULL DEFAULT '' CHECK (keyword IN ('', 'Pvt', 'Hold', 'Down')),
            node        INTEGER NOT NULL CHECK (node BETWEEN 1 AND 32767),
            name        TEXT NOT NULL,
            location    TEXT NOT NULL,
            sysop       TEXT NOT NULL,
            phone       TEXT NOT NULL DEFAULT '-Unpublished-',
            speed       TEXT NOT NULL DEFAULT '300',
            flags       TEXT NOT NULL DEFAULT '',
            UNIQUE (network_id, node)
        );
        """,
    ),
    Migration(
        description=(
            "Issue #1479, the hub's second part (design doc §6.8, \"Points and downlinks\"; §16 \"Issue "
            "#1154\", Decision 17). `ftn_link_offers` is the echoes and file echoes a network's SysOp offers "
            "to its points and downlinks: the areas their AreaFix and FileFix requests may link. "
            "`ftn_tic_waiting` keeps a TIC file echo's TIC while its file waits for a moderator, so the file "
            "is forwarded to the links carrying the echo once it is approved. `ftn_attach_waits` gains the "
            "route of a transit netmail whose attached files are forwarded with it (`forward_to`, "
            "`forward_route`, `forward_link_id`, `forward_reference`; NULL for a letter delivered here), "
            "and `forward_from`, the address of the session the netmail came in, the only one whose "
            "files it claims. "
            "`ftn_point_waiting` now keeps any link's echomail, as received, while its post waits for a "
            "moderator. Nothing is offered on upgrade, so nothing changes."
        ),
        sql="""
        CREATE TABLE ftn_link_offers (
            network_id  INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            kind        TEXT NOT NULL CHECK (kind IN ('echo', 'file')),
            tag         TEXT NOT NULL COLLATE NOCASE,
            created_at  TEXT NOT NULL,
            PRIMARY KEY (network_id, kind, tag)
        );

        CREATE TABLE ftn_tic_waiting (
            file_id     TEXT PRIMARY KEY,
            network_id  INTEGER NOT NULL REFERENCES ftn_networks(id) ON DELETE CASCADE,
            from_uplink INTEGER NOT NULL DEFAULT 1,
            link_id     INTEGER REFERENCES ftn_links(id) ON DELETE SET NULL,
            tic         BLOB NOT NULL,
            created_at  TEXT NOT NULL
        );

        ALTER TABLE ftn_attach_waits ADD COLUMN forward_to TEXT;
        ALTER TABLE ftn_attach_waits ADD COLUMN forward_route TEXT;
        ALTER TABLE ftn_attach_waits ADD COLUMN forward_link_id INTEGER;
        ALTER TABLE ftn_attach_waits ADD COLUMN forward_reference TEXT;
        ALTER TABLE ftn_attach_waits ADD COLUMN forward_from TEXT;
        """,
    ),
    Migration(
        description=(
            "Issues #1481 and #1482 (design doc §6.11, §16 \"Issue #1154\", Decision 24): QWKnet, as a node "
            "and as a hub. `qwknet_networks` holds each QWK network this node is on: the QWK ID it goes by "
            "there, its hub's QWK ID, host, transport (FTP, FTPS, HTTP or HTTPS, the last two as "
            "Synchronet's qnet-http speaks them) and password (`hub_id` empty: this node is the network's "
            "top hub), the poll interval, the tagline, whether node accounts may call, and `uplink_seq`, "
            "the last outgoing message the hub took. `qwknet_conferences` maps a conference number to one "
            "board, by its content id, never the reusable row id: a board carries one conference of one "
            "network, and is then neither Linked nor FTN. `qwknet_nodes` are the systems this node serves "
            "as a hub: their QWK ID (the login), an Argon2id hash of their password, limits, the packet "
            "built for them and not yet confirmed, and `sent_seq`; `qwknet_node_conferences` the "
            "conferences each carries. `qwknet_outbound` numbers every message that leaves on a mapped "
            "board -- local, from the hub, or from a node -- so each destination keeps one cursor. "
            "`qwknet_posts` records a post's QWKnet Message-ID and the route it came by, `qwknet_seen` "
            "the Message-IDs (or digests) already imported, and `qwknet_held` messages for unmapped "
            "conferences and packets that could not be read, bounded. No foreign key points at "
            "`boards` or `posts`, which migrations rebuild. Empty on upgrade, so nothing changes."
        ),
        sql="""
        CREATE TABLE qwknet_networks (
            id                 INTEGER PRIMARY KEY,
            name               TEXT NOT NULL UNIQUE COLLATE NOCASE,
            our_id             TEXT NOT NULL,
            hub_id             TEXT NOT NULL DEFAULT '',
            transport          TEXT NOT NULL DEFAULT 'https'
                                   CHECK (transport IN ('https', 'http', 'ftp', 'ftps')),
            host               TEXT NOT NULL DEFAULT '',
            port               INTEGER NOT NULL DEFAULT 0 CHECK (port BETWEEN 0 AND 65535),
            password           TEXT NOT NULL DEFAULT '',
            poll_minutes       INTEGER NOT NULL DEFAULT 240,
            tagline            TEXT NOT NULL DEFAULT '',
            enabled            INTEGER NOT NULL DEFAULT 0,
            serve_nodes        INTEGER NOT NULL DEFAULT 0,
            uplink_seq         INTEGER NOT NULL DEFAULT 0,
            last_poll_at       TEXT,
            last_poll_outcome  TEXT NOT NULL DEFAULT '',
            created_at         TEXT NOT NULL
        );

        CREATE TABLE qwknet_conferences (
            network_id  INTEGER NOT NULL REFERENCES qwknet_networks(id) ON DELETE CASCADE,
            number      INTEGER NOT NULL CHECK (number BETWEEN 1 AND 65535),
            board_key   TEXT NOT NULL UNIQUE,
            mapped_at   TEXT NOT NULL,
            PRIMARY KEY (network_id, number)
        );

        CREATE TABLE qwknet_nodes (
            id               INTEGER PRIMARY KEY,
            network_id       INTEGER NOT NULL REFERENCES qwknet_networks(id) ON DELETE CASCADE,
            qwk_id           TEXT NOT NULL UNIQUE COLLATE NOCASE,
            name             TEXT NOT NULL DEFAULT '',
            password_hash    TEXT NOT NULL,
            enabled          INTEGER NOT NULL DEFAULT 1,
            packet_messages  INTEGER NOT NULL DEFAULT 2000,
            rep_kib          INTEGER NOT NULL DEFAULT 4096,
            sent_seq         INTEGER NOT NULL DEFAULT 0,
            pending_packet   BLOB,
            pending_seq      INTEGER,
            pending_at       TEXT,
            last_fetch_at    TEXT,
            last_upload_at   TEXT,
            last_outcome     TEXT NOT NULL DEFAULT '',
            created_at       TEXT NOT NULL
        );

        CREATE TABLE qwknet_node_conferences (
            node_id  INTEGER NOT NULL REFERENCES qwknet_nodes(id) ON DELETE CASCADE,
            number   INTEGER NOT NULL,
            PRIMARY KEY (node_id, number)
        );

        CREATE TABLE qwknet_outbound (
            seq             INTEGER PRIMARY KEY AUTOINCREMENT,
            network_id      INTEGER NOT NULL REFERENCES qwknet_networks(id) ON DELETE CASCADE,
            post_id         TEXT NOT NULL,
            number          INTEGER NOT NULL,
            source_node_id  INTEGER,
            from_uplink     INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT NOT NULL,
            UNIQUE (network_id, post_id)
        );

        CREATE TABLE qwknet_posts (
            post_id         TEXT PRIMARY KEY,
            network_id      INTEGER NOT NULL REFERENCES qwknet_networks(id) ON DELETE CASCADE,
            msgid           TEXT NOT NULL,
            route           TEXT NOT NULL DEFAULT '',
            hub_number      INTEGER,
            source_node_id  INTEGER,
            from_uplink     INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_qwknet_posts_msgid ON qwknet_posts(network_id, msgid);
        CREATE INDEX idx_qwknet_posts_number ON qwknet_posts(network_id, hub_number) WHERE hub_number IS NOT NULL;

        CREATE TABLE qwknet_seen (
            network_id  INTEGER NOT NULL REFERENCES qwknet_networks(id) ON DELETE CASCADE,
            key         TEXT NOT NULL,
            seen_at     TEXT NOT NULL,
            PRIMARY KEY (network_id, key)
        );

        CREATE TABLE qwknet_held (
            id          INTEGER PRIMARY KEY,
            network_id  INTEGER NOT NULL REFERENCES qwknet_networks(id) ON DELETE CASCADE,
            source      TEXT NOT NULL,
            conference  INTEGER,
            reason      TEXT NOT NULL,
            content     BLOB NOT NULL,
            created_at  TEXT NOT NULL
        );
        CREATE INDEX idx_qwknet_held_conference ON qwknet_held(network_id, conference);
        """,
    ),
    Migration(
        description=(
            "Issue #1561: widens `door_events.type`'s CHECK to admit 'season', a game's own new "
            "season, which names no caller and so has no `door_event_subjects` rows. SQLite "
            "cannot change a CHECK in place, so this is the standard rebuild, with two things "
            "kept that it would otherwise lose. `door_event_subjects` references `door_events` "
            "with ON DELETE CASCADE, and DROP TABLE under foreign_keys=ON deletes every row "
            "first: the subjects are copied aside and put back. And `door_events` is "
            "AUTOINCREMENT, read by each bot's own cursor: its sqlite_sequence value is carried "
            "over, so an id is never handed out twice. The bounding trigger goes with the old "
            "table and is recreated."
        ),
        sql="""
        CREATE TABLE door_event_subjects_kept AS SELECT event_id, position, user_id FROM door_event_subjects;
        CREATE TABLE door_events_sequence_kept AS
            SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'door_events'), 0) AS seq;
        CREATE TABLE door_events_new (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            door_id     INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
            type        TEXT NOT NULL CHECK (type IN ('rank', 'achievement', 'medal', 'capture', 'perfect', 'season')),
            title       TEXT NOT NULL,
            created_at  TEXT NOT NULL
        );
        INSERT INTO door_events_new (id, door_id, type, title, created_at)
            SELECT id, door_id, type, title, created_at FROM door_events;
        DROP TABLE door_events;
        ALTER TABLE door_events_new RENAME TO door_events;
        INSERT INTO door_event_subjects (event_id, position, user_id)
            SELECT event_id, position, user_id FROM door_event_subjects_kept;
        DROP TABLE door_event_subjects_kept;
        DELETE FROM sqlite_sequence WHERE name = 'door_events';
        INSERT INTO sqlite_sequence (name, seq)
            SELECT 'door_events', MAX((SELECT seq FROM door_events_sequence_kept),
                                      (SELECT COALESCE(MAX(id), 0) FROM door_events));
        DROP TABLE door_events_sequence_kept;
        CREATE TRIGGER door_events_bound AFTER INSERT ON door_events BEGIN
            DELETE FROM door_events WHERE id <= NEW.id - 1024;
        END;
        """,
    ),
    Migration(
        description=(
            "Issue #1626: clears numbers whose item is already gone. `ftn_networks.attach_area_id`, "
            "`ftn_attach_waits.mail_id` (0 is no letter) and `moderator_grants.object_id` have no "
            "foreign key, and SQLite gives a deleted newest row's number to the next row: left as "
            "they are, the next file area, letter or board would inherit them. From now on "
            "deleting an area or a letter clears its number, and a grant is stored only on "
            "something that exists."
        ),
        sql="""
        UPDATE ftn_networks SET attach_area_id = NULL
            WHERE attach_area_id IS NOT NULL AND attach_area_id NOT IN (SELECT id FROM file_areas);
        UPDATE ftn_attach_waits SET mail_id = 0
            WHERE mail_id != 0 AND mail_id NOT IN (SELECT id FROM mail_messages);
        -- A grant for all of them has no number, and NULL NOT IN an empty
        -- table is true in SQLite.
        DELETE FROM moderator_grants
            WHERE object_id IS NOT NULL AND (
                  (object_type = 'board' AND object_id NOT IN (SELECT id FROM boards))
               OR (object_type = 'file_area' AND object_id NOT IN (SELECT id FROM file_areas))
               OR (object_type = 'channel' AND object_id NOT IN (SELECT id FROM channels)));
        """,
    ),
    Migration(
        description=(
            "Issue #1642: a block, channel ban or mute, channel membership or moderator grant "
            "outlives the account that placed it. The acting person's column was NOT NULL with ON "
            "DELETE CASCADE, so deleting a SysOp unblocked everyone that SysOp had blocked. It is "
            "now nullable with ON DELETE SET NULL, and the label beside it keeps the name. The "
            "trigger writes the label in the deletion itself, from the name held then: every way "
            "an account is deleted passes it, and a rename needs nothing. `channel_invitations` "
            "stays as it is: an inviter's pending invitations do go. SQLite cannot change a "
            "column in place, so each table is rebuilt; none of the four is a foreign-key parent "
            "and none has a trigger, so DROP TABLE takes nothing along. Ids and indexes are kept."
        ),
        sql="""
        CREATE TABLE blocklist_new (
            id                  INTEGER PRIMARY KEY,
            fingerprint         TEXT,
            -- CASCADE, not SET NULL: the CHECK needs exactly one of the two,
            -- and with the account gone nothing is left to block.
            local_user_id       INTEGER REFERENCES users(id) ON DELETE CASCADE,
            reason              TEXT,
            blocked_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            blocked_by_label    TEXT,
            created_at          TEXT NOT NULL,
            CHECK ((fingerprint IS NOT NULL) != (local_user_id IS NOT NULL))
        );
        INSERT INTO blocklist_new (id, fingerprint, local_user_id, reason, blocked_by_user_id, created_at)
            SELECT id, fingerprint, local_user_id, reason, blocked_by_user_id, created_at FROM blocklist;
        DROP TABLE blocklist;
        ALTER TABLE blocklist_new RENAME TO blocklist;
        CREATE UNIQUE INDEX idx_blocklist_fingerprint
            ON blocklist(fingerprint) WHERE fingerprint IS NOT NULL;
        CREATE UNIQUE INDEX idx_blocklist_local_user_id
            ON blocklist(local_user_id) WHERE local_user_id IS NOT NULL;

        CREATE TABLE channel_restrictions_new (
            id                   INTEGER PRIMARY KEY,
            channel_id           INTEGER NOT NULL REFERENCES channels(id),
            user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind                 TEXT NOT NULL CHECK (kind IN ('mute', 'ban')),
            expires_at           TEXT,
            imposed_by_user_id   INTEGER REFERENCES users(id) ON DELETE SET NULL,
            imposed_by_label     TEXT,
            reason               TEXT,
            created_at           TEXT NOT NULL,
            UNIQUE (channel_id, user_id, kind)
        );
        INSERT INTO channel_restrictions_new
            (id, channel_id, user_id, kind, expires_at, imposed_by_user_id, reason, created_at)
            SELECT id, channel_id, user_id, kind, expires_at, imposed_by_user_id, reason, created_at
            FROM channel_restrictions;
        DROP TABLE channel_restrictions;
        ALTER TABLE channel_restrictions_new RENAME TO channel_restrictions;
        CREATE INDEX idx_channel_restrictions_lookup
            ON channel_restrictions(channel_id, user_id, kind);

        CREATE TABLE channel_members_new (
            channel_id          INTEGER NOT NULL REFERENCES channels(id),
            user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            granted_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            granted_by_label    TEXT,
            created_at          TEXT NOT NULL,
            PRIMARY KEY (channel_id, user_id)
        );
        INSERT INTO channel_members_new (channel_id, user_id, granted_by_user_id, created_at)
            SELECT channel_id, user_id, granted_by_user_id, created_at FROM channel_members;
        DROP TABLE channel_members;
        ALTER TABLE channel_members_new RENAME TO channel_members;

        CREATE TABLE moderator_grants_new (
            id                  INTEGER PRIMARY KEY,
            user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            object_type         TEXT NOT NULL CHECK (object_type IN ('board', 'file_area', 'channel')),
            object_id           INTEGER,
            permissions         INTEGER NOT NULL,
            granted_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
            granted_by_label    TEXT,
            created_at          TEXT NOT NULL,
            community_id        INTEGER REFERENCES communities(id)
        );
        INSERT INTO moderator_grants_new
            (id, user_id, object_type, object_id, permissions, granted_by_user_id, created_at, community_id)
            SELECT id, user_id, object_type, object_id, permissions, granted_by_user_id, created_at, community_id
            FROM moderator_grants;
        DROP TABLE moderator_grants;
        ALTER TABLE moderator_grants_new RENAME TO moderator_grants;
        CREATE UNIQUE INDEX idx_moderator_grants_per_object
            ON moderator_grants(user_id, object_type, object_id)
            WHERE object_id IS NOT NULL;
        CREATE INDEX idx_moderator_grants_object
            ON moderator_grants(object_type, object_id);
        CREATE UNIQUE INDEX idx_moderator_grants_blanket
            ON moderator_grants(user_id, object_type)
            WHERE object_id IS NULL AND community_id IS NULL;
        CREATE UNIQUE INDEX idx_moderator_grants_community_blanket
            ON moderator_grants(user_id, object_type, community_id)
            WHERE object_id IS NULL AND community_id IS NOT NULL;

        CREATE TRIGGER users_keep_acting_name BEFORE DELETE ON users BEGIN
            UPDATE blocklist SET blocked_by_label = OLD.username WHERE blocked_by_user_id = OLD.id;
            UPDATE channel_restrictions SET imposed_by_label = OLD.username WHERE imposed_by_user_id = OLD.id;
            UPDATE channel_members SET granted_by_label = OLD.username WHERE granted_by_user_id = OLD.id;
            UPDATE moderator_grants SET granted_by_label = OLD.username WHERE granted_by_user_id = OLD.id;
        END;
        """,
    ),
    Migration(
        description=(
            "Issue #1634: whether a QWK network sends a message CP437 can't carry as UTF-8, "
            "marked so in HEADERS.DAT. On for every network; a SysOp whose hub can't cope "
            "switches it off."
        ),
        sql="""
        ALTER TABLE qwknet_networks ADD COLUMN send_utf8 INTEGER NOT NULL DEFAULT 1;
        """,
    ),
]
