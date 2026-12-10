"""Decide whether a file from git goes into the index, and turn its bytes into clean text.

Skipped, with a reason that ends up in the ingest report: deny-listed or security-restricted paths (policy.toml),
licence boilerplate (LICENSE, COPYING, NOTICE), binaries, files over the size limit, and text that is not valid
UTF-8. A UTF-8 byte-order mark is removed (every RW-AMER-PROD-TEST file starts with one), and Windows line
endings are normalised to "\\n".
"""
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..control import policy

# extension -> (tree-sitter language or None, source)
LANGUAGES = {
    ".py": "python", ".go": "go", ".ts": "typescript", ".tsx": "tsx", ".js": "javascript", ".jsx": "javascript",
    ".mjs": "javascript", ".kt": "kotlin", ".kts": "kotlin", ".tf": "hcl", ".hcl": "hcl", ".java": "java",
    ".cs": "csharp", ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp", ".rs": "rust",
}
DOC_EXTENSIONS = {".md", ".markdown", ".rst", ".txt", ""}  # "" = README, LICENSE, CODEOWNERS ...
CODE_FILE_NAMES = {"Dockerfile", "Makefile", "Jenkinsfile"}
# Legal text answers no engineering question but scores well on generic queries and filled agents' context blocks.
BOILERPLATE_STEMS = {"license", "licence", "copying", "notice"}


@dataclass(frozen=True)
class SourceFile:
    path: str
    text: str
    blob_sha: str
    language: str | None  # tree-sitter language name, None for plain text
    source: str           # "code" or "doc"; "design" for approved design docs (designs.py)

    @property
    def is_markdown(self) -> bool:
        return PurePosixPath(self.path).suffix.lower() in (".md", ".markdown")


@dataclass(frozen=True)
class Skipped:
    path: str
    reason: str


class FileFilter:
    def __init__(self, max_bytes: int = 512 * 1024, index_restricted: bool = False):
        self._max_bytes = max_bytes
        self._index_restricted = index_restricted

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def accept(self, path: str, blob_sha: str, data: bytes) -> SourceFile | Skipped:
        pol = policy.rules()["paths"]
        if policy.matches(path, pol["deny"]):
            return Skipped(path, "deny-listed by policy.toml")
        if policy.matches(path, pol["restricted"]) and not self._index_restricted:
            return Skipped(path, "security-restricted by policy.toml (not indexed in the demo)")
        p = PurePosixPath(path)
        if p.stem.lower() in BOILERPLATE_STEMS and p.suffix.lower() in DOC_EXTENSIONS:
            return Skipped(path, "license boilerplate")
        if len(data) > self._max_bytes:
            return Skipped(path, f"larger than {self._max_bytes} bytes")
        if b"\0" in data[:8192]:
            return Skipped(path, "binary")
        try:
            text = data.decode("utf-8-sig")  # -sig removes a leading byte-order mark
        except UnicodeDecodeError:
            return Skipped(path, "not valid UTF-8")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not text.strip():
            return Skipped(path, "empty")
        ext = p.suffix.lower()
        language = LANGUAGES.get(ext)
        is_doc = language is None and ext in DOC_EXTENSIONS and p.name not in CODE_FILE_NAMES
        return SourceFile(path, text, blob_sha, language, "doc" if is_doc else "code")
