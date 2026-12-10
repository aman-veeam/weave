"""Turn one SourceFile into chunks with exact line numbers and the enclosing symbol name.

- Code with a tree-sitter grammar: LlamaIndex CodeSplitter (D5). Facts about CodeSplitter 0.14 that shape this code
  (read from its source, pinned by tests/rag/test_chunking.py):
    * it ignores chunk_lines / chunk_lines_overlap; only max_chars decides the size, and chunks never overlap;
    * it strips each chunk and returns no positions, so line numbers are found here by locating chunks in order;
    * it raises ValueError when the file's first syntax node is an ERROR (later syntax errors are tolerated);
    * a leading byte-order mark stays inside the first chunk (FileFilter removes it before we get here);
    * empty strings are dropped defensively (strip() could produce one; not observed in tests);
    * by default it calls tree_sitter_language_pack.get_parser(), which exists only below version 1.0, so we pass
      the parser ourselves.
- Markdown: one chunk per heading section; long sections are split with LlamaIndex SentenceSplitter.
- Everything else (config, YAML, Dockerfile, code that does not parse): fixed line windows.
"""
from dataclasses import dataclass

import tree_sitter_language_pack as tslp
from llama_index.core.node_parser import CodeSplitter, SentenceSplitter

from .files import SourceFile

# Definition node types per tree-sitter language, taken from the grammars' real syntax trees.
DEFINITIONS = {
    "python": {"function_definition", "class_definition"},
    "go": {"function_declaration", "method_declaration", "type_spec"},
    "typescript": {"function_declaration", "class_declaration", "method_definition", "interface_declaration",
                   "variable_declarator"},
    "javascript": {"function_declaration", "class_declaration", "method_definition", "variable_declarator"},
    "kotlin": {"function_declaration", "class_declaration", "object_declaration"},
    "hcl": {"block"},
    "java": {"class_declaration", "interface_declaration", "method_declaration", "enum_declaration"},
    "csharp": {"class_declaration", "interface_declaration", "method_declaration", "struct_declaration"},
    "rust": {"function_item", "struct_item", "enum_item", "impl_item", "trait_item"},
}
DEFINITIONS["tsx"] = DEFINITIONS["typescript"]
NAME_NODE_TYPES = ("simple_identifier", "type_identifier", "identifier", "field_identifier", "property_identifier")


@dataclass(frozen=True)
class Chunk:
    text: str
    start_line: int  # 1-based, inclusive
    end_line: int    # 1-based, inclusive
    kind: str        # "code", "section" or "window"
    symbol: str | None = None


@dataclass(frozen=True)
class Definition:
    name: str
    start_line: int
    end_line: int


class SymbolIndex:
    """Every named definition in a file (functions, classes, methods, Terraform blocks), with qualified names."""

    def __init__(self, language: str, text: str):
        self._language = language
        self._source = text.encode("utf-8")
        self._definitions: list[Definition] = []
        if language in DEFINITIONS:
            tree = tslp.get_parser(language).parse(self._source)
            self._walk(tree.root_node, [])

    @property
    def definitions(self) -> list[Definition]:
        return list(self._definitions)

    def symbol_at(self, line: int) -> str | None:
        """The innermost definition that contains the line, or None."""
        best = None
        for d in self._definitions:
            if d.start_line <= line <= d.end_line and (best is None or d.start_line >= best.start_line):
                best = d
        return best.name if best else None

    def symbol_for(self, start_line: int, end_line: int) -> str | None:
        """Name for a chunk: the definition around its first line, else the first definition starting inside it."""
        around = self.symbol_at(start_line)
        if around:
            return around
        inside = [d for d in self._definitions if start_line <= d.start_line <= end_line]
        return min(inside, key=lambda d: d.start_line).name if inside else None

    def _walk(self, node, parents: list[str]):
        name = self._name_of(node) if node.type in DEFINITIONS[self._language] else None
        if node.type == "variable_declarator" and (node.child_by_field_name("value") is None or
                                                    node.child_by_field_name("value").type not in
                                                    ("arrow_function", "function_expression", "function")):
            name = None  # const x = 5 is not a definition worth naming
        if name:
            qualified = ".".join([*parents, name])
            self._definitions.append(Definition(qualified, node.start_point[0] + 1, node.end_point[0] + 1))
            parents = [*parents, name]
        for child in node.children:
            self._walk(child, parents)

    def _text(self, node) -> str:
        return self._source[node.start_byte:node.end_byte].decode("utf-8")

    def _name_of(self, node) -> str | None:
        if self._language == "hcl":  # resource "aws_vpc" "this" -> resource.aws_vpc.this
            parts = [self._text(c) for c in node.children if c.type == "identifier"][:1]
            parts += [self._text(c).strip('"') for c in node.children if c.type == "string_lit"]
            return ".".join(parts) or None
        if self._language == "go" and node.type == "method_declaration":  # func (c Charge) Valid() -> Charge.Valid
            receiver = node.child_by_field_name("receiver")
            types = [self._text(t).lstrip("*") for t in _descendants(receiver) if t.type == "type_identifier"]
            name = node.child_by_field_name("name")
            return ".".join([*types[:1], self._text(name)]) if name else None
        named = node.child_by_field_name("name")
        if named is not None:
            return self._text(named)
        for c in node.children:  # grammars without fields (kotlin)
            if c.type in NAME_NODE_TYPES:
                return self._text(c)
        return None


def _descendants(node):
    if node is None:
        return
    for c in node.children:
        yield c
        yield from _descendants(c)


def locate(text: str, pieces: list[str]) -> list[tuple[int, int]]:
    """(start_line, end_line) of each piece, found in order. Pieces must appear in text in the given order."""
    spans, cursor = [], 0
    for piece in pieces:
        at = text.find(piece, cursor)
        if at < 0:
            raise ValueError(f"chunk not found in source after offset {cursor}: {piece[:60]!r}")
        start = text.count("\n", 0, at) + 1
        spans.append((start, start + piece.count("\n")))
        cursor = at + len(piece)
    return spans


class Chunker:
    def __init__(self, max_chars: int = 1500, window_lines: int = 60, window_overlap: int = 10):
        if max_chars < 100 or window_lines < 1 or not 0 <= window_overlap < window_lines:
            raise ValueError("need max_chars >= 100, window_lines >= 1 and 0 <= window_overlap < window_lines")
        self._max_chars = max_chars
        self._window_lines = window_lines
        self._window_overlap = window_overlap
        self._splitters: dict[str, CodeSplitter] = {}

    @property
    def max_chars(self) -> int:
        return self._max_chars

    def chunk(self, f: SourceFile) -> list[Chunk]:
        if f.language:
            try:
                return self.code_chunks(f.text, f.language)
            except ValueError:
                pass  # the grammar could not parse the start of the file: fall back to plain windows
        if f.is_markdown:
            return self.markdown_chunks(f.text)
        return self.window_chunks(f.text)

    def code_chunks(self, text: str, language: str) -> list[Chunk]:
        pieces = [p for p in self._splitter(language).split_text(text) if p]
        symbols = SymbolIndex(language, text)
        chunks = []
        for piece, (start, end) in zip(pieces, locate(text, pieces), strict=True):
            chunks.append(Chunk(piece, start, end, "code", symbols.symbol_for(start, end)))
        return chunks

    def markdown_chunks(self, text: str) -> list[Chunk]:
        lines = text.split("\n")
        heads = [i for i, ln in enumerate(lines) if ln.startswith("#") and ln.lstrip("#").startswith(" ")]
        starts = sorted({0, *heads})
        chunks = []
        for n, s in enumerate(starts):
            e = (starts[n + 1] if n + 1 < len(starts) else len(lines)) - 1
            while e >= s and not lines[e].strip():
                e -= 1
            while s <= e and not lines[s].strip():
                s += 1
            if s > e:
                continue
            title = lines[s].lstrip("#").strip() if s in heads else None
            section = "\n".join(lines[s:e + 1])
            if len(section) <= self._max_chars:
                chunks.append(Chunk(section, s + 1, e + 1, "section", title))
                continue
            parts = SentenceSplitter(chunk_size=max(64, self._max_chars // 4), chunk_overlap=0).split_text(section)
            try:
                spans = locate(section, parts)
            except ValueError:  # SentenceSplitter rewrote whitespace somewhere: exact lines matter more
                spans, parts = None, None
            if spans is None:
                for w in self.window_chunks(section):
                    chunks.append(Chunk(w.text, s + w.start_line, s + w.end_line, "section", title))
                continue
            for part, (ps, pe) in zip(parts, spans, strict=True):
                chunks.append(Chunk(part, s + ps, s + pe, "section", title))
        return chunks

    def window_chunks(self, text: str) -> list[Chunk]:
        lines = text.split("\n")
        while lines and not lines[-1].strip():
            lines.pop()
        chunks, start, step = [], 0, self._window_lines - self._window_overlap
        while start < len(lines):
            end = min(start + self._window_lines, len(lines))
            body = "\n".join(lines[start:end])
            if body.strip():
                chunks.append(Chunk(body, start + 1, end, "window"))
            if end == len(lines):
                break
            start += step
        return chunks

    def _splitter(self, language: str) -> CodeSplitter:
        if language not in self._splitters:
            self._splitters[language] = CodeSplitter(language=language, max_chars=self._max_chars,
                                                     parser=tslp.get_parser(language))
        return self._splitters[language]
