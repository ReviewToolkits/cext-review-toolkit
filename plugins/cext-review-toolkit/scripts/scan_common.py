#!/usr/bin/env python3
"""Shared utilities for cext-review-toolkit analysis scripts.

Provides common infrastructure: project root detection, C file discovery,
API table loading, and AST helpers used across multiple scanner scripts.
"""

import json
import sys
from collections import Counter
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

try:
    import tree_sitter
    import tree_sitter_c
except ImportError:
    print(
        json.dumps(
            {
                "error": "tree-sitter not installed",
                "install": "pip install tree-sitter tree-sitter-c",
            }
        )
    )
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tree_sitter_utils import (
    get_node_text,
    get_declarator_name,
    C_EXTENSIONS,
    CPP_EXTENSIONS,
    ALL_SOURCE_EXTENSIONS,
    is_cpp_available,
    parse_bytes_for_file,
    extract_functions,
    parse_health,
)


EXCLUDE_DIRS = frozenset(
    {
        ".git",
        ".tox",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "build",
        "dist",
        ".eggs",
        "egg-info",
    }
)

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"

PYARG_PARSE_APIS = frozenset(
    {
        "PyArg_ParseTuple",
        "PyArg_ParseTupleAndKeywords",
        "PyArg_Parse",
        "PyArg_UnpackTuple",
        "PyArg_VaParse",
        "PyArg_VaParseTupleAndKeywords",
    }
)


def find_project_root(start: Path) -> Path:
    """Find project root by looking for common project markers."""
    current = start if start.is_dir() else start.parent
    for _ in range(20):
        for marker in (".git", "pyproject.toml", "setup.py", "setup.cfg"):
            if (current / marker).exists():
                return current
        parent = current.parent
        if parent == current:
            break
        current = parent
    return start if start.is_dir() else start.parent


def _get_source_extensions() -> frozenset[str]:
    """Return file extensions to scan (C only, or C+C++ if available)."""
    return ALL_SOURCE_EXTENSIONS if is_cpp_available() else C_EXTENSIONS


def discover_c_files(
    root: Path,
    *,
    max_files: int = 0,
    extensions: frozenset[str] | None = None,
) -> Generator[Path, None, None]:
    """Discover C/C++ source files under root, excluding common build dirs."""
    exts = extensions if extensions is not None else _get_source_extensions()
    count = 0
    if root.is_file():
        if root.suffix in exts:
            yield root
        return
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix not in exts:
            continue
        try:
            parts = set(p.relative_to(root).parts)
        except ValueError:
            continue
        if parts & EXCLUDE_DIRS:
            continue
        yield p
        count += 1
        if max_files and count >= max_files:
            return


def load_api_tables() -> dict:
    """Load API classification tables from the data directory."""
    path = _DATA_DIR / "api_tables.json"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"WARNING: Failed to load {path}: {e}", file=sys.stderr)
        print(
            json.dumps({"error": f"Failed to load api_tables.json: {e}"}),
            file=sys.stderr,
        )
        sys.exit(1)


HEADER_EXTENSIONS = frozenset({".h", ".hpp"})
NO_FUNCTIONS_PARSE_ERRORS_REASON = (
    "no functions found in a source file with parse errors; "
    "function-level checks were not run"
)


@dataclass
class SourceFile:
    """A source file that was read and parsed successfully."""

    path: Path
    rel: str
    source_bytes: bytes
    tree: tree_sitter.Tree
    functions: list[dict]
    health: dict


class ScanRun:
    """Shared bookkeeping and result envelope for the C/C++ scanners.

    Records what was analyzed, what was not and why, and which files did not
    parse cleanly, so a result with no findings cannot be mistaken for a
    complete one.

    ``analysis_status`` in the result is one of:

    - ``"complete"``: every discovered file was analyzed and nothing known to
      hide code from the scanner was found. This means complete within the
      scanner's supported scope; it is not proof that the code is safe.
    - ``"partial"``: some files were analyzed, but a structural problem means
      part of the code was not seen. See ``status_reasons``.
    - ``"failed"``: no file was analyzed.

    Only structural problems make a run partial: a file that was skipped
    (unreadable, parse exception, C++ without tree-sitter-cpp), ``max_files``
    truncation, a source file in which no functions were found despite parse
    errors, and a suspected merged function. Parse errors alone do not,
    because macros and preprocessor conditionals cause them in most real
    projects; they are reported in ``parse_health`` as warnings. Headers
    without functions are normal and are only listed in ``parse_health``.
    """

    def __init__(self, target: str, *, max_files: int = 0) -> None:
        self.target_path = Path(target).resolve()
        self.project_root = find_project_root(self.target_path)
        self.scan_root = (
            self.target_path if self.target_path.is_dir() else self.target_path.parent
        )
        self.max_files = max_files
        self.files_analyzed = 0
        self.functions_analyzed = 0
        self.skipped: list[dict] = []
        self._files_checked = 0
        self._parse_problems: list[dict] = []
        self._without_functions: list[str] = []
        self._merged: list[dict] = []
        self._truncated = False
        self._target_missing = not self.target_path.exists()

    def relative(self, path: Path) -> str:
        """Return *path* relative to the project root when possible."""
        try:
            return str(path.relative_to(self.project_root))
        except ValueError:
            return str(path)

    def skip(self, path: Path, reason: str) -> None:
        """Record a file that was not (fully) analyzed, with the reason."""
        self.skipped.append({"file": self.relative(path), "reason": reason})

    def mark_analyzed(self, source: SourceFile) -> None:
        """Count a file, and its functions, as analyzed."""
        self.files_analyzed += 1
        self.functions_analyzed += len(source.functions)

    def source_files(self) -> Generator[SourceFile, None, None]:
        """Yield each readable, parseable file and record its parse health.

        Files with no functions are yielded too, for scanners that can still
        use them. They are recorded here: a source file in which no function
        was found despite parse errors is skipped with a reason, and a header
        or error-free file is only listed in ``parse_health``.
        """
        if self._target_missing:
            self.skip(self.target_path, "target does not exist")
            return

        cpp_available = is_cpp_available()
        # Ask for one extra file to learn whether max_files left any out.
        limit = self.max_files + 1 if self.max_files > 0 else 0
        for index, path in enumerate(
            discover_c_files(
                self.scan_root, max_files=limit, extensions=ALL_SOURCE_EXTENSIONS
            )
        ):
            if self.max_files > 0 and index >= self.max_files:
                self._truncated = True
                return
            if path.suffix in CPP_EXTENSIONS and not cpp_available:
                self.skip(
                    path, "C++ file not analyzed: tree-sitter-cpp is not installed"
                )
                continue
            try:
                source_bytes = path.read_bytes()
            except OSError as e:
                self.skip(path, f"could not read file: {e}")
                continue
            try:
                tree = parse_bytes_for_file(source_bytes, path)
                functions = extract_functions(tree, source_bytes)
                health = parse_health(tree, source_bytes, functions)
            except Exception as e:  # one bad file must not hide the rest
                self.skip(path, f"could not parse file: {type(e).__name__}: {e}")
                continue

            rel = self.relative(path)
            self._files_checked += 1
            real_missing = (
                health["missing_nodes"] - health["missing_preprocessor_nodes"]
            )
            if health["error_nodes"] or real_missing:
                self._parse_problems.append({"file": rel, **health})
            if health["suspected_merged_functions"]:
                self._merged.append(
                    {"file": rel, "functions": health["suspected_merged_functions"]}
                )
            if not functions:
                if path.suffix not in HEADER_EXTENSIONS and health["error_nodes"]:
                    self.skip(path, NO_FUNCTIONS_PARSE_ERRORS_REASON)
                else:
                    self._without_functions.append(rel)
            yield SourceFile(path, rel, source_bytes, tree, functions, health)

    def _status(self) -> tuple[str, list[str]]:
        reasons: list[str] = []
        if self._target_missing:
            reasons.append("target does not exist")
        if self.skipped and not self._target_missing:
            reasons.append(f"{len(self.skipped)} file(s) skipped; see skipped_files")
        if self._merged:
            count = sum(len(m["functions"]) for m in self._merged)
            reasons.append(
                f"{count} suspected merged function(s) in {len(self._merged)} "
                "file(s); findings there may be attributed to the wrong function; "
                "see parse_health"
            )
        if self._truncated:
            reasons.append(
                f"max_files={self.max_files} reached; remaining files not scanned"
            )
        if not self.files_analyzed:
            if not reasons:
                if self._files_checked:
                    reasons.append("no functions found in any file")
                else:
                    reasons.append("no supported source files found")
            return "failed", reasons
        return ("partial" if reasons else "complete"), reasons

    def result(
        self,
        findings: list[dict],
        *,
        header: dict | None = None,
        counts: dict | None = None,
    ) -> dict:
        """Build the common JSON envelope.

        ``header`` and ``counts`` hold scanner-specific keys, placed after
        ``scan_root`` and after ``files_analyzed``.
        """
        status, reasons = self._status()
        return {
            "project_root": str(self.project_root),
            "scan_root": str(self.scan_root),
            **(header or {}),
            "analysis_status": status,
            "status_reasons": reasons,
            "functions_analyzed": self.functions_analyzed,
            "files_analyzed": self.files_analyzed,
            **(counts or {}),
            "findings": findings,
            "summary": {
                "total_findings": len(findings),
                "by_type": dict(Counter(f["type"] for f in findings)),
                "by_confidence": dict(Counter(f["confidence"] for f in findings)),
            },
            "skipped_files": self.skipped,
            "parse_health": {
                "files_checked": self._files_checked,
                "files_with_errors": self._parse_problems,
                "files_without_functions": self._without_functions,
                "suspected_merged_functions": self._merged,
            },
        }


def error_result(error: Exception) -> dict:
    """JSON payload for a scan that stopped on an unhandled error."""
    return {
        "error": str(error),
        "type": type(error).__name__,
        "analysis_status": "failed",
    }


def find_assigned_variable(call_node, source_bytes: bytes) -> str | None:
    """Find the variable a call result is assigned to."""
    node = call_node.parent
    while node:
        if node.type == "init_declarator":
            decl = node.child_by_field_name("declarator")
            if decl:
                return get_declarator_name(decl, source_bytes)
        if node.type == "assignment_expression":
            left = node.child_by_field_name("left")
            if left:
                return get_node_text(left, source_bytes)
        # Skip past macro wrappers (ALL_CAPS function calls that wrap assignments)
        if node.type == "call_expression":
            func = node.child_by_field_name("function")
            if func:
                func_text = get_node_text(func, source_bytes)
                if func_text.isupper():
                    node = node.parent
                    continue
        if node.type in ("expression_statement", "declaration", "compound_statement"):
            break
        node = node.parent
    return None


def deduplicate_findings(findings: list[dict]) -> list[dict]:
    """Deduplicate findings by (type, file, normalized detail).

    Groups findings that have the same type and file with similar
    detail text (after stripping line numbers and variable names).
    Keeps the first occurrence as canonical and adds duplicate_count
    and duplicate_locations fields.
    """
    import re as _re

    def _normalize_detail(detail: str) -> str:
        """Strip line numbers and variable names for grouping."""
        text = _re.sub(r"line \d+", "line N", detail)
        text = _re.sub(r"'[^']+?'", "'VAR'", text)
        return text

    groups: dict[tuple[str, str, str], list[dict]] = {}
    for f in findings:
        key = (
            f.get("type", ""),
            f.get("file", ""),
            _normalize_detail(f.get("detail", "")),
        )
        groups.setdefault(key, []).append(f)

    result = []
    for group in groups.values():
        canonical = group[0]
        if len(group) > 1:
            canonical["duplicate_count"] = len(group) - 1
            canonical["duplicate_locations"] = [
                {"file": d.get("file", ""), "line": d.get("line", 0)} for d in group[1:]
            ]
        result.append(canonical)
    return result


def extract_nearby_comments(
    source_bytes: bytes, tree, line: int, radius: int = 5
) -> list[str]:
    """Extract comments within ±radius lines of the given line.

    Uses Tree-sitter to find comment nodes. Returns list of comment
    text strings (stripped of comment markers).
    """
    comments = []
    min_line = max(0, line - radius - 1)  # 0-indexed
    max_line = line + radius - 1

    def _walk(node):
        if node.type == "comment":
            node_line = node.start_point[0]
            if min_line <= node_line <= max_line:
                text = source_bytes[node.start_byte : node.end_byte].decode(
                    "utf-8", errors="replace"
                )
                comments.append(text)
        for child in node.children:
            _walk(child)

    _walk(tree.root_node)
    return comments


_SAFETY_KEYWORDS = {
    "safety:",
    "safe because",
    "intentional",
    "by design",
    "cext-safe:",
    "nolint",
    "checked:",
    "correct because",
    "this is safe",
    "not a bug",
    "deliberately",
    "expected",
    "refcount safe",
    "borrowed ok",
    "gil held",
    "gil-held",
    "already locked",
    "already protected",
    "thread-safe",
}


def has_safety_annotation(comments: list[str]) -> bool:
    """Check if any comment contains a safety annotation keyword."""
    for comment in comments:
        lower = comment.lower()
        if any(kw in lower for kw in _SAFETY_KEYWORDS):
            return True
    return False


def is_in_region(offset: int, regions: list[tuple[int, int]]) -> bool:
    """Check if a byte offset falls within any of the given regions."""
    return any(start <= offset < end for start, end in regions)


def make_finding(
    finding_type: str,
    *,
    function: str = "",
    line: int = 0,
    classification: str,
    severity: str,
    confidence: str = "high",
    detail: str,
    **extra: object,
) -> dict:
    """Create a finding dict with consistent key naming.

    All scanners produce findings as dicts with a common structure.
    This helper ensures consistent keys and allows scanner-specific
    extra fields via **extra.
    """
    finding: dict = {
        "type": finding_type,
        "function": function,
        "line": line,
        "classification": classification,
        "severity": severity,
        "confidence": confidence,
        "detail": detail,
    }
    finding.update(extra)
    return finding


def is_suppressed_by_comment(
    source_bytes: bytes,
    tree,
    line: int,
    radius: int = 3,
) -> bool:
    """Check if a finding at the given line is suppressed by a nearby comment.

    Combines extract_nearby_comments + has_safety_annotation into a single
    call for use in scanner check functions.
    """
    comments = extract_nearby_comments(source_bytes, tree, line, radius)
    return has_safety_annotation(comments)


def parse_common_args(argv: list[str]) -> tuple[str, int]:
    """Parse common CLI arguments (path and --max-files).

    Returns (target_path, max_files).
    """
    max_files = 0
    positional: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--max-files" and i + 1 < len(argv):
            try:
                max_files = int(argv[i + 1])
            except ValueError:
                print(
                    json.dumps(
                        {
                            "error": f"--max-files requires an integer, got '{argv[i + 1]}'"
                        }
                    )
                )
                sys.exit(2)
            i += 2
        elif argv[i].startswith("--"):
            i += 1
        else:
            positional.append(argv[i])
            i += 1
    target = positional[0] if positional else "."
    return target, max_files
