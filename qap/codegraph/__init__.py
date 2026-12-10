"""Tree-sitter code graph (spec §3 fallback: own indexer).

Indexes Python, JavaScript, TypeScript/TSX into symbols (functions, classes,
exported consts), routes (Next.js app/pages dirs, FastAPI/Flask decorators,
Express calls) and a light call index (which symbols mention which names).
Plugins read it to find entry points; stage 3 reads source snippets from it.
`CodeGraph` is the interface an MCP-backed graph would implement too (see DECISIONS).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from tree_sitter import Language, Node, Parser

EXCLUDE_DIRS = {".git", "node_modules", ".next", "out", "dist", "build", ".venv", "venv", "__pycache__",
                ".pytest_cache", "coverage", ".turbo", ".cache", "site-packages", ".qap", "runs"}
MAX_FILE_BYTES = 300_000
EXT_LANG = {".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
            ".ts": "typescript", ".tsx": "tsx"}


@lru_cache(maxsize=None)
def _parser(lang: str) -> Parser:
    import tree_sitter_javascript as js
    import tree_sitter_python as py
    import tree_sitter_typescript as ts

    capsule = {"python": py.language, "javascript": js.language, "typescript": ts.language_typescript,
               "tsx": ts.language_tsx}[lang]()
    return Parser(Language(capsule))


@dataclass
class Symbol:
    name: str
    qualname: str
    kind: str  # function | class | method | const | component
    file: str  # repo-relative
    line: int
    end_line: int
    exported: bool
    signature: str = ""
    doc: str = ""


@dataclass
class Route:
    path: str
    kind: str  # page | api | endpoint | layout
    methods: list[str]
    file: str
    line: int
    handler: str = ""
    source: str = ""  # "next" for file-system routes (only kept when the repo uses Next.js)


@dataclass
class CodeGraph:
    root: Path
    symbols: list[Symbol] = field(default_factory=list)
    routes: list[Route] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    mentions: dict[str, set[str]] = field(default_factory=dict)  # qualname -> identifiers used in its body

    def public_symbols(self, include_tests: bool = False) -> list[Symbol]:
        return [s for s in self.symbols if s.exported and (include_tests or not is_test_path(s.file))]

    def find(self, name: str) -> list[Symbol]:
        return [s for s in self.symbols if s.name == name or s.qualname == name or s.qualname.endswith("." + name)]

    def source(self, sym: Symbol, context: int = 0, max_lines: int = 200) -> str:
        lines = (self.root / sym.file).read_text(errors="replace").splitlines()
        a, b = max(0, sym.line - 1 - context), min(len(lines), sym.end_line + context)
        return "\n".join(lines[a: min(b, a + max_lines)])

    def file_text(self, rel: str, max_chars: int = 12_000) -> str:
        try:
            return (self.root / rel).read_text(errors="replace")[:max_chars]
        except OSError:
            return ""

    def callers_of(self, name: str) -> list[Symbol]:
        return [s for s in self.symbols if name in self.mentions.get(s.qualname, set()) and s.name != name]

    def summary(self, limit: int = 400) -> str:
        """Compact, LLM-friendly listing of routes and public symbols."""
        out = []
        for r in self.routes[:limit]:
            out.append(f"route {','.join(r.methods) or 'GET'} {r.path}  ({r.kind}) {r.file}:{r.line}")
        for s in self.public_symbols()[: max(0, limit - len(out))]:
            doc = f" — {s.doc.splitlines()[0][:100]}" if s.doc else ""
            out.append(f"{s.kind} {s.qualname}{s.signature}  {s.file}:{s.line}{doc}")
        return "\n".join(out)


def is_test_path(rel: str) -> bool:
    return bool(re.search(r"(^|/)(tests?|__tests__|e2e|spec)/|(^|/)test_[^/]*\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$",
                          rel))


def _text(node: Node | None, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode(errors="replace") if node else ""


def _identifiers(node: Node, src: bytes, out: set[str], depth: int = 0) -> None:
    if depth > 60:
        return
    if node.type in ("identifier", "property_identifier"):
        out.add(_text(node, src))
    for c in node.children:
        _identifiers(c, src, out, depth + 1)


def _py_module(rel: str) -> str:
    parts = Path(rel).with_suffix("").parts
    if parts and parts[0] in ("src", "lib"):
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


_PY_ROUTE = re.compile(r"""@\w+\.(get|post|put|patch|delete|route|api_route)\(\s*['"]([^'"]+)['"](.*)""")
_JS_ROUTE = re.compile(r"""\b(?:app|router|server)\.(get|post|put|patch|delete|all)\(\s*['"`]([^'"`]+)['"`]""")


def _index_python(g: CodeGraph, rel: str, src: bytes) -> None:
    tree = _parser("python").parse(src)
    mod = _py_module(rel)
    exported_mod = not any(p.startswith("_") and p != "__init__" for p in Path(rel).with_suffix("").parts)
    for node in tree.root_node.children:
        decorators: list[str] = []
        target = node
        if node.type == "decorated_definition":
            decorators = [_text(d, src) for d in node.children if d.type == "decorator"]
            target = node.child_by_field_name("definition") or node
        if target.type not in ("function_definition", "class_definition"):
            continue
        name = _text(target.child_by_field_name("name"), src)
        params = _text(target.child_by_field_name("parameters"), src) if target.type == "function_definition" else ""
        body = target.child_by_field_name("body")
        doc = ""
        if body and body.children and body.children[0].type == "expression_statement":
            first = body.children[0].children[0] if body.children[0].children else None
            if first is not None and first.type == "string":
                doc = _text(first, src).strip("\"' \n")
        sym = Symbol(name=name, qualname=f"{mod}.{name}" if mod else name,
                     kind="class" if target.type == "class_definition" else "function", file=rel,
                     line=node.start_point[0] + 1, end_line=node.end_point[0] + 1,
                     exported=exported_mod and not name.startswith("_"), signature=params, doc=doc)
        g.symbols.append(sym)
        ids: set[str] = set()
        _identifiers(target, src, ids)
        g.mentions[sym.qualname] = ids
        for d in decorators:
            m = _PY_ROUTE.search(d)
            if m:
                verb, path, rest = m.groups()
                methods = re.findall(r"['\"](GET|POST|PUT|PATCH|DELETE)['\"]", rest, re.I) if verb == "route" else []
                g.routes.append(Route(path=path, kind="endpoint", file=rel, line=sym.line, handler=sym.qualname,
                                      methods=[x.upper() for x in methods] or ([verb.upper()] if verb not in
                                                                              ("route", "api_route") else ["GET"])))


def _next_route(rel: str) -> Route | None:
    p = Path(rel)
    parts = list(p.parts)
    if "app" in parts and p.stem in ("page", "route", "layout"):
        segs = parts[parts.index("app") + 1: -1]
        segs = [s for s in segs if not (s.startswith("(") and s.endswith(")")) and not s.startswith("@")]
        path = "/" + "/".join(segs)
        kind = {"page": "page", "route": "api", "layout": "layout"}[p.stem]
        return Route(path=path, kind=kind, methods=[], file=rel, line=1, source="next")
    if parts and parts[0] == "pages" or (len(parts) > 1 and parts[0] == "src" and parts[1] == "pages"):
        segs = parts[parts.index("pages") + 1:]
        segs[-1] = p.stem
        if segs[-1] in ("_app", "_document", "_error"):
            return None
        if segs[-1] == "index":
            segs = segs[:-1]
        kind = "api" if segs and segs[0] == "api" else "page"
        return Route(path="/" + "/".join(segs), kind=kind, methods=[], file=rel, line=1, source="next")
    return None


def _index_js(g: CodeGraph, rel: str, src: bytes, lang: str) -> None:
    tree = _parser(lang).parse(src)
    route = _next_route(rel)
    if route:
        g.routes.append(route)
    mod = str(Path(rel).with_suffix(""))

    def add(decl: Node, exported: bool, top: Node) -> None:
        kinds = {"function_declaration": "function", "generator_function_declaration": "function",
                 "class_declaration": "class"}
        if decl.type in kinds:
            name = _text(decl.child_by_field_name("name"), src)
            sig = _text(decl.child_by_field_name("parameters"), src)
            _add_symbol(name, kinds[decl.type], sig, exported, top)
        elif decl.type in ("lexical_declaration", "variable_declaration"):
            for d in decl.children:
                if d.type != "variable_declarator":
                    continue
                name = _text(d.child_by_field_name("name"), src)
                val = d.child_by_field_name("value")
                is_fn = val is not None and val.type in ("arrow_function", "function_expression", "function")
                sig = _text(val.child_by_field_name("parameters"), src) if is_fn else ""
                _add_symbol(name, "function" if is_fn else "const", sig, exported, top)

    def _add_symbol(name: str, kind: str, sig: str, exported: bool, top: Node) -> None:
        if not name:
            return
        if kind == "function" and name[:1].isupper():
            kind = "component"
        prev = top.prev_sibling
        doc = _text(prev, src).strip("/* \n") if prev is not None and prev.type == "comment" else ""
        sym = Symbol(name=name, qualname=f"{mod}.{name}", kind=kind, file=rel, line=top.start_point[0] + 1,
                     end_line=top.end_point[0] + 1, exported=exported, signature=sig, doc=doc[:300])
        g.symbols.append(sym)
        ids: set[str] = set()
        _identifiers(top, src, ids)
        g.mentions[sym.qualname] = ids
        if route and exported and name in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            route.methods.append(name)

    for node in tree.root_node.children:
        if node.type == "export_statement":
            decl = node.child_by_field_name("declaration")
            if decl is not None:
                add(decl, True, node)
            elif "default" in _text(node, src)[:30]:
                inner = next((c for c in node.children if c.type in ("function_declaration", "class_declaration",
                                                                     "function_expression", "arrow_function",
                                                                     "identifier")), None)
                nm = _text(inner.child_by_field_name("name"), src) if inner is not None and inner.type != "identifier" \
                    else _text(inner, src)
                _add_symbol(nm or "default", "function", "", True, node)
        else:
            add(node, False, node)
    for m in _JS_ROUTE.finditer(src.decode(errors="replace")):
        line = src[: m.start()].count(b"\n") + 1
        g.routes.append(Route(path=m.group(2), kind="endpoint", methods=[m.group(1).upper()], file=rel, line=line))
    # Exported-by-name: `export { a, b }`
    for m in re.finditer(r"export\s*\{([^}]*)\}", src.decode(errors="replace")):
        names = {x.split(" as ")[0].strip() for x in m.group(1).split(",")}
        for s in g.symbols:
            if s.file == rel and s.name in names:
                s.exported = True


def index_repo(root: str | Path, subdirs: list[str] | None = None) -> CodeGraph:
    root = Path(root).resolve()
    g = CodeGraph(root=root)
    bases = [root / s for s in subdirs] if subdirs else [root]
    for base in bases:
        for path in sorted(base.rglob("*")):
            rel_parts = path.relative_to(root).parts
            if any(p in EXCLUDE_DIRS for p in rel_parts) or not path.is_file():
                continue
            lang = EXT_LANG.get(path.suffix)
            if not lang or path.stat().st_size > MAX_FILE_BYTES or path.name.endswith(".min.js"):
                continue
            rel = str(path.relative_to(root))
            g.files.append(rel)
            src = path.read_bytes()
            try:
                if lang == "python":
                    _index_python(g, rel, src)
                else:
                    _index_js(g, rel, src, "tsx" if path.suffix == ".jsx" else lang)
            except Exception:  # a file the grammar chokes on must not stop indexing
                continue
    _client_router_routes(g)
    return g


# ---------------------------------------------------------------------- client-side routers

_RR_TAG = re.compile(r"<Route\b[^>]*?\bpath\s*=\s*\{?\s*[\"'`]([^\"'`]+)[\"'`]", re.S)
_OBJ_PATH = re.compile(r"\bpath\s*:\s*[\"'`]([^\"'`]+)[\"'`]")
_COMPONENT = re.compile(r"<\s*([A-Z]\w*)|\b(?:Component|component)\s*:\s*([A-Z]\w*)")
_NOT_SCREENS = {"Navigate", "Outlet", "Suspense", "Fragment", "Route", "Routes", "Redirect", "React", "Router"}
_IMPORT = re.compile(r"(?:import\s+([A-Z]\w*)\s+from\s*|\b([A-Z]\w*)\s*=\s*(?:React\.)?lazy\(\s*\(\)\s*=>\s*import\()"
                     r"\s*[\"'`]([^\"'`]+)[\"'`]")


def _package_deps(root: Path) -> dict[str, str] | None:
    import json

    pkg = root / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text())
    except ValueError:
        return {}
    return {**data.get("dependencies", {}), **data.get("devDependencies", {})}


def _resolve_import(g: CodeGraph, from_file: str, spec: str) -> str | None:
    if not spec.startswith((".", "/", "@/", "~/")):
        return None
    if spec.startswith(("@/", "~/")):
        base = [Path("src") / spec[2:], Path(spec[2:])]
    else:
        base = [(Path(from_file).parent / spec)]
    files = set(g.files)
    for b in base:
        b = Path(*[part for part in b.parts if part != "."])
        norm = str(Path(b)).replace("\\", "/")
        parts: list[str] = []
        for part in norm.split("/"):
            if part == "..":
                if parts:
                    parts.pop()
            else:
                parts.append(part)
        stem = "/".join(parts)
        for cand in [stem, *[stem + e for e in (".jsx", ".tsx", ".js", ".ts", ".vue", ".mjs")],
                     *[f"{stem}/index{e}" for e in (".jsx", ".tsx", ".js", ".ts")]]:
            if cand in files:
                return cand
    return None


def _client_router_routes(g: CodeGraph) -> None:
    """Routes declared in code by React Router (<Route path=…> or {path, element}) or Vue Router
    ({path, component}). Each route points at the file of the screen it renders, so modules and
    entry points follow the real screens. File-system (Next.js) routes are dropped when the repo
    clearly uses another framework and not `next`: a `src/pages/` folder in a Vite app isn't a router."""
    deps = _package_deps(g.root)
    other = ("vite", "react-scripts", "react-router", "react-router-dom", "vue-router", "@angular/core", "svelte",
             "@sveltejs/kit", "parcel", "@remix-run/react")
    if deps and "next" not in deps and any(k in deps for k in other):
        g.routes = [r for r in g.routes if r.source != "next"]
    uses_rr = deps is None or any(k in (deps or {}) for k in ("react-router", "react-router-dom", "@remix-run/react"))
    uses_vue = "vue-router" in (deps or {})
    if not (uses_rr or uses_vue):
        return
    found: list[Route] = []
    usage: dict[str, int] = {}
    pending: list[tuple[str, int, str, list[str]]] = []
    imports_of: dict[str, dict[str, str]] = {}
    for rel in g.files:
        if not rel.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".vue")):
            continue
        text = g.file_text(rel, 400_000)
        if not (("react-router" in text and uses_rr) or ("vue-router" in text and uses_vue)
                or "createBrowserRouter" in text or "<Route" in text and uses_rr):
            continue
        imports_of[rel] = {(m.group(1) or m.group(2)): m.group(3) for m in _IMPORT.finditer(text)}
        hits = [(m.start(), m.group(1)) for m in _RR_TAG.finditer(text)] if uses_rr else []
        hits += [(m.start(), m.group(1)) for m in _OBJ_PATH.finditer(text)]
        hits.sort()
        for i, (at, path) in enumerate(hits):
            end = hits[i + 1][0] if i + 1 < len(hits) else min(len(text), at + 600)
            stop = text.find("</Routes", at)
            if stop != -1:
                end = min(end, stop)
            comps = [c for m in _COMPONENT.finditer(text[at:end]) for c in [m.group(1) or m.group(2)]
                     if c not in _NOT_SCREENS]
            for c in set(comps):
                usage[c] = usage.get(c, 0) + 1
            pending.append((rel, text[:at].count("\n") + 1, path, comps))
    by_name: dict[str, str] = {}
    for sym in g.symbols:
        if sym.kind in ("component", "function", "class") and sym.name[:1].isupper():
            by_name.setdefault(sym.name, sym.file)
    for rel, line, path, comps in pending:
        imports = imports_of.get(rel, {})
        if path.strip() in ("*", "**", "/*") or path.startswith(("http:", "https:")):
            continue
        # The screen is the component used by the fewest routes (wrappers like RequireAuth are shared).
        screen = min(reversed(comps), key=lambda c: usage.get(c, 0)) if comps else ""
        file = (_resolve_import(g, rel, imports[screen]) if screen in imports else None) \
            or by_name.get(screen) or rel
        clean = "/" + path.strip().lstrip("/")
        if any(r.path == clean and r.file == file for r in found):
            continue
        found.append(Route(path=clean.rstrip("/") or "/", kind="page", methods=[], file=file, line=line,
                           handler=screen, source="client-router"))
    g.routes.extend(found)
