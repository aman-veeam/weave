"""Code-graph extraction for Go, TypeScript, JavaScript and Kotlin with tree-sitter.

Emits the same records codegraph._python does, so impact() and the agent tools work unchanged:
- definitions: (id, kind, name, file, line, sig) with kind function | method | class | test, and file->defines edges;
- calls made inside each definition, as (caller id, callee name, from_test), resolved by name in codegraph._extract;
- modules and imports, so impact() also finds callers through "file imports module":
    Go          module = the package directory;            import "x/y/internal/charge" -> directory internal/charge
    TS / JS     module = the file without its extension;   import "./api/cart" (relative, or "@/" / "~/" = src/)
    Kotlin      module = package + top-level declaration;  import com.rw.cart.api.CartApi
In a test file every definition is a test, and calls outside any definition (describe/it callbacks) belong to one
"(tests)" node per file. Grammars come from tree-sitter-language-pack, the same package the RAG chunker uses.
"""
import posixpath
from pathlib import PurePosixPath

import tree_sitter_language_pack as tslp

LANGUAGES = {".go": "go", ".ts": "typescript", ".tsx": "tsx", ".js": "javascript", ".jsx": "javascript",
             ".mjs": "javascript", ".kt": "kotlin"}
JS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs")
CLASS_TYPES = {"class_declaration", "abstract_class_declaration", "interface_declaration", "type_spec",
               "object_declaration"}
FUNCTION_TYPES = {"function_declaration", "generator_function_declaration"}
METHOD_TYPES = {"method_declaration", "method_definition"}
FUNCTION_VALUES = {"arrow_function", "function_expression", "function"}
NAME_TYPES = ("identifier", "type_identifier", "field_identifier", "property_identifier", "simple_identifier")


class Module:
    """One file's module ids and the raw import specs found in it; resolved once every file is known."""

    def __init__(self, path: str, language: str):
        self.path, self.language = path, language
        self.ids: list[str] = []
        self.imports: list[str] = []


def extract(path: str, src: str, sig, nodes: list, edges: list, calls: list, test_file: bool) -> Module | None:
    """Add this file's definitions, edges and calls. Returns its Module, or None if the grammar fails."""
    ext = PurePosixPath(path).suffix.lower()
    language = LANGUAGES[ext]
    data = src.removeprefix("\ufeff").encode("utf-8")
    try:
        root = tslp.get_parser(language).parse(data).root_node
    except Exception:  # noqa: BLE001 - a broken grammar install falls back to the regex pass
        return None
    prefix, fid = ext[1:], f"file:{path}"
    kinds: dict[str, str] = {}
    module = Module(path, language)
    package: list[str] = []

    def text(n) -> str:
        return data[n.start_byte:n.end_byte].decode("utf-8", "replace")

    def name_of(n) -> str | None:
        named = n.child_by_field_name("name")
        if named is not None:
            return text(named)
        return next((text(c) for c in n.children if c.type in NAME_TYPES), None)  # kotlin has no fields

    def define(qualified: str, kind: str, n) -> str:
        sid = f"{prefix}:{path}::{qualified}"
        if test_file:
            kind = "test"
        nodes.append((sid, kind, qualified.rsplit(".", 1)[-1], path, n.start_point[0] + 1, sig(text(n))))
        edges.append((fid, sid, "defines"))
        kinds[sid] = kind
        return sid

    def file_tests() -> str:
        sid = f"{prefix}:{path}::(tests)"
        if sid not in kinds:
            nodes.append((sid, "test", "(tests)", path, 1, sig(path)))
            edges.append((fid, sid, "defines"))
            kinds[sid] = "test"
        return sid

    def callee(n) -> str | None:
        f = n.child_by_field_name("constructor") if n.type == "new_expression" else n.child_by_field_name("function")
        if f is None and language == "kotlin":
            f = n.children[0] if n.children else None
        if f is None:
            return None
        if f.type in NAME_TYPES:
            return text(f)
        last = f.child_by_field_name("field") or f.child_by_field_name("property")  # go selector / js member
        if last is None and f.type == "navigation_expression":  # kotlin a.b.c(): the last navigation_suffix
            suffix = next((c for c in reversed(f.children) if c.type == "navigation_suffix"), None)
            last = next((c for c in suffix.children if c.type in NAME_TYPES), None) if suffix else None
        return text(last) if last is not None else None

    def walk(n, owner: str | None, scope: list[str]):
        t = n.type
        if t in CLASS_TYPES and (name := name_of(n)):
            owner, scope = define(".".join([*scope, name]), "class", n), [*scope, name]
            if language == "kotlin" and not scope[:-1]:
                module.ids.append(f"mod:kt:{'.'.join([*package, name])}")
        elif t in FUNCTION_TYPES or t in METHOD_TYPES or (
                t == "variable_declarator" and (v := n.child_by_field_name("value")) is not None
                and v.type in FUNCTION_VALUES):
            name = name_of(n)
            if t == "method_declaration" and language == "go":  # func (c *Charge) Valid() -> Charge.Valid
                recv = n.child_by_field_name("receiver")
                types = [text(x).lstrip("*") for x in _descendants(recv) if x.type == "type_identifier"][:1]
                scope = [*scope, *types]
            if name:
                kind = "method" if (t in METHOD_TYPES or scope) else "function"
                owner, scope = define(".".join([*scope, name]), kind, n), [*scope, name]
                if language == "kotlin" and len(scope) == 1:
                    module.ids.append(f"mod:kt:{'.'.join([*package, name])}")
        elif t in ("call_expression", "new_expression"):
            target = callee(n)
            source = owner or (file_tests() if test_file else None)
            if target and source:
                calls.append((source, target, kinds[source] == "test"))
        elif t == "import_spec":  # go
            spec = n.child_by_field_name("path")
            if spec is not None:
                module.imports.append(text(spec).strip('"`'))
        elif t == "import_statement":  # ts / js
            spec = n.child_by_field_name("source")
            if spec is not None:
                module.imports.append(text(spec).strip("'\"`"))
        elif t == "import_header":  # kotlin
            spec = next((c for c in n.children if c.type == "identifier"), None)
            if spec is not None and not text(n).rstrip().endswith("*"):
                module.imports.append(text(spec))
        elif t == "package_header":  # kotlin
            spec = next((c for c in n.children if c.type == "identifier"), None)
            package[:] = text(spec).split(".") if spec is not None else []
        for c in n.children:
            walk(c, owner, scope)

    walk(root, None, [])
    if language == "go":
        module.ids.append(f"mod:go:{posixpath.dirname(path) or '.'}")
    elif ext in JS_EXTENSIONS:
        stem = path[: -len(ext)]
        module.ids.append(f"mod:js:{stem}")
        if PurePosixPath(stem).name == "index":  # import "./cart" resolves to cart/index.ts
            module.ids.append(f"mod:js:{posixpath.dirname(stem)}")
    for mid in module.ids:
        nodes.append((mid, "module", mid.split(":", 2)[2], path, 1, ""))
        edges.append((mid, fid, "module_of"))
    return module


def link_imports(modules: list[Module], edges: list):
    """file -> module "imports" edges for imports that name a file in this repository; others are dropped."""
    go_dirs = sorted({m.ids[0].split(":", 2)[2] for m in modules if m.language == "go" and m.ids}, key=len,
                     reverse=True)
    for m in modules:
        fid = f"file:{m.path}"
        for spec in m.imports:
            if m.language == "go":
                d = next((d for d in go_dirs if d != "." and (spec == d or spec.endswith("/" + d))), None)
                target = f"mod:go:{d}" if d else None
            elif m.language == "kotlin":
                target = f"mod:kt:{spec}"
            else:
                target = _js_target(m.path, spec)
            if target:
                edges.append((fid, target, "imports"))


def _js_target(path: str, spec: str) -> str | None:
    if spec.startswith(("./", "../")):
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
    elif spec.startswith(("@/", "~/")):  # the usual "src/" alias in Vite and Next.js projects
        resolved = "src/" + spec[2:]
    else:
        return None  # a package from node_modules
    for ext in JS_EXTENSIONS:
        if resolved.endswith(ext):
            resolved = resolved[: -len(ext)]
            break
    return f"mod:js:{resolved}"


def _descendants(node):
    if node is None:
        return
    for c in node.children:
        yield c
        yield from _descendants(c)
