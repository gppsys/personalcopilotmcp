"""Music index: tags read-only, incremental refresh, Swinsian play history, queries."""

from __future__ import annotations

import sqlite3
import time
import unicodedata
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from executive_copilot.services import music_index as mi
from executive_copilot.services.music_index import (
    COCOA_EPOCH,
    MusicIndex,
    MusicIndexError,
    build_music_index,
    music_fts_query,
    read_tags,
)

if TYPE_CHECKING:
    from pathlib import Path


def make_flac(path: Path, **tags: str) -> None:
    """A tagged FLAC with no audio frames: enough for mutagen to read tags and stream info."""
    from mutagen.flac import FLAC

    sample_rate, channels, bits, samples = 44100, 2, 16, 44100 * 200
    packed = (sample_rate << 44) | ((channels - 1) << 41) | ((bits - 1) << 36) | samples
    streaminfo = (4096).to_bytes(2, "big") * 2 + b"\0" * 6 + packed.to_bytes(8, "big") + b"\0" * 16
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + streaminfo)
    audio = FLAC(path)
    for key, value in tags.items():
        audio[key] = value.split("|")
    audio.save()


def fake_tags(path: Path) -> dict[str, Any]:
    """Tags from the file name: "<artist>__<album>__<title>__<genre>__<year>.flac"."""
    artist, album, title, genre, year = path.stem.split("__")
    return {
        "title": title, "artist": artist, "album": album, "albumartist": artist, "genre": genre,
        "year": int(year), "track_no": 1, "duration": 180.0, "format": path.suffix[1:],
        "lossless": 1 if path.suffix == ".flac" else 0, "bitrate": 320, "sample_rate": 44100, "bit_depth": 16,
    }


def make_swinsian(path: Path, tracks: list[dict[str, Any]]) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE track (track_id INTEGER PRIMARY KEY, path TEXT, title TEXT, artist TEXT, album TEXT, "
        "genre TEXT, length FLOAT, playcount INTEGER, lastplayed FLOAT, rating INTEGER, dateadded FLOAT);"
        "CREATE TABLE playlist (playlist_id INTEGER PRIMARY KEY, name TEXT, folder INTEGER);"
        "CREATE TABLE playlisttrack (id INTEGER PRIMARY KEY, playlist_id INTEGER, track_id INTEGER, tindex INTEGER);"
    )
    for i, t in enumerate(tracks, 1):
        conn.execute(
            "INSERT INTO track VALUES (?, ?, ?, ?, ?, ?, 180, ?, ?, ?, ?)",
            (i, t["path"], t.get("title"), t.get("artist"), t.get("album"), t.get("genre"),
             t.get("playcount", 0), t.get("lastplayed"), t.get("rating", 0), None),
        )
    conn.execute("INSERT INTO playlist VALUES (1, 'Para correr', 0)")
    conn.execute("INSERT INTO playlisttrack VALUES (1, 1, 1, 0)")
    conn.commit()
    conn.close()


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[MusicIndex, Path]:
    root = tmp_path / "Music"
    (root / "Soda Stereo").mkdir(parents=True)
    (root / "Jobim").mkdir()
    for name in (
        "Soda Stereo/Soda Stereo__Canción Animal__De Música Ligera__Rock en español__1990.flac",
        "Soda Stereo/Soda Stereo__Canción Animal__Un Millón de Años Luz__Rock en español__1990.flac",
        "Jobim/Antonio Carlos Jobim__Wave__Wave__Bossa Nova__1967.mp3",
    ):
        (root / name).write_bytes(b"x")
    (root / "cover.jpg").write_bytes(b"x")
    (root / ".hidden.mp3").write_bytes(b"x")
    monkeypatch.setattr(mi, "read_tags", fake_tags)
    return MusicIndex([root], tmp_path / "music.db", ["mp3", "flac"]), root


def test_read_tags_from_a_real_flac(tmp_path: Path) -> None:
    path = tmp_path / "song.flac"
    make_flac(path, title="Angel", artist="Massive Attack", album="Mezzanine",
              date="1998-04-20", tracknumber="1/11", genre="Trip-Hop|Electronic", organization="Virgin")
    tags = read_tags(path)
    assert tags["title"] == "Angel"
    assert tags["year"] == 1998 and tags["track_no"] == 1
    assert tags["genre"] == "Trip-Hop; Electronic"
    assert tags["label"] == "Virgin"
    assert tags["lossless"] == 1 and tags["bit_depth"] == 16 and tags["sample_rate"] == 44100
    assert round(tags["duration"]) == 200
    assert mi.fmt_quality(tags | {"codec": None}) == "flac 16/44.1"


def test_nul_separated_tag_values_are_split() -> None:
    assert mi._text(["Dave Brubeck Trio\x00"]) == "Dave Brubeck Trio"
    assert mi._text("Rock\x00Pop") == "Rock; Pop"


def test_fts_query_keeps_band_names_with_stopwords() -> None:
    assert music_fts_query("The The") == '"the"* AND "the"*'
    assert music_fts_query("Canción!") == '"cancion"*'


def test_refresh_is_incremental_and_never_drops_the_index_on_an_empty_mount(
    library: tuple[MusicIndex, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    index, root = library
    assert index.refresh() == {"files": 3, "added": 3, "updated": 0, "removed": 0, "errors": 0}

    calls: list[Path] = []
    monkeypatch.setattr(mi, "read_tags", lambda p: calls.append(p) or fake_tags(p))
    assert index.refresh()["added"] == 0 and calls == []

    wave = root / "Jobim/Antonio Carlos Jobim__Wave__Wave__Bossa Nova__1967.mp3"
    wave.write_bytes(b"longer")
    first = next((root / "Soda Stereo").iterdir())
    first.unlink()
    stats = index.refresh()
    assert (stats["updated"], stats["removed"]) == (1, 1) and calls == [wave]

    for path in root.rglob("*.*"):
        path.unlink()
    with pytest.raises(MusicIndexError, match="empty or not mounted"):
        index.refresh()
    assert index.overview()["tracks"] == 2


def test_unreadable_file_is_indexed_by_name(library: tuple[MusicIndex, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    index, _ = library

    def broken(path: Path) -> dict[str, Any]:
        raise ValueError("bad header")

    monkeypatch.setattr(mi, "read_tags", broken)
    assert index.refresh()["errors"] == 3
    assert index.overview()["tracks_without_tags"] == 3
    assert index.search("Millón")["matched_tracks"] == 1  # found by its file name


def test_missing_library_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(MusicIndexError, match="not found"):
        MusicIndex([tmp_path / "nope"], tmp_path / "m.db", ["mp3"]).refresh()


def test_search_filters_groups_and_sorts(library: tuple[MusicIndex, Path]) -> None:
    index, _ = library
    index.refresh()
    assert index.search("cancion animal")["matched_tracks"] == 2  # accents ignored
    assert index.search("soda", lossless=False)["matched_tracks"] == 0
    assert [r["title"] for r in index.search(genre="bossa")["results"]] == ["Wave"]
    assert index.search(year_from=1980, year_to=1995)["matched_tracks"] == 2
    albums = index.search(group="album")["results"]
    assert {(a["album"], a["tracks"]) for a in albums} == {("Canción Animal", 2), ("Wave", 1)}
    artists = index.search("rock", group="artist")["results"]
    assert artists == [{"artist": "Soda Stereo", "albums": 1, "tracks": 2, "genre": "Rock en español", "years": 1990}]
    assert index.search(limit=500)["matched_tracks"] == 3


def test_detail_album_and_artist(library: tuple[MusicIndex, Path]) -> None:
    index, _ = library
    index.refresh()
    album = index.detail(album="cancion animal")
    assert album["artist"] == "Soda Stereo" and len(album["tracks"]) == 2
    assert album["fmt"] == "flac 16/44.1"
    artist = index.detail(artist="jobim")
    assert artist["artist"] == "Antonio Carlos Jobim" and artist["albums"][0]["album"] == "Wave"
    assert "error" in index.detail(artist="Metallica")
    with pytest.raises(MusicIndexError):
        index.detail()


def test_swinsian_counts_become_dated_history(library: tuple[MusicIndex, Path], tmp_path: Path) -> None:
    index, root = library
    index.refresh()
    soda = sorted((root / "Soda Stereo").iterdir())
    wave = root / "Jobim/Antonio Carlos Jobim__Wave__Wave__Bossa Nova__1967.mp3"
    yesterday = time.time() - 86400 - COCOA_EPOCH
    tracks = [
        # Swinsian may store decomposed (NFD) paths: they must still match the files.
        {"path": unicodedata.normalize("NFD", str(soda[0])), "title": "De Música Ligera", "artist": "Soda Stereo",
         "album": "Canción Animal", "genre": "Rock", "playcount": 5, "lastplayed": yesterday, "rating": 5},
        {"path": str(soda[1]), "title": "Un Millón", "artist": "Soda Stereo", "playcount": 0},
        {"path": str(wave), "title": "Wave", "artist": "Antonio Carlos Jobim", "playcount": 0},
    ]
    db = tmp_path / "Library.sqlite"
    make_swinsian(db, tracks)
    index.swinsian_db = db

    stats = index.sync_swinsian()
    assert stats["new_plays"] == 0 and stats["playlists"] == 1
    overview = index.overview()
    assert overview["plays_total"] == 5 and overview["playlists"] == {"Para correr": 1}
    assert index.search(min_rating=4)["results"][0]["title"] == "De Música Ligera"
    assert index.search(playlist="correr")["matched_tracks"] == 1
    assert index.search(played=False)["matched_tracks"] == 2

    # Only the last play of the first sync has a date; nothing counts as "new".
    first = index.history(days=7)
    assert first["plays"] == 1 and first.get("new_artists") is None and "note" in first

    # Next sync: two more plays of the Soda song, a first play of Jobim.
    tracks[0]["playcount"] = 7
    tracks[2].update(playcount=1, lastplayed=time.time() - COCOA_EPOCH)
    db.unlink()
    make_swinsian(db, tracks)
    assert index.sync_swinsian()["new_plays"] == 3
    history = index.history(days=1)
    assert history["plays"] == 3
    assert history["top_artist"][0] == {"name": "Soda Stereo", "plays": 2, "min": 6}
    assert history["new_artists"] == ["Antonio Carlos Jobim"]
    assert index.history(days=1, by="day")["days"][0]["plays"] == 3
    assert index.detail(artist="soda")["plays"] == 7

    # An unchanged sync records nothing.
    assert index.sync_swinsian()["new_plays"] == 0


def test_history_needs_swinsian(library: tuple[MusicIndex, Path]) -> None:
    index, _ = library
    index.refresh()
    with pytest.raises(MusicIndexError, match="No listening history"):
        index.history()
    with pytest.raises(MusicIndexError, match="YYYY-MM-DD"):
        index.swinsian_db = None
        index._connect().execute("INSERT INTO meta VALUES ('history_since', '0')").connection.commit()
        index.history(from_date="ayer")


def test_build_requires_enabled_and_paths(tmp_path: Path) -> None:
    off = SimpleNamespace(music=SimpleNamespace(enabled=False))
    with pytest.raises(MusicIndexError, match="disabled"):
        build_music_index(off)
    no_paths = SimpleNamespace(music=SimpleNamespace(enabled=True, library_paths=[]))
    with pytest.raises(MusicIndexError, match="library_paths"):
        build_music_index(no_paths)
