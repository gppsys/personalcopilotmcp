"""Local music library for assistants: file tags and listening history, read-only.

Music files are never written, moved or renamed: tags are read with mutagen
and stored in a local SQLite index (``music_index.db``), incremental by
mtime/size like the vault index. Assistants query it through compact tools
(overview, search, artist/album detail, listening history) instead of
receiving the catalogue.

Swinsian keeps only a play count and a last-played date per track. Every sync
compares its counts with the previous ones and stores the difference as dated
plays, so the history grows from the first sync on. The first sync turns each
track's existing count into one dated play (its last-played date) plus the rest
undated: they count in totals but not in date ranges.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from executive_copilot.logging import get_logger

logger = get_logger(__name__)

COCOA_EPOCH = 978_307_200.0  # 2001-01-01 UTC, Swinsian's date origin
LOSSLESS_FORMATS = {"flac", "aiff", "aif", "wav", "ape", "wv", "alac"}
BATCH = 400
MAX_TEXT = 300
MAX_LIMIT = 50

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE, mtime REAL, size INTEGER, folder TEXT,
    title TEXT, artist TEXT, album TEXT, albumartist TEXT, genre TEXT, composer TEXT,
    year INTEGER, track_no INTEGER, disc_no INTEGER, duration REAL,
    format TEXT, codec TEXT, bitrate INTEGER, sample_rate INTEGER, bit_depth INTEGER,
    channels INTEGER, lossless INTEGER, label TEXT, compilation INTEGER,
    added_at REAL, plays INTEGER NOT NULL DEFAULT 0, last_played REAL, rating REAL,
    tag_error TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
    title, artist, album, albumartist, genre, composer, folder,
    tokenize = "unicode61 remove_diacritics 2"
);
CREATE TABLE IF NOT EXISTS swinsian_counts (path TEXT PRIMARY KEY, playcount INTEGER, last_played REAL);
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY, path TEXT, played_at REAL, count INTEGER NOT NULL, source TEXT,
    title TEXT, artist TEXT, album TEXT, genre TEXT, duration REAL
);
CREATE INDEX IF NOT EXISTS plays_at ON plays(played_at);
CREATE TABLE IF NOT EXISTS playlists (name TEXT, position INTEGER, path TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS profiles (
    qid TEXT PRIMARY KEY, key TEXT, name TEXT, description TEXT, kind TEXT, is_composer INTEGER,
    born INTEGER, died INTEGER, countries TEXT, instruments TEXT, movements TEXT,
    summary TEXT, summary_lang TEXT, url TEXT, fetched_at REAL
);
CREATE INDEX IF NOT EXISTS profiles_key ON profiles(key);
CREATE TABLE IF NOT EXISTS profile_names (name_key TEXT PRIMARY KEY, qid TEXT, confidence TEXT, checked_at REAL);
CREATE TABLE IF NOT EXISTS wikidata_labels (qid TEXT PRIMARY KEY, label TEXT);
CREATE TABLE IF NOT EXISTS connections (qid TEXT PRIMARY KEY, fingerprint TEXT, text TEXT, created_at REAL);
"""

TRACK_FIELDS = (
    "mtime", "size", "folder", "title", "artist", "album", "albumartist", "genre", "composer",
    "year", "track_no", "disc_no", "duration", "format", "codec", "bitrate", "sample_rate",
    "bit_depth", "channels", "lossless", "label", "compilation", "added_at", "tag_error",
)
FTS_FIELDS = ("title", "artist", "album", "albumartist", "genre", "composer", "folder")

# Tag keys tried in order: mutagen "easy" names, Vorbis variants, raw ID3 frames (AIFF/WAV).
TAG_KEYS: dict[str, tuple[str, ...]] = {
    "title": ("title", "TIT2"),
    "artist": ("artist", "TPE1"),
    "album": ("album", "TALB"),
    "albumartist": ("albumartist", "album artist", "album_artist", "TPE2"),
    "genre": ("genre", "TCON"),
    "composer": ("composer", "TCOM"),
    "date": ("originaldate", "original date", "date", "year", "TDOR", "TDRC", "TYER"),
    "track_no": ("tracknumber", "TRCK"),
    "disc_no": ("discnumber", "TPOS"),
    "label": ("organization", "label", "publisher", "TPUB"),
    "compilation": ("compilation", "TCMP"),
}

SORTS = {
    "artist": "lower(coalesce(albumartist, artist)), year, lower(album), disc_no, track_no",
    "plays": "plays DESC, last_played DESC",
    "recent": "last_played IS NULL, last_played DESC",
    "added": "added_at IS NULL, added_at DESC",
    "year": "year IS NULL, year, lower(album)",
    "newest": "year IS NULL, year DESC, lower(album)",
    "random": "random()",
}


class MusicIndexError(ValueError):
    """The library or Swinsian cannot be read; the message is safe to show."""


def norm(text: Any) -> str:
    """Lowercase without accents, for case/accent-insensitive matching."""
    if text is None:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def path_key(path: str | Path) -> str:
    """Paths compared in NFC: macOS file names and Swinsian may differ in normalization."""
    return unicodedata.normalize("NFC", str(path))


def music_fts_query(query: str) -> str:
    """FTS5 query: every word prefix-matched. No stopwords: "The The" and "Los Lobos" are names."""
    words = re.findall(r"\w+", norm(query))
    return " AND ".join(f'"{w}"*' for w in words)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "genres"):  # ID3 TCON: resolves "(17)" style genres
        value = value.genres
    elif hasattr(value, "text"):
        value = value.text
    values = value if isinstance(value, list | tuple) else [value]
    # ID3v2.4 and some taggers separate multiple values with NUL characters.
    parts = [part.strip() for v in values for part in str(v).split("\x00") if part.strip()]
    return "; ".join(dict.fromkeys(parts))[:MAX_TEXT] or None


def _number(value: str | None) -> int | None:
    match = re.match(r"\s*(\d+)", value or "")
    return int(match.group(1)) if match else None


def _year(value: str | None) -> int | None:
    match = re.search(r"\b(1[89]\d\d|20\d\d)\b", value or "")
    return int(match.group(1)) if match else None


def read_tags(path: Path) -> dict[str, Any]:
    """Tags and stream info of one file. Opens it read-only; never writes."""
    import mutagen

    audio = mutagen.File(path, easy=True)
    if audio is None:
        raise ValueError("unsupported format")
    tags = audio.tags or {}

    def get(field: str) -> str | None:
        for key in TAG_KEYS[field]:
            try:
                value = tags.get(key)
            except Exception:
                value = None
            text = _text(value)
            if text:
                return text
        return None

    info = audio.info
    fmt = path.suffix.lower().lstrip(".")
    codec = getattr(info, "codec", None)
    codec = str(codec) if codec else None
    bitrate = getattr(info, "bitrate", None)
    compilation = get("compilation")
    return {
        "title": get("title") or path.stem,
        "artist": get("artist"),
        "album": get("album"),
        "albumartist": get("albumartist"),
        "genre": get("genre"),
        "composer": get("composer"),
        "year": _year(get("date")),
        "track_no": _number(get("track_no")),
        "disc_no": _number(get("disc_no")),
        "label": get("label"),
        "compilation": 1 if compilation and compilation.strip() not in {"0", "false"} else 0,
        "duration": round(float(getattr(info, "length", 0) or 0), 2) or None,
        "format": fmt,
        "codec": codec,
        "bitrate": int(bitrate / 1000) if bitrate else None,
        "sample_rate": getattr(info, "sample_rate", None) or None,
        "bit_depth": getattr(info, "bits_per_sample", None) or None,
        "channels": getattr(info, "channels", None) or None,
        "lossless": 1 if fmt in LOSSLESS_FORMATS or (codec or "").lower().startswith("alac") else 0,
    }


def fmt_duration(seconds: float | None) -> str | None:
    if not seconds:
        return None
    minutes, sec = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{sec:02d}" if hours else f"{minutes}:{sec:02d}"


def fmt_quality(row: Any) -> str:
    """Short technical description: "flac 24/96", "mp3 320k", "m4a alac 16/44.1"."""
    fmt = row["format"] or "?"
    codec = (row["codec"] or "").lower()
    if codec.startswith("alac"):
        fmt += " alac"
    elif codec.startswith("mp4a"):
        fmt += " aac"
    if row["lossless"]:
        rate = row["sample_rate"]
        khz = f"{rate / 1000:g}" if rate else "?"
        return f"{fmt} {row['bit_depth'] or '?'}/{khz}"
    return f"{fmt} {row['bitrate']}k" if row["bitrate"] else fmt


def _day(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts).date().isoformat() if ts else None


def _compact(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if v not in (None, "", 0, [])}


class MusicIndex:
    """Incremental index of music file tags plus Swinsian play counts and history."""

    def __init__(self, roots: list[Path], db_path: Path, extensions: list[str], swinsian_db: Path | None = None) -> None:
        self.roots = roots
        self.db_path = db_path
        self.extensions = {e.lower().lstrip(".") for e in extensions}
        self.swinsian_db = swinsian_db

    # --- storage ------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        conn.create_function("norm", 1, norm, deterministic=True)
        return conn

    def connect(self) -> sqlite3.Connection:
        """Connection to the index (rows as sqlite3.Row, ``norm()`` available in SQL)."""
        return self._connect()

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            return self._meta(conn, key)

    def set_meta(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            self._set_meta(conn, key, value)

    @staticmethod
    def _meta(conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))

    # --- files --------------------------------------------------------------

    def _files_on_disk(self) -> dict[str, tuple[Path, float, int, str]]:
        found: dict[str, tuple[Path, float, int, str]] = {}
        for root in self.roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for name in filenames:
                    if name.startswith(".") or name.rsplit(".", 1)[-1].lower() not in self.extensions:
                        continue
                    path = Path(dirpath) / name
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    folder = path_key(Path(dirpath).relative_to(root).as_posix())
                    found[path_key(path)] = (path, stat.st_mtime, stat.st_size, "" if folder == "." else folder)
        return found

    def refresh(self, force: bool = False) -> dict[str, Any]:
        """Read the tags of new or changed files and drop the ones that disappeared."""
        readable = [root for root in self.roots if root.is_dir()]
        if not readable:
            raise MusicIndexError(
                "Music folder not found: " + ", ".join(str(r) for r in self.roots)
                + " (set music.library_paths and mount it in Docker)"
            )
        on_disk = self._files_on_disk()
        stats = {"files": len(on_disk), "added": 0, "updated": 0, "removed": 0, "errors": 0}
        with self._connect() as conn:
            known = {r["path"]: r for r in conn.execute("SELECT id, path, mtime, size FROM tracks")}
            if not on_disk and known:
                # An empty mount looks like a deleted library: keep the index.
                raise MusicIndexError("The music folder is empty or not mounted; index kept as it was")

            gone = [known[p]["id"] for p in known.keys() - on_disk.keys()]
            for chunk in range(0, len(gone), BATCH):
                ids = gone[chunk : chunk + BATCH]
                marks = ",".join("?" * len(ids))
                conn.execute(f"DELETE FROM tracks WHERE id IN ({marks})", ids)
                conn.execute(f"DELETE FROM tracks_fts WHERE rowid IN ({marks})", ids)
            stats["removed"] = len(gone)

            pending = 0
            for key, (path, mtime, size, folder) in on_disk.items():
                old = known.get(key)
                if old and not force and old["mtime"] == mtime and old["size"] == size:
                    continue
                try:
                    data = read_tags(path)
                    data["tag_error"] = None
                except Exception as exc:
                    stats["errors"] += 1
                    data = {"title": path.stem, "format": path.suffix.lower().lstrip("."), "tag_error": str(exc)[:200]}
                data.update(mtime=mtime, size=size, folder=folder)
                data.setdefault("added_at", mtime)
                self._upsert(conn, key, data, keep_added=bool(old))
                stats["updated" if old else "added"] += 1
                pending += 1
                if pending >= BATCH:
                    conn.commit()
                    pending = 0
            self._set_meta(conn, "files_synced_at", time.time())
        return stats

    @staticmethod
    def _upsert(conn: sqlite3.Connection, key: str, data: dict[str, Any], keep_added: bool) -> None:
        fields = [f for f in TRACK_FIELDS if not (keep_added and f == "added_at")]
        values = [data.get(f) for f in fields]
        updates = ", ".join(f"{f} = excluded.{f}" for f in fields)
        conn.execute(
            f"INSERT INTO tracks (path, {', '.join(fields)}) VALUES (?, {', '.join('?' * len(fields))}) "
            f"ON CONFLICT(path) DO UPDATE SET {updates}",
            [key, *values],
        )
        track_id = conn.execute("SELECT id FROM tracks WHERE path = ?", (key,)).fetchone()[0]
        conn.execute("DELETE FROM tracks_fts WHERE rowid = ?", (track_id,))
        conn.execute(
            f"INSERT INTO tracks_fts (rowid, {', '.join(FTS_FIELDS)}) VALUES (?, {', '.join('?' * len(FTS_FIELDS))})",
            [track_id, *(data.get(f) for f in FTS_FIELDS)],
        )

    # --- Swinsian -------------------------------------------------------------

    def _read_swinsian(self) -> tuple[list[sqlite3.Row], list[tuple[str, int, str]]]:
        """Tracks and playlists from a private copy of the Swinsian library (never opened in place)."""
        assert self.swinsian_db is not None
        last_error: Exception | None = None
        for attempt in range(3):
            with tempfile.TemporaryDirectory() as tmp:
                copy = Path(tmp) / "Library.sqlite"
                shutil.copyfile(self.swinsian_db, copy)
                try:
                    src = sqlite3.connect(f"file:{copy}?mode=ro&immutable=1", uri=True)
                    src.row_factory = sqlite3.Row
                    try:
                        tracks = src.execute(
                            "SELECT path, title, artist, album, genre, length, playcount, lastplayed, rating, dateadded "
                            "FROM track WHERE path IS NOT NULL"
                        ).fetchall()
                        playlists = [
                            (r[0], r[1], r[2])
                            for r in src.execute(
                                "SELECT p.name, pt.tindex, t.path FROM playlist p "
                                "JOIN playlisttrack pt ON pt.playlist_id = p.playlist_id "
                                "JOIN track t ON t.track_id = pt.track_id "
                                "WHERE coalesce(p.folder, 0) = 0 ORDER BY p.name, pt.tindex"
                            )
                        ]
                        return tracks, playlists
                    finally:
                        src.close()
                except sqlite3.DatabaseError as exc:  # copied mid-write: try again
                    last_error = exc
                    time.sleep(1 + attempt)
        raise MusicIndexError(f"Swinsian library unreadable: {last_error}")

    def sync_swinsian(self) -> dict[str, Any]:
        """Copy play counts, ratings and playlists from Swinsian; store new plays as history."""
        if self.swinsian_db is None:
            return {"swinsian": "not configured"}
        if not self.swinsian_db.is_file():
            raise MusicIndexError(f"Swinsian library not found at {self.swinsian_db}")
        rows, playlists = self._read_swinsian()
        now = time.time()
        stats = {"swinsian_tracks": len(rows), "new_plays": 0, "playlists": len({p[0] for p in playlists})}
        with self._connect() as conn:
            first = self._meta(conn, "history_since") is None
            previous = {
                r["path"]: (r["playcount"], r["last_played"])
                for r in conn.execute("SELECT path, playcount, last_played FROM swinsian_counts")
            }
            counts, track_updates, plays = [], [], []
            for row in rows:
                key = path_key(row["path"])
                count = int(row["playcount"] or 0)
                last = row["lastplayed"] + COCOA_EPOCH if row["lastplayed"] else None
                info = tuple(v.strip() or None if isinstance(v, str) else v
                             for v in (row["title"], row["artist"], row["album"], row["genre"], row["length"]))
                before, before_last = previous.get(key, (None, None))
                if before is None and first:
                    if count:
                        # Existing count: the last play has a date, the earlier ones do not.
                        plays.append((key, last, 1, "baseline", *info))
                        if count > 1:
                            plays.append((key, None, count - 1, "baseline", *info))
                elif count > (before or 0):
                    delta = count - (before or 0)
                    # Date of the newest play; the sync time when Swinsian's date did not move.
                    when = last if last and last > (before_last or 0) else now
                    plays.append((key, when, delta, "swinsian", *info))
                    stats["new_plays"] += delta
                counts.append((key, count, last))
                added = row["dateadded"] + COCOA_EPOCH if row["dateadded"] else None
                rating = row["rating"] or None
                track_updates.append((count, last, rating, added, key))

            conn.executemany("INSERT OR REPLACE INTO swinsian_counts (path, playcount, last_played) VALUES (?, ?, ?)", counts)
            conn.executemany(
                "INSERT INTO plays (path, played_at, count, source, title, artist, album, genre, duration) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                plays,
            )
            conn.executemany(
                "UPDATE tracks SET plays = ?, last_played = ?, rating = ?, added_at = coalesce(?, added_at) WHERE path = ?",
                track_updates,
            )
            conn.execute("DELETE FROM playlists")
            conn.executemany(
                "INSERT INTO playlists (name, position, path) VALUES (?, ?, ?)",
                [(name, pos, path_key(path)) for name, pos, path in playlists],
            )
            if first:
                self._set_meta(conn, "history_since", now)
            self._set_meta(conn, "swinsian_synced_at", now)
        return stats

    # --- queries --------------------------------------------------------------

    def ready(self, conn: sqlite3.Connection) -> None:
        if not conn.execute("SELECT 1 FROM tracks LIMIT 1").fetchone():
            raise MusicIndexError("The music index is empty: run the music_sync job first")

    @staticmethod
    def _track(row: sqlite3.Row) -> dict[str, Any]:
        return _compact({
            "title": row["title"],
            "artist": row["artist"],
            "album": row["album"],
            "year": row["year"],
            "genre": row["genre"],
            "dur": fmt_duration(row["duration"]),
            "fmt": fmt_quality(row),
            "plays": row["plays"],
            "last": _day(row["last_played"]),
            "rating": row["rating"],
        })

    def overview(self) -> dict[str, Any]:
        """Size and shape of the library, what gets played, and how fresh the index is."""
        with self._connect() as conn:
            self.ready(conn)
            total = conn.execute(
                "SELECT count(*) n, count(DISTINCT norm(coalesce(albumartist, artist)) || '|' || norm(album)) albums, "
                "count(DISTINCT norm(artist)) artists, sum(duration) secs, sum(size) bytes, sum(lossless) lossless, "
                "sum(plays) plays, sum(plays > 0) played, sum(tag_error IS NOT NULL) tag_errors FROM tracks"
            ).fetchone()
            formats = dict(conn.execute("SELECT format, count(*) FROM tracks GROUP BY 1 ORDER BY 2 DESC").fetchall())
            decades = {
                f"{d}s": n
                for d, n in conn.execute(
                    "SELECT year / 10 * 10, count(*) FROM tracks WHERE year IS NOT NULL GROUP BY 1 ORDER BY 1"
                )
            }
            genres: dict[str, int] = {}
            for genre, n in conn.execute("SELECT genre, count(*) FROM tracks WHERE genre IS NOT NULL GROUP BY 1"):
                for part in {g.strip() for g in genre.split(";") if g.strip()}:
                    genres[part] = genres.get(part, 0) + n
            top_artists = conn.execute(
                "SELECT coalesce(albumartist, artist) a, count(*) n FROM tracks "
                "WHERE coalesce(albumartist, artist) IS NOT NULL GROUP BY norm(a) ORDER BY n DESC LIMIT 12"
            ).fetchall()
            most_played = conn.execute(
                "SELECT artist, sum(plays) p FROM tracks WHERE plays > 0 GROUP BY norm(artist) ORDER BY p DESC LIMIT 10"
            ).fetchall()
            recent_albums = conn.execute(
                "SELECT coalesce(albumartist, artist) a, album, max(added_at) t FROM tracks WHERE album IS NOT NULL "
                "GROUP BY norm(a), norm(album) ORDER BY t DESC LIMIT 8"
            ).fetchall()
            recent_tracks = conn.execute(
                "SELECT * FROM tracks WHERE last_played IS NOT NULL ORDER BY last_played DESC LIMIT 8"
            ).fetchall()
            playlists = conn.execute("SELECT name, count(*) FROM playlists GROUP BY name ORDER BY name").fetchall()
            history_since = self._meta(conn, "history_since")
            synced = self._meta(conn, "files_synced_at")
            n = total["n"]
            classical = self._classical_by_period()
            return _compact({
                "tracks": n,
                "albums": total["albums"],
                "artists": total["artists"],
                "hours": round((total["secs"] or 0) / 3600),
                "size_gb": round((total["bytes"] or 0) / 1e9, 1),
                "lossless_pct": round(100 * (total["lossless"] or 0) / n) if n else 0,
                "formats": formats,
                "decades": decades,
                "top_genres": dict(sorted(genres.items(), key=lambda kv: -kv[1])[:15]),
                "top_artists_by_tracks": {r["a"]: r["n"] for r in top_artists},
                "most_played_artists": {r["artist"]: r["p"] for r in most_played},
                "recently_added_albums": [f"{r['a']} — {r['album']} ({_day(r['t'])})" for r in recent_albums],
                "recently_played": [self._track(r) for r in recent_tracks],
                "classical_by_period": classical,
                "playlists": {r[0]: r[1] for r in playlists},
                "plays_total": total["plays"],
                "tracks_played": total["played"],
                "tracks_without_tags": total["tag_errors"],
                "history_since": _day(float(history_since)) if history_since else None,
                "indexed_at": datetime.fromtimestamp(float(synced)).isoformat(timespec="minutes") if synced else None,
            })

    def _classical_by_period(self) -> dict[str, Any] | None:
        """Classical composers by period (approximate), once their profiles have been looked up."""
        from executive_copilot.services.music_profiles import classical_catalog, period_summary

        try:
            return period_summary(classical_catalog(self)) or None
        except sqlite3.Error:
            return None

    def _context(self, *names: str | None) -> dict[str, Any] | None:
        """Cached facts (Wikipedia/Wikidata), period and forms for the first name that has a profile."""
        from executive_copilot.services.music_profiles import context_for

        for name in names:
            if name:
                try:
                    found = context_for(self, name)
                except sqlite3.Error:
                    return None
                if found:
                    return found
        return None

    def search(
        self,
        query: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        genre: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        lossless: bool | None = None,
        min_rating: float | None = None,
        played: bool | None = None,
        playlist: str | None = None,
        added_days: int | None = None,
        sort: str = "relevance",
        group: str = "track",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Tracks, albums or artists matching words and filters."""
        limit = max(1, min(int(limit or 20), MAX_LIMIT))
        where: list[str] = []
        params: list[Any] = []
        source = "tracks t"
        if query and query.strip():
            match = music_fts_query(query)
            if match:
                source = "tracks t JOIN tracks_fts f ON f.rowid = t.id"
                where.append("tracks_fts MATCH ?")
                params.append(match)
        for value, clause in (
            (artist, "(norm(t.artist) LIKE ? OR norm(t.albumartist) LIKE ?)"),
            (album, "norm(t.album) LIKE ?"),
            (genre, "norm(t.genre) LIKE ?"),
        ):
            if value and value.strip():
                where.append(clause)
                params.extend([f"%{norm(value.strip())}%"] * clause.count("?"))
        if year_from:
            where.append("t.year >= ?")
            params.append(year_from)
        if year_to:
            where.append("t.year <= ?")
            params.append(year_to)
        if lossless is not None:
            where.append("t.lossless = ?")
            params.append(1 if lossless else 0)
        if min_rating:
            where.append("t.rating >= ?")
            params.append(min_rating)
        if played is not None:
            where.append("t.plays > 0" if played else "t.plays = 0")
        if playlist and playlist.strip():
            where.append("t.path IN (SELECT path FROM playlists WHERE norm(name) LIKE ?)")
            params.append(f"%{norm(playlist.strip())}%")
        if added_days:
            where.append("t.added_at >= ?")
            params.append(time.time() - int(added_days) * 86400)
        clause = f"WHERE {' AND '.join(where)}" if where else ""

        ranked = source != "tracks t"
        if sort == "relevance":
            # Without words, the most relevant is what the user plays most.
            order = "bm25(tracks_fts)" if ranked else f"{SORTS['plays']}, {SORTS['artist']}"
        else:
            order = SORTS.get(sort, SORTS["artist"])

        with self._connect() as conn:
            self.ready(conn)
            matched = conn.execute(f"SELECT count(*) FROM {source} {clause}", params).fetchone()[0]
            if group == "album":
                album_clause = f"{clause} AND t.album IS NOT NULL" if clause else "WHERE t.album IS NOT NULL"
                rows = conn.execute(
                    f"SELECT coalesce(t.albumartist, t.artist) artist, t.album, min(t.year) year, count(*) tracks, "
                    f"group_concat(DISTINCT t.genre) genre, sum(t.duration) duration, sum(t.plays) plays, "
                    f"max(t.last_played) last_played, max(t.added_at) added_at, max(t.lossless) lossless, "
                    f"max(t.format) format, max(t.codec) codec, max(t.bitrate) bitrate, max(t.sample_rate) sample_rate, "
                    f"max(t.bit_depth) bit_depth FROM {source} {album_clause} "
                    f"GROUP BY norm(coalesce(t.albumartist, t.artist)), norm(t.album) "
                    f"ORDER BY {self._group_order(sort, ranked)} LIMIT ?",
                    [*params, limit],
                ).fetchall()
                results = [
                    _compact({
                        "artist": r["artist"], "album": r["album"], "year": r["year"], "tracks": r["tracks"],
                        "genre": r["genre"], "dur": fmt_duration(r["duration"]), "fmt": fmt_quality(r),
                        "plays": r["plays"], "last": _day(r["last_played"]),
                    })
                    for r in rows
                ]
            elif group == "artist":
                rows = conn.execute(
                    f"SELECT coalesce(t.albumartist, t.artist) artist, count(DISTINCT norm(t.album)) albums, "
                    f"count(*) tracks, group_concat(DISTINCT t.genre) genre, min(t.year) y0, max(t.year) y1, "
                    f"sum(t.plays) plays, max(t.last_played) last_played, max(t.added_at) added_at, "
                    f"min(t.year) year FROM {source} {clause} GROUP BY norm(coalesce(t.albumartist, t.artist)) "
                    f"ORDER BY {self._group_order(sort, ranked)} LIMIT ?",
                    [*params, limit],
                ).fetchall()
                results = [
                    _compact({
                        "artist": r["artist"], "albums": r["albums"], "tracks": r["tracks"],
                        "genre": (r["genre"] or "")[:120] or None,
                        "years": f"{r['y0']}–{r['y1']}" if r["y0"] and r["y1"] != r["y0"] else r["y0"],
                        "plays": r["plays"], "last": _day(r["last_played"]),
                    })
                    for r in rows
                ]
            else:
                rows = conn.execute(f"SELECT t.* FROM {source} {clause} ORDER BY {order} LIMIT ?", [*params, limit]).fetchall()
                results = [self._track(r) for r in rows]
        return {"matched_tracks": matched, "group": group if group in {"album", "artist"} else "track", "results": results}

    @staticmethod
    def _group_order(sort: str, ranked: bool) -> str:
        """Albums/artists sort on their aggregates; with words, the ones with most matching tracks first."""
        orders = {
            "plays": "plays DESC",
            "recent": "last_played IS NULL, last_played DESC",
            "added": "added_at DESC",
            "year": "year IS NULL, year",
            "newest": "year IS NULL, year DESC",
            "random": "random()",
        }
        if sort in orders:
            return orders[sort]
        if sort == "relevance":
            return "tracks DESC, plays DESC" if ranked else "plays DESC, last_played DESC, lower(artist), year"
        return "lower(artist), year"

    def detail(self, artist: str | None = None, album: str | None = None) -> dict[str, Any]:
        """An album's track list, or an artist's albums."""
        if not (artist and artist.strip()) and not (album and album.strip()):
            raise MusicIndexError("Give an artist, an album, or both")
        with self._connect() as conn:
            self.ready(conn)
            where, params = [], []
            if artist and artist.strip():
                where.append("(norm(artist) LIKE ? OR norm(albumartist) LIKE ? OR norm(composer) LIKE ?)")
                params += [f"%{norm(artist.strip())}%"] * 3
            if album and album.strip():
                where.append("norm(album) LIKE ?")
                params.append(f"%{norm(album.strip())}%")
            rows = conn.execute(
                f"SELECT * FROM tracks WHERE {' AND '.join(where)} ORDER BY year, lower(album), disc_no, track_no",
                params,
            ).fetchall()
            if not rows:
                return {"error": "Nothing in the library matches; try search_music with fewer words"}

            albums: dict[tuple[str, str], list[sqlite3.Row]] = {}
            for r in rows:
                albums.setdefault((norm(r["albumartist"] or r["artist"]), norm(r["album"])), []).append(r)

            if album and album.strip():
                wanted = norm(album.strip())
                exact = [k for k in albums if k[1] == wanted]
                if len(albums) > 1 and len(exact) != 1:
                    return {"candidates": [self._album_line(t) for t in list(albums.values())[:15]],
                            "hint": "Several albums match: call again with the exact album (and artist)"}
                return self._album(albums[exact[0]] if exact else next(iter(albums.values())))

            names = sorted({r["albumartist"] or r["artist"] for r in rows if r["albumartist"] or r["artist"]})
            first = conn.execute(
                "SELECT min(played_at) FROM plays WHERE played_at IS NOT NULL AND norm(artist) LIKE ?",
                (f"%{norm(artist.strip())}%",),  # type: ignore[union-attr]
            ).fetchone()[0]
            genres = sorted({g.strip() for r in rows if r["genre"] for g in r["genre"].split(";") if g.strip()})
            return _compact({
                "artist": names[0] if len(names) == 1 else None,
                "matched_artists": names[:15] if len(names) > 1 else None,
                "tracks": len(rows),
                "hours": round(sum(r["duration"] or 0 for r in rows) / 3600, 1),
                "plays": sum(r["plays"] for r in rows),
                "last_played": _day(max((r["last_played"] or 0) for r in rows) or None),
                "first_play_in_history": _day(first),
                "genres": genres[:12],
                "albums": [self._album_line(t) for t in albums.values()][:60],
                "most_played": [self._track(r) for r in sorted(rows, key=lambda r: -r["plays"])[:8] if r["plays"]],
                "context": self._context(names[0] if len(names) == 1 else None, artist.strip()),  # type: ignore[union-attr]
            })

    @staticmethod
    def _album_line(tracks: list[sqlite3.Row]) -> dict[str, Any]:
        head = tracks[0]
        return _compact({
            "album": head["album"],
            "artist": head["albumartist"] or head["artist"],
            "year": head["year"],
            "tracks": len(tracks),
            "fmt": fmt_quality(head),
            "plays": sum(t["plays"] for t in tracks),
        })

    def _album(self, tracks: list[sqlite3.Row]) -> dict[str, Any]:
        head = tracks[0]
        album_artist = head["albumartist"] or head["artist"]
        return _compact({
            "album": head["album"],
            "artist": album_artist,
            "year": head["year"],
            "genre": head["genre"],
            "label": head["label"],
            "fmt": fmt_quality(head),
            "dur": fmt_duration(sum(t["duration"] or 0 for t in tracks)),
            "plays": sum(t["plays"] for t in tracks),
            "added": _day(min((t["added_at"] or 0) for t in tracks) or None),
            "folder": head["folder"],
            "tracks": [
                _compact({
                    "n": f"{t['disc_no']}-{t['track_no']}" if (head["disc_no"] or 0) != (tracks[-1]["disc_no"] or 0) else t["track_no"],
                    "title": t["title"],
                    "artist": t["artist"] if t["artist"] and t["artist"] != album_artist else None,
                    "dur": fmt_duration(t["duration"]),
                    "plays": t["plays"],
                    "rating": t["rating"],
                })
                for t in sorted(tracks, key=lambda t: (t["disc_no"] or 0, t["track_no"] or 0))
            ],
        })

    def history(
        self,
        days: int | None = 30,
        from_date: str | None = None,
        to_date: str | None = None,
        by: str = "artist",
        limit: int = 15,
    ) -> dict[str, Any]:
        """What was played in a date range (local days), grouped by artist, album, track, genre or day."""
        limit = max(1, min(int(limit or 15), MAX_LIMIT))
        today = date.today()
        try:
            end = date.fromisoformat(to_date) if to_date else today
            start = date.fromisoformat(from_date) if from_date else end - timedelta(days=max(1, int(days or 30)) - 1)
        except ValueError as exc:
            raise MusicIndexError("Dates must be YYYY-MM-DD") from exc
        t0 = datetime.combine(start, datetime.min.time()).timestamp()
        t1 = datetime.combine(end + timedelta(days=1), datetime.min.time()).timestamp()
        groups = {
            "artist": ("max(p.artist)", "norm(p.artist)"),
            "album": ("max(p.artist) || ' — ' || max(p.album)", "norm(p.artist), norm(p.album)"),
            "track": ("max(p.artist) || ' — ' || max(p.title)", "p.path"),
            "genre": ("max(p.genre)", "norm(p.genre)"),
            "day": ("date(p.played_at, 'unixepoch', 'localtime')", "date(p.played_at, 'unixepoch', 'localtime')"),
        }
        label, key = groups.get(by, groups["artist"])
        with self._connect() as conn:
            since = self._meta(conn, "history_since")
            if since is None:
                raise MusicIndexError("No listening history yet: configure music.swinsian_db and run music_sync")
            rng = "p.played_at >= ? AND p.played_at < ?"
            totals = conn.execute(
                f"SELECT sum(p.count) plays, sum(p.count * coalesce(p.duration, 0)) secs, count(DISTINCT p.path) tracks, "
                f"count(DISTINCT norm(p.artist)) artists FROM plays p WHERE {rng}",
                (t0, t1),
            ).fetchone()
            order = "name" if by == "day" else "plays DESC"
            top = conn.execute(
                f"SELECT {label} name, sum(p.count) plays, sum(p.count * coalesce(p.duration, 0)) secs "
                f"FROM plays p WHERE {rng} GROUP BY {key} ORDER BY {order} LIMIT ?",
                (t0, t1, limit if by != "day" else 400),
            ).fetchall()
            # Artists first heard in the range: only knowable for plays after the history started
            # (the first sync's plays are older than that, so they never count as new).
            new_artists = conn.execute(
                "SELECT max(artist) a FROM plays GROUP BY norm(artist) "
                "HAVING min(coalesce(played_at, 0)) >= ? AND min(coalesce(played_at, 0)) < ? "
                "ORDER BY min(played_at) LIMIT 15",
                (max(t0, float(since)), t1),
            ).fetchall()
        result = _compact({
            "from": start.isoformat(),
            "to": end.isoformat(),
            "plays": totals["plays"] or 0,
            "minutes": round((totals["secs"] or 0) / 60),
            "tracks": totals["tracks"],
            "artists": totals["artists"],
            f"top_{by}" if by != "day" else "days": [
                _compact({"name": r["name"] or "(sin dato)", "plays": r["plays"], "min": round((r["secs"] or 0) / 60)})
                for r in top
            ],
            "new_artists": [r["a"] for r in new_artists if r["a"]],
            "history_since": _day(float(since)),
        })
        if t0 < float(since):
            result["note"] = (
                "Plays are dated from history_since on; before that only each track's last play has a date "
                "(all-time totals: search_music sort=plays)"
            )
        return result


def build_music_index(config: Any) -> MusicIndex:
    """MusicIndex from config; raises MusicIndexError when music is off or not configured."""
    music = getattr(config, "music", None)
    if music is None or not music.enabled:
        raise MusicIndexError("Music is disabled (music.enabled in config.local.yaml)")
    if not music.library_paths:
        raise MusicIndexError("Set music.library_paths")
    return MusicIndex(
        [Path(p) for p in music.library_paths],
        Path(music.index_file),
        music.extensions,
        Path(music.swinsian_db) if music.swinsian_db else None,
    )
