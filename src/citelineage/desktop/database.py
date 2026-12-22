"""SQLite workspace. Connections belong to one operation and never cross Qt threads."""

import json
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

SCHEMA = """
CREATE TABLE workspace(singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL,
    legacy_hash TEXT NOT NULL);
CREATE TABLE papers(id TEXT PRIMARY KEY NOT NULL, pos INTEGER NOT NULL, title TEXT NOT NULL,
    author TEXT NOT NULL, year TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
    external_id TEXT NOT NULL, search_log TEXT NOT NULL, content_hash TEXT NOT NULL);
CREATE INDEX by_external_id ON papers(external_id);
CREATE INDEX by_digest ON papers(digest);
CREATE TABLE paragraphs(paper TEXT REFERENCES papers ON DELETE CASCADE, pos INTEGER, pid TEXT, section TEXT,
    body TEXT NOT NULL, extra TEXT NOT NULL, PRIMARY KEY(paper,pos));
CREATE INDEX by_paragraph ON paragraphs(paper,pid);
CREATE TABLE bibliography(paper TEXT REFERENCES papers ON DELETE CASCADE, pos INTEGER, entry TEXT NOT NULL,
    PRIMARY KEY(paper,pos));
CREATE TABLE reference_pool(paper TEXT REFERENCES papers ON DELETE CASCADE, pos INTEGER, entry TEXT NOT NULL,
    PRIMARY KEY(paper,pos));
CREATE TABLE edges(source TEXT NOT NULL REFERENCES papers ON DELETE CASCADE,
    target TEXT NOT NULL REFERENCES papers ON DELETE CASCADE, pos INTEGER NOT NULL, review_reason TEXT NOT NULL, card_hash TEXT NOT NULL,
    PRIMARY KEY(source,target), CHECK(source<>target));
CREATE INDEX by_target ON edges(target,source);
CREATE TABLE evidence_cards(source TEXT,target TEXT,pos INTEGER,card TEXT NOT NULL,
    PRIMARY KEY(source,target,pos), FOREIGN KEY(source,target) REFERENCES edges ON DELETE CASCADE);
CREATE TABLE preferences(name TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE notes(fingerprint TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE VIEW claims AS SELECT c.source,c.target,c.pos AS citation_index,j.key AS claim_index,
    json_extract(j.value,'$.relation') AS relation,json_extract(j.value,'$.statement') AS statement,
    json_extract(j.value,'$.evidence') AS evidence FROM evidence_cards c,json_each(c.card,'$.claims') j;
"""


V2 = """
CREATE TABLE edge_syntheses(source TEXT, target TEXT, evidence_hash TEXT NOT NULL,
    findings TEXT NOT NULL, note TEXT NOT NULL, PRIMARY KEY(source,target),
    FOREIGN KEY(source,target) REFERENCES edges ON DELETE CASCADE);
CREATE TABLE dismissed_edges(source TEXT REFERENCES papers ON DELETE CASCADE,
    target TEXT REFERENCES papers ON DELETE CASCADE, pos INTEGER, PRIMARY KEY(source,target));
CREATE TABLE analysis_history(source TEXT, target TEXT, saved_at TEXT DEFAULT CURRENT_TIMESTAMP,
    cards TEXT NOT NULL, findings TEXT, note TEXT,
    FOREIGN KEY(source,target) REFERENCES edges ON DELETE CASCADE);
CREATE TABLE analysis_jobs(kind TEXT, seed TEXT, payload TEXT NOT NULL, PRIMARY KEY(kind,seed));
CREATE TABLE job_items(kind TEXT,seed TEXT,stage TEXT,item TEXT,payload TEXT NOT NULL,
    PRIMARY KEY(kind,seed,stage,item), FOREIGN KEY(kind,seed) REFERENCES analysis_jobs ON DELETE CASCADE);
"""


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _read(db):
    papers = {}
    for row in db.execute(
        "SELECT id,title,author,year,path,digest,external_id,search_log FROM papers ORDER BY pos"
    ):
        key, title, author, year, path, digest, ext, log = row
        papers[key] = dict(
            id=key,
            title=title,
            author=author,
            year=year,
            path=path,
            digest=digest,
            external_id=ext,
            search_log=json.loads(log),
            ignored_sources=[],
            paragraphs=[],
            references=[],
            reference_pool=[],
        )
    for a, b in db.execute("SELECT source,target FROM dismissed_edges ORDER BY target,pos"):
        papers[b]["ignored_sources"].append(a)
    for key, pid, section, body, extra in db.execute(
        "SELECT paper,pid,section,body,extra FROM paragraphs ORDER BY paper,pos"
    ):
        papers[key]["paragraphs"].append(dict(json.loads(extra), id=pid, section=section, text=body))
    for key, raw in db.execute("SELECT paper,entry FROM bibliography ORDER BY paper,pos"):
        papers[key]["references"].append(raw)
    for key, raw in db.execute("SELECT paper,entry FROM reference_pool ORDER BY paper,pos"):
        papers[key]["reference_pool"].append(json.loads(raw))
    edges = {
        (a, b): dict(source=a, target=b, items=[], synthesis=[], synthesis_note="")
        for a, b in db.execute("SELECT source,target FROM edges ORDER BY pos")
    }
    for a, b, card in db.execute("SELECT source,target,card FROM evidence_cards ORDER BY source,target,pos"):
        edges[a, b]["items"].append(json.loads(card))
    for a, b, digest, rows, note in db.execute("SELECT * FROM edge_syntheses"):
        edge = edges[a, b]
        if digest == sha256(encode(edge["items"]).encode()).hexdigest():
            edge.update(synthesis=json.loads(rows), synthesis_note=note)
    return list(papers.values()), list(edges.values())


def _write(db, papers, edges):
    previous = dict(db.execute("SELECT id,content_hash FROM papers"))
    keys = {(e.source, e.target) for e in edges}
    if len(keys) != len(edges):
        raise ValueError("检测到重复引用关系，保存已取消。")
    old_pairs = set(db.execute("SELECT source,target FROM edges"))
    db.executemany("DELETE FROM edges WHERE source=? AND target=?", old_pairs - keys)
    db.executemany("DELETE FROM papers WHERE id=?", [(k,) for k in previous.keys() - papers.keys()])
    for idx, (k, p) in enumerate(papers.items()):
        if k != p.id:
            raise ValueError("文献 ID 与索引不一致")
        fingerprint = sha256(encode(vars(p)).encode()).hexdigest()
        if previous.get(k) == fingerprint:
            db.execute("UPDATE papers SET pos=? WHERE id=? AND pos<>?", (idx, k, idx))
            continue
        db.execute(
            "INSERT INTO papers VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET pos=excluded.pos,title=excluded.title,author=excluded.author,"
            "year=excluded.year,path=excluded.path,digest=excluded.digest,external_id=excluded.external_id,"
            "search_log=excluded.search_log,content_hash=excluded.content_hash",
            (
                k,
                idx,
                p.title,
                p.author,
                p.year,
                p.path,
                p.digest,
                p.external_id,
                encode(p.search_log),
                fingerprint,
            ),
        )
        for table in ("paragraphs", "bibliography", "reference_pool"):
            db.execute(f"DELETE FROM {table} WHERE paper=?", (k,))
        db.executemany(
            "INSERT INTO paragraphs VALUES(?,?,?,?,?,?)",
            (
                (
                    k,
                    i,
                    q["id"],
                    q["section"],
                    q["text"],
                    encode({name: v for name, v in q.items() if name not in ("id", "section", "text")}),
                )
                for i, q in enumerate(p.paragraphs)
            ),
        )
        db.executemany(
            "INSERT INTO bibliography VALUES(?,?,?)", ((k, i, v) for i, v in enumerate(p.references))
        )
        db.executemany(
            "INSERT INTO reference_pool VALUES(?,?,?)",
            ((k, i, encode(v)) for i, v in enumerate(p.reference_pool)),
        )
    db.execute("DELETE FROM dismissed_edges")
    db.executemany(
        "INSERT INTO dismissed_edges VALUES(?,?,?)",
        ((a, k, i) for k, p in papers.items() for i, a in enumerate(p.ignored_sources)),
    )
    old = {(a, b): h for a, b, h in db.execute("SELECT source,target,card_hash FROM edges")}
    for pos, e in enumerate(edges):
        key = (e.source, e.target)
        digest = sha256(encode(e.items).encode()).hexdigest()
        _write_edge(db, e, pos, digest, old.get(key))


def _write_edge(db, e, pos, digest, previous):
    key = e.source, e.target
    if previous != digest:
        if previous:
            cards = [
                json.loads(raw)
                for (raw,) in db.execute(
                    "SELECT card FROM evidence_cards WHERE source=? AND target=? ORDER BY pos", key
                )
            ]
            if any(c.get("claims") or c.get("reason") for c in cards):
                prior = db.execute(
                    "SELECT findings,note FROM edge_syntheses WHERE source=? AND target=?", key
                ).fetchone()
                db.execute(
                    "INSERT INTO analysis_history(source,target,cards,findings,note) VALUES(?,?,?,?,?)",
                    (*key, encode(cards), *(prior or (None, None))),
                )
        db.execute(
            "INSERT INTO edges VALUES(?,?,?,?,?) ON CONFLICT(source,target) DO UPDATE SET "
            "pos=excluded.pos,review_reason=excluded.review_reason,card_hash=excluded.card_hash",
            (*key, pos, e.review_reason, digest),
        )
        db.execute("DELETE FROM evidence_cards WHERE source=? AND target=?", key)
        db.executemany(
            "INSERT INTO evidence_cards VALUES(?,?,?,?)",
            ((*key, i, encode(item)) for i, item in enumerate(e.items)),
        )
    else:
        # A synthesis-only rerun may change the conclusion without changing a single card.
        if (
            previous
            and db.execute(
                "SELECT 1 FROM edge_syntheses WHERE source=? AND target=? AND findings<>'[]' AND findings<>?",
                (*key, encode(e.synthesis)),
            ).fetchone()
        ):
            db.execute(
                "INSERT INTO analysis_history(source,target,cards,findings,note) "
                "SELECT source,target,?,findings,note FROM edge_syntheses WHERE source=? AND target=?",
                (encode(e.items), *key),
            )
        db.execute(
            "UPDATE edges SET pos=?,review_reason=? WHERE source=? AND target=? AND (pos<>? OR review_reason<>?)",
            (pos, e.review_reason, *key, pos, e.review_reason),
        )
    if e.synthesis or e.synthesis_note:
        db.execute(
            "INSERT INTO edge_syntheses VALUES(?,?,?,?,?) ON CONFLICT(source,target) DO UPDATE SET "
            "evidence_hash=excluded.evidence_hash,findings=excluded.findings,note=excluded.note",
            (*key, digest, encode(e.synthesis), e.synthesis_note),
        )
    else:
        db.execute("DELETE FROM edge_syntheses WHERE source=? AND target=?", key)


class Workspace:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.path = self.folder / "library.sqlite3"
        self.legacy = self.folder / "library.json"

    @contextmanager
    def connect(self, *, write=False, initialize=False):
        self.folder.mkdir(exist_ok=True, parents=True)
        if not initialize and not self.path.is_file():
            raise OSError("未找到 SQLite 文献库，请重新打开应用。")
        if initialize and self.legacy.exists() and not self.path.exists() and self.path.parent == self.folder:
            raise ValueError("旧库未迁移，请先加载文献库。")
        with closing(sqlite3.connect(self.path, timeout=8)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and initialize and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                for sql in SCHEMA.split(";"):
                    if sql.strip():
                        db.execute(sql)
                db.execute("PRAGMA user_version=1")
                db.execute("INSERT INTO workspace VALUES(1,0,'')")
                version = 1
            if version == 1:
                for sql in V2.split(";"):
                    if sql.strip():
                        db.execute(sql)
                # The local fusion v1 stored these separately from the original v1 schema.
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "edge_summaries" in tables:
                    db.execute("""INSERT INTO edge_syntheses
                        SELECT source,target,digest,rows_json,note FROM edge_summaries""")
                    db.execute("DROP TABLE edge_summaries")
                if "ignored_sources" in tables:
                    keys = {r[0] for r in db.execute("SELECT id FROM papers")}
                    for target, raw in db.execute("SELECT paper,ids FROM ignored_sources"):
                        db.executemany(
                            "INSERT OR IGNORE INTO dismissed_edges VALUES(?,?,?)",
                            [
                                (source, target, i)
                                for i, source in enumerate(json.loads(raw))
                                if source in keys
                            ],
                        )
                    db.execute("DROP TABLE ignored_sources")
                from ..tasks import legacy_jobs

                for data in legacy_jobs(self.folder):
                    matched = data.pop("matched", {})
                    if "parsed" in data:
                        data["matched"] = {}
                    db.execute(
                        "INSERT INTO analysis_jobs VALUES(?,?,?)", (data["kind"], data["seed"], encode(data))
                    )
                    db.executemany(
                        "INSERT INTO job_items VALUES(?,?,?,?,?)",
                        (
                            (data["kind"], data["seed"], "matched", str(k), encode(v))
                            for k, v in matched.items()
                        ),
                    )
                db.execute("PRAGMA user_version=2")
            elif version != 2:
                raise ValueError("数据库版本不受支持，请检查 library.sqlite3。")
            yield db

    def read(self):
        with self.connect() as db:
            revision, old_hash = db.execute("SELECT revision,legacy_hash FROM workspace").fetchone()
            if self.legacy.exists() and sha256(self.legacy.read_bytes()).hexdigest() != old_hash:
                raise ValueError("发现另一个版本写入的 library.json。为避免覆盖，请先核对两份文献库。")
            return revision, _read(db)

    def save(self, papers, edges, revision, *, legacy_hash="", checkpoint=None):
        with self.connect(write=True, initialize=revision == 0) as db:
            current, old_hash = db.execute("SELECT revision,legacy_hash FROM workspace").fetchone()
            if revision and self.legacy.exists() and sha256(self.legacy.read_bytes()).hexdigest() != old_hash:
                raise ValueError("发现另一个版本写入的 library.json。请先核对两份文献库。")
            if current != revision:
                raise ValueError("文献库已更新，请重新载入后再保存。")
            if not revision and self.legacy.exists() and not legacy_hash:
                raise ValueError("旧库未迁移，请先加载文献库。")
            _write(db, papers, edges)
            if checkpoint:
                checkpoint.save(db)
            if not revision:
                if legacy_hash and sha256(self.legacy.read_bytes()).hexdigest() != legacy_hash:
                    raise ValueError("迁移过程中旧库发生变化，已取消。")
                db.execute("UPDATE workspace SET legacy_hash=?", (legacy_hash,))
                if legacy_hash:
                    prefs = self.folder / "desktop.json"
                    if prefs.exists():
                        _save_preferences(db, json.loads(prefs.read_text("utf-8-sig")))
                    for file in (self.folder / "Memory").glob("*.json"):
                        if len(file.stem) == 64:
                            db.execute(
                                "INSERT INTO notes VALUES(?,?)",
                                (file.stem, encode(json.loads(file.read_text("utf-8-sig")))),
                            )
                    restored = _read(db)
                    if restored != (
                        [vars(p) for p in papers.values()],
                        [
                            dict(
                                source=e.source,
                                target=e.target,
                                items=e.items,
                                synthesis=e.synthesis,
                                synthesis_note=e.synthesis_note,
                            )
                            for e in edges
                        ],
                    ):
                        raise ValueError("旧库与 SQLite 回读结果不一致，已回滚。")
            db.execute("UPDATE workspace SET revision=revision+1")
        return revision + 1

    def save_analysis(self, edge, revision, job, *, pending_summary=""):
        """Publish one completed edge and its restart checkpoint atomically."""
        with self.connect(write=True) as db:
            current, legacy = db.execute("SELECT revision,legacy_hash FROM workspace").fetchone()
            if revision != current or (
                self.legacy.exists() and sha256(self.legacy.read_bytes()).hexdigest() != legacy
            ):
                raise ValueError("文献库已更新，请重新载入后再保存。")
            pos, previous = db.execute(
                "SELECT pos,card_hash FROM edges WHERE source=? AND target=?", (edge.source, edge.target)
            ).fetchone()
            _write_edge(db, edge, pos, sha256(encode(edge.items).encode()).hexdigest(), previous)
            if pending_summary:
                job.data.setdefault("summary_pending", {})[edge.source] = edge.synthesis_note
            else:
                job.data.get("summary_pending", {}).pop(edge.source, None)
            job.record(edge.source, pending_summary, db=db)
            db.execute("UPDATE workspace SET revision=revision+1")
        return revision + 1

    def neighbors(self, key):
        with self.connect() as db:
            return [
                k
                for (k,) in db.execute(
                    """SELECT source FROM edges WHERE target=?
                UNION SELECT target FROM edges WHERE source=?""",
                    (key, key),
                )
            ]

    def search_text(self, query):
        """Search literal phrases in paragraphs and verified relationship statements."""
        term = query.strip().casefold()
        if not term or not self.path.exists():
            return {}
        found = {}
        with self.connect() as db:
            for key, body in db.execute(
                "SELECT paper,body FROM paragraphs WHERE instr(lower(body),?)>0", (term,)
            ):
                if key not in found:
                    idx = body.casefold().find(term)
                    found[key] = body[max(0, idx - 28) : idx + len(term) + 65]
            for a, b, statement in db.execute(
                """SELECT c.source,c.target,c.statement FROM claims c
                    JOIN edges USING(source,target) WHERE review_reason='' AND instr(lower(c.statement),?)>0""",
                (term,),
            ):
                found.setdefault(a, statement[:120])
                found.setdefault(b, statement[:120])
            for a, b, summary in db.execute(
                """SELECT s.source,s.target,json_extract(j.value,'$.text')
                       FROM edge_syntheses s JOIN edges e USING(source,target),json_each(s.findings) j
                       WHERE e.review_reason='' AND e.card_hash=s.evidence_hash
                         AND instr(lower(json_extract(j.value,'$.text')),?)>0""",
                (term,),
            ):
                found.setdefault(a, summary[:120])
                found.setdefault(b, summary[:120])
        return found

    def previous_analyses(self, source, target):
        if not self.path.is_file():
            return []
        with self.connect() as db:
            return [
                (date, json.loads(cards), json.loads(rows or "[]"), note or "")
                for date, cards, rows, note in db.execute(
                    "SELECT saved_at,cards,findings,note FROM analysis_history "
                    "WHERE source=? AND target=? ORDER BY rowid DESC",
                    (source, target),
                )
            ]

    def preferences(self):
        if not self.path.exists():
            return {}
        with self.connect() as db:
            return {k: json.loads(v) for k, v in db.execute("SELECT name,value FROM preferences")}

    def save_preferences(self, prefs):
        with self.connect(write=True, initialize=True) as db:
            _save_preferences(db, prefs)

    def note(self, key):
        with self.connect() as db:
            row = db.execute("SELECT value FROM notes WHERE fingerprint=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def save_note(self, key, value):
        with self.connect(write=True) as db:
            db.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (key, encode(value)))


def _save_preferences(db, prefs):
    db.execute("DELETE FROM preferences")
    db.executemany("INSERT INTO preferences VALUES(?,?)", ((k, encode(v)) for k, v in prefs.items()))
