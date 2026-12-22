"""Cooperative cancellation across worker pools and restartable, key-free queues."""

import json
from contextvars import ContextVar, copy_context
from hashlib import sha256
from pathlib import Path
from threading import Event


class Cancelled(Exception):
    pass


stop_event: ContextVar[Event | None] = ContextVar("stop_event", default=None)


def check_stop():
    event = stop_event.get()
    if event and event.is_set():
        raise Cancelled("已取消，已完成的工作已保留。")


def submit(pool, fn, *args, **kwargs):
    return pool.submit(copy_context().run, fn, *args, **kwargs)


class Journal:
    """Each completed item is recorded after the library has been saved."""

    def __init__(self, storage: Path, kind: str, seed: str):
        self.only = None
        self.storage = storage
        self._fresh = True
        self.path = storage / "Tasks" / (kind + "-" + sha256(seed.encode()).hexdigest()[:24] + ".json")
        self.data = {"kind": kind, "seed": seed, "done": [], "errors": {}, "active": True}

    def save(self, db=None):
        if db is None:
            from .desktop.database import Workspace

            with Workspace(self.storage).connect(write=True) as conn:
                self.save(conn)
            return
        key = self.data["kind"], self.data["seed"]
        if self._fresh or (not self.data["active"] and not self.data["errors"]):
            db.execute("DELETE FROM analysis_jobs WHERE kind=? AND seed=?", key)
            self._fresh = False
        if not self.data["active"] and not self.data["errors"]:
            return
        payload = dict(self.data)
        if "matched" in payload:
            payload["matched"] = {}
        payload.pop("fetched", None)
        db.execute(
            "INSERT INTO analysis_jobs VALUES(?,?,?) ON CONFLICT(kind,seed) DO UPDATE SET payload=excluded.payload",
            (*key, json.dumps(payload, ensure_ascii=False)),
        )

    def checkpoint_item(self, stage, item, value):
        """Write only the new match or download, not all prior document text."""
        from .desktop.database import Workspace

        with Workspace(self.storage).connect(write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO job_items VALUES(?,?,?,?,?)",
                (self.data["kind"], self.data["seed"], stage, item, json.dumps(value, ensure_ascii=False)),
            )
        self.data.setdefault(stage, {})[item] = value

    def record(self, key, error="", db=None):
        if error:
            self.data["errors"][key] = error
        else:
            self.data["errors"].pop(key, None)
            if key not in self.data["done"]:
                self.data["done"].append(key)
        self.save(db)

    def finish(self):
        self.data["active"] = False
        self.save()

    @classmethod
    def pending(cls, storage):
        from .desktop.database import Workspace

        store = Workspace(storage)
        if not store.path.exists():
            return []
        with store.connect() as db:
            jobs = []
            for kind, seed, raw in db.execute("SELECT kind,seed,payload FROM analysis_jobs"):
                job = cls(storage, kind, seed)
                job.data = json.loads(raw)
                job._fresh = False
                for stage, item, value in db.execute(
                    "SELECT stage,item,payload FROM job_items WHERE kind=? AND seed=?", (kind, seed)
                ):
                    job.data.setdefault(stage, {})[item] = json.loads(value)
                jobs.append(job)
            return jobs


def legacy_jobs(storage):
    for path in (storage / "Tasks").glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if (
                data["kind"] in ("refs", "batch")
                and (data["active"] or data["errors"])
                and isinstance(data.get("done"), list)
                and isinstance(data.get("errors"), dict)
                and isinstance(data.get("matched", {}), dict)
                and (
                    isinstance(data.get("ids"), list)
                    if data["kind"] == "batch"
                    else isinstance(data.get("options"), dict) and "map_id" in data
                )
                and Journal(storage, data["kind"], data["seed"]).path == path
            ):
                yield data
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
