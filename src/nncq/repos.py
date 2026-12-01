"""Registered workspaces. Each gets its own SQLite index at cache/db/<name>/index.db.

Sources, later wins on the same name:
  cache/db/repos.json   ad-hoc workspaces (`nncq index <path>`, no profile)
  NNCQ_REPOS in .env    name=path;name2=path2, optionally name=path|SubDir1,SubDir2
  profiles/*/profile.toml  codebase profiles (profiles.py): the profile finds its workspace on this machine

The bundled sample codebase (demo/orbitkit, see sample.py) is not among them: every other home reaches it by name
(get(SAMPLE)) on the demo home's index, read-only, for the guided tour and to try nncq before adding a codebase.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from nncq import config


@dataclass
class Repo:
    name: str
    root: Path
    dirs: list[str] = field(default_factory=list)   # code subdirectories ([] = whole root)
    profile: "object | None" = None                  # profiles.Profile, when the workspace comes from one
    sample: bool = False                             # the bundled sample seen from another home: read-only
    db_file: Path | None = None                      # the index, when it is not this home's cache/db/<name>

    @property
    def db(self) -> Path:
        return self.db_file or config.DATA_DIR / self.name / "index.db"

    def to_json(self) -> dict:
        return {"root": str(self.root), "dirs": self.dirs}

    @property
    def vcs(self) -> str:
        """git | p4 | none: the profile's [workspace] vcs, else detected from the workspace."""
        from nncq import vcs
        v = getattr(self.profile, "vcs", "") if self.profile else ""
        return v or vcs.detect(self.root)

    @property
    def xrefs(self) -> list:
        return list(self.profile.xrefs) if self.profile else []

    @property
    def read_only(self) -> str:
        """Why MCP and the dashboard may not write here ('' = they may): the sample seen from another home, or
        anything on the demo home."""
        return READ_ONLY if self.sample else DEMO_READ_ONLY if locked() else ""


def locked() -> bool:
    """The demo home serves its sample read-only, the way every other home sees it. Only the server demo/run.py
    starts to seed the model (NNCQ_DEMO_SEED=1) writes; generated diagrams are not writes (the tour needs them)."""
    return config.HOME.resolve() == config.DEMO.resolve() and os.environ.get("NNCQ_DEMO_SEED") != "1"


def _from_env() -> dict[str, Repo]:
    out = {}
    for item in filter(None, (x.strip() for x in config.settings().repos.split(";"))):
        name, _, rest = item.partition("=")
        path, _, dirs = rest.partition("|")
        if name.strip() and path.strip():
            out[name.strip()] = Repo(name.strip(), Path(path.strip()),
                                     [d.strip().replace("\\", "/") for d in dirs.split(",") if d.strip()])
    return out


def _from_profiles() -> dict[str, Repo]:
    from nncq import profiles
    out = {}
    for p in profiles.load_all().values():
        if p.root is not None:
            out[p.name] = Repo(p.name, p.root, list(p.dirs), p)
    return out


def load() -> dict[str, Repo]:
    out = {}
    if config.REPOS_FILE.exists():
        for name, v in json.loads(config.REPOS_FILE.read_text(encoding="utf-8")).items():
            out[name] = Repo(name, Path(v["root"]), v.get("dirs", []))
    out.update(_from_env())
    out.update(_from_profiles())
    return out


def _save(repos: dict[str, Repo]) -> None:
    skip = set(_from_env()) | {n for n, r in repos.items() if r.profile is not None}
    data = {n: r.to_json() for n, r in repos.items() if n not in skip}
    config.REPOS_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.REPOS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def default_name(root: Path) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", root.resolve().name).strip("-").lower() or "repo"


def add(root: Path, name: str = "", dirs: list[str] | None = None) -> Repo:
    from nncq import profiles
    root = root.resolve()
    if not root.is_dir():
        raise SystemExit(f"not a directory: {root}")
    demo = config.DEMO.resolve()
    if config.HOME.resolve() != demo and (root == demo or demo in root.parents):
        raise SystemExit(READ_ONLY)
    if profiles.nested(root):
        raise SystemExit(f"{root} overlaps the nncq folder {config.ROOT}; workspaces live outside it")
    repos = load()
    for r in repos.values():
        if r.root.resolve() == root and not name:
            name = r.name
    name = name or default_name(root)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise SystemExit(f"bad name {name!r}: letters, digits, _ . - only")
    if name == SAMPLE and config.HOME.resolve() != config.DEMO.resolve():
        raise SystemExit(f"'{SAMPLE}' is the bundled sample codebase's name: pick another")
    old = repos.get(name)
    if old is None and (p := profiles.get(name)) is not None:     # a profile not yet linked on this machine
        why = p.accepts(root)
        if why:
            raise SystemExit(f"'{name}' is a profile for another workspace ({why}); pick another name")
        profiles.add_root(p, root)
        return get(name)
    if old is not None and old.profile is not None:
        if old.root.resolve() != root:
            raise SystemExit(f"'{name}' is a profile linked to {old.root}; edit {old.profile.path} to change it")
        if dirs is not None and dirs != old.dirs:
            print(f"note: '{name}' comes from {old.profile.path}; edit its dirs there")
        return old
    if dirs is None:
        dirs = old.dirs if old else []
    repos[name] = Repo(name, root, [d.strip("/\\").replace("\\", "/") for d in dirs])
    _save(repos)
    return repos[name]


def remove(name: str) -> None:
    repos = load()
    repos.pop(name, None)
    _save(repos)


SAMPLE = "orbitkit"
READ_ONLY = "orbitkit is the bundled sample codebase: read-only here (add your own codebase to index it)"
DEMO_READ_ONLY = "the demo is read-only: install nncq to index and model your own code"
_sample: dict = {}


def sample() -> Repo | None:
    """The bundled sample as seen from this home: read-only, on the demo home's index (demo/cache/db/orbitkit).
    None in the demo home itself (there it is an ordinary profile repo), when demo/ is absent, or when a codebase of
    this home has its name."""
    if config.HOME.resolve() == config.DEMO.resolve() or not (config.DEMO / SAMPLE).is_dir() or SAMPLE in load():
        return None
    if "repo" not in _sample:
        from nncq import profiles
        pf = config.DEMO / "profiles" / SAMPLE / "profile.toml"
        _sample["repo"] = Repo(SAMPLE, (config.DEMO / SAMPLE).resolve(), [], profiles.parse(pf) if pf.is_file() else None,
                               sample=True, db_file=config.DEMO / "cache" / "db" / SAMPLE / "index.db")
    return _sample["repo"]


def sample_name() -> str:
    """The name the guided tour runs on: the sample, from any home ('' when it is not there)."""
    if config.HOME.resolve() == config.DEMO.resolve():
        return SAMPLE if SAMPLE in load() else ""
    return SAMPLE if sample() is not None else ""


def get(name: str = "") -> Repo:
    """By name (the sample too); else the only repo; else the repo containing the current directory."""
    repos = load()
    if name:
        if name not in repos and name == SAMPLE and (s := sample()) is not None:
            return s
        if name not in repos:
            raise KeyError(f"unknown repo '{name}' (have: {', '.join(repos) or 'none'})")
        return repos[name]
    if len(repos) == 1:
        return next(iter(repos.values()))
    if not repos:
        raise KeyError("no repos indexed yet: run `nncq index <path>`")
    cwd = Path.cwd().resolve()
    for r in repos.values():
        if cwd == r.root or r.root in cwd.parents:
            return r
    raise KeyError(f"several repos ({', '.join(repos)}): pass repo=<name>")
