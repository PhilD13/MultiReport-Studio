"""
src/utils/docs_manager.py
Scans and parses Markdown documentation files from /app/docs and /config/docs.
Caches full document content in memory for millisecond full-text search.
"""

import os
import re
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional

logger = logging.getLogger("multireport.docs")

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class DocsManager:
    """Discovers, parses, and loads Markdown documents."""

    @classmethod
    def get_search_paths(cls) -> List[Path]:
        """Resolves documentation directories across container and local paths."""
        paths = []
        # Primary shipped docs
        if Path("/app/docs").exists():
            paths.append(Path("/app/docs"))
        elif (PROJECT_ROOT / "docs").exists():
            paths.append(PROJECT_ROOT / "docs")

        # Custom user runbooks/docs in persistent config
        if Path("/config/docs").exists():
            paths.append(Path("/config/docs"))
        elif (PROJECT_ROOT / "config" / "docs").exists():
            paths.append(PROJECT_ROOT / "config" / "docs")

        return paths

    @classmethod
    def list_documents(cls) -> List[Dict[str, Any]]:
        """
        Scans all documentation directories and returns a sorted list
        of documents with extracted titles, summaries, and full text for search.
        """
        documents: List[Dict[str, Any]] = []
        seen_filenames = set()

        for d_path in cls.get_search_paths():
            if not d_path.exists():
                continue

            for f in sorted(d_path.glob("*.md")):
                if f.name in seen_filenames:
                    continue
                seen_filenames.add(f.name)

                title = f.stem.replace("_", " ").title()
                summary = ""
                content = ""

                try:
                    content = f.read_text(encoding="utf-8", errors="replace")
                    for line in content.splitlines():
                        line_s = line.strip()
                        if line_s.startswith("# "):
                            title = line_s[2:].strip()
                            break
                        elif line_s and not summary and not line_s.startswith("#"):
                            summary = line_s[:120]
                except Exception as e:
                    logger.warning(f"Error reading doc {f.name}: {e}")

                documents.append(
                    {
                        "id": f.stem,
                        "filename": f.name,
                        "title": title,
                        "path": str(f),
                        "summary": summary,
                        "content": content,
                        "is_custom": "config" in str(f),
                    }
                )

        # Sort naturally by filename (e.g. 01_..., 02_...)
        documents.sort(key=lambda x: x["filename"])
        return documents

    @classmethod
    def get_document_content(cls, filename: str) -> Optional[str]:
        """Reads the full Markdown text for a requested document."""
        for d_path in cls.get_search_paths():
            target = d_path / filename
            if target.exists() and target.is_file():
                try:
                    return target.read_text(encoding="utf-8", errors="replace")
                except Exception as e:
                    logger.error(f"Error reading doc {filename}: {e}")
                    return f"# Error\nCould not load document: {e}"
        return None
