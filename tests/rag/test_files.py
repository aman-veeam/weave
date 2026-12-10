"""FileFilter: what gets indexed, what is skipped and why, and how bytes become clean text."""
import pytest

from weave.rag.files import FileFilter, Skipped, SourceFile

BLOB = "f" * 40


def accept(path, data, **kw):
    return FileFilter(**kw).accept(path, BLOB, data)


@pytest.mark.parametrize("path", [".github/CODEOWNERS", ".github/workflows/ci.yml", ".gitignore", "src/.env",
                                  "keys/server.pem", "x/.weave/state"])
def test_deny_listed_paths_are_skipped(path):
    r = accept(path, b"anything")
    assert isinstance(r, Skipped) and r.reason == "deny-listed by policy.toml"


def test_restricted_paths_are_skipped_in_the_demo():
    r = accept("app/secrets/keys.py", b"x = 1\n")
    assert isinstance(r, Skipped) and "security-restricted" in r.reason


def test_restricted_paths_can_be_indexed_when_allowed():
    assert isinstance(accept("app/crypto/aes.py", b"x = 1\n", index_restricted=True), SourceFile)


@pytest.mark.parametrize("path", ["LICENSE", "LICENSE.md", "license.txt", "LICENCE", "COPYING", "NOTICE",
                                  "vendor/lib/LICENSE"])
def test_license_boilerplate_is_skipped(path):
    r = accept(path, b"MIT License\n\nPermission is hereby granted...\n")
    assert isinstance(r, Skipped) and r.reason == "license boilerplate"


@pytest.mark.parametrize("path", ["app/license.py", "docs/licensing.md", "README.md"])
def test_files_that_only_mention_licenses_are_kept(path):
    assert isinstance(accept(path, b"x\n"), SourceFile)


def test_size_limit():
    assert isinstance(accept("a.py", b"x" * 101, max_bytes=100), Skipped)
    assert isinstance(accept("a.py", b"x" * 100, max_bytes=100), SourceFile)


def test_binary_files_are_skipped():
    r = accept("logo.png", b"\x89PNG\r\n\x1a\n\x00\x00")
    assert isinstance(r, Skipped) and r.reason == "binary"


def test_invalid_utf8_is_skipped():
    r = accept("latin1.txt", "café".encode("latin-1"))
    assert isinstance(r, Skipped) and r.reason == "not valid UTF-8"


@pytest.mark.parametrize("data", [b"", b"   \n\t\n", b"\xef\xbb\xbf\n"])
def test_empty_files_are_skipped(data):
    r = accept("e.py", data)
    assert isinstance(r, Skipped) and r.reason == "empty"


def test_byte_order_mark_is_removed():
    f = accept("app/main.py", b"\xef\xbb\xbffrom fastapi import FastAPI\n")
    assert f.text == "from fastapi import FastAPI\n"


def test_windows_and_old_mac_line_endings_become_newlines():
    assert accept("a.py", b"a\r\nb\rc\n").text == "a\nb\nc\n"


def test_blob_sha_and_path_are_kept():
    f = accept("src/App.tsx", b"export function App() {}\n")
    assert (f.path, f.blob_sha) == ("src/App.tsx", BLOB)


@pytest.mark.parametrize("path,language,source", [
    ("app/main.py", "python", "code"), ("internal/charge/charge.go", "go", "code"), ("src/App.tsx", "tsx", "code"),
    ("src/index.ts", "typescript", "code"), ("main.tf", "hcl", "code"), ("Main.kt", "kotlin", "code"),
    ("build.gradle.kts", "kotlin", "code"), ("package.json", None, "code"), ("pyproject.toml", None, "code"),
    ("Dockerfile", None, "code"), ("README.md", None, "doc"), ("CONTRIBUTING", None, "doc"), ("notes.txt", None, "doc"),
    ("docs/guide.rst", None, "doc"), ("APP.PY", "python", "code"),
])
def test_language_and_source(path, language, source):
    f = accept(path, b"x\n")
    assert (f.language, f.source) == (language, source)


@pytest.mark.parametrize("path,md", [("README.md", True), ("a.markdown", True), ("a.txt", False), ("a.py", False)])
def test_is_markdown(path, md):
    assert accept(path, b"x\n").is_markdown is md


def test_max_bytes_property():
    assert FileFilter(max_bytes=10).max_bytes == 10
