"""Context for composers and artists: Wikidata facts, a Wikipedia summary, period and forms.

Only public, keyless sources are used, one artist name per request, and the
result is cached in ``music_index.db`` (names are looked up once; misses are
retried after 60 days, profiles refreshed yearly). Nothing from the user's files
beyond the artist or composer name leaves the machine, and the client name
carries no personal data.

Tags are messy ("Bach", "Boyce, William (1711-1779)", "Marianelli"), so a name is
only accepted when the matched Wikidata entity is a musician or an ensemble,
and uncertain matches are recorded as such (``confidence``) so the notes can say so:

- ``exact``    the full name matched an entity
- ``surname``  found by a text search from a partial name ("Bach")
- ``homonym``  several musicians share that exact name; the best-known composer was taken

The catalogue of classical composers groups every spelling of a name under one
Wikidata entity and finds the forms (sonata, fugue…) and catalogue numbers
(BWV, K., Op.…) in the titles of their tracks.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import re
import time
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any

import httpx

from executive_copilot.logging import get_logger
from executive_copilot.services.music_glossary import (
    CATALOGUES,
    ERAS,
    FORMS,
    forms_in,
    is_classical_genre,
    period_for,
)
from executive_copilot.services.music_index import norm

if TYPE_CHECKING:
    from executive_copilot.services.music_index import MusicIndex

logger = get_logger(__name__)

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
USER_AGENT = "ExecutiveCopilot/1.0 (personal music library)"
NOT_FOUND_RETRY_DAYS = 60
PROFILE_REFRESH_DAYS = 365
CONNECTION_REFRESH_DAYS = 60
CONNECTION_VERSION = "v2"
SUMMARY_CHARS = 900
SKIP_NAMES = {
    "various artists", "varios artistas", "various", "va", "unknown artist", "artista desconocido",
    "original soundtrack", "soundtrack", "compilation",
}

_YEARS = re.compile(r"\s*\([^()]*\d{3,4}[^()]*\)")
_SPLIT = re.compile(r"\s*(?:;|/|\s&\s|\sand\s|\sy\s)\s*")
_MUSIC = re.compile(
    r"compositor|composer|m[uú]sic|pianist|cantante|singer|director de orquesta|conductor|guitar|violin|"
    r"violonchel|cellist|organist|orquest|orchestra|\bbanda\b|\bband\b|\bgrupo\b|\bgroup\b|ensemble|conjunto|"
    r"\bcoro\b|choir|rapper|productor|producer|\bdj\b|songwriter|cantautor|vocalist|trompet|trumpet|saxof|"
    r"saxoph|bajista|bassist|baterista|drummer|arpista|harp|soprano|\btenor|bar[ií]tono|baritone|mezzo|"
    r"contralto|clarinet|flaut|flute|[oó]pera|clavecin|harpsichord",
    re.I,
)
_COMPOSER = re.compile(r"compositor|composer", re.I)
_NOT_A_MUSICIAN = re.compile(r"disambiguation|desambiguaci|apellido|surname|family name|nombre|given name|miniserie|película|\bfilm\b|discograf|discograph|\balbum\b|\b[aá]lbum\b|canci[oó]n|\bsong\b|\bsingle\b|lista de|list of|death of|muerte de|award|premio|written work|school", re.I)
_GROUP = re.compile(r"banda|band\b|grupo|group|orquesta|orchestra|ensemble|conjunto|coro\b|choir|cuarteto|quartet|d[uú]o\b", re.I)


def user_agent(contact: str | None = None) -> str:
    """Client name for Wikimedia; the contact is only included when the user configured one."""
    return f"{USER_AGENT} ({contact.strip()})" if contact and contact.strip() else USER_AGENT


def clean_person(raw: str | None, flip: bool = True) -> str:
    """"Boyce, William (1711-1779)" -> "William Boyce"."""
    text = re.sub(r"\s+", " ", _YEARS.sub("", raw or "")).strip(" ,;")
    if flip and text.count(",") == 1:
        last, first = (part.strip() for part in text.split(","))
        if last and first and len(last.split()) <= 3:
            text = f"{first} {last}"
    return text


def split_composers(raw: str | None) -> list[str]:
    """The composers named in a composer tag ("Bach, J. S.; Handel, G. F.")."""
    names = []
    for part in _SPLIT.split(raw or ""):
        name = clean_person(part)
        if name and name_key(name) not in SKIP_NAMES:
            names.append(name)
    return list(dict.fromkeys(names))


def name_key(name: str | None) -> str:
    """Case-, accent- and punctuation-insensitive key of a person's name."""
    return re.sub(r"[^a-z0-9]+", " ", norm(clean_person(name))).strip()


def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9]+", " ", norm(text)).split()


def _tokens(text: str) -> set[str]:
    return set(_words(text))


def _similar(word: str, found: set[str], threshold: float) -> bool:
    return word in found or (len(word) >= 4 and any(difflib.SequenceMatcher(None, word, f).ratio() >= threshold for f in found))


def same_person(query: str, label: str) -> bool:
    """Whether ``label`` can be the person named by ``query``: the surname must match (spelling variants
    allowed: Rachmaninov / Rachmaninoff) and at least half of the other words (Peter / Pyotr, Serguéi / Sergei)."""
    wanted, found = _words(query), _tokens(label)
    if not wanted or not found:
        return False
    if not _similar(wanted[-1], found, 0.85):
        return False
    others = wanted[:-1]
    return not others or sum(_similar(w, found, 0.6) for w in others) >= (len(others) + 1) // 2


def identical_name(query: str, label: str) -> bool:
    """The label names exactly the same words (allowing the same variants), not just contains them."""
    return len(_words(query)) == len(_words(label)) and same_person(query, label) and same_person(label, query)


def short_summary(text: str, limit: int = SUMMARY_CHARS) -> str:
    """The summary cut at the end of a sentence."""
    text = re.sub(r"\s+", " ", re.sub("[\u200b\u200e\u200f\ufeff]", "", text or "")).strip()  # Wikipedia's invisible marks
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("; "))
    return cut[: end + 1] if end > limit * 0.5 else cut.rsplit(" ", 1)[0] + "…"


def _year(snak: dict[str, Any]) -> int | None:
    value = (snak.get("mainsnak") or {}).get("datavalue", {}).get("value")
    if not isinstance(value, dict) or "time" not in value or value.get("precision", 0) < 9:
        return None
    try:
        return int(value["time"][:5])
    except ValueError:
        return None


def _ids(claims: dict[str, Any], prop: str) -> list[str]:
    ids = []
    for snak in claims.get(prop, []):
        value = (snak.get("mainsnak") or {}).get("datavalue", {}).get("value")
        if isinstance(value, dict) and value.get("id"):
            ids.append(value["id"])
    return ids


class WikiBusy(RuntimeError):
    """Wikimedia asked to slow down; the run stops and resumes later."""


class WikiBlocked(RuntimeError):
    """Wikimedia refused this client (403, its robot policy): retrying only makes it worse."""


class WikiProfiles:
    """Resolves a person or ensemble name to a Wikidata entity with its Wikipedia summary."""

    def __init__(
        self, language: str = "es", transport: httpx.AsyncBaseTransport | None = None, delay: float = 2.0,
        contact: str | None = None,
    ) -> None:
        self.language = language
        self.base_delay = self.delay = delay  # anonymous clients are rate limited; slows down if asked to
        self.requests = 0
        self.throttled = 0
        self.labels: dict[str, str] = {}  # Wikidata ids already named (countries, instruments, movements…)
        self._client = httpx.AsyncClient(
            headers={"User-Agent": user_agent(contact), "Accept": "application/json"}, timeout=20, transport=transport,
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        for attempt in range(3):
            await asyncio.sleep(self.delay)
            self.requests += 1
            self.delay = max(self.base_delay, self.delay * 0.98)
            try:
                response = await self._client.get(url, params=params)
            except httpx.TransportError:
                if attempt == 2:
                    raise
                continue
            if response.status_code == 429:
                self.throttled += 1
                self.delay = min(self.delay * 1.6, 8.0)
                wait = min(float(response.headers.get("retry-after") or 10), 60)
                if attempt == 2:
                    raise WikiBusy("Wikimedia rate limit")
                await asyncio.sleep(wait + 1)
                continue
            if response.status_code == 403:
                raise WikiBlocked(
                    "Wikimedia refused the requests (403, robot policy): set music.contact (an e-mail or URL "
                    "for the User-Agent) as its policy asks"
                )
            if response.status_code == 404:
                return None
            if response.status_code >= 500:
                await asyncio.sleep(1 + attempt)
                continue
            response.raise_for_status()
            data: dict[str, Any] = response.json()
            return data
        return None

    async def _search(self, name: str, language: str) -> list[dict[str, Any]]:
        data = await self._get(WIKIDATA_API, {
            "action": "wbsearchentities", "search": name, "language": language, "uselang": language,
            "type": "item", "limit": 7, "format": "json",
        })
        return list((data or {}).get("search", []))

    @staticmethod
    def _is_musician(description: str | None) -> bool:
        return bool(description and _MUSIC.search(description) and not _NOT_A_MUSICIAN.search(description))

    async def _wikipedia_titles(self, name: str) -> list[tuple[str, str]]:
        """(language, title) of the best Wikipedia hits for a partial name, in the user's language first."""
        hits: list[tuple[str, str]] = []
        for language in dict.fromkeys([self.language, "en"]):
            word = "compositor" if language == "es" else "composer"
            data = await self._get(f"https://{language}.wikipedia.org/w/api.php", {
                "action": "query", "list": "search", "srsearch": f"{name} {word}", "srlimit": 3,
                "format": "json", "srprop": "",
            })
            hits += [(language, h["title"]) for h in ((data or {}).get("query") or {}).get("search", [])]
        return hits

    async def _entity(self, qid: str) -> dict[str, Any] | None:
        data = await self._get(WIKIDATA_API, {
            "action": "wbgetentities", "ids": qid, "props": "labels|descriptions|claims|sitelinks",
            "languages": f"{self.language}|en", "sitefilter": f"{self.language}wiki|enwiki", "format": "json",
        })
        entity = ((data or {}).get("entities") or {}).get(qid)
        return entity if entity and "missing" not in entity else None

    async def _labels(self, ids: list[str]) -> dict[str, str]:
        unknown = [i for i in ids if i not in self.labels]
        for start in range(0, len(unknown), 50):
            data = await self._get(WIKIDATA_API, {
                "action": "wbgetentities", "ids": "|".join(unknown[start : start + 50]), "props": "labels",
                "languages": f"{self.language}|en", "format": "json",
            })
            for qid, entity in ((data or {}).get("entities") or {}).items():
                found = entity.get("labels", {})
                label = (found.get(self.language) or found.get("en") or {}).get("value")
                if label:
                    self.labels[qid] = label
        return {i: self.labels[i] for i in ids if i in self.labels}

    async def _summary(self, sitelinks: dict[str, Any]) -> tuple[str, str, str]:
        """Introduction of the Wikipedia article (the first sentences), in the user's language if it exists."""
        for language in dict.fromkeys([self.language, "en"]):
            title = (sitelinks.get(f"{language}wiki") or {}).get("title")
            if not title:
                continue
            data = await self._get(f"https://{language}.wikipedia.org/w/api.php", {
                "action": "query", "prop": "extracts|info", "exintro": 1, "explaintext": 1, "exsentences": 7,
                "inprop": "url", "redirects": 1, "titles": title, "format": "json",
            })
            for page in (((data or {}).get("query") or {}).get("pages") or {}).values():
                extract = page.get("extract")
                if extract:
                    return short_summary(extract), language, page.get("fullurl", "")
        return "", "", ""

    async def resolve(self, name: str, prefer_composer: bool = False) -> dict[str, Any] | None:
        """Profile of the best-matching musician or ensemble, or None. Raises WikiBusy / httpx errors."""
        if not _words(name):
            return None
        found: tuple[str, str] | None = None  # (qid, confidence)

        for language in dict.fromkeys(["en", self.language]):
            valid = [
                c for c in await self._search(name, language)
                if self._is_musician(c.get("description")) and same_person(name, c.get("label") or "")
            ]
            if valid:
                composers = [c for c in valid if _COMPOSER.search(c.get("description") or "")]
                pool = composers if prefer_composer and composers else valid
                exact = [c for c in pool if identical_name(name, c["label"])]
                pick = exact[0] if exact else pool[0]
                homonyms = [c for c in pool if identical_name(name, c["label"])]
                found = (pick["id"], "surname" if not exact else ("homonym" if len(homonyms) > 1 else "exact"))
                break

        if found is None:  # partial names ("Bach", "Marianelli"): text search, then check the entity
            for language, title in await self._wikipedia_titles(name):
                data = await self._get(WIKIDATA_API, {
                    "action": "wbgetentities", "sites": f"{language}wiki", "titles": title, "props": "labels|descriptions",
                    "languages": f"{self.language}|en", "format": "json",
                })
                for qid, entity in ((data or {}).get("entities") or {}).items():
                    if "missing" in entity:
                        continue
                    texts = [v["value"] for v in entity.get("descriptions", {}).values()]
                    label = (entity.get("labels", {}).get(self.language) or entity.get("labels", {}).get("en") or {}).get("value", "")
                    if any(self._is_musician(t) for t in texts) and same_person(name, label):
                        found = (qid, "surname")
                        break
                if found:
                    break

        if found is None:
            return None
        result = await self._profile(*found)
        if result is not None and not result["name"]:  # an entity without a label in either language
            result["name"] = clean_person(name, flip=False)
        return result

    async def _profile(self, qid: str, confidence: str) -> dict[str, Any] | None:
        entity = await self._entity(qid)
        if entity is None:
            return None
        claims = entity.get("claims", {})
        person = "Q5" in _ids(claims, "P31")
        refs = {
            "countries": _ids(claims, "P27" if person else "P495")[:3],
            "instruments": _ids(claims, "P1303")[:4],
            "movements": [*_ids(claims, "P135"), *[g for g in _ids(claims, "P136") if g not in _ids(claims, "P135")]][:4],
        }
        labels = await self._labels(sorted({i for ids in refs.values() for i in ids}))

        def label(ids: list[str]) -> list[str]:
            return [labels[i] for i in ids if i in labels]

        names = entity.get("labels", {})
        descriptions = entity.get("descriptions", {})
        summary, summary_lang, url = await self._summary(entity.get("sitelinks", {}))
        born = _year((claims.get("P569") or claims.get("P571") or [{}])[0])
        died = _year((claims.get("P570") or claims.get("P576") or [{}])[0])
        return {
            "qid": qid,
            "name": (names.get(self.language) or names.get("en") or {}).get("value", ""),
            "description": (descriptions.get(self.language) or descriptions.get("en") or {}).get("value", ""),
            "kind": "person" if person else "group",
            "is_composer": "Q36834" in _ids(claims, "P106"),
            "born": born,
            "died": died,
            "countries": label(refs["countries"]),
            "instruments": label(refs["instruments"]),
            "movements": label(refs["movements"]),
            "summary": summary,
            "summary_lang": summary_lang,
            "url": url,
            "confidence": confidence,
        }


# --- cache ---------------------------------------------------------------------------


def _join(values: list[str]) -> str:
    return "; ".join(values)


def _split(value: str | None) -> list[str]:
    return [v for v in (value or "").split("; ") if v]


def save_profile(conn: Any, key: str, profile: dict[str, Any] | None) -> None:
    """Remember what a name resolved to (or that nothing matched)."""
    now = time.time()
    if profile is None:
        conn.execute(
            "INSERT OR REPLACE INTO profile_names (name_key, qid, confidence, checked_at) VALUES (?, NULL, NULL, ?)",
            (key, now),
        )
        return
    conn.execute(
        "INSERT OR REPLACE INTO profiles (qid, key, name, description, kind, is_composer, born, died, countries, "
        "instruments, movements, summary, summary_lang, url, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            profile["qid"], name_key(profile["name"]), profile["name"], profile["description"], profile["kind"],
            1 if profile["is_composer"] else 0, profile["born"], profile["died"], _join(profile["countries"]),
            _join(profile["instruments"]), _join(profile["movements"]), profile["summary"], profile["summary_lang"],
            profile["url"], now,
        ),
    )
    conn.execute(
        "INSERT OR REPLACE INTO profile_names (name_key, qid, confidence, checked_at) VALUES (?, ?, ?, ?)",
        (key, profile["qid"], profile["confidence"], now),
    )


def profile_targets(index: MusicIndex, artist_min_tracks: int = 10, composer_min_tracks: int = 3) -> list[tuple[str, str]]:
    """(name, kind) worth looking up: composers of classical tracks first, then artists with a note."""
    composers: Counter[str] = Counter()
    display: dict[str, str] = {}
    artists: Counter[str] = Counter()
    with index.connect() as conn:
        rows = conn.execute("SELECT artist, albumartist, composer, genre FROM tracks").fetchall()
    for row in rows:
        owner = row["albumartist"] or row["artist"]
        owners = [o for o in (clean_person(part, flip=False) for part in (owner or "").split(";")) if o]  # "A; B" credits
        for one in owners:
            if name_key(one) not in SKIP_NAMES:
                artists[one] += 1
        if not is_classical_genre(row["genre"]):
            continue
        names = split_composers(row["composer"]) if row["composer"] else owners
        for name in names:
            key = name_key(name)
            if key and key not in SKIP_NAMES:
                composers[key] += 1
                display.setdefault(key, name)
    targets = [(display[k], "composer") for k, n in composers.most_common() if n >= composer_min_tracks]
    targets += [(a, "artist") for a, n in artists.most_common() if n >= artist_min_tracks]
    seen: set[str] = set()
    unique = []
    for name, kind in targets:
        key = name_key(name)
        if key and key not in seen:
            seen.add(key)
            unique.append((name, kind))
    return unique


async def refresh_profiles(
    index: MusicIndex,
    wiki: WikiProfiles,
    *,
    artist_min_tracks: int = 10,
    composer_min_tracks: int = 3,
    budget: int = 400,
    seconds: float = 900,
) -> dict[str, Any]:
    """Look up the names that are missing or stale; resumable (stops at the budget or the time limit)."""
    now = time.time()
    with index.connect() as conn:
        known = {r["name_key"]: r for r in conn.execute("SELECT name_key, qid, checked_at FROM profile_names")}
        stale_profiles = {
            r["qid"] for r in conn.execute(
                "SELECT qid FROM profiles WHERE fetched_at < ?", (now - PROFILE_REFRESH_DAYS * 86400,)
            )
        }
    todo = []
    for name, kind in profile_targets(index, artist_min_tracks, composer_min_tracks):
        row = known.get(name_key(name))
        missed_long_ago = row is not None and row["qid"] is None and row["checked_at"] < now - NOT_FOUND_RETRY_DAYS * 86400
        if row is None or missed_long_ago or row["qid"] in stale_profiles:
            todo.append((name, kind))
    stats: dict[str, Any] = {"pending": len(todo), "resolved": 0, "not_found": 0, "errors": 0, "stopped": None}
    started = time.monotonic()
    with index.connect() as conn:
        wiki.labels.update(dict(conn.execute("SELECT qid, label FROM wikidata_labels").fetchall()))
    saved_labels = set(wiki.labels)
    for name, kind in todo[:budget]:
        if time.monotonic() - started > seconds:
            stats["stopped"] = "time limit"
            break
        try:
            profile = await wiki.resolve(clean_person(name, flip=False), prefer_composer=kind == "composer")
        except WikiBusy:
            stats["stopped"] = "Wikimedia asked to slow down"
            break
        except WikiBlocked as exc:
            stats["stopped"] = "blocked"
            stats["error"] = str(exc)
            break
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Profile lookup failed", name=name, error=str(exc))
            stats["errors"] += 1
            continue
        with index.connect() as conn:
            save_profile(conn, name_key(name), profile)
            conn.executemany(
                "INSERT OR REPLACE INTO wikidata_labels (qid, label) VALUES (?, ?)",
                [(q, wiki.labels[q]) for q in set(wiki.labels) - saved_labels],
            )
        saved_labels = set(wiki.labels)
        stats["resolved" if profile else "not_found"] += 1
        done = stats["resolved"] + stats["not_found"] + stats["errors"]
        if done % 10 == 0:
            logger.info("Music profiles", done=done, pending=len(todo), last=name, found=bool(profile))
    stats["remaining"] = max(0, len(todo) - stats["resolved"] - stats["not_found"] - stats["errors"])
    return stats


# --- reading the cache -------------------------------------------------------------------


def _profile_dict(row: Any, confidence: str | None = None) -> dict[str, Any]:
    return {
        "qid": row["qid"], "name": row["name"], "description": row["description"], "kind": row["kind"],
        "is_composer": bool(row["is_composer"]), "born": row["born"], "died": row["died"],
        "countries": _split(row["countries"]), "instruments": _split(row["instruments"]),
        "movements": _split(row["movements"]), "summary": row["summary"], "summary_lang": row["summary_lang"],
        "url": row["url"], "confidence": confidence,
        "period": period_for(row["born"], row["died"]) if row["kind"] == "person" else None,
    }


def profile_for(index: MusicIndex, name: str) -> dict[str, Any] | None:
    """Cached profile of a person or ensemble by name (any spelling that was looked up), or None."""
    key = name_key(name)
    if not key:
        return None
    with index.connect() as conn:
        row = conn.execute(
            "SELECT p.*, n.confidence FROM profile_names n JOIN profiles p ON p.qid = n.qid WHERE n.name_key = ?", (key,)
        ).fetchone()
        if row is None:
            rows = conn.execute("SELECT *, NULL confidence FROM profiles WHERE key = ?", (key,)).fetchall()
            row = rows[0] if len(rows) == 1 else None
        if row is None and " " not in key:  # a bare surname ("Mozart"): fine when only one profile ends with it
            rows = conn.execute("SELECT *, 'surname' confidence FROM profiles WHERE key LIKE ?", (f"% {key}",)).fetchall()
            row = rows[0] if len(rows) == 1 else None
    return _profile_dict(row, row["confidence"]) if row else None


def classical_catalog(index: MusicIndex, composer_min_tracks: int = 3) -> list[dict[str, Any]]:
    """Composers of the classical tracks, every spelling merged by Wikidata entity.

    A track belongs to the composers named in its composer tag; without one, to its artist
    when that artist is a composer born before 1900 (so a conductor is not taken for the composer).
    """
    with index.connect() as conn:
        tracks = conn.execute("SELECT * FROM tracks").fetchall()
        names = {
            r["name_key"]: (r["qid"], r["confidence"])
            for r in conn.execute("SELECT name_key, qid, confidence FROM profile_names WHERE qid IS NOT NULL")
        }
        profiles = {r["qid"]: _profile_dict(r) for r in conn.execute("SELECT * FROM profiles")}
    grouped: dict[str, list[Any]] = defaultdict(list)
    confidences: dict[str, set[str]] = defaultdict(set)
    for track in tracks:
        if not is_classical_genre(track["genre"]):
            continue
        if track["composer"]:
            keys = [name_key(n) for n in split_composers(track["composer"])]
        else:
            owner = track["albumartist"] or track["artist"]
            keys = [name_key(owner)] if owner else []
        for key in dict.fromkeys(keys):
            qid, confidence = names.get(key, (None, None))
            profile = profiles.get(qid) if qid else None
            if not profile or not profile["is_composer"] or profile["kind"] != "person":
                continue
            if not track["composer"] and (profile["born"] or 9999) >= 1900:
                continue
            grouped[qid].append(track)
            confidences[qid].add(confidence or "exact")
    catalog = []
    for qid, items in grouped.items():
        if len(items) < composer_min_tracks:
            continue
        profile = profiles[qid]
        form_count: Counter[str] = Counter()
        catalogue_count: Counter[str] = Counter()
        for track in items:
            raw = f"{track['title'] or ''} {track['album'] or ''}"
            found_forms, found_catalogues = forms_in(raw, re.sub(r"[^a-z0-9. ]+", " ", norm(raw)))
            form_count.update(found_forms)
            catalogue_count.update(found_catalogues)
        catalog.append({
            **profile,
            "tracks": items,
            "forms": form_count,
            "catalogues": catalogue_count,
            "confidences": confidences[qid],
            "plays": sum(t["plays"] for t in items),
        })
    return sorted(catalog, key=lambda c: (c["born"] or 9999, norm(c["name"])))


def period_summary(catalog: list[dict[str, Any]]) -> dict[str, Any]:
    """Classical composers and tracks by period, for the overview."""
    summary: dict[str, Any] = {}
    for key, era in ERAS.items():
        members = [c for c in catalog if c["period"] == key]
        if members:
            members.sort(key=lambda c: -len(c["tracks"]))
            summary[era["name"]] = {
                "composers": len(members),
                "tracks": sum(len(c["tracks"]) for c in members),
                "top": [c["name"] for c in members[:3]],
            }
    return summary


def context_for(index: MusicIndex, name: str) -> dict[str, Any] | None:
    """Compact context of an artist or composer for tools: facts, period, forms and any cached connection."""
    profile = profile_for(index, name)
    if profile is None:
        return None
    era = ERAS.get(profile["period"] or "")
    context: dict[str, Any] = {
        "name": profile["name"],
        "about": profile["description"] or None,
        "years": f"{profile['born'] or '?'}–{profile['died'] or ''}".rstrip("–") if profile["born"] else None,
        "country": ", ".join(profile["countries"]) or None,
        "instruments": ", ".join(profile["instruments"]) or None,
        "movement": ", ".join(profile["movements"]) or None,
        "summary": short_summary(profile["summary"], 380) or None,
        "source": profile["url"] or None,
    }
    if profile["confidence"] and profile["confidence"] != "exact":
        context["match"] = "approximate (" + profile["confidence"] + "): verify the name"
    if era:
        context["period_approx"] = f"{era['name']} ({era['span']})"
        context["period_traits"] = [re.sub(r"[*_]", "", t) for t in era["style"][:3]]
    with index.connect() as conn:
        row = conn.execute("SELECT text FROM connections WHERE qid = ?", (profile["qid"],)).fetchone()
        tracks = conn.execute("SELECT title, album, genre, composer FROM tracks WHERE norm(composer) LIKE ? OR norm(artist) LIKE ?",
                              (f"%{norm(profile['name'])}%",) * 2).fetchall()
    found_forms: Counter[str] = Counter()
    found_catalogues: Counter[str] = Counter()
    for track in tracks:
        raw = f"{track['title'] or ''} {track['album'] or ''}"
        f, c = forms_in(raw, re.sub(r"[^a-z0-9. ]+", " ", norm(raw)))
        found_forms.update(f)
        found_catalogues.update(c)
    if found_forms:
        context["forms_in_library"] = [FORMS[k][1] for k, _ in found_forms.most_common(6)]
    if found_catalogues:
        context["catalogues_in_library"] = [f"{CATALOGUES[k][1]}: {re.sub(r'[*_]', '', CATALOGUES[k][2])}" for k, _ in found_catalogues.most_common(3)]
    if row:
        context["possible_connection"] = "Interpretation proposed from the titles of the user's reflections, not evidence: " + row["text"]
    return {k: v for k, v in context.items() if v}


# --- connections with the user's reflections ------------------------------------------------------

CONNECTION_PROMPT = """Ayudas a un lector a relacionar su música con sus propias reflexiones escritas.

Compositor: {name} ({years}; {about}). Periodo aproximado: {period}.
Datos verificados (Wikipedia/Wikidata): {summary}
Títulos de sus obras en la biblioteca del lector: {works}
Títulos de las notas de reflexión del lector: {themes}

Escribe como máximo 2 conexiones propuestas entre este compositor o su periodo y esas notas. Reglas:
- Los hechos históricos o biográficos salen SOLO de los datos de arriba: no agregues fechas, obras ni anécdotas que no estén ahí.
- De cada nota de reflexión solo conoces el título: no describas, resumas ni supongas lo que dice. La conexión debe apoyarse en el título y en un hecho concreto de los datos de arriba (una forma, una época, una circunstancia de vida u obra); si no hay un hecho concreto que la sostenga, escribe solo "Sin conexión clara." y nada más.
- Son interpretaciones propuestas: nunca afirmes qué cree, siente o es el lector, ni que ya piense algo.
- Cita una nota solo con su título exacto entre [[ ]], tomado de la lista de notas.
- Cada conexión son dos líneas: "**Conexión propuesta:** …" y "**Tensión o límite:** …" (qué no se puede concluir).
- En español, sin introducción ni cierre, máximo 90 palabras en total."""


def connection_fingerprint(profile: dict[str, Any]) -> str:
    return hashlib.sha1(f"{CONNECTION_VERSION}|{profile['qid']}|{profile['summary']}".encode()).hexdigest()[:16]


def _only_known_links(text: str, titles: set[str]) -> str:
    """Wikilinks to notes that do not exist are turned into plain text."""
    return re.sub(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", lambda m: m.group(0) if m.group(1) in titles else m.group(1), text)


async def refresh_connections(
    index: MusicIndex, ai: Any, themes: list[str], catalog: list[dict[str, Any]], budget: int = 40,
) -> dict[str, int]:
    """Short interpretive links between classical composers and the titles of the user's reflections.

    Only the composer's public facts, the titles of the user's own works and the TITLES of their reflection
    notes (never their content) go to the model. Cached; regenerated when the profile changes or after 60 days.
    """
    from executive_copilot.services.ai import AITextRequest

    stats = {"written": 0, "failed": 0, "skipped": 0}
    if ai is None or not themes:
        return stats
    now = time.time()
    with index.connect() as conn:
        cached = {r["qid"]: r for r in conn.execute("SELECT qid, fingerprint, created_at FROM connections")}
    titles = set(themes)
    for entry in sorted(catalog, key=lambda c: -len(c["tracks"])):
        if stats["written"] + stats["failed"] >= budget:
            break
        if not entry["summary"]:
            stats["skipped"] += 1
            continue
        fingerprint = connection_fingerprint(entry)
        old = cached.get(entry["qid"])
        if old and old["fingerprint"] == fingerprint and old["created_at"] > now - CONNECTION_REFRESH_DAYS * 86400:
            continue
        era = ERAS.get(entry["period"] or "")
        works = list(dict.fromkeys(t["title"] for t in entry["tracks"] if t["title"]))[:8]
        try:
            reply = await ai.generate_text(AITextRequest(
                input=CONNECTION_PROMPT.format(
                    name=entry["name"],
                    years=f"{entry['born'] or '?'}–{entry['died'] or ''}",
                    about=entry["description"] or "compositor",
                    period=f"{era['name']} ({era['span']})" if era else "no determinado",
                    summary=entry["summary"],
                    works="; ".join(works),
                    themes="; ".join(f"[[{t}]]" for t in themes[:25]),
                ),
                max_output_tokens=260,
                temperature=0.3,
            ))
        except Exception as exc:
            logger.warning("Music connection failed", name=entry["name"], error=str(exc))
            stats["failed"] += 1
            continue
        text = _only_known_links((reply.text or "").strip(), titles)
        if not text:
            stats["failed"] += 1
            continue
        with index.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO connections (qid, fingerprint, text, created_at) VALUES (?, ?, ?, ?)",
                (entry["qid"], fingerprint, text, now),
            )
        stats["written"] += 1
    return stats


async def sync_profiles(config: Any, ai: Any = None, budget: int = 400, seconds: float = 1500) -> dict[str, Any]:
    """Look up what is missing, then write the connections with the user's reflections (when there are any)."""
    from pathlib import Path

    from executive_copilot.services.music_index import MusicIndexError, build_music_index
    from executive_copilot.services.music_reflections import scan_reflections

    music = config.music
    if not music.profiles:
        return {"skipped": "music.profiles is false"}
    index = build_music_index(config)
    wiki = WikiProfiles(music.profile_language, contact=music.contact)
    try:
        stats = await refresh_profiles(
            index, wiki, composer_min_tracks=music.composer_min_tracks, budget=budget, seconds=seconds
        )
    finally:
        stats["requests"], stats["throttled"] = wiki.requests, wiki.throttled
        await wiki.close()

    stats["connections"] = {}
    obs = config.obsidian
    if ai is not None and music.use_ai and music.reflection_folders and obs.vault_path:
        try:
            reflections = scan_reflections(
                Path(obs.vault_path), music.reflection_folders, music.reflection_exclude, music.obsidian_folder
            )
        except OSError as exc:
            raise MusicIndexError(f"Could not read the reflection folders: {exc}") from exc
        catalog = classical_catalog(index, music.composer_min_tracks)
        stats["reflections"] = len(reflections)
        stats["connections"] = await refresh_connections(index, ai, [r.title for r in reflections if r.kind == "reflection"][:25], catalog)
    return stats
