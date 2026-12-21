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
        self.path = storage / "Tasks" / (kind + "-" + sha256(seed.encode()).hexdigest()[:24] + ".json")
        self.data = {"kind": kind, "seed": seed, "done": [], "errors": {}, "active": True}

    def save(self):
        from .pdf_reader import save_json

        # Completed queues no longer need copies of article text or metadata.
        if not self.data["active"] and not self.data["errors"]:
            save_json(self.path, {"kind": self.data["kind"], "active": False, "errors": {}})
        else:
            save_json(self.path, self.data)

    def record(self, key, error=""):
        if error:
            self.data["errors"][key] = error
        else:
            self.data["errors"].pop(key, None)
            if key not in self.data["done"]:
                self.data["done"].append(key)
        self.save()

    def finish(self):
        self.data["active"] = False
        self.save()

    @classmethod
    def pending(cls, storage):
        jobs = []
        folder = storage / "Tasks"
        for path in folder.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf8"))
                if data["kind"] not in ("refs", "batch") or not (data["active"] or data["errors"]):
                    continue
                job = cls(storage, data["kind"], data["seed"])
                if job.path == path:
                    job.data = data
                    jobs.append(job)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return jobs
