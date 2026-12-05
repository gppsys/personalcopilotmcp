"""Reference text for the music notes: periods, forms and catalogue numbers.

This is fixed, hand-written background (nothing is generated), so the notes
never depend on a model for historical facts. Periods are approximate on
purpose: the dates are the conventional ones and styles overlap.

Everything the notes say about a specific composer comes from Wikidata and
Wikipedia (``music_profiles``); this module only explains the period, the forms
and the catalogues in general.
"""

from __future__ import annotations

import re
from typing import Any

# A composer's period is the one that contains the year they were about 30:
# an approximation, always shown as such. (key, display name, first year, last year)
PERIODS: list[tuple[str, str, int, int]] = [
    ("barroco", "Barroco", 1600, 1750),
    ("clasicismo", "Clasicismo", 1750, 1820),
    ("romanticismo", "Romanticismo", 1820, 1910),
    ("siglo-xx", "Siglo XX", 1910, 1975),
    ("contemporaneo", "Contemporáneo", 1975, 2100),
]

ERAS: dict[str, dict[str, Any]] = {
    "barroco": {
        "name": "Barroco",
        "span": "c. 1600–1750",
        "context": [
            "Contrarreforma, absolutismo y mecenazgo: la música se escribe para iglesias, cortes y ciudades libres (Venecia, Roma, Leipzig, Versalles).",
            "Nace la ópera en Italia hacia 1600 (Monteverdi, *L'Orfeo*, 1607) y se consolida la tonalidad moderna.",
            "Es la época de la revolución científica (Galileo, Newton).",
            "Se cierra de forma simbólica con la muerte de J. S. Bach, en 1750.",
        ],
        "style": [
            "**Bajo continuo:** una línea grave (violonchelo, fagot) más un instrumento de armonía (clave, órgano o tiorba) que sostiene toda la música.",
            "**Contrapunto:** voces independientes que se imitan entre sí; su forma más rigurosa es la fuga.",
            "**Teoría de los afectos:** cada pieza o movimiento suele sostener un solo estado emocional.",
            "**Dinámicas por contraste** (fuerte/piano en bloques), sin los crescendos graduales del Clasicismo.",
            "**Ornamentación e improvisación:** el intérprete adorna la melodía y completa la armonía sobre un bajo cifrado.",
            "**Armonía tonal en consolidación:** el *Tratado de la armonía* de Rameau (1722) y *El clave bien temperado* de Bach (1722 y 1742) exploran las tonalidades.",
        ],
        "forms": "concierto grosso y concierto solista, suite de danzas, preludio y fuga, tocata, cantata, oratorio, pasión, ópera seria, chacona y passacaglia",
        "figures": "Monteverdi, Corelli, Purcell, Vivaldi, Händel, Telemann, J. S. Bach, Rameau, D. Scarlatti",
    },
    "clasicismo": {
        "name": "Clasicismo",
        "span": "c. 1750–1820",
        "context": [
            "Ilustración: razón, claridad y equilibrio como ideales estéticos.",
            "Los conciertos públicos y la edición musical crean un mercado: el músico deja de depender solo de una corte (Mozart se independiza en Viena en 1781).",
            "Viena se vuelve el centro musical: Haydn, Mozart y Beethoven se establecen allí.",
            "La Revolución Americana (1776), la Revolución Francesa (1789) y las guerras napoleónicas marcan el final del periodo.",
        ],
        "style": [
            "**Melodía clara** en frases simétricas sobre un acompañamiento sencillo (homofonía).",
            "**Forma sonata:** exposición, desarrollo y reexposición de temas contrastantes.",
            "**Crescendo y dinámicas graduales** (herencia de la orquesta de Mannheim); el piano sustituye al clave.",
            "**Estandarización:** la orquesta y el cuarteto de cuerda adquieren su formación moderna.",
        ],
        "forms": "sinfonía, sonata, cuarteto de cuerda, concierto solista, ópera (seria, buffa, singspiel), serenata y divertimento, misa y réquiem",
        "figures": "Haydn, Mozart, Gluck, C. P. E. Bach, Boccherini, Beethoven (primera etapa)",
    },
    "romanticismo": {
        "name": "Romanticismo",
        "span": "c. 1820–1910",
        "context": [
            "Romanticismo literario y filosófico (Goethe, Byron, Schopenhauer): primacía del sentimiento, la individualidad y lo sublime.",
            "Revoluciones de 1830 y 1848, industrialización y nacionalismos: la música también busca voz nacional (Chopin, Smetana, Grieg, Dvořák, Sibelius).",
            "El virtuoso (Paganini, Liszt) y el concierto público masivo; el piano moderno llega a la casa burguesa.",
            "Beethoven (hasta 1827) es el puente: abre el camino a la música como expresión personal.",
        ],
        "style": [
            "**Expresión personal y emoción** como motor de la obra.",
            "**Cromatismo y armonías ampliadas**, con modulaciones más lejanas.",
            "**Rubato:** libertad de tempo para dar intención a la frase.",
            "**Música programática:** el poema sinfónico (Liszt) cuenta o evoca algo extramusical; el leitmotiv (Wagner) asocia temas a ideas o personajes.",
            "**Orquestas más grandes** (Berlioz, Mahler) y mayor rango dinámico.",
        ],
        "forms": "sinfonía, poema sinfónico, concierto virtuoso, nocturno, balada, estudio, preludio, lied, ópera y drama musical, piezas de carácter",
        "figures": "Schubert, Chopin, Schumann, Liszt, Wagner, Verdi, Brahms, Chaikovski, Dvořák, Mahler, Rajmáninov (etapa tardía)",
    },
    "siglo-xx": {
        "name": "Siglo XX",
        "span": "c. 1910–1975",
        "context": [
            "Dos guerras mundiales, vanguardias artísticas y nuevos medios: la grabación, la radio y el cine sonoro (1927).",
            "Se rompe el consenso tonal: impresionismo (Debussy, Ravel), atonalidad y serialismo (Schönberg, desde c. 1908) y neoclasicismo (Stravinski).",
            "Compositores bajo regímenes políticos (Shostakóvich y Prokófiev en la URSS) y en el exilio (Stravinski, Bartók y Schönberg en Estados Unidos).",
            "John Cage (*4′33″*, 1952), la música electrónica y el minimalismo temprano de los años 60 (Reich, Riley, Glass).",
        ],
        "style": [
            "**Ampliación o abandono de la tonalidad:** modos, politonalidad, atonalidad, serialismo.",
            "**Ritmo irregular y polirritmia** (Stravinski, Bartók).",
            "**Timbre y color orquestal** como material compositivo.",
            "**Neoclasicismo:** formas del siglo XVIII con un lenguaje nuevo.",
            "**Minimalismo:** repetición y procesos graduales (desde los años 60).",
        ],
        "forms": "sinfonía, ballet, concierto, cuarteto de cuerda, música para cine, obras electrónicas y de azar",
        "figures": "Debussy, Ravel, Stravinski, Schönberg, Bartók, Prokófiev, Shostakóvich, Copland, Messiaen, Cage; también Orff (*Carmina Burana*, estrenada en 1937)",
    },
    "contemporaneo": {
        "name": "Contemporáneo",
        "span": "c. 1975–hoy",
        "context": [
            "Globalización, grabación digital y streaming: ya no hay un canon dominante único, conviven estilos.",
            "El minimalismo y sus herederos (Glass, Reich, Adams) llegan a la ópera, al cine y al gran público.",
            "Espiritualidad y simplicidad: Pärt desarrolla el estilo *tintinnabuli* (desde 1976) y la Sinfonía n.º 3 de Górecki (1976) se vuelve un éxito de ventas en 1992.",
            "La música para cine, series y videojuegos pasa a ser uno de los principales espacios de la composición orquestal.",
        ],
        "style": [
            "**Minimalismo y postminimalismo:** repetición, patrones y cambios graduales.",
            "***Tintinnabuli*** (Pärt): una melodía por grados conjuntos junto a notas de la tríada.",
            "**Neotonalidad y neorromanticismo:** regreso a la melodía y a la armonía tonal.",
            "**Fusión con electrónica y ambient** (Richter, Einaudi) y con la música de pantalla.",
        ],
        "forms": "obras para ensamble y electrónica, ópera contemporánea, música de cámara, bandas sonoras, piezas para piano de estilo minimalista",
        "figures": "Glass, Reich, Adams, Pärt, Górecki, Einaudi, Richter",
    },
}

CINE: dict[str, Any] = {
    "name": "Música de cine y series",
    "span": "1927–hoy",
    "context": [
        "Con el cine sonoro (1927) la música de película se vuelve un oficio propio; antes, el cine mudo se acompañaba en vivo.",
        "En la edad de oro de Hollywood (años 30 a 50) Steiner, Korngold y Newman usan un lenguaje sinfónico tardorromántico y el leitmotiv heredado de Wagner.",
        "En los años 70 John Williams recupera la gran orquesta (*Star Wars*, 1977); en los 80 los sintetizadores (Vangelis, *Blade Runner*, 1982) abren otra vía.",
        "Desde los 2000 la orquesta se mezcla con sintetizadores y diseño sonoro (Zimmer, Djawadi, Göransson, entre otros).",
    ],
    "style": [
        "**Leitmotiv:** un tema asociado a un personaje, lugar o idea que reaparece transformado.",
        "**Función dramática:** acompañar, anticipar, contradecir o dar continuidad entre escenas.",
        "***Underscore*:** música de fondo que sostiene la escena sin pasar al primer plano.",
        "**Sincronía con la imagen:** la duración y los acentos se ajustan al montaje.",
    ],
}

# Forms found in titles: key -> (regex over normalized "title album", display name, definition).
FORMS: dict[str, tuple[str, str, str]] = {
    "sinfonia": (r"symphon|sinfon", "Sinfonía", "obra orquestal de varios movimientos (cuatro, en el Clasicismo)."),
    "concierto": (r"concert", "Concierto", "obra para solista(s) y orquesta, normalmente en tres movimientos (rápido, lento, rápido)."),
    "sonata": (r"sonat", "Sonata", "obra para uno o dos instrumentos en varios movimientos; también da nombre a la forma sonata (exposición, desarrollo, reexposición)."),
    "cuarteto": (r"quartet|cuarteto", "Cuarteto de cuerda", "dos violines, viola y violonchelo; el género de cámara por excelencia desde Haydn."),
    "suite": (r"\bsuite", "Suite", "serie de danzas estilizadas (allemande, courante, sarabande, gigue) o de piezas extraídas de una obra mayor."),
    "preludio": (r"prelud", "Preludio", "pieza introductoria o independiente de carácter libre; en Bach suele ir antes de una fuga."),
    "fuga": (r"\bfug(?:a|ue)\b", "Fuga", "composición contrapuntística en la que un tema (sujeto) entra sucesivamente en cada voz."),
    "tocata": (r"toccata|tocata", "Tocata", "pieza virtuosa para teclado, de escritura brillante y aire improvisado."),
    "nocturno": (r"nocturn", "Nocturno", "pieza lírica para piano de carácter nocturno, popularizada por Field y Chopin."),
    "estudio": (r"\betude|\bestudio|\bstudy\b", "Estudio", "pieza que trabaja un problema técnico; en Chopin y Liszt también es música de concierto."),
    "balada": (r"ballad", "Balada", "forma narrativa para piano o voz; Chopin escribió cuatro para piano."),
    "danza": (r"waltz|\bvals\b|mazurk|polonais|polones|minuet|menuet|gavott|sarabande|gigue", "Danza estilizada", "danzas (vals, mazurca, polonesa, minueto, sarabanda, giga…) llevadas a la sala de concierto."),
    "requiem": (r"requiem", "Réquiem", "misa de difuntos con textos fijos (Introito, Kyrie, Dies irae, Lacrimosa…)."),
    "misa": (r"\bmass\b|\bmisa\b|\bmesse\b", "Misa", "ordinario de la liturgia católica (Kyrie, Gloria, Credo, Sanctus, Agnus Dei) puesto en música."),
    "cantata": (r"cantata", "Cantata", "obra vocal con solistas, coro y orquesta, de menor escala que el oratorio; en Bach, ligada a la liturgia luterana."),
    "oratorio": (r"oratori", "Oratorio", "obra dramática sacra sin escena para solistas, coro y orquesta (*El Mesías*, de Händel)."),
    "pasion": (r"\bpassion\b|\bpasion\b", "Pasión", "relato de la Pasión de Cristo en música (las de Bach según San Juan y San Mateo)."),
    "opera": (r"\bopera\b|\baria\b", "Ópera y aria", "drama cantado con orquesta; el aria es el momento lírico de un solista."),
    "lied": (r"\blied\b|\blieder\b", "Lied", "canción de arte para voz y piano (Schubert, Schumann)."),
    "rapsodia": (r"rhapsod|rapsod", "Rapsodia", "pieza de forma libre con carácter nacional o improvisado (Liszt, Rajmáninov)."),
    "variaciones": (r"variation|variacion", "Variaciones", "un tema que se transforma varias veces (Bach, *Variaciones Goldberg*; Beethoven, *Diabelli*)."),
    "obertura": (r"overture|obertura", "Obertura", "pieza orquestal que abre una ópera, un ballet o un concierto."),
    "fantasia": (r"fantas", "Fantasía", "pieza de forma libre, de aire improvisado."),
    "impromptu": (r"impromptu|intermezzo", "Impromptu e intermezzo", "piezas breves y líricas, sobre todo para piano."),
}

# Catalogue numbers: key -> (regex over the raw "title album", name, meaning).
CATALOGUES: dict[str, tuple[str, str, str]] = {
    "BWV": (r"\bBWV\s?\d+", "BWV", "*Bach-Werke-Verzeichnis* (Wolfgang Schmieder, 1950): catálogo de las obras de J. S. Bach."),
    "K": (r"\bKV?\.\s?\d{1,3}\b|\bKV\s?\d{1,3}\b", "K. / KV", "catálogo Köchel (Ludwig von Köchel, 1862): obras de Mozart, en orden cronológico aproximado."),
    "RV": (r"\bRV\s?\d+", "RV", "*Ryom-Verzeichnis* (Peter Ryom): catálogo de las obras de Vivaldi."),
    "HWV": (r"\bHWV\s?\d+", "HWV", "*Händel-Werke-Verzeichnis*: catálogo de las obras de Händel."),
    "TWV": (r"\bTWV\b", "TWV", "*Telemann-Werke-Verzeichnis*: catálogo de las obras de Telemann."),
    "Hob": (r"\bHob\.", "Hob.", "catálogo Hoboken: obras de Haydn."),
    "WoO": (r"\bWoO\s?\d+", "WoO", "*Werk ohne Opuszahl*: obra sin número de opus (frecuente en Beethoven)."),
    "Op": (r"\bOp\.?\s?\d+", "Op.", "opus: número de publicación, que no siempre coincide con el orden de composición."),
}

_FORM_RES = {key: re.compile(pattern) for key, (pattern, _, _) in FORMS.items()}
_CATALOGUE_RES = {key: re.compile(pattern) for key, (pattern, _, _) in CATALOGUES.items()}

# "Rock clásico", "Progresivo clásico" or "Pop vocal clásico" are classic rock/pop, not classical music.
_CLASSICAL_GENRE = re.compile(r"\bclassical\b|\bcl[aá]sica\b|\bbaroque\b|\bbarroc[oa]\b|\bopera\b|\b[oó]pera\b|\bchamber music\b|\bsymphon", re.I)
_SOUNDTRACK_GENRE = re.compile(r"soundtrack|\bscore\b|banda sonora|\bbso\b|film|cine\b|m[uú]sica para cine|television|\btv\b|videogame|video game", re.I)


def is_classical_genre(genre: str | None) -> bool:
    """Whether a genre tag means classical music (and not "classic rock" and the like)."""
    if not genre:
        return False
    return any(_CLASSICAL_GENRE.search(part) and "clásico" not in part.lower() for part in re.split(r"[;/]", genre))


def is_soundtrack_genre(genre: str | None) -> bool:
    return bool(genre and _SOUNDTRACK_GENRE.search(genre))


def period_for(born: int | None, died: int | None) -> str | None:
    """Period key by the year the composer was about 30 (their maturity); approximate by design."""
    if not born:
        return None
    year = born + 30
    if died:
        year = min(year, died)
    for key, _, start, end in PERIODS:
        if start <= year < end:
            return key
    return "barroco" if year < PERIODS[0][2] else None


def forms_in(text: str, normalized: str) -> tuple[set[str], set[str]]:
    """Forms (by normalized text) and catalogue prefixes (by raw text) mentioned in a title."""
    forms = {key for key, rx in _FORM_RES.items() if rx.search(normalized)}
    catalogues = {key for key, rx in _CATALOGUE_RES.items() if rx.search(text)}
    return forms, catalogues
