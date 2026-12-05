"""Music library notes in Obsidian: the library, one note per main artist, monthly listening.

The notes are rewritten once a month (``music.obsidian_day``, the 29th by
default). The job checks a few times a day and writes when the last export is
older than the most recent due day, so a day the Mac was off just moves the
update to the next check. Months without a 29th use their last day.

Everything generated lives between two markers: whatever the user writes
outside them is kept. Notes whose content did not change are not rewritten, so
the vault backup only sees real changes. Music files are never touched: the
notes are built from the index alone.
"""

from __future__ import annotations

import calendar
import json
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from executive_copilot.logging import get_logger
from executive_copilot.services.knowledge.locking import coordinated_write
from executive_copilot.services.music_context_notes import CINE_NOTE, ContextNotes
from executive_copilot.services.music_glossary import ERAS, is_soundtrack_genre
from executive_copilot.services.music_index import (
    MusicIndex,
    MusicIndexError,
    fmt_duration,
    fmt_quality,
    norm,
)
from executive_copilot.services.music_profiles import classical_catalog, profile_for
from executive_copilot.services.music_reflections import scan_reflections
from executive_copilot.services.vault_index import FORBIDDEN_NAME_CHARS, render_note

if TYPE_CHECKING:
    from pathlib import Path

logger = get_logger(__name__)

MARK_START = "<!-- copiloto:música (generado; lo que escribas fuera de este bloque se conserva) -->"
MARK_END = "<!-- /copiloto:música -->"
FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
SKIP_ARTISTS = {
    "various artists", "varios artistas", "various", "va", "v.a.", "unknown artist", "artista desconocido",
    "original soundtrack", "soundtrack",
}
MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
          "octubre", "noviembre", "diciembre"]
EXPORTED_KEY = "obsidian_exported_on"
EXPORTED_AT_KEY = "obsidian_exported_at"

AI_PROMPT = """Resume en 2 o 3 frases, en español y en segunda persona, la música que el usuario
escuchó en {period}. Solo hechos que estén en los datos de abajo: los artistas, álbumes o géneros
que más se repiten y alguna cifra. Prohibido: inventar o suponer emociones, estados de ánimo,
momentos o gustos; adjetivos de valoración; exclamaciones; recomendaciones. {compare}
Sin títulos ni viñetas.

Datos (JSON):
{data}"""


# --- schedule -----------------------------------------------------------------


def due_day(year: int, month: int, day: int) -> date:
    """The export day of a month; months shorter than ``day`` use their last day."""
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def last_due(today: date, day: int) -> date:
    """Most recent export day on or before ``today``."""
    this_month = due_day(today.year, today.month, day)
    if this_month <= today:
        return this_month
    previous = today.replace(day=1) - timedelta(days=1)
    return due_day(previous.year, previous.month, day)


def next_due(today: date, day: int) -> date:
    this_month = due_day(today.year, today.month, day)
    if this_month > today:
        return this_month
    following = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    return due_day(following.year, following.month, day)


def export_due(today: date, last_export: date | None, day: int) -> bool:
    """Whether an export is owed: never exported, or not since the last due day."""
    return last_export is None or last_export < last_due(today, day)


# --- formatting -----------------------------------------------------------------


def note_name(name: str) -> str:
    """A file name Obsidian can link to."""
    cleaned = "".join("-" if c in FORBIDDEN_NAME_CHARS or c == "/" else c for c in name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:120] or "Sin nombre"


def cell(text: Any) -> str:
    """Safe Markdown table cell."""
    return str(text if text not in (None, "") else "–").replace("|", "\\|").replace("\n", " ")


def listened(minutes: int | None) -> str:
    hours, mins = divmod(int(minutes or 0), 60)
    return f"{hours} h {mins} min" if hours else f"{mins} min"


def num(value: int | None) -> str:
    return f"{value or 0:,}"


def spanish_date(day: date) -> str:
    return f"{day.day} {MONTHS[day.month - 1][:3]} {day.year}"


def merge_note(existing: str | None, frontmatter: dict[str, Any], body: str) -> str:
    """Generated block (with fresh frontmatter) plus whatever the user wrote around it."""
    block = f"{MARK_START}\n{body.strip()}\n{MARK_END}"
    if not existing:
        return render_note(block, frontmatter)
    rest = FRONTMATTER.sub("", existing, count=1)
    if MARK_START in rest and MARK_END in rest:
        before, _, tail = rest.partition(MARK_START)
        _, _, after = tail.partition(MARK_END)
        content = "\n\n".join(p for p in (before.strip("\n"), block, after.strip("\n")) if p)
    else:  # a note the user already had under this name: keep it below
        content = f"{block}\n\n{rest.strip()}" if rest.strip() else block
    return render_note(content, frontmatter)


# --- writer -----------------------------------------------------------------------


class MusicNotes:
    """Writes the library notes into the vault from the music index."""

    def __init__(
        self,
        index: MusicIndex,
        vault: Path,
        folder: str,
        *,
        day: int = 29,
        min_tracks: int = 10,
        ai_service: Any = None,
        coordination_dir: Path | None = None,
        profiles: bool = False,
        composer_min_tracks: int = 3,
        reflection_folders: list[str] | None = None,
        reflection_exclude: list[str] | None = None,
    ) -> None:
        self.index = index
        self.vault = vault
        self.folder = folder.strip("/")
        self.day = day
        self.min_tracks = min_tracks
        self.ai = ai_service
        self.coordination_dir = coordination_dir
        self.profiles = profiles
        self.composer_min_tracks = composer_min_tracks
        self.reflection_folders = reflection_folders or []
        self.reflection_exclude = reflection_exclude or []

    # --- state ---

    def last_export(self) -> date | None:
        value = self.index.get_meta(EXPORTED_KEY)
        return date.fromisoformat(value) if value else None

    def status(self, today: date | None = None) -> dict[str, Any]:
        today = today or date.today()
        last = self.last_export()
        at = self.index.get_meta(EXPORTED_AT_KEY)
        return {
            "folder": self.folder,
            "library_note": f"{self.folder}/Biblioteca",
            "last_export": datetime.fromtimestamp(float(at)).isoformat(timespec="minutes") if at else None,
            "due": export_due(today, last, self.day),
            "next_due": (today if export_due(today, last, self.day) else next_due(today, self.day)).isoformat(),
            "day": self.day,
        }

    # --- export ---

    async def export(self, force: bool = False, today: date | None = None) -> dict[str, Any]:
        """Write the notes if an export is owed (or forced); returns what was written."""
        today = today or date.today()
        last = self.last_export()
        if not force and not export_due(today, last, self.day):
            return {"skipped": True, "next_due": next_due(today, self.day).isoformat()}
        if not self.vault.is_dir():
            raise MusicIndexError(f"Obsidian vault not found at {self.vault}")
        with self.index.connect() as conn:
            self.index.ready(conn)

        stats: dict[str, Any] = {"written": 0, "unchanged": 0, "artists": 0, "composers": 0, "periods": 0, "months": []}
        artists = self._artists()
        links = {a["key"]: f"[[{self.folder}/Artistas/{a['file']}|{a['name']}]]" for a in artists}
        context = self._context()

        for artist in artists:
            changed = self._write(f"Artistas/{artist['file']}", *self._artist_note(artist, context))
            stats["written" if changed else "unchanged"] += 1
        stats["artists"] = len(artists)

        for path, note in self._context_notes(context):
            stats["written" if self._write(path, *note) else "unchanged"] += 1
            if path.startswith("Compositores/"):
                stats["composers"] += 1
            elif path.startswith("Épocas/"):
                stats["periods"] += 1

        for month in await self._months(today, links):
            stats["months"].append(month["month"])
            stats["written" if self._write(month["path"], month["frontmatter"], month["body"]) else "unchanged"] += 1

        changed = self._write("Biblioteca", *self._library_note(artists, links, today, context))
        stats["written" if changed else "unchanged"] += 1

        self.index.set_meta(EXPORTED_KEY, today.isoformat())
        self.index.set_meta(EXPORTED_AT_KEY, time.time())
        stats["next_due"] = next_due(today, self.day).isoformat()
        return stats

    @coordinated_write
    def _write(self, rel: str, frontmatter: dict[str, Any], body: str) -> bool:
        path = self.vault / self.folder / f"{rel}.md"
        existing = path.read_text(encoding="utf-8") if path.exists() else None
        text = merge_note(existing, frontmatter, body)
        if text == existing:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        return True

    # --- context (composers, periods, film music) ---

    def _context(self) -> ContextNotes | None:
        """Reference + cached Wikipedia facts + the user's reflections; None when profiles are off."""
        if not self.profiles:
            return None
        catalog = classical_catalog(self.index, self.composer_min_tracks)
        reflections = (
            scan_reflections(self.vault, self.reflection_folders, self.reflection_exclude, skip=self.folder)
            if self.reflection_folders else []
        )
        with self.index.connect() as conn:
            connections = {r["qid"]: r["text"] for r in conn.execute("SELECT qid, text FROM connections")}
        return ContextNotes(
            self.folder, catalog, reflections, connections,
            profile_lookup=lambda name: profile_for(self.index, name),
            file_name=note_name,
        )

    def _context_notes(self, context: ContextNotes | None) -> list[tuple[str, tuple[dict[str, Any], str]]]:
        if context is None:
            return []
        notes: list[tuple[str, tuple[dict[str, Any], str]]] = [
            (f"Compositores/{note_name(entry['name'])}", context.composer_note(entry)) for entry in context.catalog
        ]
        present = {c["period"] for c in context.catalog}
        notes += [(f"Épocas/{ERAS[key]['name']}", context.era_note(key)) for key in ERAS if key in present]
        with self.index.connect() as conn:
            screen = [t for t in conn.execute("SELECT * FROM tracks").fetchall() if is_soundtrack_genre(t["genre"])]
        if screen:
            notes.append((f"Géneros/{CINE_NOTE}", context.cine_note(screen)))
        return notes

    # --- data ---

    def _artists(self) -> list[dict[str, Any]]:
        """Artists (by album artist) with enough tracks, with their albums and appearances."""
        with self.index.connect() as conn:
            rows = conn.execute("SELECT * FROM tracks").fetchall()
            first_plays = dict(conn.execute(
                "SELECT norm(artist), min(played_at) FROM plays WHERE played_at IS NOT NULL GROUP BY 1"
            ).fetchall())
        groups: dict[str, list[Any]] = defaultdict(list)
        by_track_artist: dict[str, list[Any]] = defaultdict(list)
        for r in rows:
            owner = r["albumartist"] or r["artist"]
            if owner:
                groups[norm(owner)].append(r)
            if r["artist"]:
                by_track_artist[norm(r["artist"])].append(r)

        artists, files = [], set()
        for key, tracks in groups.items():
            if len(tracks) < self.min_tracks or key.strip() in SKIP_ARTISTS:
                continue
            name = Counter(t["albumartist"] or t["artist"] for t in tracks).most_common(1)[0][0]
            file = note_name(name)
            while norm(file) in files:  # two spellings that clean up to the same file name
                file += " (2)"
            files.add(norm(file))
            albums: dict[str, list[Any]] = defaultdict(list)
            for t in tracks:
                albums[norm(t["album"])].append(t)
            appears = {
                (t["album"], t["albumartist"]) for t in by_track_artist.get(key, [])
                if t["albumartist"] and norm(t["albumartist"]) != key and t["album"]
            }
            genres = Counter(g.strip() for t in tracks if t["genre"] for g in t["genre"].split(";") if g.strip())
            artists.append({
                "key": key, "name": name, "file": file, "tracks": tracks,
                "albums": sorted(albums.values(), key=lambda ts: (min(t["year"] or 9999 for t in ts), norm(ts[0]["album"]))),
                "appears": sorted(appears, key=lambda a: norm(a[0]))[:15],
                "genres": [g for g, _ in genres.most_common(5)],
                "plays": sum(t["plays"] for t in tracks),
                "first_play": first_plays.get(key),
            })
        return sorted(artists, key=lambda a: norm(a["name"]))

    def _artist_note(
        self, artist: dict[str, Any], context: ContextNotes | None = None
    ) -> tuple[dict[str, Any], str]:
        tracks = artist["tracks"]
        last = max((t["last_played"] or 0) for t in tracks) or None
        lines = [
            f"# {artist['name']}",
            "",
            f"**{len(artist['albums'])} álbumes · {len(tracks)} pistas · "
            f"{fmt_duration(sum(t['duration'] or 0 for t in tracks))}**"
            + (f" · {', '.join(artist['genres'])}" if artist["genres"] else ""),
        ]
        if artist["plays"]:
            extra = f" · última: {spanish_date(date.fromtimestamp(last))}" if last else ""
            if artist["first_play"]:
                extra += f" · primera en el historial: {spanish_date(date.fromtimestamp(artist['first_play']))}"
            lines.append(f"Reproducciones: **{artist['plays']}**{extra}")
        lines += ["", "## Álbumes", "", "| Año | Álbum | Pistas | Duración | Calidad | Reprod. |", "|---|---|---|---|---|---|"]
        for album in artist["albums"]:
            head = album[0]
            year = min((t["year"] for t in album if t["year"]), default=None)
            lines.append(
                f"| {cell(year)} | {cell(head['album'] or '(sin álbum)')} | {len(album)} | "
                f"{cell(fmt_duration(sum(t['duration'] or 0 for t in album)))} | {cell(fmt_quality(head))} | "
                f"{sum(t['plays'] for t in album) or ''} |"
            )
        if artist["appears"]:
            lines += ["", "## Aparece en", ""]
            lines += [f"- {album} ({owner})" for album, owner in artist["appears"]]
        played = sorted((t for t in tracks if t["plays"]), key=lambda t: (-t["plays"], -(t["last_played"] or 0)))[:10]
        if played:
            lines += ["", "## Más escuchadas", ""]
            lines += [f"- {t['title']} ({t['album'] or 'sin álbum'}) · {t['plays']}" for t in played]
        if context is not None:
            lines += context.artist_context(artist)
        lines += ["", f"[[{self.folder}/Biblioteca|Biblioteca musical]]"]
        frontmatter = {"tags": ["musica", "artista"], "artista": artist["name"], "generos": artist["genres"]}
        return frontmatter, "\n".join(lines)

    async def _months(self, today: date, links: dict[str, str]) -> list[dict[str, Any]]:
        """Monthly listening notes still open: the current month and any month not yet closed."""
        since_value = self.index.get_meta("history_since")
        if not since_value:
            return []
        since = date.fromtimestamp(float(since_value))
        months, cursor = [], since.replace(day=1)
        while cursor <= today:
            months.append(cursor)
            cursor = (cursor + timedelta(days=32)).replace(day=1)

        notes = []
        for first in months:
            last_day = first.replace(day=calendar.monthrange(first.year, first.month)[1])
            closed = last_day < today
            rel = f"Escuchas/{first:%Y-%m}"
            path = self.vault / self.folder / f"{rel}.md"
            if path.exists() and "completo: true" in path.read_text(encoding="utf-8"):
                continue
            # Before the history started only each track's last play is dated: it still counts.
            start, end = first, min(last_day, today)
            summary = self.index.history(None, start.isoformat(), end.isoformat(), "artist", 15)
            if not summary.get("plays"):
                continue
            albums = self.index.history(None, start.isoformat(), end.isoformat(), "album", 10)
            songs = self.index.history(None, start.isoformat(), end.isoformat(), "track", 10)
            genres = self.index.history(None, start.isoformat(), end.isoformat(), "genre", 8)
            label = f"{MONTHS[first.month - 1]} {first.year}"
            comment = await self._comment(label, summary, albums, genres, first, since)

            def link(name: str) -> str:
                return links.get(norm(name), name)

            lines = [
                f"# Escuchas de {label}",
                "",
                f"> Del {spanish_date(start)} al {spanish_date(end)}"
                + ("" if closed else " (mes en curso: se completa en la próxima actualización)")
                + ". Fuente: Swinsian."
                + (f" Antes del {spanish_date(since)} solo cuenta la última reproducción de cada pista."
                   if first <= since else ""),
                "",
                f"**{num(summary['plays'])} reproducciones · {listened(summary['minutes'])} · "
                f"{num(summary.get('tracks'))} pistas · {num(summary.get('artists'))} artistas**",
            ]
            if comment:
                lines += ["", comment]
            lines += ["", "## Artistas", ""]
            lines += [f"{i}. {link(r['name'])} · {r['plays']}" for i, r in enumerate(summary.get("top_artist", []), 1)]
            lines += ["", "## Álbumes", ""]
            lines += [f"{i}. {r['name']} · {r['plays']}" for i, r in enumerate(albums.get("top_album", []), 1)]
            lines += ["", "## Canciones", ""]
            lines += [f"{i}. {r['name']} · {r['plays']}" for i, r in enumerate(songs.get("top_track", []), 1)]
            if genres.get("top_genre"):
                lines += ["", "## Géneros", ""]
                lines += [f"- {r['name']} · {r['plays']}" for r in genres["top_genre"]]
            if summary.get("new_artists"):
                lines += ["", "## Descubrimientos", ""]
                lines += [f"- {link(a)}" for a in summary["new_artists"]]
            lines += ["", f"[[{self.folder}/Biblioteca|Biblioteca musical]]"]
            notes.append({
                "month": f"{first:%Y-%m}",
                "path": rel,
                "frontmatter": {"tags": ["musica", "escuchas"], "mes": f"{first:%Y-%m}", "completo": closed},
                "body": "\n".join(lines),
            })
        return notes

    async def _comment(
        self, label: str, summary: dict[str, Any], albums: dict[str, Any], genres: dict[str, Any],
        first: date, since: date,
    ) -> str | None:
        if self.ai is None:
            return None
        from executive_copilot.services.ai import AITextRequest

        data: dict[str, Any] = {
            "reproducciones": summary["plays"], "minutos": summary["minutes"],
            "artistas": [(r["name"], r["plays"]) for r in summary.get("top_artist", [])[:10]],
            "albumes": [(r["name"], r["plays"]) for r in albums.get("top_album", [])[:6]],
            "generos": [(r["name"], r["plays"]) for r in genres.get("top_genre", [])[:6]],
            "artistas_nuevos": summary.get("new_artists", [])[:8],
        }
        previous_first = (first - timedelta(days=1)).replace(day=1)
        if previous_first >= since.replace(day=1):
            prev = self.index.history(
                from_date=previous_first.isoformat(), to_date=(first - timedelta(days=1)).isoformat(),
                by="artist", limit=8,
            )
            if prev.get("plays"):
                data["mes_anterior"] = {
                    "reproducciones": prev["plays"],
                    "artistas": [(r["name"], r["plays"]) for r in prev.get("top_artist", [])],
                }
        try:
            reply = await self.ai.generate_text(AITextRequest(
                input=AI_PROMPT.format(
                    period=label,
                    data=json.dumps(data, ensure_ascii=False),
                    compare=(
                        "Compara brevemente con mes_anterior."
                        if "mes_anterior" in data
                        else "No hay datos de otros meses: no compares ni menciones otros meses."
                    ),
                ),
                max_output_tokens=200,
                temperature=0.2,
            ))
        except Exception as e:
            logger.warning("Music AI comment failed", error=str(e))
            return None
        text = (reply.text or "").strip()
        return text or None

    def _library_note(
        self, artists: list[dict[str, Any]], links: dict[str, str], today: date, context: ContextNotes | None = None
    ) -> tuple[dict[str, Any], str]:
        overview = self.index.overview()
        # "New" covers the whole cycle (previous due day on), so re-running within a cycle keeps the list.
        since_day = last_due(last_due(today, self.day) - timedelta(days=1), self.day)
        since = datetime.combine(since_day, datetime.min.time()).timestamp()
        formats = overview.get("formats", {})
        lines = [
            "# Biblioteca musical",
            "",
            f"> Generada el {spanish_date(today)} desde las etiquetas de los archivos (solo lectura) y las "
            f"reproducciones de Swinsian. Se actualiza cada mes el día {self.day}.",
            "",
            "## Resumen",
            "",
            f"- **{num(overview['tracks'])}** pistas · **{num(overview.get('albums'))}** álbumes · "
            f"**{num(overview.get('artists'))}** artistas · **{num(overview.get('hours'))} h** · "
            f"{overview.get('size_gb', 0)} GB",
            f"- Sin pérdida: {overview.get('lossless_pct', 0)}% · "
            + " · ".join(f"{fmt} {num(n)}" for fmt, n in formats.items()),
        ]
        if overview.get("plays_total"):
            lines.append(
                f"- Reproducciones registradas: {num(overview['plays_total'])} en {num(overview.get('tracks_played'))} "
                f"pistas · historial con fecha desde {overview.get('history_since') or '–'}"
            )

        with self.index.connect() as conn:
            added = conn.execute(
                "SELECT coalesce(albumartist, artist) a, album, min(year) year, count(*) n, min(added_at) t, "
                "max(format) format, max(codec) codec, max(bitrate) bitrate, max(sample_rate) sample_rate, "
                "max(bit_depth) bit_depth, max(lossless) lossless FROM tracks WHERE album IS NOT NULL "
                "GROUP BY norm(a), norm(album) HAVING min(added_at) >= ? ORDER BY t DESC",
                (since,),
            ).fetchall()
        lines += ["", f"## Agregado desde el {spanish_date(since_day)}", ""]
        if added:
            if len(added) > 40:
                lines.append(f"{len(added)} álbumes nuevos; los 40 más recientes:")
                lines.append("")
            for r in added[:40]:
                lines.append(
                    f"- {links.get(norm(r['a']), r['a'] or '–')} — {r['album']}"
                    + (f" ({r['year']})" if r["year"] else "") + f" · {r['n']} pistas · {fmt_quality(r)}"
                )
        else:
            lines.append("Nada nuevo.")

        if overview.get("history_since"):
            recent = self.index.history(days=30, by="artist", limit=10)
            if recent.get("plays"):
                lines += ["", "## Escucha reciente (30 días)", "",
                          f"{num(recent['plays'])} reproducciones · {num(recent.get('artists'))} artistas", ""]
                lines += [f"- {links.get(norm(r['name']), r['name'])} · {r['plays']}" for r in recent.get("top_artist", [])]
                lines += ["", f"Meses: [[{self.folder}/Escuchas/{today:%Y-%m}|{MONTHS[today.month - 1]}]] y la carpeta "
                          f"`{self.folder}/Escuchas`."]

        if overview.get("most_played_artists"):
            lines += ["", "## Más escuchados", ""]
            lines += [f"- {links.get(norm(a), a)} · {n}" for a, n in overview["most_played_artists"].items()]

        lines += ["", "## Géneros", "", "| Género | Pistas |", "|---|---|"]
        lines += [f"| {cell(g)} | {num(n)} |" for g, n in overview.get("top_genres", {}).items()]
        lines += ["", "## Décadas", "", "| Década | Pistas |", "|---|---|"]
        lines += [f"| {d} | {num(n)} |" for d, n in overview.get("decades", {}).items()]

        if context is not None and context.catalog:
            lines += ["", "## Música clásica por periodo", "", "| Periodo | Compositores | Pistas | Con más pistas |", "|---|---|---|---|"]
            for key, era in ERAS.items():
                members = sorted((c for c in context.catalog if c["period"] == key), key=lambda c: -len(c["tracks"]))
                if members:
                    top = ", ".join(context.composer_link(m) for m in members[:3])
                    lines.append(
                        f"| {context.era_link(key)} | {len(members)} | {sum(len(m['tracks']) for m in members)} | {top} |"
                    )
            lines += ["", f"Contexto de la música de pantalla: [[{self.folder}/Géneros/{CINE_NOTE}|{CINE_NOTE}]]."]

        if overview.get("playlists"):
            lines += ["", "## Playlists", ""]
            lines += [f"- {name} · {n} pistas" for name, n in overview["playlists"].items()]

        lines += ["", f"## Artistas ({len(artists)} con {self.min_tracks}+ pistas)", "",
                  "| Artista | Álbumes | Pistas | Géneros | Reprod. |", "|---|---|---|---|---|"]
        for a in artists:
            lines.append(
                f"| {links[a['key']]} | {len(a['albums'])} | {len(a['tracks'])} | "
                f"{cell(', '.join(a['genres'][:3]))} | {a['plays'] or ''} |"
            )
        frontmatter = {"tags": ["musica", "biblioteca"], "actualizado": today.isoformat()}
        return frontmatter, "\n".join(lines)


def build_music_notes(config: Any, ai_service: Any = None) -> MusicNotes:
    """MusicNotes from config; raises MusicIndexError when music or the vault are not configured."""
    from pathlib import Path

    from executive_copilot.services.music_index import build_music_index

    index = build_music_index(config)
    music = config.music
    if not music.obsidian_folder:
        raise MusicIndexError("music.obsidian_folder is empty: Obsidian notes are off")
    obs = config.obsidian
    if not obs.enabled or not obs.vault_path:
        raise MusicIndexError("Obsidian vault not configured (OBSIDIAN_VAULT_PATH)")
    knowledge = getattr(config, "knowledge", None)
    return MusicNotes(
        index,
        Path(obs.vault_path),
        music.obsidian_folder,
        day=music.obsidian_day,
        min_tracks=music.artist_min_tracks,
        ai_service=ai_service if music.use_ai else None,
        coordination_dir=knowledge.state_dir if knowledge is not None and knowledge.enabled else None,
        profiles=music.profiles,
        composer_min_tracks=music.composer_min_tracks,
        reflection_folders=music.reflection_folders,
        reflection_exclude=music.reflection_exclude,
    )
