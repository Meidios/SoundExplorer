"""Library-local UCS decisions. No metadata writer or audio output is involved."""

import sqlite3
import time

FIELDS = ("category", "subcategory", "cateid")


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_ucs'").fetchone()


def scan_assignments(conn):
    """A forced re-read of an unchanged, untagged source must keep its reviewed label."""
    if not _exists(conn):
        return ",".join(f"{k}=excluded.{k}" for k in FIELDS)
    keep = """excluded.source_size=files.source_size AND excluded.mtime_ns=files.mtime_ns
              AND COALESCE(excluded.category,'')='' AND COALESCE(excluded.subcategory,'')=''
              AND COALESCE(excluded.cateid,'')='' AND EXISTS(SELECT 1 FROM local_ucs WHERE file_id=files.id)"""
    return ",".join(f"{k}=CASE WHEN {keep} THEN files.{k} ELSE excluded.{k} END" for k in FIELDS)


def _prepare(conn):
    if _exists(conn):
        return
    conn.execute("""CREATE TABLE local_ucs(
        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE, batch INTEGER NOT NULL,
        category TEXT, subcategory TEXT, cateid TEXT, old_cat TEXT, old_sub TEXT, old_code TEXT)""")
    conn.execute("CREATE INDEX local_ucs_batch ON local_ucs(batch)")
    # Invalidate undo even if a later manual edit eventually returns to the same label.
    conn.execute("""CREATE TRIGGER local_ucs_changed AFTER UPDATE OF
        path,source_size,mtime_ns,category,subcategory,cateid ON files
        WHEN NEW.path IS NOT OLD.path OR NEW.source_size IS NOT OLD.source_size OR NEW.mtime_ns IS NOT OLD.mtime_ns
        OR NEW.category IS NOT OLD.category OR NEW.subcategory IS NOT OLD.subcategory OR NEW.cateid IS NOT OLD.cateid
        BEGIN DELETE FROM local_ucs WHERE file_id=OLD.id; END""")


def latest(conn):
    if not _exists(conn):
        return None
    row = conn.execute("""SELECT u.batch,count(*),min(f.name) FROM local_ucs u
                          JOIN files f ON f.id=u.file_id WHERE u.batch=(SELECT max(batch) FROM local_ucs)""").fetchone()
    return tuple(row) if row[1] else None


def unclassified(conn, path, metadata_version):
    row = conn.execute("""SELECT id,category,subcategory,cateid,source_size,mtime_ns FROM files
                          WHERE path=? AND is_missing=0 AND rate>0 AND metadata_version>=?
                          AND analysis_state NOT IN ('indexing','unreadable','deferred')""",
                       (path, metadata_version)).fetchone()
    return row if row and not any(row[k] for k in FIELDS) else None


def confirm(db, decisions, catalog, metadata_version):
    """Only accept explicitly selected, still-unclassified files from the current library."""
    allowed = set(catalog)
    if db.conn.in_transaction:
        raise sqlite3.OperationalError("Library busy")
    saved: set[str] = set()
    with db.conn as conn:
        conn.execute("BEGIN IMMEDIATE")
        batch = time.time_ns()
        for proposal, choice in decisions:
            path = proposal.asset.path
            if proposal.asset.library != db.path or choice not in allowed or not all(choice):
                continue
            row = unclassified(conn, path, metadata_version)
            if not row or not proposal.current((row["source_size"], row["mtime_ns"])):
                continue
            if not saved:
                _prepare(conn)
            conn.execute("UPDATE files SET category=?,subcategory=?,cateid=? WHERE id=?", (*choice, row["id"]))
            conn.execute("INSERT INTO local_ucs VALUES(?,?,?,?,?,?,?,?)",
                         (row["id"], batch, *choice, *(row[k] for k in FIELDS)))
            saved.add(path)
    return saved


def undo(conn, expected):
    """Compare again inside the transaction so a stale prompt cannot undo a different batch."""
    if not expected or conn.in_transaction:
        return 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if latest(conn) != expected:
            return 0
        rows = conn.execute("SELECT * FROM local_ucs WHERE batch=?", (expected[0],)).fetchall()
        count = 0
        for row in rows:
            # local_ucs_changed removes the matching undo entry on successful restoration.
            count += conn.execute("""UPDATE files SET category=?,subcategory=?,cateid=?
                                     WHERE id=? AND category IS ? AND subcategory IS ? AND cateid IS ?""",
                                  (row["old_cat"], row["old_sub"], row["old_code"], row["file_id"],
                                   row["category"], row["subcategory"], row["cateid"])).rowcount
        return count
