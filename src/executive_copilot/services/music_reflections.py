"""The user's own reflection notes, read locally to link them with the music.

Reflections are the notes whose frontmatter says ``type: reflection`` (or
``reflexion``, or tag ``reflexion``/``reflection``) in the configured folders.
They are read from disk here only to:

- link a composer, artist or period to the notes that mention it (plain text
  matching, nothing leaves the machine), and
- list the notes' TITLES, the only thing a model ever receives about them.

Folders and exclusions (personality assessments, questionnaires…) come from
``music.reflection_folders`` and ``music.reflection_exclude``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import TYPE_CHECKING

import yaml

from executive_copilot.logging import get_logger
from executive_copilot.services.music_index import norm

if TYPE_CHECKING:
    from pathlib import Path

logger = get_logger(__name__)

KINDS = {"reflection", "reflexion", "reflexión"}
LINK_KINDS = KINDS | {"personal"}  # the user's own notes (e.g. their music note) can be linked, but are not "themes"
SKIP_DIRS = {".obsidian", ".trash", ".git"}
MAX_CHARS = 60_000  # per note: reflections are short; this only guards against a stray huge file
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


@dataclass(frozen=True)
class Reflection:
    title: str  # file name without .md: what a [[wikilink]] uses
    kind: str  # "reflection" (its title may reach a model) or "personal" (only linked, locally)
    path: str  # vault-relative, with .md
    text: str  # normalized (lowercase, no accents or punctuation) for matching
    mtime: float


def _normalized(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", norm(text)).strip() + " "


def _kind(frontmatter: dict[str, object]) -> str | None:
    kinds = {str(frontmatter.get(k, "")).strip().lower() for k in ("type", "tipo")}
    tags = frontmatter.get("tags") or []
    listed = [tags] if isinstance(tags, str) else (tags if isinstance(tags, list) else [])
    kinds |= {str(t).strip().lower().lstrip("#") for t in listed}
    if kinds & KINDS:
        return "reflection"
    return "personal" if kinds & LINK_KINDS else None


def scan_reflections(vault: Path, folders: list[str], exclude: list[str], skip: str | None = None) -> list[Reflection]:
    """Reflection and personal notes under ``folders`` (vault-relative), newest first; ``skip`` is a folder to ignore."""
    found: list[Reflection] = []
    for folder in folders:
        base = vault / folder.strip("/")
        if not base.is_dir():
            continue
        for path in base.rglob("*.md"):
            rel = path.relative_to(vault).as_posix()
            if any(part in SKIP_DIRS or part.startswith(".") for part in path.relative_to(vault).parts):
                continue
            if (skip and rel.startswith(skip.strip("/") + "/")) or any(fnmatch(rel, pattern) for pattern in exclude):
                continue
            try:
                text = path.read_text(encoding="utf-8")[:MAX_CHARS]
            except (OSError, UnicodeDecodeError):
                continue
            header = FRONTMATTER.match(text)
            try:
                frontmatter = (yaml.safe_load(header.group(1)) if header else None) or {}
            except yaml.YAMLError:
                frontmatter = {}
            kind = _kind(frontmatter) if isinstance(frontmatter, dict) else None
            if kind is None:
                continue
            found.append(Reflection(path.stem, kind, rel, _normalized(path.stem + " " + text[header.end() if header else 0 :]), path.stat().st_mtime))
    return sorted(found, key=lambda r: -r.mtime)


def terms_for(name: str) -> list[str]:
    """Search terms for a person's name: the full name and a surname long enough to be meaningful."""
    words = _normalized(name).split()
    terms = [" ".join(words)] if words else []
    if len(words) > 1 and len(words[-1]) >= 4:
        terms.append(words[-1])
    return terms


def related(reflections: list[Reflection], terms: list[str], limit: int = 3) -> list[Reflection]:
    """The notes that mention any of the terms most, title mentions weighing more."""
    scored = []
    for note in reflections:
        score = 0
        for term in terms:
            needle = f" {term.strip()} "
            score += note.text.count(needle) + (5 if needle in _normalized(note.title) else 0)
        if score:
            scored.append((score, note))
    scored.sort(key=lambda item: (-item[0], -item[1].mtime))
    return [note for _, note in scored[:limit]]
