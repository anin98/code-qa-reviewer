"""The app's modules as its users see them, for any repo.

1. **Modules come from the app's top-level routes** (`/map-view`, `/settings`, `GET /users/...`),
   which the code graph finds for Next.js (app/ and pages/), FastAPI, Flask and Express.
   Every file under a route's folder belongs to that module.
2. **Shared code goes to the module(s) that use it.** "Used by" links come from the code
   graph (which symbols mention which) and, when enabled, from Serena. Code used by one
   module joins it; code used by several goes to "Shared".
3. **Module names are the labels users see**, read from the code: navigation entries such as
   `{title: 'Forecast Analysis', href: '/map-view'}` or `<Link href="/x">Label</Link>`.
   Falls back to the route name ("/map-view" → "Map View").

Repos without routes (libraries, jobs) keep folder-based modules (`models.module_of`).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from qap.models import module_of

SHARED = "Shared code"
HOME = "home"
_SKIP_SEGMENTS = {"api", "_next", "static"}


@dataclass
class AppModules:
    by_segment: dict[str, str] = field(default_factory=dict)  # "map-view" -> "Forecast Analysis"
    dirs: dict[str, str] = field(default_factory=dict)  # "app/map-view/" -> "map-view"
    files: dict[str, str] = field(default_factory=dict)  # route file -> segment (for single-file routes)
    used_by: dict[str, set[str]] = field(default_factory=dict)  # file -> files that use it
    _memo: dict[str, set[str]] = field(default_factory=dict)

    @property
    def found(self) -> bool:
        return len(self.by_segment) >= 2

    def label(self, segment: str) -> str:
        return self.by_segment.get(segment, segment)

    def _direct(self, file: str) -> str | None:
        best = None
        for d, seg in self.dirs.items():
            if file.startswith(d) and (best is None or len(d) > len(best[0])):
                best = (d, seg)
        if best:
            return best[1]
        return self.files.get(file)

    def segments_of(self, file: str, depth: int = 0, seen: set[str] | None = None) -> set[str]:
        """Route segments a file serves: its own, or (for shared code) those of the files using it."""
        if file in self._memo:
            return self._memo[file]
        direct = self._direct(file)
        if direct:
            return {direct}
        seen = seen or set()
        out: set[str] = set()
        if depth < 4:
            for user in self.used_by.get(file, ()):
                if user not in seen:
                    seen.add(user)
                    out |= self.segments_of(user, depth + 1, seen)
        if depth == 0:
            self._memo[file] = out
        return out

    def module_for_files(self, files: list[str]) -> str:
        """The module for a feature, from the files it lives in."""
        votes: Counter = Counter()
        for f in files:
            segs = self.segments_of(f)
            if len(segs) == 1:
                votes[next(iter(segs))] += 2
            elif len(segs) > 1:
                votes[SHARED] += 1
        if not votes:
            return SHARED if files else HOME
        seg = votes.most_common(1)[0][0]
        return SHARED if seg == SHARED else self.label(seg)

    def module_for_file(self, file: str) -> str:
        return self.module_for_files([file])


def _segment(path: str) -> str:
    segs = [s for s in path.strip("/").split("/") if s and not s.startswith("(")]
    return segs[0] if segs else HOME


def _humanize(seg: str) -> str:
    if seg == HOME:
        return "Home"
    s = re.sub(r"[-_]+", " ", seg)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    return s.strip().title()


_LABEL_KEYS = r"(?:title|label|name|text|displayName)"
_OBJECT_GAP = re.compile(r"\}\s*,\s*\{|\]\s*[;)]|\)\s*;|;\s*\n|</")  # entry/statement boundaries


def _looks_like_label(s: str) -> bool:
    """'Forecast Analysis' yes; '/map-view', 'email', 'user_id' no."""
    return (bool(re.search(r"[A-Za-z]", s)) and not s.startswith(("/", ".", "#", "http"))
            and (s[0].isupper() or " " in s) and not re.fullmatch(r"[\w.-]+_[\w.-]+", s))


def _labels_from_source(graph: Any, segments: set[str]) -> dict[str, str]:
    """Find the user-facing name of each top-level route in the app's own navigation code."""
    votes: dict[str, Counter] = {s: Counter() for s in segments}
    for rel in getattr(graph, "files", {}):
        if not re.search(r"\.(jsx?|tsx?|vue|svelte|html?|py)$", rel):
            continue
        try:
            text = graph.file_text(rel, 400_000)
        except Exception:
            continue
        for seg in segments:
            if seg == HOME:
                continue
            for m in re.finditer(r"['\"`]/" + re.escape(seg) + r"(?:/|\?|['\"`])", text):
                # <Link href="/seg">Label</Link> / <a href="/seg">Label</a>: the link's own text wins
                after = text[m.end(): m.end() + 200]
                j = re.match(r"[^>]*>\s*([A-Za-z][^<>{}\n]{1,40}?)\s*<", after)
                if j and _looks_like_label(j.group(1).strip()):
                    votes[seg][j.group(1).strip()] += 3
                    continue
                lo = max(0, m.start() - 300)
                window = text[lo: m.end() + 300]
                at = m.start() - lo
                best = None
                for k in re.finditer(_LABEL_KEYS + r"\s*[:=]\s*['\"`]([^'\"`\n{}<>]{2,40})['\"`]", window):
                    label = k.group(1).strip()
                    between = window[min(k.start(), at): max(k.start(), at)]
                    # same entry only: no "}, {" between label and link; and it must read like a name
                    if _OBJECT_GAP.search(between) or not _looks_like_label(label):
                        continue
                    dist = abs(k.start() - at)
                    if best is None or dist < best[0]:
                        best = (dist, label)
                if best and best[0] < 260:
                    votes[seg][best[1]] += 2
    return {s: c.most_common(1)[0][0] for s, c in votes.items() if c}


def build(graph: Any, used: dict[tuple[str, str], list[str]] | None = None) -> AppModules:
    am = AppModules()
    routes = [r for r in getattr(graph, "routes", []) or [] if r.kind in ("page", "endpoint", "layout")]
    segs: set[str] = set()
    for r in routes:
        seg = _segment(r.path or "/")
        if seg in _SKIP_SEGMENTS or seg.startswith("["):
            continue
        segs.add(seg)
        p = PurePosixPath(r.file)
        if r.kind in ("page", "layout") and seg != HOME and seg in p.parts:
            i = p.parts.index(seg)
            am.dirs["/".join(p.parts[: i + 1]) + "/"] = seg
        else:
            am.files.setdefault(r.file, seg)
    labels = _labels_from_source(graph, segs)
    am.by_segment = {s: labels.get(s) or _humanize(s) for s in segs}
    # "used by": file -> files whose symbols mention it (code graph), plus Serena's links
    defined: dict[str, set[str]] = {}
    for s in getattr(graph, "symbols", []) or []:
        defined.setdefault(s.name, set()).add(s.file)
    for s in getattr(graph, "symbols", []) or []:
        for name in getattr(graph, "mentions", {}).get(s.qualname, ()):
            for f in defined.get(name, ()):
                if f != s.file:
                    am.used_by.setdefault(f, set()).add(s.file)
    for (file, _name), users in (used or {}).items():
        am.used_by.setdefault(file, set()).update(u for u in users if u != file)
    return am


def module_name(am: AppModules | None, files: list[str]) -> str:
    """Module for a feature: the app module when the repo has routes, else its folder."""
    if am is not None and am.found:
        return am.module_for_files(files)
    refs = [module_of(f) for f in files]
    return max(set(refs), key=refs.count) if refs else "(root)"
