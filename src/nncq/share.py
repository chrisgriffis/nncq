"""Export / import a codebase's index for a teammate who already has the same code (nncq export / import,
the export_index / import_index tools, the dashboard's Export / Import dialogs).

No source text leaves: chunk text, the full-text index and signatures are stripped; the importer re-reads them from
its own files (line ranges / locators, checked against each file's content hash). Files that differ locally are
re-parsed after the import by the normal incremental update.

The key is gated on having the code: a random content key K encrypts the payload (AES-256-GCM, 1 MiB segments);
K is split with Shamir threshold sharing (GF(2^8), per byte) over N anchor files (N = min(64, eligible), threshold
t = ceil(0.75 N)), each share encrypted under a key derived from that file's path and content hash plus a random
per-export salt. Anchor paths are stored only as salted hashes.

File (.nncqindex): MAGIC | u32 header length | header JSON (clear: format, name, created, parts, n, t, salt,
anchors) | segments (u32 length | AES-GCM ciphertext; nonce = 8-byte prefix + u32 counter, associated data =
sha256(header) + last-segment flag). Plaintext stream (zlib): u32 manifest length | manifest JSON | index.db with
the source stripped (+ xp_files / xp_sig / xp_data: content hashes and signature locators).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import time
import zlib
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from nncq import answers, chunker, config, indexer, repos, walk
from nncq.store import SCHEMA_VERSION, Store, fts_row
from nncq.uml.extract import _one

EXT = ".nncqindex"
MAGIC = b"NNCQIDX\x01"
PARTS = ("cards", "full", "xref", "uml", "views")    # optional; profile + index (keyword + graph) always go
SEG = 1 << 20
EXPERIMENTAL = ("experimental: the format and key scheme may change and have not been independently reviewed. No "
                "source inside, but anyone with ~75% of the anchor files can read symbol names, paths, file hashes, "
                "the graph and the chosen parts (vectors reveal what code does): share it only with people who already "
                "have this code; it is not access control")
MAX_ANCHORS, MIN_ANCHORS, MIN_ANCHOR_BYTES = 64, 4, 256
_GENERATED = re.compile(r"(?i)(^|/)(generated|gen|dist|build|out|bin|obj|node_modules)/|\.(g|generated|designer|min|pb)"
                        r"\.|_pb2|_generated\.|(^|/)(license|copying|notice)[^/]*$")
_UML_TABLES = ("components", "comp_files", "comp_deps", "file_deps", "build_configs")
_VIEW_TABLES = ("views", "view_refs", "view_scope", "view_dirty", "view_render")
_DATA_TABLES = ("data_files", "data_types", "data_inst", "data_assets", "data_refs")
_TABLES = ("files", "symbols", "edges") + _DATA_TABLES + _UML_TABLES + _VIEW_TABLES   # + chunks, vecs (ids shifted)

# ---------------------------------------------------------------- Shamir over GF(2^8) (AES polynomial 0x11b)
_EXP, _LOG = [0] * 510, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _EXP[_i + 255] = _x
    _LOG[_x] = _i
    _x ^= (_x << 1) ^ (0x11B if _x & 0x80 else 0)      # times 3, a generator


def _mul(a: int, b: int) -> int:
    return _EXP[_LOG[a] + _LOG[b]] if a and b else 0


def split(secret: bytes, n: int, t: int) -> list[bytes]:
    """n shares (x = 1..n) of which any t give the secret back."""
    polys = [[b] + list(secrets.token_bytes(t - 1)) for b in secret]
    out = []
    for x in range(1, n + 1):
        sh = bytearray()
        for co in polys:
            y = 0
            for c in reversed(co):
                y = _mul(y, x) ^ c
            sh.append(y)
        out.append(bytes(sh))
    return out


def combine(points: list[tuple[int, bytes]]) -> bytes:
    """Lagrange interpolation at 0 from exactly t (x, share) points."""
    out = bytearray(len(points[0][1]))
    for i, (xi, yi) in enumerate(points):
        li = 1
        for j, (xj, _) in enumerate(points):
            if j != i:
                li = _mul(li, _EXP[(_LOG[xj] - _LOG[xj ^ xi]) % 255])
        for k, b in enumerate(yi):
            out[k] ^= _mul(b, li)
    return bytes(out)


# ---------------------------------------------------------------- hashing and keys
def _norm(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _h(key: bytes, *parts: bytes) -> bytes:
    return hmac.new(key, b"\0".join(parts), hashlib.sha256).digest()


def _pid(salt: bytes, path: str) -> str:
    return _h(salt, b"nncq-path", path.encode()).hex()[:32]


def _akey(salt: bytes, path: str, nhash: bytes) -> bytes:
    return _h(salt, b"nncq-anchor", path.encode(), nhash)


def _sad(salt: bytes, x: int) -> bytes:
    return b"nncq-share" + salt + bytes([x])


# ---------------------------------------------------------------- signature locators
def _text(data: bytes) -> tuple[str, list[str], list[int]]:
    """Line-ending-normalised text, its lines and line start offsets (what locators index into)."""
    t = chunker.decode(_norm(data))
    lines = t.splitlines(keepends=True) or [""]
    offs = [0]
    for ln in lines:
        offs.append(offs[-1] + len(ln))
    return t, lines, offs


def _locate(t: str, lines: list[str], offs: list[int], line: int, sig: str) -> str | None:
    """A locator that rebuilds sig from the file: L,row,k (k stripped lines joined, as chunker._signature / the DSL
    chunker) or W,start,end (whitespace-collapsed span, as uml.extract._one)."""
    r, n = max(0, line - 1), len(lines)
    lo, hi = max(0, r - 2), min(n, r + 30)
    for r0 in range(lo, hi):
        acc = []
        for k in range(1, min(4, n - r0) + 1):
            acc.append(lines[r0 + k - 1].strip())
            if " ".join(x for x in acc if x)[:200] == sig:
                return f"L,{r0},{k}"
    rx = re.compile(r"\s+".join(map(re.escape, sig.split(" "))))
    for m in rx.finditer(t, offs[lo], min(len(t), offs[hi] + 4000)):
        if m.start() >= offs[hi]:
            break
        e = m.end()
        if len(sig) >= 200:                          # truncated: include what follows so the cut lands the same
            while e < len(t) and t[e].isspace():
                e += 1
            e = min(len(t), e + 1)
        if _one(t[m.start():e]) == sig:
            return f"W,{m.start()},{e}"
    return None


def _rebuild(t: str, lines: list[str], loc: str) -> str | None:
    try:
        k, a, b = loc.split(",")
        a, b = int(a), int(b)
    except ValueError:
        return None
    if k == "L":
        return " ".join(x for x in (ln.strip() for ln in lines[a:a + b]) if x)[:200] if a + b <= len(lines) else None
    return _one(t[a:b]) if k == "W" and b <= len(t) else None


# ---------------------------------------------------------------- encrypted stream
class _Sealer:
    def __init__(self, f, key: bytes, prefix: bytes, hh: bytes):
        self.f, self.aead, self.prefix, self.hh = f, AESGCM(key), prefix, hh
        self.buf, self.i, self.z = bytearray(), 0, zlib.compressobj(6)

    def write(self, b: bytes) -> None:
        self.buf += self.z.compress(b)
        while len(self.buf) > SEG:
            self._seg(bytes(self.buf[:SEG]), False)
            del self.buf[:SEG]

    def close(self) -> None:
        self.buf += self.z.flush()
        while len(self.buf) > SEG:
            self._seg(bytes(self.buf[:SEG]), False)
            del self.buf[:SEG]
        self._seg(bytes(self.buf), True)

    def _seg(self, pt: bytes, last: bool) -> None:
        ct = self.aead.encrypt(self.prefix + self.i.to_bytes(4, "big"), pt, self.hh + (b"\1" if last else b"\0"))
        self.f.write(len(ct).to_bytes(4, "big") + ct)
        self.i += 1


def _opened(f, key: bytes, prefix: bytes, hh: bytes):
    aead, z, i, nxt = AESGCM(key), zlib.decompressobj(), 0, f.read(4)
    while True:
        n = int.from_bytes(nxt, "big") if len(nxt) == 4 else -1
        ct = f.read(n) if n >= 0 else b""
        if n < 0 or len(ct) < n:
            raise ValueError("the export file is truncated")
        nxt = f.read(4)
        try:
            pt = aead.decrypt(prefix + i.to_bytes(4, "big"), ct, hh + (b"\0" if nxt else b"\1"))
        except InvalidTag:
            raise ValueError("the export file is damaged or was altered") from None
        i += 1
        yield z.decompress(pt)
        if not nxt:
            yield z.flush()
            return


def read_header(file: Path) -> tuple[dict, bytes, int]:
    """(header, header bytes, payload offset)."""
    with open(file, "rb") as f:
        if f.read(len(MAGIC)) != MAGIC:
            raise ValueError(f"not an nncq index export: {file}")
        n = int.from_bytes(f.read(4), "big")
        raw = f.read(n)
    if len(raw) != n:
        raise ValueError("the export file is truncated")
    return json.loads(raw), raw, len(MAGIC) + 4 + n


# ---------------------------------------------------------------- export
def exports_dir() -> Path:
    """Where the server / dashboard save exports: ~/Downloads when there is one, else <home>/exports."""
    d = Path.home() / "Downloads"
    return d if d.is_dir() else config.HOME / "exports"


def _tmp() -> Path:
    d = config.CACHE / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"share-{os.getpid()}-{secrets.token_hex(4)}"


def parse_parts(spec) -> list[str]:
    xs = [p.strip().lower() for p in (spec.split(",") if isinstance(spec, str) else spec or []) if p.strip()]
    if "all" in xs:
        return list(PARTS)
    bad = [p for p in xs if p not in PARTS]
    if bad:
        raise ValueError(f"unknown part(s) {', '.join(bad)}: choose from {', '.join(PARTS)} (or all)")
    return [p for p in PARTS if p in xs]


def _profile_toml(r: repos.Repo) -> str | None:
    if r.profile is None:
        return None
    text = r.profile.path.read_text(encoding="utf-8")
    return re.sub(r"(?m)^roots\s*=\s*\[[^\]]*\]", "roots = []", text, count=1)   # this machine's paths stay here


def export(r: repos.Repo, parts=(), dest: Path | str | None = None, log=print) -> dict:
    """Write <dest> (a file, or a folder, existing or ending in a slash, for <name>-<date>.nncqindex; default
    exports_dir())."""
    parts = parse_parts(parts)
    if not r.db.exists():
        raise ValueError(f"'{r.name}' has no index yet: index it first")
    folder = str(dest or "").endswith(("/", "\\"))
    dest = Path(dest) if dest else exports_dir()
    if folder or dest.is_dir():
        dest = dest / f"{r.name}-{time.strftime('%Y%m%d')}{EXT}"
    elif not dest.suffix:
        dest = dest.with_name(dest.name + EXT)
    tmp = _tmp()
    db = tmp.with_suffix(".db")
    try:
        src = sqlite3.connect(f"file:{r.db.as_posix()}?mode=ro", uri=True, timeout=30)
        try:
            pid = indexer._other_parser(_StoreView(src))
            if pid:
                raise ValueError(f"an index update (pid {pid}) is running on '{r.name}': export when it is done")
            x = sqlite3.connect(db, isolation_level=None)
            src.backup(x)
        finally:
            src.close()
        try:
            hdr, man = _strip(x, r, parts, log)
        finally:
            x.close()
        salt, prefix, key = hdr.pop("_salt"), hdr.pop("_prefix"), hdr.pop("_key")
        raw = json.dumps(hdr, separators=(",", ":")).encode()
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        with open(part, "wb") as f:
            f.write(MAGIC + len(raw).to_bytes(4, "big") + raw)
            s = _Sealer(f, key, prefix, hashlib.sha256(raw).digest())
            m = json.dumps(man).encode()
            s.write(len(m).to_bytes(4, "big") + m)
            with open(db, "rb") as g:
                while b := g.read(SEG):
                    s.write(b)
            s.close()
        os.replace(part, dest)
        log(f"[{r.name}] exported to {dest} ({dest.stat().st_size // 1024} KB; {hdr['t']} of {hdr['n']} anchor "
            "files needed to open it)")
        return {"file": str(dest), "kb": dest.stat().st_size // 1024, "parts": ["profile", "index"] + parts,
                "files": hdr["files"], "anchors": hdr["n"], "need": hdr["t"], "counts": man["counts"]}
    finally:
        for f in (db, db.with_name(db.name + "-journal")):
            f.unlink(missing_ok=True)


class _StoreView:
    """Just enough of Store for indexer._other_parser on a plain connection."""
    def __init__(self, db):
        self.db = db

    def meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default


def _strip(x: sqlite3.Connection, r: repos.Repo, parts: list[str], log) -> tuple[dict, dict]:
    """Strip the copy in place (source text out, content hashes + locators in); the header (with its secrets under
    _-keys) and the manifest."""
    x.execute("PRAGMA journal_mode=DELETE")
    x.execute("PRAGMA secure_delete=ON")
    x.executescript("CREATE TABLE xp_files(id INTEGER PRIMARY KEY, nhash BLOB);"
                    "CREATE TABLE xp_sig(id INTEGER PRIMARY KEY, loc TEXT);"
                    "CREATE TABLE xp_data(id INTEGER PRIMARY KEY, nhash BLOB);")
    salt = secrets.token_bytes(16)
    files = x.execute("SELECT id, path, sha1, error FROM files").fetchall()
    cand, last = [], time.time()
    x.execute("BEGIN")
    for i, (fid, path, sha1, err) in enumerate(files, 1):
        try:
            data = (r.root / path).read_bytes()
        except OSError:
            continue
        if hashlib.sha1(data).hexdigest() != sha1:
            continue                                  # disk differs from the index: the importer re-parses it
        nh = hashlib.sha256(_norm(data)).digest()
        x.execute("INSERT INTO xp_files VALUES(?,?)", (fid, nh))
        if not err and len(_norm(data)) >= MIN_ANCHOR_BYTES and not _GENERATED.search(path):
            cand.append((path, nh))
        sigs = x.execute("SELECT id, start_line, signature FROM symbols WHERE file_id=? AND signature IS NOT NULL "
                         "AND signature!=''", (fid,)).fetchall()
        if sigs:
            t, lines, offs = _text(data)
            x.executemany("INSERT INTO xp_sig VALUES(?,?)",
                          ((sid, _locate(t, lines, offs, ln or 1, sig)) for sid, ln, sig in sigs))
        if time.time() - last > 10:
            last = time.time()
            log(f"  export: hashed {i}/{len(files)} files")
    x.execute("UPDATE chunks SET text=NULL")
    x.execute("UPDATE symbols SET signature=NULL WHERE id IN (SELECT id FROM xp_sig)")
    x.execute("UPDATE symbols SET signature=NULL WHERE signature!='' AND file_id NOT IN (SELECT id FROM xp_files)")
    tiers = {"cards": 1, "full": 2}
    keep = [tiers[p] for p in ("cards", "full") if p in parts]
    q = ",".join(map(str, keep)) or "-1"
    x.execute(f"DELETE FROM vecs WHERE tier NOT IN ({q})")
    x.execute(f"UPDATE chunks SET tier=0 WHERE tier NOT IN ({q})")
    if "xref" in parts:
        for fid, path in x.execute("SELECT id, path FROM data_files").fetchall():
            try:
                x.execute("INSERT INTO xp_data VALUES(?,?)",
                          (fid, hashlib.sha256(_norm((r.root / path).read_bytes())).digest()))
            except OSError:
                pass
    else:
        for t in _DATA_TABLES:
            x.execute(f"DELETE FROM {t}")
        x.execute("DELETE FROM meta WHERE key LIKE 'data\\_%' ESCAPE '\\'")
    if "uml" not in parts:
        for t in _UML_TABLES:
            x.execute(f"DELETE FROM {t}")
        x.execute("DELETE FROM meta WHERE key IN ('uml', 'uml_built_at', 'uml_model')")
    for t in _VIEW_TABLES if "views" not in parts else ("view_render",):
        x.execute(f"DELETE FROM {t}")
    x.execute("DELETE FROM meta WHERE key IN ('root', 'sync')")
    x.execute("COMMIT")
    x.execute("DROP TABLE fts")
    # anchors: stable, non-trivial, unique files, ranked by a salted hash (unpredictable without the salt)
    seen: dict[bytes, int] = {}
    for _, nh in cand:
        seen[nh] = seen.get(nh, 0) + 1
    cand = sorted(((p, nh) for p, nh in cand if seen[nh] == 1), key=lambda c: _h(salt, b"nncq-rank", c[0].encode()))
    n = min(MAX_ANCHORS, len(cand))
    if n < MIN_ANCHORS:
        raise ValueError(f"too few stable files to lock the export with ({n}; need {MIN_ANCHORS} of at least "
                         f"{MIN_ANCHOR_BYTES} bytes whose content matches the index): run `nncq update` first")
    t = math.ceil(0.75 * n)
    key = secrets.token_bytes(32)
    anchors = []
    for i, ((path, nh), sh) in enumerate(zip(cand[:n], split(key, n, t)), 1):
        nonce = secrets.token_bytes(12)
        anchors.append([_pid(salt, path), nonce.hex(), AESGCM(_akey(salt, path, nh)).encrypt(nonce, sh,
                                                                                            _sad(salt, i)).hex()])
    one = lambda sql: x.execute(sql).fetchone()[0]
    counts = {"files": len(files), "chunks": one("SELECT COUNT(*) FROM chunks"),
              "symbols": one("SELECT COUNT(*) FROM symbols"), "edges": one("SELECT COUNT(*) FROM edges"),
              "vectors": one("SELECT COUNT(*) FROM vecs"), "data_files": one("SELECT COUNT(*) FROM data_files"),
              "views": one("SELECT COUNT(*) FROM views"), "in_sync": one("SELECT COUNT(*) FROM xp_files")}
    x.execute("VACUUM")                               # no freed pages with old text left in the file
    dim = x.execute("SELECT length(v) / 2 FROM vecs LIMIT 1").fetchone()
    from nncq import models
    man = {"name": r.name, "parts": parts, "profile": _profile_toml(r), "dirs": r.dirs, "schema": SCHEMA_VERSION,
           "embed": {"dim": dim[0], "model": models.EMBED_MODEL} if dim else None, "counts": counts}
    hdr = {"format": 1, "name": r.name, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "parts": parts,
           "files": len(files), "schema": SCHEMA_VERSION, "n": n, "t": t, "salt": salt.hex(),
           "nonce": (prefix := secrets.token_bytes(8)).hex(), "anchors": anchors,
           "_salt": salt, "_prefix": prefix, "_key": key}
    return hdr, man


# ---------------------------------------------------------------- precheck
def _refuse_here() -> None:
    if config.settings().public:
        raise ValueError("not available on the public demo")
    if config.HOME.resolve() == config.DEMO.resolve():
        raise ValueError("the demo home is read-only: import into your own nncq home")


def _target(hdr: dict, path: str = "", name: str = "") -> tuple[str, Path, repos.Repo | None]:
    """(name, root, the registered repo or None). Only a codebase already on this machine can take an import."""
    from nncq import profiles
    regs = repos.load()
    name = name.strip()
    if name == repos.SAMPLE and name not in regs:
        raise ValueError(repos.READ_ONLY)
    if path.strip():
        root = Path(path.strip().strip('"').strip("'")).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"not a folder: {root}")
        if (config.DEMO / repos.SAMPLE).resolve() == root and config.HOME.resolve() != config.DEMO.resolve():
            raise ValueError(repos.READ_ONLY)
        if profiles.nested(root):
            raise ValueError(f"{root} overlaps the nncq folder {config.ROOT}; workspaces live outside it")
        name = name or next((r.name for r in regs.values() if r.root.resolve() == root), "") or hdr["name"]
        r = regs.get(name)
        if r is not None and r.root.resolve() != root:
            raise ValueError(f"'{name}' is already a codebase here, at {r.root}: pass a name to import under")
        if name == repos.SAMPLE and r is None:
            raise ValueError(repos.READ_ONLY)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError(f"bad name {name!r}: letters, digits, _ . - only")
        return name, root, r
    name = name or hdr["name"]
    r = regs.get(name)
    if r is None:
        raise ValueError(f"no codebase '{name}' here: give the folder where its code is (path)")
    return name, r.root.resolve(), r


def _anchors(hdr: dict, root: Path) -> tuple[int, bytes | None]:
    """(how many anchors match the files under root, the content key when at least t do)."""
    salt = bytes.fromhex(hdr["salt"])
    want = {a[0]: i for i, a in enumerate(hdr["anchors"])}
    local = {}
    for p in walk.list_files(root, []):
        i = want.get(_pid(salt, p))
        if i is not None:
            local[i] = p
    good = []
    for i, p in local.items():
        try:
            nh = hashlib.sha256(_norm((root / p).read_bytes())).digest()
        except OSError:
            continue
        _, nonce, ct = hdr["anchors"][i]
        try:
            good.append((i + 1, AESGCM(_akey(salt, p, nh)).decrypt(bytes.fromhex(nonce), bytes.fromhex(ct),
                                                                   _sad(salt, i + 1))))
        except InvalidTag:
            pass
    return len(good), combine(good[:hdr["t"]]) if len(good) >= hdr["t"] else None


def check(file, path: str = "", name: str = "") -> dict:
    """Precheck, writes nothing: which codebase it goes into, how many anchor files match, whether it can open."""
    return _check(file, path, name)[0]


def _check(file, path: str, name: str) -> tuple[dict, bytes | None]:
    file = Path(str(file).strip().strip('"').strip("'")).expanduser()
    if not file.is_file():
        raise ValueError(f"no such file: {file}")
    hdr, _, _ = read_header(file)
    _refuse_here()
    tname, root, r = _target(hdr, path, name)
    m, key = _anchors(hdr, root)
    out = {"file": str(file.resolve()), "exported_as": hdr["name"], "created": hdr["created"],
           "parts": ["profile", "index"] + hdr["parts"], "files": hdr["files"], "name": tname, "root": str(root),
           "registered": r is not None, "anchors": f"{m}/{hdr['n']} anchors match (need {hdr['t']})",
           "match": m, "need": hdr["t"], "ok": key is not None, "has_index": _has_index(tname)}
    if hdr.get("schema") != SCHEMA_VERSION:
        out.update(ok=False, error=f"made by another nncq version (index schema {hdr.get('schema')}, this one "
                                   f"{SCHEMA_VERSION}): update both sides")
    elif key is None:
        out["error"] = (f"only {m} of {hdr['n']} anchor files match the code under {root} (need {hdr['t']}): this "
                        "export is for other code, or a very different version of it")
    return out, key


def _has_index(name: str) -> bool:
    db = config.DATA_DIR / name / "index.db"
    if not db.exists():
        return False
    c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        return bool(c.execute("SELECT 1 FROM files LIMIT 1").fetchone())
    except sqlite3.Error:
        return False
    finally:
        c.close()


# ---------------------------------------------------------------- import
def import_(file, path: str = "", name: str = "", overwrite: bool = False, log=print) -> dict:
    """Precheck, register the codebase if needed, unpack, re-read the source from local files, re-parse what
    differs. The index is replaced in one transaction."""
    from nncq import search
    chk, key = _check(file, path, name)
    if chk.get("error"):
        raise ValueError(chk["error"])
    if chk["has_index"] and not overwrite:
        raise ValueError(f"'{chk['name']}' already has an index: pass overwrite to replace it")
    file, tname, root = Path(chk["file"]), chk["name"], Path(chk["root"])
    hdr, raw, off = read_header(file)
    tmp = _tmp()
    db = tmp.with_suffix(".db")
    try:
        with open(file, "rb") as f:
            f.seek(off)
            man = _unpack(f, key, bytes.fromhex(hdr["nonce"]), hashlib.sha256(raw).digest(), db)
        r = _register(tname, root, man, chk["registered"], log)
        x = sqlite3.connect(db, isolation_level=None)
        try:
            stats = _rematerialize(x, root, man, log)
        finally:
            x.close()
        st = indexer.open_store(r)
        try:
            if (pid := indexer._other_parser(st)):
                raise ValueError(f"an index update (pid {pid}) is running on '{tname}': import when it is done")
            _copy(st, db, man)
        finally:
            st.close()
    finally:
        for f in (db, db.with_name(db.name + "-journal")):
            f.unlink(missing_ok=True)
    search._vectors.pop(str(r.db), None)
    answers.bump()
    log(f"[{tname}] imported {stats['files']} files ({stats['reparse']} to re-parse); updating ...")
    res = indexer.update(r, log=log)
    answers.bump()
    return {"repo": tname, "root": str(root), "anchors": chk["anchors"], "parts": chk["parts"], **stats,
            "update": {k: v for k, v in res.items() if k in ("changed", "removed", "errors", "seconds_total")}}


def _unpack(f, key: bytes, prefix: bytes, hh: bytes, db: Path) -> dict:
    buf, man = bytearray(), None
    with open(db, "wb") as out:
        for piece in _opened(f, key, prefix, hh):
            if man is not None:
                out.write(piece)
                continue
            buf += piece
            if len(buf) >= 4 and len(buf) >= 4 + (n := int.from_bytes(buf[:4], "big")):
                man = json.loads(bytes(buf[4:4 + n]))
                out.write(buf[4 + n:])
    if man is None:
        raise ValueError("the export file is damaged")
    return man


def _register(name: str, root: Path, man: dict, registered: bool, log) -> repos.Repo:
    """The registered codebase keeps its own setup; a new one gets the exported profile (linked to root), else an
    ad-hoc entry with the exported code folders."""
    from nncq import profiles
    if registered:
        return repos.get(name)
    pdir = config.PROFILES_DIR / name
    if man.get("profile") and not (pdir / "profile.toml").exists() and profiles.get(name) is None:
        pdir.mkdir(parents=True, exist_ok=True)
        toml = pdir / "profile.toml"
        toml.write_text(re.sub(r"(?m)^name\s*=.*$", f"name = {profiles._q(name)}", man["profile"], count=1),
                        encoding="utf-8")
        try:
            p = profiles.parse(toml)
            why = p.accepts(root)
            if why:
                raise ValueError(why)
            profiles.add_root(p, root)
            log(f"[{name}] profile added: {toml}")
            return repos.get(name)
        except Exception as e:
            shutil.rmtree(pdir, ignore_errors=True)
            log(f"[{name}] the exported profile does not fit {root} ({e}): registered without it")
    try:
        return repos.add(root, name, man.get("dirs") or [])
    except SystemExit as e:
        raise ValueError(str(e)) from None


def _rematerialize(x: sqlite3.Connection, root: Path, man: dict, log) -> dict:
    """Fill chunk text and signatures from the local files whose content matches; drop what is known of the
    others and leave them for the update to re-parse."""
    x.execute("BEGIN")
    out = {"files": 0, "reparse": 0, "chunks": 0, "vectors": 0}
    last = time.time()
    rows = x.execute("SELECT f.id, f.path, p.nhash FROM files f LEFT JOIN xp_files p ON p.id=f.id").fetchall()
    for i, (fid, path, nh) in enumerate(rows, 1):
        out["files"] += 1
        try:
            data = (root / path).read_bytes()
            stt = os.stat(root / path)
        except OSError:
            data = None
        ok = data is not None and nh is not None and hashlib.sha256(_norm(data)).digest() == nh
        if ok:
            lines = chunker.decode(data).splitlines(keepends=True) or [""]
            ch = x.execute("SELECT id, start_line, end_line FROM chunks WHERE file_id=?", (fid,)).fetchall()
            if any(e > len(lines) for _, _, e in ch):
                ok = False
            else:
                x.executemany("UPDATE chunks SET text=? WHERE id=?", (("".join(lines[s - 1:e]), c) for c, s, e in ch))
                sigs = x.execute("SELECT s.id, p.loc FROM symbols s JOIN xp_sig p ON p.id=s.id WHERE s.file_id=?",
                                 (fid,)).fetchall()
                flag = False
                if sigs:
                    t, nl, _ = _text(data)
                    for sid, loc in sigs:
                        sig = _rebuild(t, nl, loc) if loc else None
                        flag |= sig is None
                        x.execute("UPDATE symbols SET signature=? WHERE id=?", (sig or "", sid))
                x.execute("UPDATE files SET size=?, mtime_ns=?, sha1=? WHERE id=?",
                          (stt.st_size, 0 if flag else stt.st_mtime_ns, "" if flag else hashlib.sha1(data).hexdigest(),
                           fid))
                out["reparse"] += flag
        if not ok:
            ids = [c for (c,) in x.execute("SELECT id FROM chunks WHERE file_id=?", (fid,))]
            x.executemany("DELETE FROM vecs WHERE chunk_id=?", ((c,) for c in ids))
            for t in ("chunks", "symbols", "edges"):
                x.execute(f"DELETE FROM {t} WHERE file_id=?", (fid,))
            x.execute("UPDATE files SET size=-1, mtime_ns=0, sha1='' WHERE id=?", (fid,))
            out["reparse"] += 1
        if time.time() - last > 10:
            last = time.time()
            log(f"  import: {i}/{len(rows)} files")
    for fid, path, nh in x.execute("SELECT d.id, d.path, p.nhash FROM data_files d LEFT JOIN xp_data p ON p.id=d.id"
                                   ).fetchall():
        try:
            data = (root / path).read_bytes()
            stt = os.stat(root / path)
            same = nh is not None and hashlib.sha256(_norm(data)).digest() == nh
        except OSError:
            same = False
        x.execute("UPDATE data_files SET size=?, mtime_ns=? WHERE id=?",
                  (stt.st_size, stt.st_mtime_ns, fid) if same else (-1, 0, fid))
    dim = (man.get("embed") or {}).get("dim")
    if dim and dim != config.settings().embed_dim:
        log(f"  vectors were made at {dim} dimensions, this machine uses {config.settings().embed_dim}: dropped")
        x.execute("DELETE FROM vecs")
        x.execute("UPDATE chunks SET tier=0")
    x.execute("UPDATE symbols SET signature='' WHERE signature IS NULL")
    x.execute("COMMIT")
    out["chunks"] = x.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    out["vectors"] = x.execute("SELECT COUNT(*) FROM vecs").fetchone()[0]
    return out


def _cols(db, schema: str, table: str) -> list[str]:
    return [r[1] for r in db.execute(f"PRAGMA {schema}.table_info({table})")]


def _copy(st: Store, db: Path, man: dict) -> None:
    """Replace the target index with the unpacked one in one transaction. Chunk ids are shifted above any the
    target ever used (ids are never reused: an embedding batch in flight then writes nothing)."""
    st.db.execute("ATTACH DATABASE ? AS x", (str(db),))
    try:
        keep_views = "views" not in man["parts"]
        with st.tx() as d:
            base = max(d.execute("SELECT COALESCE(MAX(id), 0) FROM chunks").fetchone()[0],
                       (d.execute("SELECT seq FROM sqlite_sequence WHERE name='chunks'").fetchone() or (0,))[0])
            d.execute("INSERT INTO fts(fts) VALUES('delete-all')")
            d.execute("DELETE FROM vecs")
            d.execute("DELETE FROM chunks")
            for t in _TABLES:
                if keep_views and t in _VIEW_TABLES:
                    continue
                d.execute(f"DELETE FROM main.{t}")
                cols = [c for c in _cols(d, "main", t) if c in set(_cols(d, "x", t))]
                if cols:
                    c = ", ".join(cols)
                    d.execute(f"INSERT INTO main.{t}({c}) SELECT {c} FROM x.{t}")
            cc = [c for c in _cols(d, "main", "chunks") if c in set(_cols(d, "x", "chunks")) and c != "id"]
            d.execute(f"INSERT INTO chunks(id, {', '.join(cc)}) SELECT id + ?, {', '.join(cc)} FROM x.chunks", (base,))
            d.execute("INSERT INTO vecs(chunk_id, tier, v) SELECT chunk_id + ?, tier, v FROM x.vecs ORDER BY seq",
                      (base,))
            d.executemany("INSERT INTO fts(rowid, path, symbol, body) VALUES(?,?,?,?)",
                          (fts_row(cid + base, p, s or "", t or "") for cid, p, s, t in d.execute(
                              "SELECT c.id, f.path, c.symbol, c.text FROM x.chunks c JOIN x.files f ON f.id=c.file_id"
                          ).fetchall()))
            uml = st.meta("uml")
            d.execute("DELETE FROM meta WHERE key NOT IN ('schema', 'root')")
            d.execute("INSERT OR REPLACE INTO meta SELECT key, value FROM x.meta WHERE key NOT IN ('schema', 'root', "
                      "'sync')")
            if uml and st.meta("uml") is None:
                st.set_meta("uml", uml)
    finally:
        st.db.execute("DETACH DATABASE x")
