"""PowerPoint export of the Operación view for one service and date range.

Built from the same range view as the chat digest (``ops_digest.range_view``), so the
numbers match what the web view shows for that range. Charts are native PowerPoint
charts (editable, with their data inside); the highlights are computed, not written by
a model.
"""

from __future__ import annotations

from datetime import datetime, tzinfo
from io import BytesIO
from typing import Any

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION, XL_MARKER_STYLE
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt


def _rgb(hex_color: str) -> RGBColor:
    color: RGBColor = RGBColor.from_string(hex_color)  # type: ignore[no-untyped-call]
    return color


INK = _rgb("0F172A")
TEXT = _rgb("334155")
MUTED = _rgb("64748B")
LINE = _rgb("E2E8F0")
PANEL = _rgb("F8FAFC")
HEAD = _rgb("F1F5F9")
WHITE = _rgb("FFFFFF")
ACCENT = _rgb("4F46E5")
ACCENT2 = _rgb("0891B2")
LEVEL_COLOR = {
    "ok": _rgb("10B981"),
    "warn": _rgb("F59E0B"),
    "bad": _rgb("F43F5E"),
}
LEVEL_LABEL = {"ok": "Normal", "warn": "Degradado", "bad": "Grave"}
TAG = {"gap": ("HUECO", LEVEL_COLOR["bad"]), "risk": ("RIESGO", LEVEL_COLOR["warn"]), "ok": ("OK", LEVEL_COLOR["ok"])}
REASON = {"down": "sin host sano", "errors": "errores 5xx", "latency": "latencia", "db_cpu": "CPU de la base"}
KIND = {"database": "Base de datos", "server": "Servidor", "cache": "Caché"}
MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
WEEKDAYS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
FONT = "Calibri"

W, H = Inches(13.333), Inches(7.5)
MARGIN = Inches(0.6)
HOURLY_UP_TO = 72  # ranges up to this many hours are charted hour by hour


# --- formatting -------------------------------------------------------------------


def _num(n: float | int | None) -> str:
    if n is None:
        return "–"
    return f"{n:,.0f}".replace(",", " ")


def _pct(v: float | None, digits: int = 2) -> str:
    return "–" if v is None else f"{v:.{digits}f} %"


def _ms(ms: float | None) -> str:
    if ms is None:
        return "–"
    return f"{round(ms)} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def _day(d: datetime) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"


def _when(iso: str, tz: tzinfo) -> str:
    d = datetime.fromisoformat(iso).astimezone(tz)
    return f"{_day(d)} {d:%H:%M}"


def _period(view: dict[str, Any], tz: tzinfo) -> str:
    start = datetime.fromisoformat(view["start"]).astimezone(tz)
    end = datetime.fromisoformat(view["end"]).astimezone(tz)
    n = view["hours_count"]
    length = f"{n // 24} días" if n % 24 == 0 and n >= 48 else f"{n} h" if n < 48 else f"{n / 24:.1f} días"
    return f"{start.day} {MONTHS[start.month - 1]} {start:%H:%M} – {end.day} {MONTHS[end.month - 1]} {end.year} {end:%H:%M} · {length}"


# --- drawing helpers ----------------------------------------------------------------


def _text(
    slide: Any, x: int, y: int, w: int, h: int, text: str | list[tuple[str, dict[str, Any]]],
    size: float = 12, color: RGBColor = TEXT, bold: bool = False, align: Any = PP_ALIGN.LEFT,
    anchor: Any = MSO_ANCHOR.TOP,
) -> Any:
    box = slide.shapes.add_textbox(x, y, w, h)
    frame = box.text_frame
    frame.word_wrap = True
    frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
    frame.vertical_anchor = anchor
    runs = [(text, {})] if isinstance(text, str) else text
    para = frame.paragraphs[0]
    para.alignment = align
    for chunk, style in runs:
        for i, line in enumerate(chunk.split("\n")):
            if i:
                para = frame.add_paragraph()
                para.alignment = align
            run = para.add_run()
            run.text = line
            font = run.font
            font.name = FONT
            font.size = Pt(style.get("size", size))
            font.bold = style.get("bold", bold)
            font.color.rgb = style.get("color", color)
    return box


def _rect(slide: Any, x: int, y: int, w: int, h: int, fill: RGBColor, line: RGBColor | None = None, rounded: bool = False) -> Any:
    shape = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE, x, y, w, h)
    if rounded:
        shape.adjustments[0] = 0.08
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill
    if line is None:
        shape.line.fill.background()
    else:
        shape.line.color.rgb = line
        shape.line.width = Pt(0.75)
    shape.shadow.inherit = False
    return shape


def _bullets(slide: Any, x: int, y: int, w: int, h: int, items: list[str], size: float = 14) -> None:
    box = slide.shapes.add_textbox(x, y, w, h)
    frame = box.text_frame
    frame.word_wrap = True
    frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
    for i, item in enumerate(items):
        para = frame.paragraphs[0] if i == 0 else frame.add_paragraph()
        para.space_after = Pt(8)
        dot = para.add_run()
        dot.text = "●  "
        dot.font.size, dot.font.color.rgb, dot.font.name = Pt(size - 4), ACCENT, FONT
        run = para.add_run()
        run.text = item
        run.font.size, run.font.color.rgb, run.font.name = Pt(size), TEXT, FONT


class Deck:
    def __init__(self, service: str, period: str) -> None:
        self.prs = Presentation()
        self.prs.slide_width, self.prs.slide_height = W, H
        self.blank = self.prs.slide_layouts[6]
        self.service = service
        self.period = period
        self.count = 0

    def slide(self, title: str, subtitle: str | None = None) -> Any:
        slide = self.prs.slides.add_slide(self.blank)
        self.count += 1
        _rect(slide, 0, 0, Inches(0.12), H, ACCENT)
        _text(slide, MARGIN, Inches(0.45), W - 2 * MARGIN, Inches(0.6), title, 26, INK, bold=True)
        if subtitle:
            _text(slide, MARGIN, Inches(1.02), W - 2 * MARGIN, Inches(0.35), subtitle, 13, MUTED)
        _text(slide, MARGIN, H - Inches(0.45), Inches(9), Inches(0.25), f"Operación · {self.service} · {self.period}", 9, MUTED)
        _text(slide, W - MARGIN - Inches(1), H - Inches(0.45), Inches(1), Inches(0.25), str(self.count), 9, MUTED, align=PP_ALIGN.RIGHT)
        return slide

    def save(self) -> bytes:
        out = BytesIO()
        self.prs.save(out)
        return out.getvalue()


def _kpi(slide: Any, x: int, y: int, w: int, h: int, label: str, value: str, hint: str, color: RGBColor, extra: str = "") -> None:
    _rect(slide, x, y, w, h, PANEL, LINE, rounded=True)
    _rect(slide, x, y + Inches(0.18), Inches(0.06), h - Inches(0.36), color)
    pad = Inches(0.25)
    _text(slide, x + pad, y + Inches(0.16), w - 2 * pad, Inches(0.3), label.upper(), 10, MUTED, bold=True)
    _text(slide, x + pad, y + Inches(0.45), w - 2 * pad, Inches(0.6), value, 28, INK, bold=True)
    _text(slide, x + pad, y + Inches(1.05), w - 2 * pad, Inches(0.3), hint, 11, TEXT)
    if extra:
        _text(slide, x + pad, y + Inches(1.32), w - 2 * pad, Inches(0.3), extra, 10, MUTED)


def _table(
    slide: Any, x: int, y: int, w: int, headers: list[str], rows: list[list[str]], widths: list[float],
    size: float = 11, colors: dict[tuple[int, int], RGBColor] | None = None, row_h: float = 0.36,
) -> Any:
    shape = slide.shapes.add_table(len(rows) + 1, len(headers), x, y, w, Inches(row_h * (len(rows) + 1)))
    table = shape.table
    total = sum(widths)
    for i, share in enumerate(widths):
        table.columns[i].width = Emu(int(w * share / total))
    for r in range(len(rows) + 1):
        table.rows[r].height = Inches(row_h)
        for c in range(len(headers)):
            cell = table.cell(r, c)
            cell.margin_left = cell.margin_right = Inches(0.08)
            cell.margin_top = cell.margin_bottom = Inches(0.04)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.fill.solid()
            cell.fill.fore_color.rgb = HEAD if r == 0 else (WHITE if r % 2 else PANEL)
            text = headers[c] if r == 0 else rows[r - 1][c]
            frame = cell.text_frame
            frame.word_wrap = True
            para = frame.paragraphs[0]
            para.text = ""
            run = para.add_run()
            run.text = text
            run.font.name = FONT
            run.font.size = Pt(size - 1 if r == 0 else size)
            run.font.bold = r == 0
            run.font.color.rgb = (colors or {}).get((r - 1, c), MUTED if r == 0 else TEXT)
    return shape


def _style_chart(chart: Any, number_format: str = "#,##0", legend: bool = False) -> None:
    chart.font.name = FONT
    chart.font.size = Pt(10)
    chart.font.color.rgb = MUTED
    chart.has_legend = legend
    if legend:
        chart.legend.position = XL_LEGEND_POSITION.TOP
        chart.legend.include_in_layout = False
        chart.legend.font.size = Pt(10)
    value_axis = chart.value_axis
    value_axis.has_major_gridlines = True
    value_axis.major_gridlines.format.line.color.rgb = LINE
    value_axis.format.line.fill.background()
    value_axis.tick_labels.number_format = number_format
    value_axis.tick_labels.number_format_is_linked = False
    category_axis = chart.category_axis
    category_axis.format.line.color.rgb = LINE
    category_axis.has_major_gridlines = False


def _chart(
    slide: Any, x: int, y: int, w: int, h: int, title: str, kind: Any, labels: list[str],
    series: list[tuple[str, list[float | None], RGBColor]], number_format: str = "#,##0",
) -> None:
    _text(slide, x, y, w, Inches(0.3), title, 13, INK, bold=True)
    data = CategoryChartData()  # type: ignore[no-untyped-call]
    data.categories = labels
    for name, values, _ in series:
        data.add_series(name, values)  # type: ignore[no-untyped-call]
    frame = slide.shapes.add_chart(kind, x, y + Inches(0.35), w, h - Inches(0.35), data)
    chart = frame.chart
    chart.has_title = False
    _style_chart(chart, number_format, legend=len(series) > 1)
    peak = max((v for _, values, _ in series for v in values if v is not None), default=0)
    chart.value_axis.minimum_scale = 0
    if peak < 5:
        chart.value_axis.maximum_scale = 5
        chart.value_axis.major_unit = 1
    plot = chart.plots[0]
    if kind in (XL_CHART_TYPE.COLUMN_CLUSTERED, XL_CHART_TYPE.COLUMN_STACKED):
        plot.gap_width = 50
        if kind == XL_CHART_TYPE.COLUMN_STACKED:
            plot.overlap = 100
    for chart_series, (_, _, color) in zip(plot.series, series, strict=True):
        if kind == XL_CHART_TYPE.LINE:
            chart_series.format.line.color.rgb = color
            chart_series.format.line.width = Pt(2.25)
            chart_series.smooth = False
            chart_series.marker.style = XL_MARKER_STYLE.NONE
        else:
            chart_series.format.fill.solid()
            chart_series.format.fill.fore_color.rgb = color


# --- content ------------------------------------------------------------------------


def _buckets(view: dict[str, Any], tz: tzinfo) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Chart rows: per hour for short ranges, per local day otherwise."""
    if view["hours_count"] <= HOURLY_UP_TO:
        labels, rows = [], []
        step = 3 if view["hours_count"] <= 48 else 6
        for h in view["hours"]:
            t = datetime.fromisoformat(h["t"]).astimezone(tz)
            # Thin labels so they fit on one line: the day at midnight, the hour every few hours.
            labels.append(
                f"{t.day} {MONTHS[t.month - 1]}" if t.hour == 0 else f"{t:%H}h" if t.hour % step == 0 else ""
            )
            rows.append({
                "requests": h["requests"], "app_5xx": h["app_5xx"], "lb_5xx": h["lb_5xx"],
                "p95": h["p95_ms"], "sentry": h.get("sentry_events") or 0,
            })
        return "por hora", labels, rows
    labels = [f"{int(d['date'][8:])} {MONTHS[int(d['date'][5:7]) - 1]}" for d in view["days"]]
    rows = [
        {
            "requests": d["requests"], "app_5xx": d["app_5xx"], "lb_5xx": d["lb_5xx"],
            "p95": d["p95_peak_ms"], "sentry": d.get("sentry_events") or 0,
        }
        for d in view["days"]
    ]
    return "por día", labels, rows


def highlights(view: dict[str, Any], tz: tzinfo) -> list[str]:
    """The few facts worth saying out loud, computed from the numbers."""
    s, out = view["summary"], []
    prev = s.get("previous")
    line = f"Disponibilidad de {_pct(s.get('availability'), 3)}: {_num(s.get('errors'))} errores 5xx en {_num(s.get('requests'))} peticiones"
    if prev and prev.get("availability") is not None:
        line += f" (periodo previo: {_pct(prev['availability'], 3)})"
    out.append(line + ".")
    incidents = view["incidents"]
    if incidents:
        rank = {"bad": 2, "warn": 1, "ok": 0}
        top = max(incidents, key=lambda i: (rank[i["level"]], i["hours"], i["errors"]))
        why = ", ".join(REASON.get(r, r) for r in top["reasons"])
        out.append(
            f"{len(incidents)} incidente{'s' if len(incidents) != 1 else ''} detectado{'s' if len(incidents) != 1 else ''}"
            f" ({s.get('bad_incidents', 0)} grave{'s' if s.get('bad_incidents', 0) != 1 else ''}); el principal: "
            f"{_when(top['start'], tz)}, {top['hours']} h, {why}."
        )
    else:
        out.append("Ninguna hora superó los umbrales de error, latencia o disponibilidad de hosts.")
    busy = [d for d in view["days"] if d["p95_peak_ms"] is not None]
    if busy:
        worst = max(busy, key=lambda d: d["p95_peak_ms"])
        out.append(
            f"Latencia p95 {'≈ ' if not s.get('p95_exact') else ''}{_ms(s.get('p95_ms'))}; el pico horario más alto fue"
            f" {_ms(worst['p95_peak_ms'])} el {_day(datetime.fromisoformat(worst['date']))}."
        )
    if s.get("down_minutes"):
        out.append(f"{s['down_minutes']} minutos sin ningún host sano detrás del balanceador.")
    sentry = view.get("sentry")
    if sentry:
        line = f"Sentry: {_num(sentry['unresolved'])} issues de error activos, {sentry['new_issues']} nuevos"
        if sentry.get("regressed"):
            line += f", {sentry['regressed']} regresados"
        if sentry.get("rate_per_10k") is not None:
            line += f"; {sentry['rate_per_10k']} errores por cada 10 000 solicitudes"
        if sentry["issues"]:
            top_issue = sentry["issues"][0]
            line += f"; el más frecuente es {top_issue['short_id']} ({_num(top_issue['events'])} eventos)"
        out.append(line + ".")
    if view.get("github"):
        line = f"{view['deploys']} despliegues a producción y {view['merged']} PR fusionados"
        if view["failed_deploys"]:
            line += f" ({view['failed_deploys']} despliegues fallidos)"
        out.append(line + ".")
    gaps = sum(c["level"] == "gap" for c in view["coverage"])
    risks = sum(c["level"] == "risk" for c in view["coverage"])
    if gaps or risks:
        out.append(f"{gaps} huecos de monitoreo y {risks} riesgos de arquitectura abiertos.")
    return out


def _overall(view: dict[str, Any]) -> str:
    levels = [d["level"] for d in view["days"]]
    return "bad" if "bad" in levels else "warn" if "warn" in levels else "ok"


def build_report(view: dict[str, Any], tz: tzinfo, fetched_at: str, thresholds: dict[str, Any]) -> bytes:
    """The .pptx for one service and range."""
    period = _period(view, tz)
    deck = Deck(view["name"], period)
    s = view["summary"]
    sentry = view.get("sentry")
    content_w = W - 2 * MARGIN

    # 1. Cover
    slide = deck.prs.slides.add_slide(deck.blank)
    deck.count += 1
    _rect(slide, 0, 0, W, H, INK)
    _rect(slide, 0, 0, Inches(0.25), H, ACCENT)
    _text(slide, Inches(1), Inches(2.0), Inches(11), Inches(0.5), "OPERACIÓN DE PRODUCCIÓN", 16, _rgb("A5B4FC"), bold=True)
    _text(slide, Inches(1), Inches(2.6), Inches(11), Inches(1.2), view["name"], 48, WHITE, bold=True)
    _text(slide, Inches(1), Inches(3.8), Inches(11), Inches(0.5), period, 20, _rgb("CBD5E1"))
    level = _overall(view)
    pill = _rect(slide, Inches(1), Inches(4.6), Inches(2.6), Inches(0.5), LEVEL_COLOR[level], rounded=True)
    pill.adjustments[0] = 0.5
    _text(slide, Inches(1), Inches(4.6), Inches(2.6), Inches(0.5),
          {"ok": "Sin incidentes", "warn": "Con degradaciones", "bad": "Con incidentes graves"}[level],
          14, INK, bold=True, align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
    sources = "AWS CloudWatch" + (" · GitHub" if view.get("github") else "") + (" · Sentry" if sentry else "")
    _text(slide, Inches(1), H - Inches(1.1), Inches(11), Inches(0.4),
          f"Fuentes: {sources} · lectura del {_when(fetched_at, tz)}", 12, _rgb("94A3B8"))

    # 2. Summary
    slide = deck.slide("Resumen", period)
    prev = s.get("previous") or {}
    approx = "" if s.get("p95_exact") else "≈ "
    tiles = [
        ("Disponibilidad", _pct(s.get("availability"), 3), f"{_num(s.get('errors'))} errores 5xx",
         f"previo: {_pct(prev.get('availability'), 3)}" if prev else "", LEVEL_COLOR["ok"]),
        ("Uptime por host", _pct(s.get("uptime_hosts"), 3), f"{s.get('down_minutes', 0)} min sin host sano",
         "medido dentro de AWS", ACCENT),
        ("Latencia p95", approx + _ms(s.get("p95_ms")), f"{_num(s.get('requests'))} peticiones",
         f"previo: {_ms(prev.get('p95_ms'))}" if prev else "", ACCENT2),
        ("Incidentes", str(s.get("incidents", 0)), f"{s.get('bad_incidents', 0)} graves",
         f"5xx: {_num(s.get('lb_5xx'))} balanceador · {_num(s.get('app_5xx'))} app", LEVEL_COLOR["bad"]),
    ]
    gap = Inches(0.25)
    tile_w = int((content_w - 3 * gap) / 4)
    for i, (label, value, hint, extra, color) in enumerate(tiles):
        _kpi(slide, MARGIN + i * (tile_w + gap), Inches(1.6), tile_w, Inches(1.7), label, value, hint, color, extra)
    _text(slide, MARGIN, Inches(3.65), content_w, Inches(0.35), "Lo más relevante", 15, INK, bold=True)
    _bullets(slide, MARGIN, Inches(4.1), content_w, Inches(2.8), highlights(view, tz), 14)

    # 3. Traffic and errors
    grain, labels, rows = _buckets(view, tz)
    slide = deck.slide(f"Tráfico y errores {grain}", "Peticiones atendidas por el balanceador y respuestas 5xx (aplicación y balanceador)")
    top: int = Inches(1.55)
    if grain == "por día":
        n = len(view["days"])
        cell_gap = Inches(0.06)
        cell_w = int((content_w - (n - 1) * cell_gap) / n)
        for i, d in enumerate(view["days"]):
            x = MARGIN + i * (cell_w + cell_gap)
            _rect(slide, x, top, cell_w, Inches(0.42), LEVEL_COLOR[d["level"]], rounded=True)
            date = datetime.fromisoformat(d["date"])
            _text(slide, x, top + Inches(0.47), cell_w, Inches(0.25), f"{date.day} {MONTHS[date.month - 1]}", 9, MUTED, align=PP_ALIGN.CENTER)
        _text(slide, MARGIN, top + Inches(0.75), content_w, Inches(0.25),
              "Verde: normal · Ámbar: degradado · Rojo: incidente grave", 9, MUTED)
        top += Inches(1.15)
    half = int((content_w - Inches(0.4)) / 2)
    chart_h = H - top - Inches(0.75)
    _chart(slide, MARGIN, top, half, chart_h, f"Peticiones {grain}", XL_CHART_TYPE.COLUMN_CLUSTERED, labels,
           [("Peticiones", [r["requests"] for r in rows], ACCENT)])
    _chart(slide, MARGIN + half + Inches(0.4), top, half, chart_h, f"Errores 5xx {grain}", XL_CHART_TYPE.COLUMN_STACKED, labels,
           [("Aplicación", [r["app_5xx"] for r in rows], ACCENT), ("Balanceador", [r["lb_5xx"] for r in rows], ACCENT2)])

    # 4. Latency (and Sentry volume)
    slide = deck.slide(
        f"Latencia{' y errores de la aplicación' if sentry else ''} {grain}",
        f"p95 del tiempo de respuesta ({'pico horario de cada día' if grain == 'por día' else 'cada hora'});"
        f" umbrales: degradado ≥ {_ms(thresholds.get('latency_warn_ms'))}, grave ≥ {_ms(thresholds.get('latency_bad_ms'))}",
    )
    width = half if sentry else content_w
    _chart(slide, MARGIN, Inches(1.6), width, H - Inches(2.35), f"Latencia p95 {grain} (ms)", XL_CHART_TYPE.LINE, labels,
           [("p95", [r["p95"] for r in rows], ACCENT)])
    if sentry:
        _chart(slide, MARGIN + half + Inches(0.4), Inches(1.6), half, H - Inches(2.35), f"Errores en Sentry {grain}",
               XL_CHART_TYPE.COLUMN_CLUSTERED, labels, [("Eventos", [r["sentry"] for r in rows], LEVEL_COLOR["bad"])])

    # 5. Incidents
    incidents = view["incidents"]
    slide = deck.slide(
        "Incidentes detectados",
        f"Horas con 5xx ≥ {thresholds.get('error_rate_warn')} %, p95 ≥ {_ms(thresholds.get('latency_warn_ms'))}"
        " o sin host sano, agrupadas · cambios y issues nuevos de las 6 h previas",
    )
    if not incidents:
        _rect(slide, MARGIN, Inches(2.2), content_w, Inches(2.2), PANEL, LINE, rounded=True)
        _text(slide, MARGIN, Inches(2.2), content_w, Inches(2.2), "Ningún incidente en el periodo",
              24, LEVEL_COLOR["ok"], bold=True, align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
    else:
        rows_out, colors = [], {}
        for r, i in enumerate(incidents[:9]):
            context = [
                f"{'Deploy' if c['kind'] == 'deploy' else c.get('ref', 'PR')} {c['title'][:50]}"
                + (" (falló)" if c.get("result") == "failure" else "")
                for c in i["changes"][:2]
            ]
            context += [f"Sentry {x['short_id']}: {x['title'][:50]}" for x in (i.get("sentry_issues") or [])[:2]]
            if i.get("sentry_events"):
                context.append(f"{_num(i['sentry_events'])} eventos en Sentry")
            rows_out.append([
                _when(i["start"], tz), f"{i['hours']} h", LEVEL_LABEL[i["level"]],
                ", ".join(REASON.get(x, x) for x in i["reasons"]),
                f"{_num(i['errors'])} ({i['peak_error_rate']} %)", _ms(i["peak_p95_ms"]),
                "\n".join(context) or "–",
            ])
            colors[(r, 2)] = LEVEL_COLOR[i["level"]]
        _table(slide, MARGIN, Inches(1.6), content_w,
               ["Inicio", "Duración", "Nivel", "Causa", "5xx (pico)", "p95 pico", "Cambios / Sentry cercanos"],
               rows_out, [1.6, 0.8, 0.9, 1.6, 1.3, 0.9, 4.2], size=11, colors=colors, row_h=0.42)
        if len(incidents) > 9:
            _text(slide, MARGIN, H - Inches(0.8), content_w, Inches(0.3), f"y {len(incidents) - 9} incidentes más en el periodo", 11, MUTED)

    # 6. Sentry
    if sentry:
        slide = deck.slide(
            "Errores de la aplicación (Sentry)",
            f"Proyectos: {', '.join(sentry['projects'])}"
            + (f" · entornos {', '.join(sentry['environments'])}" if sentry.get("environments") else ""),
        )
        rate = sentry.get("rate_per_10k")
        sentry_tiles = [
            ("Issues de error activos", _num(sentry["unresolved"]), "sin resolver, vistos en el periodo", ACCENT),
            ("Issues nuevos", _num(sentry["new_issues"]), "primera vez en el periodo", LEVEL_COLOR["warn"]),
            ("Issues regresados", _num(sentry.get("regressed", 0)), "volvieron tras resolverse", LEVEL_COLOR["warn"]),
            ("Errores por 10 000 sol.", "–" if rate is None else f"{rate:.2f}".replace(".", ","),
             f"{_num(sentry['events'])} errores · aceptable ≤ {(sentry.get('reference') or {}).get('acceptable', 10):g}",
             LEVEL_COLOR["bad"]),
        ]
        tile_w3 = int((content_w - 3 * gap) / 4)
        for i, (label, value, hint, color) in enumerate(sentry_tiles):
            _kpi(slide, MARGIN + i * (tile_w3 + gap), Inches(1.55), tile_w3, Inches(1.45), label, value, hint, color)
        issues = sentry["issues"][:8]
        if issues:
            _table(slide, MARGIN, Inches(3.25), content_w, ["Issue", "Error", "Eventos", "Usuarios", "Visto por primera vez", "Última vez"],
                   [[i["short_id"], i["title"][:90], _num(i["events"]), _num(i["users"]),
                     _when(i["first_seen"], tz) if i.get("first_seen") else "–",
                     _when(i["last_seen"], tz) if i.get("last_seen") else "–"] for i in issues],
                   [1.6, 5.4, 0.9, 0.9, 1.6, 1.6], size=10, row_h=0.36)
        else:
            _text(slide, MARGIN, Inches(3.4), content_w, Inches(0.4), "Ningún issue sin resolver con actividad en el periodo.", 14, MUTED)

    # 7. Infrastructure
    if view["dependencies"]:
        slide = deck.slide("Infraestructura", "Dependencias del servicio en el periodo: último valor, máximo y mínimo por hora")
        rows_out = []
        for d in view["dependencies"]:
            for j, m in enumerate(d["metrics"]):
                unit = f" {m['unit']}" if m["unit"] else ""

                def val(v: float | None, unit: str = unit) -> str:
                    return "–" if v is None else (f"{v:,.0f}" if abs(v) >= 100 else f"{v:.1f}") + unit

                rows_out.append([
                    f"{KIND.get(d['kind'], d['kind'])} · {d['name']}" if j == 0 else "",
                    m["label"], val(m["latest"]), val(m["max"]), val(m["min"]),
                ])
        rows_out = rows_out[:14]
        _table(slide, MARGIN, Inches(1.6), content_w, ["Recurso", "Métrica", "Actual", "Máximo", "Mínimo"],
               rows_out, [3.6, 3.0, 1.4, 1.4, 1.4], size=11, row_h=0.34)

    # 8. Coverage and risks
    coverage = [c for c in view["coverage"] if c["level"] != "ok"] + [c for c in view["coverage"] if c["level"] == "ok"]
    if coverage:
        slide = deck.slide("Cobertura de monitoreo y riesgos", "Qué vigila este servicio y qué no; puntos únicos de falla")
        y: int = Inches(1.6)
        for c in coverage[:8]:
            label, color = TAG[c["level"]]
            tag = _rect(slide, MARGIN, y + Inches(0.04), Inches(0.95), Inches(0.3), color, rounded=True)
            tag.adjustments[0] = 0.3
            _text(slide, MARGIN, y + Inches(0.04), Inches(0.95), Inches(0.3), label, 10, WHITE, bold=True,
                  align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
            _text(slide, MARGIN + Inches(1.15), y, content_w - Inches(1.15), Inches(0.62),
                  [(c["title"] + "\n", {"size": 13, "bold": True, "color": INK}), (c["detail"], {"size": 11, "color": TEXT})])
            y += Inches(0.64)

    # 9. Changes
    github = view.get("github")
    if github:
        slide = deck.slide("Cambios en producción", f"Repositorio {github['repo']}")
        change_tiles = [
            ("Despliegues", str(view["deploys"]), "a producción", ACCENT),
            ("Fallidos", str(view["failed_deploys"]), "despliegues con error", LEVEL_COLOR["bad"]),
            ("PR fusionados", str(view["merged"]), "en el periodo", ACCENT2),
            ("PR abiertos", str(len(github.get("open") or [])), "al momento de la lectura", LEVEL_COLOR["warn"]),
        ]
        for i, (label, value, hint, color) in enumerate(change_tiles):
            _kpi(slide, MARGIN + i * (tile_w + gap), Inches(1.55), tile_w, Inches(1.45), label, value, hint, color)
        changes = view["changes"][:10]
        if changes:
            _table(slide, MARGIN, Inches(3.25), content_w, ["Fecha", "Tipo", "Cambio", "Autor"],
                   [[_when(c["at"], tz),
                     ("Deploy" + (" (falló)" if c.get("result") == "failure" else "")) if c["kind"] == "deploy" else c.get("ref", "PR"),
                     c["title"][:100], c.get("author") or ""] for c in changes],
                   [1.7, 1.2, 6.8, 1.6], size=10, row_h=0.33)
        else:
            _text(slide, MARGIN, Inches(3.4), content_w, Inches(0.4), "Sin cambios registrados en el periodo.", 14, MUTED)

    return deck.save()


def report_filename(view: dict[str, Any], tz: tzinfo) -> str:
    start = datetime.fromisoformat(view["start"]).astimezone(tz)
    end = datetime.fromisoformat(view["end"]).astimezone(tz)
    name = "".join(ch if ch.isalnum() else "-" for ch in view["name"]).strip("-")
    return f"Operacion-{name}-{start:%Y%m%d}-{end:%Y%m%d}.pptx"
