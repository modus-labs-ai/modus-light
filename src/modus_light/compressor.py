"""
Modus Light — Zero-Cost Context Compressor
==========================================
Titans-inspired surprise filtering for routine logs and AST skeletonization
for Python source code — reducing context before any model call occurs.
"""

from __future__ import annotations

import ast
import re
from typing import List


class TitansSurpriseGate:
    """Scores log lines by novelty to strip routine noise while keeping errors."""

    ROUTINE_RE = re.compile(
        r"^(?:ok|done|clean|up to date|no changes|already exists|success|\d+\s+passed.*)$",
        re.IGNORECASE,
    )
    NOVEL_RE = re.compile(
        r"(?:error|exception|traceback|failed|fatal|critical|refused|denied|warning|class\s+|def\s+)",
        re.IGNORECASE,
    )

    def __init__(self, low_threshold: float = 0.25):
        self.low_threshold = low_threshold

    def score_line(self, line: str) -> float:
        cleaned = line.strip()
        if not cleaned:
            return 0.0
        if self.ROUTINE_RE.match(cleaned):
            return 0.1
        novel_hits = len(self.NOVEL_RE.findall(cleaned))
        words = cleaned.split()
        unique_ratio = len(set(words)) / max(len(words), 1)
        score = min(1.0, (novel_hits * 0.35) + (unique_ratio * 0.4))
        return score

    def compress_logs(self, text: str, max_lines: int = 80) -> str:
        """Deduplicates lines and drops low-surprise boilerplate unless errors are absent."""
        seen = set()
        kept: List[str] = []
        raw_words = len(text.split())

        for line in text.splitlines():
            key = line.strip()
            if not key or key in seen:
                continue
            seen.add(key)
            if self.score_line(key) >= self.low_threshold or self.NOVEL_RE.search(key):
                kept.append(line)
            if len(kept) >= max_lines:
                break

        if not kept and text.strip():
            return f"[compressed: routine output, {raw_words} words -> ok]"
        return "\n".join(kept)


class ASTSkeletonizer:
    """Parses Python source into compact class/function signature skeletons."""

    @staticmethod
    def compress_python(source: str) -> str:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return "\n".join(
                line
                for line in source.splitlines()
                if line.strip().startswith(("import ", "from ", "class ", "def ", "async def "))
            )

        out: List[str] = []
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                out.append(ast.unparse(node))
            elif isinstance(node, ast.ClassDef):
                out.append(f"class {node.name}:")
                doc = ast.get_docstring(node)
                if doc:
                    out.append(f'    """{doc.splitlines()[0]}"""')
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        prefix = "async def" if isinstance(item, ast.AsyncFunctionDef) else "def"
                        args = [a.arg for a in item.args.args]
                        out.append(f"    {prefix} {item.name}({', '.join(args)}): ...")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                args = [a.arg for a in node.args.args]
                out.append(f"{prefix} {node.name}({', '.join(args)}): ...")
        return "\n".join(out)
