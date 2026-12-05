"""Context for classical and screen music: name resolution, cached profiles, periods and vault notes."""

from __future__ import annotations

import json
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from executive_copilot.services import music_index as mi
from executive_copilot.services import music_profiles as mp
from executive_copilot.services.music_glossary import (
    forms_in,
    is_classical_genre,
    is_soundtrack_genre,
    period_for,
)
from executive_copilot.services.music_index import MusicIndex
from executive_copilot.services.music_notes import MusicNotes
from executive_copilot.services.music_reflections import related, scan_reflections, terms_for

if TYPE_CHECKING:
    from pathlib import Path


# --- names and glossary ---------------------------------------------------------------


def test_composer_tags_become_clean_names() -> None:
    assert mp.split_composers("Bach, J. S.; Handel, George Frideric") == ["J. S. Bach", "George Frideric Handel"]
    assert mp.clean_person("Boyce, William (1711-1779)") == "William Boyce"
    assert mp.name_key("Dvořák, Antonín") == mp.name_key("antonin dvorak")


def test_same_person_allows_spelling_variants_but_not_other_people() -> None:
    assert mp.same_person("Rachmaninov", "Sergei Rachmaninoff")
    assert mp.same_person("Peter Ilyich Tchaikovsky", "Pyotr Ilyich Tchaikovsky")
    assert not mp.same_person("Bach", "Johann Strauss")
    assert not mp.same_person("John Williams", "John Cage")
    assert mp.identical_name("Antonio Vivaldi", "Antonio Vivaldi")
    assert not mp.identical_name("Bach", "Johann Sebastian Bach")
    assert not mp.identical_name("Wolfgang Amadeus Mozart", "death of Wolfgang Amadeus Mozart")


def test_period_is_where_the_composer_was_about_thirty() -> None:
    assert period_for(1685, 1750) == "barroco"
    assert period_for(1756, 1791) == "clasicismo"  # Mozart died at 35: the year of his death wins over 1786
    assert period_for(1810, 1849) == "romanticismo"
    assert period_for(1873, 1943) == "romanticismo"
    assert period_for(1946, None) == "contemporaneo"
    assert period_for(None, None) is None


def test_genres_and_forms() -> None:
    assert is_classical_genre("Classical") and is_classical_genre("Clásica")
    assert not is_classical_genre("Rock clásico")
    assert is_soundtrack_genre("Soundtrack") and not is_soundtrack_genre("Rock")
    found, catalogues = forms_in("Piano Concerto No. 21, K. 467", "piano concerto no 21 k 467")
    assert "concierto" in found and "K" in catalogues
    found, catalogues = forms_in("Fugue in C, BWV 846", "fugue in c bwv 846")
    assert "fuga" in found and "BWV" in catalogues


def test_summary_is_cut_at_a_sentence() -> None:
    text = "Primera frase larga. " * 100
    cut = mp.short_summary(text, 100)
    assert len(cut) <= 100 and cut.endswith(".")


# --- Wikidata client ------------------------------------------------------------------


def wiki_transport(calls: list[dict[str, str]], status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        calls.append(params)
        if status != 200:
            return httpx.Response(status, headers={"retry-after": "0"})
        action = params.get("action")
        if action == "wbsearchentities":
            return httpx.Response(200, json={"search": [
                {"id": "Q255", "label": "Ludwig van Beethoven", "description": "German composer and pianist"},
                {"id": "Q1", "label": "Beethoven", "description": "1936 film"},
            ]})
        if action == "wbgetentities" and params.get("props") == "labels":
            return httpx.Response(200, json={"entities": {
                "Q183": {"labels": {"es": {"value": "Alemania"}}}, "Q6581": {"labels": {"es": {"value": "piano"}}},
            }})
        if action == "wbgetentities":
            return httpx.Response(200, json={"entities": {"Q255": {
                "labels": {"es": {"value": "Ludwig van Beethoven"}},
                "descriptions": {"es": {"value": "compositor alemán"}},
                "claims": {
                    "P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q5"}}}}],
                    "P106": [{"mainsnak": {"datavalue": {"value": {"id": "Q36834"}}}}],
                    "P27": [{"mainsnak": {"datavalue": {"value": {"id": "Q183"}}}}],
                    "P1303": [{"mainsnak": {"datavalue": {"value": {"id": "Q6581"}}}}],
                    "P569": [{"mainsnak": {"datavalue": {"value": {"time": "+1770-12-17T00:00:00Z", "precision": 11}}}}],
                    "P570": [{"mainsnak": {"datavalue": {"value": {"time": "+1827-03-26T00:00:00Z", "precision": 11}}}}],
                },
                "sitelinks": {"eswiki": {"title": "Ludwig van Beethoven"}},
            }}})
        return httpx.Response(200, json={"query": {"pages": {"1": {
            "extract": "Ludwig van Beethoven fue un compositor alemán.", "fullurl": "https://es.wikipedia.org/wiki/Beethoven",
        }}}})

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_resolve_picks_the_musician_and_reads_the_facts() -> None:
    calls: list[dict[str, str]] = []
    wiki = mp.WikiProfiles("es", transport=wiki_transport(calls), delay=0)
    try:
        profile = await wiki.resolve("Ludwig van Beethoven", prefer_composer=True)
    finally:
        await wiki.close()
    assert profile is not None
    assert profile["qid"] == "Q255" and profile["confidence"] == "exact" and profile["is_composer"]
    assert (profile["born"], profile["died"], profile["countries"], profile["instruments"]) == (1770, 1827, ["Alemania"], ["piano"])
    assert profile["summary"].startswith("Ludwig van Beethoven fue") and profile["url"].endswith("Beethoven")
    assert not any("film" in str(c) for c in calls)  # nothing but the name goes out


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error"), [(403, mp.WikiBlocked), (429, mp.WikiBusy)])
async def test_blocked_or_throttled_stops_instead_of_retrying_around_it(
    status: int, error: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(mp.asyncio, "sleep", no_sleep)
    wiki = mp.WikiProfiles("es", transport=wiki_transport([], status), delay=0)
    try:
        with pytest.raises(error):
            await wiki.resolve("Mozart")
    finally:
        await wiki.close()


def test_discographies_and_albums_are_not_musicians() -> None:
    assert not mp.WikiProfiles._is_musician("Wikimedia band discography")
    assert not mp.WikiProfiles._is_musician("álbum de música de Soda Stereo")
    assert not mp.WikiProfiles._is_musician("1791 death of Austrian composer Mozart")
    assert mp.WikiProfiles._is_musician("banda alemana de metal industrial")


def test_user_agent_only_carries_a_contact_when_configured() -> None:
    assert "@" not in mp.user_agent(None)
    assert mp.user_agent("me@example.com").endswith("(me@example.com)")


# --- reflections -----------------------------------------------------------------------


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_reflections_are_found_by_type_and_the_excluded_ones_are_left_out(tmp_path: Path) -> None:
    write(tmp_path / "Personal/Mozart - Lacrimosa.md", "---\ntype: reflection\n---\nMozart y el juicio.")
    write(tmp_path / "Personal/Musica.md", "---\ntype: personal\n---\nMi música: el barroco me calma.")
    write(tmp_path / "Personal/Personalidad/Test.md", "---\ntype: reflection\n---\nMozart")
    write(tmp_path / "Personal/Otra.md", "Sin frontmatter: Mozart")
    write(tmp_path / "Personal/Música/Mozart.md", "---\ntype: reflection\n---\ngenerada")
    found = scan_reflections(tmp_path, ["Personal"], ["Personal/Personalidad/*"], skip="Personal/Música")
    assert {r.title: r.kind for r in found} == {"Mozart - Lacrimosa": "reflection", "Musica": "personal"}
    assert [r.title for r in related(found, terms_for("Wolfgang Amadeus Mozart"))] == ["Mozart - Lacrimosa"]
    assert [r.title for r in related(found, ["barroco"])] == ["Musica"]


# --- catalog, context and notes --------------------------------------------------------


TRACKS = {
    "Karajan__Mozart Requiem__Lacrimosa K. 626__Classical__1962__Mozart, Wolfgang Amadeus": "mp3",
    "Karajan__Mozart Requiem__Dies irae K. 626__Classical__1962__Mozart, Wolfgang Amadeus": "mp3",
    "Karajan__Mozart Requiem__Kyrie K. 626__Classical__1962__Mozart, Wolfgang Amadeus": "mp3",
    "Gould__Goldberg__Aria BWV 988__Classical__1955__Bach, Johann Sebastian": "mp3",
    "Hans Zimmer__Dune__Paul's Dream__Soundtrack__2021__Hans Zimmer": "mp3",
}


def tags_from_name(path: Path) -> dict[str, Any]:
    artist, album, title, genre, year, composer = path.stem.split("__")
    return {
        "title": title, "artist": artist, "album": album, "albumartist": artist, "genre": genre, "composer": composer,
        "year": int(year), "track_no": 1, "duration": 240.0, "format": "mp3", "lossless": 0, "bitrate": 320,
        "sample_rate": 44100, "bit_depth": 16,
    }


def profile(qid: str, name: str, born: int, died: int, *, composer: bool = True, kind: str = "person") -> dict[str, Any]:
    return {
        "qid": qid, "name": name, "description": "compositor", "kind": kind, "is_composer": composer, "born": born,
        "died": died, "countries": ["Austria"], "instruments": ["piano"], "movements": ["Clasicismo"],
        "summary": f"{name} fue un compositor del periodo.", "summary_lang": "es", "url": f"https://es.wikipedia.org/{qid}",
        "confidence": "exact",
    }


@pytest.fixture
def notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MusicNotes:
    root = tmp_path / "Music"
    root.mkdir()
    for name, ext in TRACKS.items():
        (root / f"{name}.{ext}").write_bytes(b"x")
    monkeypatch.setattr(mi, "read_tags", tags_from_name)
    index = MusicIndex([root], tmp_path / "music.db", ["mp3"])
    index.refresh()
    with index.connect() as conn:
        mp.save_profile(conn, "wolfgang amadeus mozart", profile("Q254", "Wolfgang Amadeus Mozart", 1756, 1791))
        mp.save_profile(conn, "johann sebastian bach", {
            **profile("Q1339", "Johann Sebastian Bach", 1685, 1750), "confidence": "surname",
        })
        mp.save_profile(conn, "hans zimmer", profile("Q1", "Hans Zimmer", 1957, 2100))
        conn.execute(
            "INSERT INTO connections (qid, fingerprint, text, created_at) VALUES ('Q254', 'x', "
            "'**Conexión propuesta:** una pregunta sobre [[Mozart - Lacrimosa]].', 0)"
        )
    vault = tmp_path / "vault"
    write(vault / "Personal/Mozart - Lacrimosa.md", "---\ntype: reflection\n---\nMozart y el juicio de la existencia.")
    write(vault / "Personal/Musica.md", "---\ntype: personal\n---\nSecreto personal sobre el barroco.")
    return MusicNotes(
        index, vault, "Personal/Música", min_tracks=1, profiles=True, composer_min_tracks=1,
        reflection_folders=["Personal"], reflection_exclude=[],
    )


def test_catalog_groups_tracks_by_composer_and_period(notes: MusicNotes) -> None:
    catalog = mp.classical_catalog(notes.index, 1)
    assert [(c["name"], c["period"], len(c["tracks"])) for c in catalog] == [
        ("Johann Sebastian Bach", "barroco", 1), ("Wolfgang Amadeus Mozart", "clasicismo", 3),
    ]  # Zimmer is not classical
    mozart = catalog[1]
    assert mozart["catalogues"]["K"] == 3 and {"requiem"} <= set(mozart["forms"])
    assert mp.period_summary(catalog)["Clasicismo"]["tracks"] == 3


def test_tools_get_context_with_the_caution_and_the_connection(notes: MusicNotes) -> None:
    detail = notes.index.detail(artist="Mozart")  # the composer tag matches, not only the performer
    assert detail["tracks"] == 3 and detail["context"]["name"] == "Wolfgang Amadeus Mozart"
    assert detail["context"]["period_approx"].startswith("Clasicismo")
    assert "Interpretation proposed" in detail["context"]["possible_connection"]
    bach = mp.context_for(notes.index, "Johann Sebastian Bach")
    assert bach is not None and "verify" in bach["match"]
    assert "Clasicismo" in notes.index.overview()["classical_by_period"]


@pytest.mark.asyncio
async def test_export_writes_composer_period_and_screen_notes(notes: MusicNotes) -> None:
    stats = await notes.export(force=True, today=date(2026, 12, 4))
    folder = notes.vault / "Personal/Música"
    assert stats["composers"] == 2 and stats["periods"] == 2

    mozart = (folder / "Compositores/Wolfgang Amadeus Mozart.md").read_text()
    assert "Periodo aproximado: [[Personal/Música/Épocas/Clasicismo|Clasicismo]]" in mozart
    assert "**Réquiem**" in mozart and "K. / KV" in mozart  # form and catalogue found in the titles
    assert "[[Personal/Mozart - Lacrimosa|Mozart - Lacrimosa]]" in mozart  # vault note linked
    assert "Posibles conexiones con tus reflexiones" in mozart and "No son hechos" in mozart

    bach = (folder / "Compositores/Johann Sebastian Bach.md").read_text()
    assert "Identificación aproximada (solo coincide el apellido)" in bach
    assert "Posibles conexiones" not in bach  # nothing cached for him

    era = (folder / "Épocas/Barroco.md").read_text()
    assert "Bajo continuo" in era and "[[Personal/Música/Compositores/Johann Sebastian Bach|" in era
    assert "[[Personal/Musica|Musica]]" in era  # a personal note is linked, locally

    cine = (folder / "Géneros/Música de cine y series.md").read_text()
    assert "Leitmotiv" in cine and "Hans Zimmer" in cine
    assert "Compositores/Hans Zimmer" not in "".join(p.name for p in (folder / "Compositores").iterdir())

    artist = (folder / "Artistas/Hans Zimmer.md").read_text()
    assert "## Contexto" in artist and "Música de cine y series" in artist
    assert "Mozart" in (folder / "Biblioteca.md").read_text()
    assert "Música clásica por periodo" in (folder / "Biblioteca.md").read_text()


@pytest.mark.asyncio
async def test_reexport_does_not_churn_the_new_notes(notes: MusicNotes) -> None:
    await notes.export(force=True, today=date(2026, 12, 4))
    again = await notes.export(force=True, today=date(2026, 12, 4))
    assert again["written"] == 0


@pytest.mark.asyncio
async def test_only_titles_of_reflections_reach_the_model(notes: MusicNotes) -> None:
    prompts: list[str] = []

    class Reply:
        text = "**Conexión propuesta:** x [[Mozart - Lacrimosa]] y [[No existe]]."

    class FakeAI:
        async def generate_text(self, request: Any) -> Reply:
            prompts.append(request.input)
            return Reply()

    catalog = mp.classical_catalog(notes.index, 1)
    reflections = scan_reflections(notes.vault, ["Personal"], [])
    themes = [r.title for r in reflections if r.kind == "reflection"]
    stats = await mp.refresh_connections(notes.index, FakeAI(), themes, catalog, budget=5)
    assert stats["written"] == 2
    joined = "\n".join(prompts)
    assert "Mozart - Lacrimosa" in joined
    assert "juicio de la existencia" not in joined and "Secreto personal" not in joined and "Musica" not in joined
    with notes.index.connect() as conn:
        text = conn.execute("SELECT text FROM connections WHERE qid = 'Q1339'").fetchone()["text"]
    assert "[[Mozart - Lacrimosa]]" in text and "[[No existe]]" not in text and "No existe" in text
    json.dumps(stats)
