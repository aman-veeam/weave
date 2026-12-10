"""Chunker and SymbolIndex: exact line numbers, symbol names per language, markdown sections, windows, fallbacks.
Also pins the LlamaIndex CodeSplitter behaviours the chunker is built around."""
import pytest
import tree_sitter_language_pack as tslp
from llama_index.core.node_parser import CodeSplitter

from weave.rag.chunking import Chunk, Chunker, SymbolIndex, locate
from weave.rag.files import SourceFile


def sf(path, text, language=None, source="code"):
    return SourceFile(path, text, "0" * 40, language, source)


def lines_of(text, c: Chunk) -> str:
    return "\n".join(text.split("\n")[c.start_line - 1:c.end_line])


def assert_exact(text, chunks):
    """Every chunk is exactly the source lines it claims (CodeSplitter strips only the edges)."""
    for c in chunks:
        assert lines_of(text, c).strip() == c.text.strip(), c


# ---- CodeSplitter facts (library behaviour this module depends on) ---------------------------------------------

def splitter(**kw):
    return CodeSplitter(language="python", parser=tslp.get_parser("python"), **kw)


def test_codesplitter_ignores_chunk_lines():
    src = "\n\n".join(f"def f{i}(x):\n    return x + {i}\n" for i in range(50))
    assert splitter(max_chars=200).split_text(src) == splitter(max_chars=200, chunk_lines=2, chunk_lines_overlap=1).split_text(src)


def test_codesplitter_rejects_files_that_start_unparseable():
    with pytest.raises(ValueError, match="Could not parse"):
        splitter().split_text(")))\ndef f(): pass\n")


def test_codesplitter_tolerates_later_syntax_errors():
    assert splitter().split_text("def f(:\n  pass\n") == ["def f(:\n  pass"]


def test_codesplitter_keeps_a_byte_order_mark():
    assert splitter().split_text("\ufeffdef f():\n    pass\n")[0].startswith("\ufeff")  # why FileFilter strips it


# ---- locate --------------------------------------------------------------------------------------------------

def test_locate_finds_lines_in_order_even_for_repeated_text():
    text = "a\nx = 1\nb\nx = 1\nc"
    assert locate(text, ["x = 1", "x = 1"]) == [(2, 2), (4, 4)]


def test_locate_multiline():
    assert locate("one\ntwo\nthree\nfour", ["two\nthree", "four"]) == [(2, 3), (4, 4)]


def test_locate_raises_when_a_piece_is_missing_or_out_of_order():
    with pytest.raises(ValueError):
        locate("a\nb", ["b", "a"])
    with pytest.raises(ValueError):
        locate("a\nb", ["zzz"])


# ---- code chunks ---------------------------------------------------------------------------------------------

def test_small_file_is_one_chunk_named_after_its_function():
    text = 'ISSUER = "https://auth.example.com"\n\n\ndef discovery_document() -> dict:\n    return {"issuer": ISSUER}\n'
    (c,) = Chunker().chunk(sf("app/oidc.py", text, "python"))
    assert (c.start_line, c.end_line, c.kind, c.symbol) == (1, 5, "code", "discovery_document")
    assert c.text == text.strip()


def test_big_file_splits_on_syntax_with_exact_lines_and_size_limit():
    text = "import os\n\n" + "\n\n".join(f"def handler_{i}(event):\n    '''Handle {i}.'''\n    value = event['v{i}']\n"
                                         f"    return value * {i}\n" for i in range(80))
    chunks = Chunker(max_chars=400).chunk(sf("h.py", text, "python"))
    assert len(chunks) > 5
    assert all(len(c.text) <= 400 for c in chunks)
    assert_exact(text, chunks)
    starts = [c.start_line for c in chunks]
    assert starts == sorted(starts) and chunks[-1].end_line == len(text.rstrip("\n").split("\n"))
    assert all(c.symbol and c.symbol.startswith("handler_") for c in chunks[1:])


def test_unparseable_code_falls_back_to_line_windows():
    text = ")))\n" + "\n".join(f"line {i}" for i in range(100))
    chunks = Chunker(window_lines=40, window_overlap=5).chunk(sf("bad.py", text, "python"))
    assert {c.kind for c in chunks} == {"window"} and chunks[0].start_line == 1


SYMBOL_CASES = [
    ("python", "class A:\n    def m(self):\n        pass\n", [("A", 1, 3), ("A.m", 2, 3)]),
    ("go", "package x\ntype S struct{}\nfunc (s *S) M() {}\nfunc F() {}\n", [("S", 2, 2), ("S.M", 3, 3), ("F", 4, 4)]),
    ("tsx", "export function App() {\n  return <main/>;\n}\n", [("App", 1, 3)]),
    ("typescript", "export class C { m() { return 1 } }\ninterface I { a: number }\nexport const f = () => 1;\nconst n = 5;\n",
     [("C", 1, 1), ("C.m", 1, 1), ("I", 2, 2), ("f", 3, 3)]),
    ("kotlin", "class K { fun m() {} }\nfun main() {\n    println(1)\n}\n", [("K", 1, 1), ("K.m", 1, 1), ("main", 2, 4)]),
    ("hcl", 'resource "aws_vpc" "this" {\n  cidr_block = "10.0.0.0/16"\n}\nvariable "region" {\n  type = string\n}\n',
     [("resource.aws_vpc.this", 1, 3), ("variable.region", 4, 6)]),
]


@pytest.mark.parametrize("language,text,expected", SYMBOL_CASES, ids=[c[0] for c in SYMBOL_CASES])
def test_symbol_index_per_language(language, text, expected):
    assert [(d.name, d.start_line, d.end_line) for d in SymbolIndex(language, text).definitions] == expected


def test_symbol_at_picks_the_innermost_definition():
    idx = SymbolIndex("python", "class A:\n    x = 1\n    def m(self):\n        pass\n")
    assert (idx.symbol_at(2), idx.symbol_at(4), idx.symbol_at(99)) == ("A", "A.m", None)


def test_symbol_for_uses_first_definition_inside_when_none_surrounds():
    idx = SymbolIndex("python", "import os\n\ndef a():\n    pass\n\ndef b():\n    pass\n")
    assert idx.symbol_for(1, 7) == "a" and idx.symbol_for(1, 2) is None and idx.symbol_for(6, 7) == "b"


def test_language_without_symbol_rules_has_no_definitions():
    assert SymbolIndex("markdown", "# x\n").definitions == []


# ---- markdown ------------------------------------------------------------------------------------------------

MD = "Intro line.\n\n# Architecture\nService boundaries.\n\n## Data stores\nPostgres.\n\n\n# Runbook\nOn-call steps.\n"


def test_markdown_splits_at_headings_with_titles_and_exact_lines():
    chunks = Chunker().chunk(sf("docs/a.md", MD, None, "doc"))
    assert [(c.symbol, c.start_line, c.end_line) for c in chunks] == \
        [(None, 1, 1), ("Architecture", 3, 4), ("Data stores", 6, 7), ("Runbook", 10, 11)]
    assert {c.kind for c in chunks} == {"section"}
    assert_exact(MD, chunks)


def test_hash_without_space_is_not_a_heading():
    chunks = Chunker().chunk(sf("a.md", "#not-a-heading\ntext\n", None, "doc"))
    assert len(chunks) == 1 and chunks[0].symbol is None


def test_long_markdown_section_is_split_with_exact_lines():
    body = "\n".join(f"Sentence number {i} explains one step of the runbook in detail." for i in range(60))
    text = "# Runbook\n" + body + "\n"
    chunks = Chunker(max_chars=400).chunk(sf("r.md", text, None, "doc"))
    assert len(chunks) > 3 and all(c.symbol == "Runbook" for c in chunks)
    assert_exact(text, chunks)


def test_long_section_falls_back_to_windows_if_splitter_rewrites_text(monkeypatch):
    from llama_index.core.node_parser import SentenceSplitter
    monkeypatch.setattr(SentenceSplitter, "split_text", lambda self, t: ["REWRITTEN " + t[:10]])
    text = "# Big\n" + "\n".join(f"row {i} " + "x" * 30 for i in range(80)) + "\n"
    chunks = Chunker(max_chars=300, window_lines=20, window_overlap=0).chunk(sf("b.md", text, None, "doc"))
    assert chunks and all(c.symbol == "Big" for c in chunks)
    assert_exact(text, chunks)


# ---- windows and validation ----------------------------------------------------------------------------------

def test_line_windows_overlap_and_cover_the_file():
    text = "\n".join(f"key{i} = {i}" for i in range(1, 101)) + "\n\n\n"
    chunks = Chunker(window_lines=40, window_overlap=10).chunk(sf("c.toml", text))
    assert [(c.start_line, c.end_line) for c in chunks] == [(1, 40), (31, 70), (61, 100)]
    assert_exact(text, chunks)


def test_tiny_config_file_is_one_window():
    (c,) = Chunker().chunk(sf("package.json", '{\n  "name": "web-storefront"\n}\n'))
    assert (c.start_line, c.end_line, c.kind) == (1, 3, "window")


@pytest.mark.parametrize("kw", [{"max_chars": 99}, {"window_lines": 0}, {"window_overlap": 60}, {"window_overlap": -1}])
def test_chunker_rejects_bad_settings(kw):
    with pytest.raises(ValueError):
        Chunker(**kw)


def test_max_chars_property():
    assert Chunker(max_chars=900).max_chars == 900
