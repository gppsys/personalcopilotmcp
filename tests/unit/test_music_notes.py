"""Music notes in Obsidian: monthly schedule with catch-up, user text kept, no churn."""

from __future__ import annotations

import time
from datetime import date, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from executive_copilot.services import music_index as mi
from executive_copilot.services.music_index import COCOA_EPOCH, MusicIndex, MusicIndexError
from executive_copilot.services.music_notes import (
    MARK_END,
    MARK_START,
    MusicNotes,
    build_music_notes,
    export_due,
    last_due,
    merge_note,
    next_due,
    note_name,
)

from .test_music_index import fake_tags, make_swinsian

if TYPE_CHECKING:
    from pathlib import Path


def test_due_day_is_the_29th_or_the_month_end() -> None:
    assert last_due(date(2027, 1, 29), 29) == date(2027, 1, 29)
    assert last_due(date(2027, 1, 28), 29) == date(2026, 12, 29)
    assert last_due(date(2027, 3, 5), 29) == date(2027, 2, 28)  # no 29 in February 2027
    assert last_due(date(2028, 3, 5), 29) == date(2028, 2, 29)
    assert next_due(date(2027, 1, 29), 29) == date(2027, 2, 28)
    assert next_due(date(2026, 12, 4), 29) == date(2026, 12, 29)


def test_a_missed_day_is_caught_up_on_the_next_check() -> None:
    assert export_due(date(2026, 12, 4), None, 29)  # never exported
    assert not export_due(date(2026, 12, 28), date(2026, 12, 4), 29)
    assert export_due(date(2026, 12, 29), date(2026, 12, 4), 29)
    assert export_due(date(2026, 12, 30), date(2026, 12, 4), 29)  # Mac off on the 29th
    assert export_due(date(2027, 1, 10), date(2026, 12, 4), 29)  # off for weeks
    assert not export_due(date(2026, 12, 31), date(2026, 12, 30), 29)


def test_merge_keeps_what_the_user_wrote_around_the_block() -> None:
    first = merge_note(None, {"tags": ["musica"]}, "# Pink Floyd\nv1")
    assert first.startswith("---\ntags:\n- musica\n---\n") and MARK_START in first
    edited = first.replace(MARK_START, "Mi intro\n\n" + MARK_START) + "\n## Mis notas\nVer en vivo en 1994.\n"
    again = merge_note(edited, {"tags": ["musica"]}, "# Pink Floyd\nv2")
    assert "v2" in again and "v1" not in again
    assert again.index("Mi intro") < again.index(MARK_START) < again.index(MARK_END) < again.index("Ver en vivo")
    # A note the user already had under that name stays below the block.
    assert merge_note("Mi texto", {}, "# X").endswith(f"{MARK_END}\n\nMi texto\n")


def test_note_names_are_linkable() -> None:
    assert note_name("AC/DC") == "AC-DC"
    assert note_name("Guns N' Roses: [Live] #1?") == "Guns N' Roses- -Live- -1-"
    assert note_name("  ...  ") == "Sin nombre"


@pytest.fixture
def notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MusicNotes:
    root = tmp_path / "M"
    for i in range(3):
        (root / "Soda").mkdir(parents=True, exist_ok=True)
        (root / f"Soda/Soda Stereo__Canción Animal__Track {i}__Rock__1990.flac").write_bytes(b"x")
    (root / "Jobim").mkdir()
    (root / "Jobim/Antonio Carlos Jobim__Wave__Wave__Bossa__1967.mp3").write_bytes(b"x")
    (root / "Various").mkdir()
    for i in range(3):
        (root / f"Various/Various Artists__Hits__Hit {i}__Pop__2001.mp3").write_bytes(b"x")
    monkeypatch.setattr(mi, "read_tags", fake_tags)
    index = MusicIndex([root], tmp_path / "m.db", ["mp3", "flac"])
    index.refresh()
    swinsian = tmp_path / "Library.sqlite"
    played = time.time() - 3600 - COCOA_EPOCH
    make_swinsian(swinsian, [
        {"path": str(p), "title": p.stem.split("__")[2], "artist": p.stem.split("__")[0],
         "album": p.stem.split("__")[1], "genre": "Rock", "playcount": 2, "lastplayed": played}
        for p in sorted((root / "Soda").iterdir())
    ])
    index.swinsian_db = swinsian
    index.sync_swinsian()
    vault = tmp_path / "vault"
    vault.mkdir()
    return MusicNotes(index, vault, "Personal/Música", day=29, min_tracks=3)


@pytest.mark.asyncio
async def test_export_writes_library_artists_and_month_then_only_when_due(notes: MusicNotes) -> None:
    today = date.today()
    stats = await notes.export(today=today)
    folder = notes.vault / "Personal/Música"
    assert stats["artists"] == 1  # Soda Stereo; Jobim has 1 track, "Various Artists" is skipped
    assert (folder / "Artistas/Soda Stereo.md").exists()
    assert not (folder / "Artistas/Various Artists.md").exists()
    library = (folder / "Biblioteca.md").read_text()
    assert "[[Personal/Música/Artistas/Soda Stereo|Soda Stereo]]" in library
    assert "Canción Animal" in (folder / "Artistas/Soda Stereo.md").read_text()

    month = folder / f"Escuchas/{today:%Y-%m}.md"
    text = month.read_text()
    assert "completo: false" in text and "[[Personal/Música/Artistas/Soda Stereo|Soda Stereo]] · 3" in text
    assert stats["months"] == [f"{today:%Y-%m}"]

    # Not due again until the next 29th; a forced run rewrites nothing that did not change.
    assert (await notes.export(today=today))["skipped"] is True
    again = await notes.export(force=True, today=today)
    assert again["written"] == 0 and again["unchanged"] == 3


@pytest.mark.asyncio
async def test_user_notes_survive_the_monthly_rewrite(notes: MusicNotes) -> None:
    await notes.export()
    path = notes.vault / "Personal/Música/Artistas/Soda Stereo.md"
    path.write_text(path.read_text() + "\n## Mis notas\nConcierto 2007.\n")
    await notes.export(force=True)
    assert "Concierto 2007." in path.read_text()


@pytest.mark.asyncio
async def test_closed_months_are_not_rewritten(notes: MusicNotes) -> None:
    await notes.export()
    month_note = notes.vault / f"Personal/Música/Escuchas/{date.today():%Y-%m}.md"
    later = date(date.today().year + 1, 1, 29)
    await notes.export(force=True, today=later)
    closed = month_note.read_text()
    assert "completo: true" in closed
    month_note.write_text(closed + "\nEditado a mano\n")
    await notes.export(force=True, today=later)
    assert "Editado a mano" in month_note.read_text()


@pytest.mark.asyncio
async def test_ai_comment_is_added_and_failures_are_ignored(notes: MusicNotes) -> None:
    class FakeAI:
        def __init__(self, fail: bool) -> None:
            self.fail, self.prompts = fail, []

        async def generate_text(self, request: Any) -> Any:
            self.prompts.append(request.input)
            if self.fail:
                raise RuntimeError("quota")
            return SimpleNamespace(text="Este mes fue de rock en español.")

    notes.ai = FakeAI(fail=True)
    await notes.export()
    month_note = notes.vault / f"Personal/Música/Escuchas/{date.today():%Y-%m}.md"
    assert "rock en español" not in month_note.read_text()
    notes.ai = FakeAI(fail=False)
    await notes.export(force=True)
    assert "Este mes fue de rock en español." in month_note.read_text()
    assert "Soda Stereo" in notes.ai.prompts[0]


@pytest.mark.asyncio
async def test_export_needs_the_vault(notes: MusicNotes, tmp_path: Path) -> None:
    notes.vault = tmp_path / "missing"
    with pytest.raises(MusicIndexError, match="vault not found"):
        await notes.export()


def test_status_reports_the_schedule(notes: MusicNotes) -> None:
    status = notes.status(today=date(2026, 12, 4))
    assert status["due"] is True and status["last_export"] is None
    notes.index.set_meta("obsidian_exported_on", "2026-12-04")
    notes.index.set_meta("obsidian_exported_at", datetime(2026, 12, 4, 10).timestamp())
    status = notes.status(today=date(2026, 12, 5))
    assert status["due"] is False and status["next_due"] == "2026-12-29"


def test_build_requires_folder_and_vault(tmp_path: Path) -> None:
    music = SimpleNamespace(enabled=True, library_paths=[str(tmp_path)], index_file=str(tmp_path / "m.db"),
                            extensions=["mp3"], swinsian_db=None, obsidian_folder=None, obsidian_day=29,
                            artist_min_tracks=10, use_ai=False)
    config = SimpleNamespace(music=music, obsidian=SimpleNamespace(enabled=True, vault_path=str(tmp_path)))
    with pytest.raises(MusicIndexError, match="obsidian_folder"):
        build_music_notes(config)
    music.obsidian_folder = "Música"
    config.obsidian.vault_path = None
    with pytest.raises(MusicIndexError, match="vault"):
        build_music_notes(config)
