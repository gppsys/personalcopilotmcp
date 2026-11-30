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

    async def service_reading(self, slugs: list[str], start: datetime, end: datetime) -> dict[str, Any]:
        """Errors of one production service over the Operación window.

        Hourly error events (aligned to the window's hours), the top unresolved issues
        seen in the window, and how many issues appeared for the first time in it.
        """
        provider = await self.provider()
        ids = await self.project_ids(slugs)
        env = self.settings.environment
        counts = await provider.error_counts(ids, start, end)
        warning = None
        top: list[SentryIssue] = []
        new: list[SentryIssue] = []
        unresolved: int | None = None
        new_total: int | None = None
        try:
            top, unresolved = await provider.list_issues(
                ids, "is:unresolved", start=start, end=end, sort="freq", limit=self.settings.top_issues,
                environment=env,
            )
            since = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
            new, new_total = await provider.list_issues(
                ids, f"firstSeen:>={since}", start=start, end=end, sort="new", limit=50, environment=env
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
        return {
            "organization": provider.organization,
            "projects": slugs,
            **({"environment": env} if env else {}),
            "url": f"{self.settings.base_url.rstrip('/')}/organizations/{provider.organization}/issues/?project={projects}",
            "events": sum(hourly),
            "hourly": hourly,
            "unresolved": unresolved if unresolved is not None else len(top),
            "new_issues": new_total if new_total is not None else len(new),
            "issues": [issue_row(i) for i in top],
            "new": [issue_row(i) for i in new[:20]],
            **({"warning": warning} if warning else {}),
        }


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
