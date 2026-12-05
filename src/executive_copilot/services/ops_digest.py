"""The stored Operación reading seen through a date range, for models and reports.

Everything is recomputed from the hourly rows of the last snapshot (the same math as
the web view), so asking about a range never calls AWS. ``digest`` is the compact form
the chat and MCP clients get; ``range_view`` is the full form the PowerPoint export uses.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from executive_copilot.services.ops import build_days
from executive_copilot.services.sentry import per_10k

MAX_INCIDENTS = 10
MAX_CHANGES_PER_INCIDENT = 3


def resolve_range(
    hours: list[dict[str, Any]],
    tz: tzinfo,
    days: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[datetime, datetime]:
    """Hour bounds [start, end) for "last N days" or local calendar days (inclusive)."""
    first = datetime.fromisoformat(hours[0]["t"])
    end = datetime.fromisoformat(hours[-1]["t"]) + timedelta(hours=1)
    start = first
    if from_date or to_date:
        if from_date:
            start = max(first, datetime.combine(date.fromisoformat(from_date), datetime.min.time(), tz))
        if to_date:
            end = min(end, datetime.combine(date.fromisoformat(to_date) + timedelta(days=1), datetime.min.time(), tz))
    elif days:
        start = max(first, end - timedelta(days=days))
    if end <= start:
        raise ValueError("The range has no hours inside the stored reading")
    return start, end


def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    requests = sum(h["requests"] for h in rows)
    app, lb = sum(h["app_5xx"] for h in rows), sum(h["lb_5xx"] for h in rows)
    weight = sum(h["requests"] for h in rows if h["p95_ms"] is not None)
    p95 = sum(h["p95_ms"] * h["requests"] for h in rows if h["p95_ms"] is not None) / weight if weight else None
    return {
        "requests": requests,
        "app_5xx": app,
        "lb_5xx": lb,
        "errors": app + lb,
        "down_minutes": sum(h["down_minutes"] for h in rows),
        "availability": round(100 * (1 - (app + lb) / requests), 3) if requests else None,
        "p95_ms": round(p95) if p95 is not None else None,
    }


def _overlaps(item: dict[str, Any], start: datetime, end: datetime) -> bool:
    return datetime.fromisoformat(item["start"]) < end and datetime.fromisoformat(item["end"]) > start


def range_view(
    service: dict[str, Any], settings: Any, tz: tzinfo, start: datetime | None = None, end: datetime | None = None
) -> dict[str, Any]:
    """One service of the snapshot restricted to [start, end)."""
    hours = service["hours"]
    if not hours:
        raise ValueError(f"{service['name']} has no hourly data")
    first, last = resolve_range(hours, tz)
    start = max(start, first) if start else first
    end = min(end, last) if end else last
    idx = [i for i, h in enumerate(hours) if start <= datetime.fromisoformat(h["t"]) < end]
    if not idx:
        raise ValueError("The range has no hours inside the stored reading")
    a, b = idx[0], idx[-1] + 1
    rows = hours[a:b]
    full = a == 0 and b == len(hours)
    incidents = [i for i in service["incidents"] if _overlaps(i, start, end)]
    if full:
        summary = {**service["summary"], "p95_exact": True}
    else:
        totals = _totals(rows)
        before = hours[a - len(rows) : a] if a - len(rows) >= 0 else []
        previous = _totals(before) if before else None
        summary = {
            **totals,
            "uptime_hosts": round(100 * (1 - totals["down_minutes"] / (len(rows) * 60)), 3),
            "incidents": len(incidents),
            "bad_incidents": sum(i["level"] == "bad" for i in incidents),
            "previous": previous if previous and previous["requests"] else None,
            "p95_exact": False,
        }
    days = build_days(rows, tz, settings)
    sentry = service.get("sentry")
    if sentry:
        by_day: dict[str, int] = {}
        for h in rows:
            key = datetime.fromisoformat(h["t"]).astimezone(tz).date().isoformat()
            by_day[key] = by_day.get(key, 0) + int(h.get("sentry_events") or 0)
        for d in days:
            d["sentry_events"] = by_day.get(d["date"], 0)

        def seen_in_range(issue: dict[str, Any]) -> bool:
            last, first = issue.get("last_seen"), issue.get("first_seen")
            return (not last or datetime.fromisoformat(last) >= start) and (
                not first or datetime.fromisoformat(first) < end
            )

        events = sum(int(h.get("sentry_events") or 0) for h in rows)
        sentry = {
            **sentry,
            "events": events,
            "rate_per_10k": per_10k(events, sum(int(h.get("requests") or 0) for h in rows)),
            "regressed_issues": [i for i in sentry.get("regressed_issues", []) if seen_in_range(i)],
            "issues": [i for i in sentry.get("issues", []) if seen_in_range(i)],
            "new": [
                i for i in sentry.get("new", [])
                if i.get("first_seen") and start <= datetime.fromisoformat(i["first_seen"]) < end
            ],
        }
        if not full:
            sentry["new_issues"] = len(sentry["new"])
            sentry["regressed"] = len(sentry["regressed_issues"])
    dependencies = []
    for dep in service.get("dependencies", []):
        metrics = []
        for m in dep["metrics"]:
            series = m["series"][a:b]
            present = [v for v in series if v is not None]
            metrics.append({
                **m, "series": series, "latest": present[-1] if present else None,
                "max": max(present) if present else None, "min": min(present) if present else None,
            })
        dependencies.append({**dep, "metrics": metrics})
    changes = [c for c in service.get("changes", []) if start <= datetime.fromisoformat(c["at"]) < end]
    return {
        "name": service["name"],
        "start": start.isoformat(),
        "end": end.isoformat(),
        "hours_count": len(rows),
        "full": full,
        "summary": summary,
        "days": days,
        "hours": rows,
        "incidents": incidents,
        "changes": changes,
        "merged": sum(c["kind"] == "pr" for c in changes),
        "deploys": sum(c["kind"] == "deploy" for c in changes),
        "failed_deploys": sum(c["kind"] == "deploy" and c.get("result") == "failure" for c in changes),
        "dependencies": dependencies,
        "coverage": service.get("coverage", []),
        "alarms": service.get("alarms", []),
        "targets": service.get("targets", []),
        "load_balancer": service.get("load_balancer"),
        "github": service.get("github"),
        "sentry": sentry,
    }


def find_service(snapshot: dict[str, Any], name: str | None) -> dict[str, Any]:
    services = snapshot.get("services") or []
    if not services:
        raise ValueError("The Operación reading has no services")
    if not name:
        return dict(services[0])
    key = name.strip().lower()
    for s in services:
        if s["name"].lower() == key or key in s["name"].lower():
            return dict(s)
    raise ValueError(f"Unknown service {name}. Services: {', '.join(s['name'] for s in services)}")


def _day_line(d: dict[str, Any]) -> str:
    parts = [
        d["date"], d["level"], f"{d['availability']}%", f"{d['requests']} req", f"{d['errors']} 5xx",
        f"p95pk {d['p95_peak_ms']}ms" if d["p95_peak_ms"] is not None else "p95pk -",
    ]
    if d["down_minutes"]:
        parts.append(f"down {d['down_minutes']}min")
    if d.get("sentry_events"):
        parts.append(f"sentry {d['sentry_events']}")
    return " ".join(parts)


def _local(iso: str, tz: tzinfo) -> str:
    return datetime.fromisoformat(iso).astimezone(tz).strftime("%Y-%m-%d %H:%M")


def digest(view: dict[str, Any], tz: tzinfo) -> dict[str, Any]:
    """Compact form of a range view for a model (no hourly series)."""
    s = view["summary"]
    out: dict[str, Any] = {
        "service": view["name"],
        "period": {
            "from": _local(view["start"], tz),
            "to": _local(view["end"], tz),
            "hours": view["hours_count"],
        },
        "summary": {
            "availability_pct": s.get("availability"),
            "uptime_hosts_pct": s.get("uptime_hosts"),
            "p95_ms": s.get("p95_ms"),
            **({} if s.get("p95_exact") else {"p95_is_approximate": True}),
            "requests": s.get("requests"),
            "errors_5xx_app": s.get("app_5xx"),
            "errors_5xx_load_balancer": s.get("lb_5xx"),
            "minutes_without_healthy_host": s.get("down_minutes"),
            "incidents": s.get("incidents"),
            "bad_incidents": s.get("bad_incidents"),
            **({"previous_period": s["previous"]} if s.get("previous") else {}),
        },
        "days": [_day_line(d) for d in view["days"]],
        "days_format": "date level availability% requests 5xx p95-peak [down-min] [sentry-events]",
        "incidents": [
            {
                "start": _local(i["start"], tz),
                "hours": i["hours"],
                "level": i["level"],
                "reasons": i["reasons"],
                "errors_5xx": i["errors"],
                "peak_error_rate_pct": i["peak_error_rate"],
                "peak_p95_ms": i["peak_p95_ms"],
                **({"down_minutes": i["down_minutes"]} if i["down_minutes"] else {}),
                **({"peak_db_cpu": i["peak_db_cpu"]} if (i.get("peak_db_cpu") or 0) >= 70 else {}),
                **({"sentry_events": i["sentry_events"]} if i.get("sentry_events") else {}),
                **({"sentry_new_issues": [f"{x['short_id']} {x['title'][:80]}" for x in i["sentry_issues"]]}
                   if i.get("sentry_issues") else {}),
                "changes_before": [
                    f"{_local(c['at'], tz)} {c['kind']} {c.get('ref', '')} {c['title'][:80]}"
                    + (" (failed)" if c.get("result") == "failure" else "")
                    for c in i["changes"][:MAX_CHANGES_PER_INCIDENT]
                ],
            }
            for i in view["incidents"][:MAX_INCIDENTS]
        ],
        "thresholds_note": "hours flagged by 5xx rate, p95 latency, no healthy host or DB CPU",
    }
    if len(view["incidents"]) > MAX_INCIDENTS:
        out["incidents_omitted"] = len(view["incidents"]) - MAX_INCIDENTS
    out["targets_now"] = [f"{t['name']} {t['state']}" for t in view["targets"]]
    out["monitoring_gaps_and_risks"] = [
        f"[{c['level']}] {c['title']}: {c['detail'][:160]}" for c in view["coverage"] if c["level"] != "ok"
    ]
    alarms = [a for a in view["alarms"] if a["state"] != "OK" or a["fired"]]
    if alarms:
        out["alarms"] = [f"{a['name']} {a['state']} fired {a['fired']}x" for a in alarms[:8]]
    out["dependencies"] = [
        {
            "kind": d["kind"],
            "name": d["name"],
            "metrics": {
                m["label"]: f"now {m['latest']} max {m['max']} min {m['min']} {m['unit']}".strip()
                for m in d["metrics"]
            },
        }
        for d in view["dependencies"]
    ]
    github = view.get("github")
    if github:
        out["changes"] = {
            "repo": github["repo"],
            "merged_prs": view["merged"],
            "production_deploys": view["deploys"],
            "failed_deploys": view["failed_deploys"],
            "open_prs": len(github.get("open") or []),
            "latest": [
                f"{_local(c['at'], tz)} {c['kind']} {c.get('ref', '')} {c['title'][:80]}" for c in view["changes"][:8]
            ],
        }
    sentry = view.get("sentry")
    if sentry:
        health = sentry.get("health") or {}
        out["sentry"] = {
            "projects": sentry["projects"],
            **({"environments": sentry["environments"]} if sentry.get("environments") else {}),
            **({"health_last_24h": {
                "level": health.get("level"),
                "reasons": health.get("reasons"),
                "errors_per_10k_requests": health.get("rate_24h"),
                "usual_errors_per_10k": health.get("usual_rate"),
                **({"rating": health["rating"]} if health.get("rating") else {}),
                **({"serious": health["serious_24h"]} if health.get("serious_24h") else {}),
            }} if health else {}),
            "error_events": sentry["events"],
            "errors_per_10k_requests": sentry.get("rate_per_10k"),
            **({"errors_per_10k_reference": f"good <= {ref['good']:g}, acceptable <= {ref['acceptable']:g} (99.9% SLO)"}
               if (ref := sentry.get("reference")) else {}),
            **({} if sentry.get("issues_readable", True) else {"issues_unreadable": True}),
            "active_error_issues": sentry["unresolved"],
            "new_issues": sentry["new_issues"],
            "regressed_issues": sentry.get("regressed", 0),
            "top_issues": [
                f"{i['short_id']} {i['title'][:90]} · {i['events']} events · {i['users']} users"
                + (f" · {i['substatus']}" if i.get("substatus") else "")
                + (" · unhandled" if i.get("unhandled") else "")
                + f" · last {_local(i['last_seen'], tz) if i.get('last_seen') else '?'}"
                for i in sentry["issues"][:8]
            ],
            "url": sentry["url"],
        }
    return out

