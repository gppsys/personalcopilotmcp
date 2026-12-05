"""Context sections and notes for the music vault export: composers, periods and film music.

Built from three sources that never mix silently:

- fixed reference text (``music_glossary``): what a period or a form is,
- Wikidata/Wikipedia facts cached by ``music_profiles``: who the composer was,
- the user's own notes (``music_reflections``): linked locally by plain text matching.

Anything a model wrote (``connections``) is shown under its own heading, as a proposal and never as a fact.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, Any

from executive_copilot.services.music_glossary import (
    CATALOGUES,
    CINE,
    ERAS,
    FORMS,
    is_soundtrack_genre,
)
from executive_copilot.services.music_index import fmt_duration, norm
from executive_copilot.services.music_profiles import short_summary, split_composers
from executive_copilot.services.music_reflections import related, terms_for

if TYPE_CHECKING:
    from executive_copilot.services.music_reflections import Reflection

# Words that identify a period in the user's own notes (generic ones such as "clasica" are left out on purpose).
ERA_TERMS = {
    "barroco": ["barroco", "barroca"],
    "clasicismo": ["clasicismo"],
    "romanticismo": ["romanticismo", "romantico", "romantica"],
    "siglo-xx": ["siglo xx"],
    "contemporaneo": [],
}
CINE_TERMS = ["banda sonora", "bandas sonoras", "soundtrack", "musica de cine"]
CINE_NOTE = "Música de cine y series"
APPROX = {
    "surname": "solo coincide el apellido",
    "homonym": "hay varias personas con ese nombre",
}


def _plain(text: str) -> str:
    return re.sub(r"[*_]", "", text)


def _years(profile: dict[str, Any]) -> str:
    if not profile.get("born"):
        return ""
    return f"{profile['born']}–{profile['died'] or ''}"


def _cell(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text if text is not None else "")).replace("|", "\\|").strip()


def link_to(reflection: Reflection) -> str:
    return f"[[{reflection.path.removesuffix('.md')}|{reflection.title}]]"


class ContextNotes:
    """Renders the composer, period and film-music notes and the "Contexto" block of artist notes."""

    def __init__(
        self,
        folder: str,
        catalog: list[dict[str, Any]],
        reflections: list[Reflection],
        connections: dict[str, str],
        profile_lookup: Any,
        file_name: Any,
    ) -> None:
        self.folder = folder
        self.catalog = catalog
        self.reflections = reflections
        self.connections = connections  # qid -> proposed text (AI, cached)
        self.profile_lookup = profile_lookup  # name -> profile dict | None
        self.file_name = file_name  # name -> safe file name
        self.by_qid = {c["qid"]: c for c in catalog}

    # --- links ---

    def composer_link(self, entry: dict[str, Any]) -> str:
        return f"[[{self.folder}/Compositores/{self.file_name(entry['name'])}|{entry['name']}]]"

    def era_link(self, key: str) -> str:
        return f"[[{self.folder}/Épocas/{ERAS[key]['name']}|{ERAS[key]['name']}]]"

    def _notes_for(self, terms: list[str], limit: int = 3) -> list[str]:
        return [link_to(r) for r in related(self.reflections, terms, limit=limit)] if terms else []

    # --- composers ---

    def composer_note(self, entry: dict[str, Any]) -> tuple[dict[str, Any], str]:
        era = ERAS.get(entry["period"] or "")
        tracks = entry["tracks"]
        facts = [x for x in (
            _years(entry), ", ".join(entry["countries"]), ", ".join(entry["instruments"]), ", ".join(entry["movements"])
        ) if x]
        lines = [f"# {entry['name']}", ""]
        if entry["description"]:
            lines.append(f"*{entry['description']}*")
        if facts:
            lines.append("**" + " · ".join(facts) + "**")
        if era:
            lines.append(f"Periodo aproximado: {self.era_link(entry['period'])} ({era['span']}).")
        confidences = entry["confidences"] - {"exact"}
        if confidences:
            why = " / ".join(sorted(APPROX.get(c, c) for c in confidences))
            lines += ["", f"> ⚠ Identificación aproximada ({why}): verifica que sea la persona correcta."]
        if entry["summary"]:
            lines += ["", "## Quién fue", "", short_summary(entry["summary"])]
            if entry["url"]:
                lines += ["", f"Fuente: {entry['url']} (Wikipedia, vía Wikidata)."]

        if era:
            lines += ["", f"## Elementos de su periodo ({era['name']})", ""]
            lines += [f"- {s}" for s in era["style"]]
            lines += ["", f"Más contexto histórico en {self.era_link(entry['period'])}."]

        if entry["forms"] or entry["catalogues"]:
            lines += ["", "## Formas y catálogos en tu biblioteca", ""]
            for key, count in entry["forms"].most_common():
                lines.append(f"- **{FORMS[key][1]}** ({count}): {FORMS[key][2]}")
            for key, count in entry["catalogues"].most_common():
                lines.append(f"- **{CATALOGUES[key][1]}** ({count}): {_plain(CATALOGUES[key][2])}")

        albums: dict[str, list[Any]] = {}
        for t in tracks:
            albums.setdefault(t["album"] or "(sin álbum)", []).append(t)
        lines += ["", "## En tu biblioteca", "",
                  f"**{len(tracks)} pistas · {fmt_duration(sum(t['duration'] or 0 for t in tracks))}**"
                  + (f" · reproducciones: {entry['plays']}" if entry["plays"] else ""), "",
                  "| Álbum | Intérprete | Pistas | Duración | Reprod. |", "|---|---|---|---|---|"]
        for album, items in sorted(albums.items(), key=lambda kv: (-len(kv[1]), norm(kv[0])))[:40]:
            performers = ", ".join(dict.fromkeys(t["albumartist"] or t["artist"] for t in items if t["albumartist"] or t["artist"]))
            lines.append(
                f"| {_cell(album)} | {_cell(performers[:80])} | {len(items)} | "
                f"{fmt_duration(sum(t['duration'] or 0 for t in items))} | {sum(t['plays'] for t in items) or ''} |"
            )
        if len(albums) > 40:
            lines.append(f"\n… y {len(albums) - 40} álbumes más.")

        mentions = self._notes_for(terms_for(entry["name"]))
        if mentions:
            lines += ["", "## En tu vault", "", "Notas tuyas que mencionan a este compositor (coincidencia de texto):", ""]
            lines += [f"- {m}" for m in mentions]
        proposal = self.connections.get(entry["qid"])
        if proposal:
            lines += [
                "", "## Posibles conexiones con tus reflexiones", "",
                "> Interpretaciones propuestas por un modelo a partir de los *títulos* de tus reflexiones y de datos públicos "
                "del compositor. No son hechos ni dicen lo que piensas: tómalas como preguntas.", "", proposal,
            ]
        lines += ["", f"[[{self.folder}/Biblioteca|Biblioteca musical]]"]
        frontmatter = {
            "tags": ["musica", "compositor"], "compositor": entry["name"], "periodo": era["name"] if era else None,
            "nacimiento": entry["born"], "fallecimiento": entry["died"],
        }
        return {k: v for k, v in frontmatter.items() if v}, "\n".join(lines)

    # --- periods ---

    def era_note(self, key: str) -> tuple[dict[str, Any], str]:
        era = ERAS[key]
        members = sorted((c for c in self.catalog if c["period"] == key), key=lambda c: -len(c["tracks"]))
        lines = [f"# {era['name']}", "", f"**{era['span']}** · fechas convencionales y aproximadas: los estilos se solapan.",
                 "", "## Contexto histórico", ""]
        lines += [f"- {c}" for c in era["context"]]
        lines += ["", "## Elementos del estilo", ""] + [f"- {s}" for s in era["style"]]
        lines += ["", "## Formas habituales", "", era["forms"] + ".", "", "## Figuras clave", "", era["figures"] + "."]
        if members:
            lines += ["", "## En tu biblioteca", "",
                      f"**{len(members)} compositores · {sum(len(m['tracks']) for m in members)} pistas · "
                      f"{fmt_duration(sum(t['duration'] or 0 for m in members for t in m['tracks']))}**", "",
                      "| Compositor | Años | Pistas | Duración | Reprod. |", "|---|---|---|---|---|"]
            for m in members:
                lines.append(
                    f"| {self.composer_link(m)} | {_years(m)} | {len(m['tracks'])} | "
                    f"{fmt_duration(sum(t['duration'] or 0 for t in m['tracks']))} | {m['plays'] or ''} |"
                )
            forms: Counter[str] = Counter()
            for m in members:
                forms.update(m["forms"])
            if forms:
                lines += ["", "Formas que aparecen en los títulos: "
                          + ", ".join(f"{FORMS[k][1]} ({n})" for k, n in forms.most_common(8)) + "."]
        mentions = self._notes_for(ERA_TERMS.get(key, []))
        if mentions:
            lines += ["", "## En tu vault", "", "Notas tuyas que mencionan este periodo (coincidencia de texto):", ""]
            lines += [f"- {m}" for m in mentions]
        lines += ["", f"[[{self.folder}/Biblioteca|Biblioteca musical]]"]
        return {"tags": ["musica", "periodo"], "periodo": era["name"]}, "\n".join(lines)

    # --- film and series music ---

    def cine_note(self, tracks: list[Any]) -> tuple[dict[str, Any], str]:
        lines = [f"# {CINE['name']}", "", f"**{CINE['span']}**", "", "## Contexto histórico", ""]
        lines += [f"- {c}" for c in CINE["context"]] + ["", "## Elementos del género", ""] + [f"- {s}" for s in CINE["style"]]
        owners: Counter[str] = Counter()
        for t in tracks:
            names = split_composers(t["composer"]) if t["composer"] else [t["albumartist"] or t["artist"] or ""]
            owners.update(n for n in names if n)
        if tracks:
            lines += ["", "## En tu biblioteca", "",
                      f"**{len(tracks)} pistas · {fmt_duration(sum(t['duration'] or 0 for t in tracks))}**", "",
                      "| Compositor o artista | Pistas | Quién fue |", "|---|---|---|"]
            for name, count in owners.most_common(25):
                profile = self.profile_lookup(name)
                about = profile["description"] if profile and profile["kind"] == "person" else ""
                if profile and profile.get("confidence") not in (None, "exact"):
                    about = f"{about} (identificación aproximada)".strip()
                lines.append(f"| {_cell(name)} | {count} | {_cell(about)} |")
        mentions = self._notes_for(CINE_TERMS)
        if mentions:
            lines += ["", "## En tu vault", ""] + [f"- {m}" for m in mentions]
        lines += ["", f"[[{self.folder}/Biblioteca|Biblioteca musical]]"]
        return {"tags": ["musica", "genero"], "genero": CINE["name"]}, "\n".join(lines)

    # --- block inside artist notes ---

    def artist_context(self, artist: dict[str, Any]) -> list[str]:
        """Lines for the "Contexto" section of an artist note (empty when there is nothing to say)."""
        profile = self.profile_lookup(artist["name"])
        lines: list[str] = []
        if profile is not None:
            entry = self.by_qid.get(profile["qid"])
            facts = [x for x in (_years(profile), ", ".join(profile["countries"]), ", ".join(profile["instruments"])) if x]
            if profile["description"]:
                lines.append(f"*{profile['description']}*" + (f" · {' · '.join(facts)}" if facts else ""))
            confidence = profile.get("confidence")
            if confidence and confidence != "exact":
                lines.append(f"> ⚠ Identificación aproximada ({APPROX.get(confidence, confidence)}): verifica que sea la misma persona.")
            if profile["summary"]:
                lines += ["", short_summary(profile["summary"], 450)]
                if profile["url"]:
                    lines.append(f"Fuente: {profile['url']}")
            if entry:
                lines += ["", f"Compositor de música clásica en tu biblioteca: {self.composer_link(entry)}"
                          + (f" · periodo {self.era_link(entry['period'])}" if entry["period"] else "")]
            elif profile["period"] and profile["is_composer"] and profile["period"] in ERAS:
                lines += ["", f"Periodo aproximado: {self.era_link(profile['period'])}"]
        if any(is_soundtrack_genre(t["genre"]) for t in artist["tracks"]):
            lines += ["", f"Incluye música de pantalla: [[{self.folder}/Géneros/{CINE_NOTE}|{CINE_NOTE}]]"]
        if not lines:
            return []
        return ["", "## Contexto", "", *lines]


def soundtrack_tracks(rows: list[Any]) -> list[Any]:
    return [t for t in rows if is_soundtrack_genre(t["genre"])]

