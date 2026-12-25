"""What a run has done so far, kept in the database while it works, so that nothing is done twice.

    with alone(conn, profile, "harvest"):                    one run of a kind per profile; Busy when there is one
        j = Journal.begin(store, conn, profile, "harvest", now, asked)
        j.list_of(row) / j.keep_list(row, result)            a site's list, once read
        j.done / j.finish(tx, key)                           a record, saved in the same transaction as the record
        j.close(conn)

A run that was cut off (a crash, a lost connection, a machine that went to sleep) left its journal open. The next run
asked for the same thing within RESUME takes it over: same number, same clock, the lists and records it had. An older
one, or one asked for something else, is marked abandoned; what it saved stays saved.
"""
import json
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta

from . import normalize as N
from .store import J

RESUME = timedelta(hours=12)


class Busy(Exception):
    """Another run of this kind is at work on this profile."""


@contextmanager
def alone(conn, profile, kind):
    """The lock belongs to the connection: a run that dies lets go of it by itself."""
    conn.autocommit = True                     # a transaction open for the whole run would hold everything else up
    key = f"discover-run:{profile.name}:{kind}"
    if not conn.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS got", (key,)).fetchone()["got"]:
        raise Busy(f"a {kind} of {profile.name} is already running")
    try:
        yield
    finally:
        if not conn.closed and not conn.broken:
            conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (key,))


class Journal:
    def __init__(self, store, run_id, now, resumed=False):
        self.store, self.run_id, self.now, self.resumed = store, run_id, now, resumed
        self.lists, self.done = {}, set()

    @classmethod
    def begin(cls, store, conn, profile, kind, now, asked):
        asked = json.loads(json.dumps(asked))
        open_ = conn.execute("SELECT id, started_at, stats->'asked' AS asked FROM runs WHERE profile=%s AND kind=%s AND status='running' ORDER BY id DESC",
                             (profile.name, kind)).fetchall()
        last = next((r for r in open_ if r["asked"] == asked and timedelta(0) <= now - r["started_at"] <= RESUME), None)
        for r in open_:
            if r is not last:
                conn.execute("UPDATE runs SET status='abandoned' WHERE id=%s", (r["id"],))
                cls._clear(conn, r["id"])
        if last:
            j = cls(store, last["id"], last["started_at"].astimezone(now.tzinfo), True)
            j.lists = {r["url_key"]: r["result"] for r in conn.execute("SELECT url_key, result FROM run_lists WHERE run_id=%s", (j.run_id,))}
            j.done = {r["key"] for r in conn.execute("SELECT key FROM run_done WHERE run_id=%s", (j.run_id,))}
            return j
        return cls(store, conn.execute("INSERT INTO runs(profile, kind, started_at, status, stats) VALUES (%s,%s,%s,'running',%s) RETURNING id",
                                       (profile.name, kind, now, J({"asked": asked}))).fetchone()["id"], now)

    def list_of(self, row):
        """What `keep_list` kept for this site, in the same form, or None."""
        kept = self.lists.get(row["url_key"])
        plans = row["plan"]["plans"]
        if kept is None or any(i >= len(plans) for i, *_ in kept["recs"]):
            return None
        return [(plans[i], f, raws, r) for i, f, raws, r in kept["recs"]], Counter(kept["stats"]), kept["why"]

    def keep_list(self, row, result):
        recs, stats, why = result
        if why:                                    # not read, or not whole: the next go may ask again
            return
        place = {id(p): i for i, p in enumerate(row["plan"]["plans"])}
        try:
            kept = json.loads(N.jdump({"recs": [(place[id(p)], f, raws, r) for p, f, raws, r in recs], "stats": dict(stats), "why": why}).replace("\\u0000", ""))
            with self.store.tx() as tx:
                tx.execute("INSERT INTO run_lists(run_id, url_key, result) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (self.run_id, row["url_key"], J(kept)))
        except (TypeError, ValueError, KeyError):  # something in it cannot be written down: this list would be read again, no more
            pass

    def finish(self, tx, key):
        """This piece of work is over. Given the transaction that saves it, both are kept or neither."""
        if tx is None:
            with self.store.tx() as own:
                return self.finish(own, key)
        tx.execute("INSERT INTO run_done(run_id, key) VALUES (%s,%s) ON CONFLICT DO NOTHING", (self.run_id, key))

    def came(self, conn):
        """New records worth listing that this run had brought before it was cut off."""
        if not self.resumed:
            return 0
        return conn.execute("SELECT count(*) AS n FROM entities WHERE published AND created_at=%s", (self.now,)).fetchone()["n"]

    def close(self, conn):
        self._clear(conn, self.run_id)

    @staticmethod
    def _clear(conn, run_id):
        conn.execute("DELETE FROM run_lists WHERE run_id=%s", (run_id,))
        conn.execute("DELETE FROM run_done WHERE run_id=%s", (run_id,))
