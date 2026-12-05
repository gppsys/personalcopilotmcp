"""Application errors from Sentry: issues, their latest stack trace and error volume.

Read live from Sentry's API. Outputs are compact because they go to a model; stack
traces keep only the frames of the application's own code.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from executive_copilot.providers.monitoring import SentryError, SentryIssue, SentryProvider

if TYPE_CHECKING:
    from executive_copilot.credentials import CredentialManager

SORTS = {"freq", "date", "new", "user", "trends"}
MAX_FRAMES = 8


class SentryService:
    def __init__(self, config: Any, credential_manager: CredentialManager) -> None:
        self.settings = config.sentry
        self.cm = credential_manager
        self._org: str | None = self.settings.organization or None
        self._projects: dict[str, str] | None = None  # slug -> id

    async def provider(self) -> SentryProvider:
        if not self.settings.enabled:
            raise ValueError("Sentry is not configured (sentry.enabled)")
        if self._org is None:
            probe = SentryProvider(self.cm, "", self.settings.base_url, self.settings.account)
            orgs = await probe.list_organizations()
            if len(orgs) != 1:
                raise ValueError(
                    f"Set sentry.organization: the token sees {len(orgs)} organizations ({', '.join(orgs[:10])})"
                )
            self._org = orgs[0]
        return SentryProvider(self.cm, self._org, self.settings.base_url, self.settings.account)

    async def project_ids(self, slugs: list[str] | None) -> list[str]:
        """Numeric ids for project slugs (the issues API filters by id); unknown slugs are an error."""
        if not slugs:
            return []
        if self._projects is None:
            self._projects = {p.slug: p.id for p in await (await self.provider()).list_projects()}
        missing = [s for s in slugs if s not in self._projects]
        if missing:
            known = ", ".join(sorted(self._projects)[:30])
            raise ValueError(f"Unknown Sentry project(s): {', '.join(missing)}. Projects: {known}")
        return [self._projects[s] for s in slugs]

    # --- tools ------------------------------------------------------------------

    async def projects(self) -> dict[str, Any]:
        provider = await self.provider()
        projects = await provider.list_projects()
        self._projects = {p.slug: p.id for p in projects}
        return {
            "organization": provider.organization,
            "projects": [{"slug": p.slug, "name": p.name, "platform": p.platform} for p in projects],
        }

    async def issues(
        self,
        query: str | None = None,
        project: str | None = None,
        days: int = 14,
        limit: int = 10,
        sort: str = "freq",
    ) -> dict[str, Any]:
        """Issues matching a Sentry search (default: unresolved), most frequent first."""
        provider = await self.provider()
        days = max(1, min(int(days or 14), 90))
        sort = sort if sort in SORTS else "freq"
        search = (query or "").strip() or "is:unresolved"
        ids = await self.project_ids([project]) if project else None
        found, total = await provider.list_issues(
            ids, query=search, stats_period=f"{days}d", sort=sort, limit=max(1, min(int(limit or 10), 50)),
            environment=self.settings.environment,
        )
        return {
            "organization": provider.organization,
            "query": search,
            "days": days,
            **({"environment": self.settings.environment} if self.settings.environment else {}),
            "total": total if total is not None else len(found),
            "issues": [issue_row(i) for i in found],
        }

    async def issue(self, issue: str) -> dict[str, Any]:
        """One issue with the stack trace (application frames) and tags of its latest event."""
        provider = await self.provider()
        found = await provider.get_issue(issue)
        out: dict[str, Any] = {**issue_row(found), "status": found.status}
        if found.substatus:
            out["substatus"] = found.substatus
        try:
            event = await provider.latest_event(found.id)
        except SentryError as e:
            out["latest_event_error"] = str(e)
            return out
        latest: dict[str, Any] = {"id": event.id, "date": _iso(event.date)}
        if event.request:
            latest["request"] = event.request[:300]
        wanted = ("environment", "release", "server_name", "transaction", "url", "level", "handled", "runtime", "browser")
        tags = {k: v[:200] for k, v in event.tags.items() if k in wanted}
        if tags:
            latest["tags"] = tags
        latest["exceptions"] = [
            {
                "type": e.type,
                "value": e.value[:500],
                # Sentry lists frames oldest call first; the most recent (where it failed) goes first here.
                "frames": [
                    f"{f.filename}:{f.line or '?'} in {f.function}"
                    for f in [f for f in reversed(e.frames) if f.in_app][:MAX_FRAMES]
                ] or [
                    f"{f.filename}:{f.line or '?'} in {f.function}" for f in list(reversed(e.frames))[:3]
                ],
            }
            for e in event.exceptions[-3:]
        ]
        if not event.exceptions and event.message:
            latest["message"] = event.message[:500]
        out["latest_event"] = latest
        return out

    # --- Operación ----------------------------------------------------------------

    async def service_reading(
        self, slugs: list[str], start: datetime, end: datetime, environments: list[str] | None = None
    ) -> dict[str, Any]:
        """Errors of one production service over the Operación window.

        Only error issues (no performance issues) of the configured levels and production
        environments count: the unresolved ones seen in the window, those first seen in
        it, and those that regressed. Hourly error events (aligned to the window's hours)
        stay as the volume behind the error rate.
        """
        provider = await self.provider()
        ids = await self.project_ids(slugs)
        envs = environments or ([self.settings.environment] if self.settings.environment else [])
        levels = [lvl for lvl in self.settings.levels if lvl]
        level_query = f"level:[{','.join(levels)}]" if levels else ""
        counts, filtered = await provider.error_counts(ids, start, end, environments=envs, query=level_query)
        scope = f"issue.category:error {level_query}".strip()
        warning = None
        top: list[SentryIssue] = []
        new: list[SentryIssue] = []
        regressed: list[SentryIssue] = []
        unresolved: int | None = None
        new_total: int | None = None
        regressed_total: int | None = None
        try:
            top, unresolved = await provider.list_issues(
                ids, f"is:unresolved {scope}", start=start, end=end, sort="freq", limit=self.settings.top_issues,
                environment=envs,
            )
            since = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
            new, new_total = await provider.list_issues(
                ids, f"firstSeen:>={since} {scope}", start=start, end=end, sort="new", limit=50, environment=envs
            )
            regressed, regressed_total = await provider.list_issues(
                ids, f"is:unresolved is:regressed {scope}", start=start, end=end, sort="date", limit=20,
                environment=envs,
            )
        except SentryError as e:
            if e.status != 403:
                raise
            # A token without event:read still counts errors: keep the volume, say what is missing.
            warning = "El token de Sentry no puede leer issues: créalo con el permiso «Issue & Event: Read»"
        count = int((end - start).total_seconds() // 3600)
        hourly = [0] * count
        for ts, value in counts:
            i = int((ts - start).total_seconds() // 3600)
            if 0 <= i < count:
                hourly[i] += value
        projects = ",".join(ids)
        url = f"{self.settings.base_url.rstrip('/')}/organizations/{provider.organization}/issues/?project={projects}"
        url += "".join(f"&environment={env}" for env in envs)
        return {
            "organization": provider.organization,
            "projects": slugs,
            "environments": envs,
            "levels": levels,
            "reference": {"good": self.settings.good_per_10k, "acceptable": self.settings.acceptable_per_10k},
            **({} if filtered else {"volume_unfiltered": True}),
            "url": url,
            "events": sum(hourly),
            "hourly": hourly,
            "issues_readable": warning is None,
            "unresolved": unresolved if unresolved is not None else len(top),
            "new_issues": new_total if new_total is not None else len(new),
            "regressed": regressed_total if regressed_total is not None else len(regressed),
            "issues": [issue_row(i) for i in top],
            "new": [issue_row(i) for i in new[:20]],
            "regressed_issues": [issue_row(i) for i in regressed[:10]],
            **({"warning": warning} if warning else {}),
        }


def sentry_health(
    hours: list[dict[str, Any]],
    incidents: list[dict[str, Any]],
    sentry: dict[str, Any],
    settings: Any = None,
) -> dict[str, Any]:
    """Traffic light of the application's errors over the last 24 h of the reading.

    The error rate (errors per 10 000 requests of the load balancer) is compared with
    the median daily rate of up to 7 days before; new, regressed, fatal or unhandled
    issues and a bad 5xx incident with Sentry errors also raise it.
    """
    if settings is None:
        from executive_copilot.config.models import SentryConfig

        settings = SentryConfig()
    last, before = hours[-24:], hours[:-24][-24 * 7 :]
    if not last:
        return {"level": "unknown", "reasons": ["Sin horas en la lectura"]}
    t0 = datetime.fromisoformat(last[0]["t"])
    errors = sum(int(h.get("sentry_events") or 0) for h in last)
    requests = sum(int(h.get("requests") or 0) for h in last)
    rate = per_10k(errors, requests)
    daily: list[float] = []
    for i in range(len(before) - 24, -1, -24):
        day = before[i : i + 24]
        req = sum(int(h.get("requests") or 0) for h in day)
        if req:
            daily.append(sum(int(h.get("sentry_events") or 0) for h in day) * 10_000 / req)
    usual = round(sorted(daily)[len(daily) // 2], 2) if daily else None
    factor = round(rate / usual, 1) if rate is not None and usual else None

    def recent(issue: dict[str, Any], key: str) -> bool:
        return bool(issue.get(key)) and datetime.fromisoformat(issue[key]) >= t0

    new = [i for i in sentry.get("new", []) if recent(i, "first_seen")]
    regressed = [i for i in sentry.get("regressed_issues", []) if recent(i, "last_seen")]
    serious = [i for i in new + regressed if i.get("level") == "fatal" or i.get("unhandled")]
    tied = [i for i in incidents if i["level"] == "bad" and i.get("sentry_events") and datetime.fromisoformat(i["end"]) > t0]

    bad: list[str] = []
    warn: list[str] = []
    enough = errors >= settings.min_errors
    if factor is not None and enough and factor >= settings.rate_bad_factor:
        bad.append(f"Tasa de errores {factor}× la habitual")
    elif factor is not None and enough and factor >= settings.rate_warn_factor:
        warn.append(f"Tasa de errores {factor}× la habitual")
    elif usual == 0 and enough:
        warn.append(f"{errors} errores cuando lo habitual es ninguno")
    acceptable = settings.acceptable_per_10k
    if rate is not None and enough and rate > acceptable:
        warn.append(f"{rate} errores por 10k solicitudes: más de lo aceptable ({acceptable:g}, SLO 99,9 %)")
    if serious:
        bad.append(f"{len(serious)} issue(s) fatales o no manejados nuevos o regresados")
    if tied:
        bad.append("Errores de Sentry durante un incidente de 5xx")
    if new:
        warn.append(f"{len(new)} issue(s) nuevo(s)")
    if regressed:
        warn.append(f"{len(regressed)} issue(s) regresado(s)")
    readable = sentry.get("issues_readable", True)
    if not readable:
        warn.append("Sin acceso a issues: solo se mide la tasa")
    level = "bad" if bad else "warn" if warn else "ok"
    return {
        "level": level,
        "reasons": bad + warn or ["Tasa de errores habitual, sin issues nuevos ni regresados"],
        "since": t0.isoformat(),
        "errors_24h": errors,
        "requests_24h": requests,
        "rate_24h": rate,
        "usual_rate": usual,
        "factor": factor,
        "rating": rate_rating(rate, settings),
        "new_24h": len(new),
        "regressed_24h": len(regressed),
        "serious_24h": [f"{i['short_id']} {i['title'][:80]}" for i in serious[:5]],
    }


def rate_rating(rate: float | None, settings: Any) -> str | None:
    """good / acceptable / high against the configured references (None without traffic)."""
    if rate is None:
        return None
    if rate <= settings.good_per_10k:
        return "good"
    return "acceptable" if rate <= settings.acceptable_per_10k else "high"


def per_10k(errors: int, requests: int) -> float | None:
    """Errors per 10 000 requests, rounded to 2 decimals (None without traffic)."""
    return round(errors * 10_000 / requests, 2) if requests else None


def issue_row(i: SentryIssue) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": i.id,
        "short_id": i.short_id,
        "title": i.title[:200],
        "culprit": i.culprit[:160],
        "level": i.level,
        "events": i.count,
        "users": i.users,
        "first_seen": _iso(i.first_seen),
        "last_seen": _iso(i.last_seen),
        "project": i.project,
        "url": i.url,
    }
    if i.unhandled:
        row["unhandled"] = True
    if i.substatus in ("new", "regressed", "escalating"):
        row["substatus"] = i.substatus
    return row


def issues_near(issues: list[dict[str, Any]], start: datetime, end: datetime, lookback: timedelta) -> list[dict[str, Any]]:
    """Issues first seen shortly before or during a time span (candidates for an incident's cause)."""
    out = []
    for issue in issues:
        first = issue.get("first_seen")
        if first and start - lookback <= datetime.fromisoformat(first) < end:
            out.append({k: issue[k] for k in ("short_id", "title", "events", "url", "first_seen")})
    return out


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
