"""Sentry provider: projects, issues, error volume and the latest event of an issue (read-only REST API)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from executive_copilot.logging import get_logger

if TYPE_CHECKING:
    from executive_copilot.credentials import CredentialManager

logger = get_logger(__name__)

SENTRY_API_BASE = "https://sentry.io"


class SentryError(Exception):
    """Sentry answered with an error; ``hint`` says what to fix when it is a token problem."""

    def __init__(self, message: str, status: int | None = None, hint: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.hint = hint


@dataclass(frozen=True)
class SentryProject:
    id: str
    slug: str
    name: str
    platform: str | None


@dataclass(frozen=True)
class SentryIssue:
    id: str
    short_id: str
    title: str
    culprit: str
    level: str
    status: str
    substatus: str | None
    count: int
    users: int
    first_seen: datetime | None
    last_seen: datetime | None
    project: str
    url: str
    unhandled: bool
    error_type: str | None
    error_value: str | None


@dataclass(frozen=True)
class SentryFrame:
    filename: str
    function: str
    line: int | None
    in_app: bool


@dataclass(frozen=True)
class SentryException:
    type: str
    value: str
    frames: tuple[SentryFrame, ...]


@dataclass(frozen=True)
class SentryEvent:
    id: str
    date: datetime | None
    message: str
    exceptions: tuple[SentryException, ...]
    tags: dict[str, str]
    request: str | None


class SentryProvider:
    """Sentry REST client authenticated with an auth token (org or user token, read scopes)."""

    def __init__(
        self,
        credential_manager: CredentialManager,
        organization: str = "",
        base_url: str = SENTRY_API_BASE,
        account_id: str = "default",
    ) -> None:
        self.credential_manager = credential_manager
        self.organization = organization
        self.base_url = (base_url or SENTRY_API_BASE).rstrip("/")
        self.account_id = account_id

    def _token(self) -> str:
        cred = self.credential_manager.get_credential("monitoring", "sentry", self.account_id) or {}
        token = str(cred.get("access_token") or "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            raise SentryError(
                "No Sentry token",
                hint="Agrega en Cuentas un token de Sentry con lectura de org, project y event",
            )
        return token

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"{self.base_url}/api/0",
            headers={"Authorization": f"Bearer {self._token()}", "Accept": "application/json"},
            timeout=httpx.Timeout(10.0, read=30.0),
        )

    async def _get(self, path: str, params: Any = None) -> tuple[Any, httpx.Headers]:
        async with self._client() as client:
            response = await client.get(path, params=params)
            _raise(response)
            return response.json(), response.headers

    def _org(self) -> str:
        if not self.organization:
            raise SentryError("sentry.organization is not configured")
        return self.organization

    # --- organization ---------------------------------------------------------

    async def list_organizations(self) -> list[str]:
        """Slugs of the organizations the token can see (finds the org when it is not configured)."""
        data, _ = await self._get("/organizations/")
        return [str(o.get("slug")) for o in data if o.get("slug")]

    async def list_projects(self) -> list[SentryProject]:
        projects: list[SentryProject] = []
        cursor: str | None = None
        for _ in range(10):
            params: dict[str, Any] = {"per_page": 100}
            if cursor:
                params["cursor"] = cursor
            data, headers = await self._get(f"/organizations/{self._org()}/projects/", params)
            projects.extend(
                SentryProject(
                    id=str(p.get("id")),
                    slug=str(p.get("slug") or ""),
                    name=str(p.get("name") or p.get("slug") or ""),
                    platform=p.get("platform"),
                )
                for p in data
            )
            cursor = _next_cursor(headers)
            if not cursor:
                break
        return projects

    # --- issues -----------------------------------------------------------------

    async def list_issues(
        self,
        project_ids: list[str] | None = None,
        query: str = "is:unresolved",
        stats_period: str | None = "14d",
        start: datetime | None = None,
        end: datetime | None = None,
        sort: str = "freq",
        limit: int = 25,
        environment: str | list[str] | None = None,
    ) -> tuple[list[SentryIssue], int | None]:
        """Issues matching a Sentry search, and the total count of matches (X-Hits) when known."""
        params: list[tuple[str, Any]] = [("query", query), ("sort", sort), ("limit", max(1, min(limit, 100)))]
        params += [("project", pid) for pid in (project_ids or ["-1"])]
        if start and end:
            params += [("start", _iso(start)), ("end", _iso(end))]
        elif stats_period:
            params.append(("statsPeriod", stats_period))
        params += [("environment", env) for env in _envs(environment)]
        data, headers = await self._get(f"/organizations/{self._org()}/issues/", params)
        hits = headers.get("X-Hits")
        return [self._issue(i) for i in data], int(hits) if hits and hits.isdigit() else None

    async def get_issue(self, issue: str) -> SentryIssue:
        """An issue by numeric id or short id (e.g. PAYCODE-API-1A2)."""
        issue = issue.strip()
        if not issue.isdigit():
            data, _ = await self._get(f"/organizations/{self._org()}/shortids/{issue}/")
            return self._issue(data.get("group") or {})
        data, _ = await self._get(f"/organizations/{self._org()}/issues/{issue}/")
        return self._issue(data)

    async def latest_event(self, issue_id: str) -> SentryEvent:
        try:
            data, _ = await self._get(f"/organizations/{self._org()}/issues/{issue_id}/events/latest/")
        except SentryError as e:
            if e.status != 404:
                raise
            data, _ = await self._get(f"/issues/{issue_id}/events/latest/")
        return _event(data)

    # --- volume -----------------------------------------------------------------

    async def error_counts(
        self,
        project_ids: list[str],
        start: datetime,
        end: datetime,
        interval: str = "1h",
        environments: list[str] | None = None,
        query: str | None = None,
    ) -> tuple[list[tuple[datetime, int]], bool]:
        """Error events received per interval, and whether the environment/query filter applied.

        With a filter (environments or query) Discover's events-stats is used, since the
        usage stats endpoint cannot filter; without one, or when the token cannot read
        Discover, the usage stats (all accepted error events) are the fallback.
        """
        if environments or query:
            try:
                return await self._events_stats(project_ids, start, end, interval, environments, query), True
            except SentryError as e:
                if e.status not in (400, 403, 404):
                    raise
                logger.info("Sentry events-stats unavailable, using unfiltered stats_v2", status=e.status)
        params: list[tuple[str, Any]] = [
            ("field", "sum(quantity)"), ("groupBy", "outcome"), ("category", "error"),
            ("interval", interval), ("start", _iso(start)), ("end", _iso(end)),
        ]
        params += [("project", pid) for pid in project_ids]
        try:
            data, _ = await self._get(f"/organizations/{self._org()}/stats_v2/", params)
            intervals = [_parse_dt(t) for t in data.get("intervals") or []]
            accepted = next(
                (g for g in data.get("groups") or [] if (g.get("by") or {}).get("outcome") == "accepted"), None
            )
            values = (accepted or {}).get("series", {}).get("sum(quantity)") or [0] * len(intervals)
            counts = [(t, int(v or 0)) for t, v in zip(intervals, values, strict=False) if t is not None]
            return counts, not (environments or query)
        except SentryError as e:
            if e.status not in (400, 403, 404) or environments or query:
                raise
            logger.info("Sentry stats_v2 unavailable, using events-stats", status=e.status)
        return await self._events_stats(project_ids, start, end, interval, None, None), True

    async def _events_stats(
        self,
        project_ids: list[str],
        start: datetime,
        end: datetime,
        interval: str,
        environments: list[str] | None,
        query: str | None,
    ) -> list[tuple[datetime, int]]:
        params: list[tuple[str, Any]] = [
            ("yAxis", "count()"), ("interval", interval), ("query", f"event.type:error {query or ''}".strip()),
            ("dataset", "errors"), ("start", _iso(start)), ("end", _iso(end)),
        ]
        params += [("project", pid) for pid in project_ids]
        params += [("environment", env) for env in environments or []]
        data, _ = await self._get(f"/organizations/{self._org()}/events-stats/", params)
        out = []
        for ts, values in data.get("data") or []:
            count = sum(int(v.get("count") or 0) for v in values or [])
            out.append((datetime.fromtimestamp(int(ts), UTC), count))
        return out

    # --- mapping ----------------------------------------------------------------

    def _issue(self, i: dict[str, Any]) -> SentryIssue:
        metadata = i.get("metadata") or {}
        project = i.get("project") or {}
        return SentryIssue(
            id=str(i.get("id") or ""),
            short_id=str(i.get("shortId") or ""),
            title=str(i.get("title") or ""),
            culprit=str(i.get("culprit") or ""),
            level=str(i.get("level") or "error"),
            status=str(i.get("status") or ""),
            substatus=i.get("substatus"),
            count=int(i.get("count") or 0),
            users=int(i.get("userCount") or 0),
            first_seen=_parse_dt(i.get("firstSeen")),
            last_seen=_parse_dt(i.get("lastSeen")),
            project=str(project.get("slug") or ""),
            url=str(i.get("permalink") or ""),
            unhandled=bool(i.get("isUnhandled")),
            error_type=metadata.get("type"),
            error_value=metadata.get("value"),
        )


def _event(data: dict[str, Any]) -> SentryEvent:
    exceptions: list[SentryException] = []
    request = None
    for entry in data.get("entries") or []:
        kind = entry.get("type")
        body = entry.get("data") or {}
        if kind == "exception":
            for value in body.get("values") or []:
                frames = (value.get("stacktrace") or {}).get("frames") or []
                exceptions.append(SentryException(
                    type=str(value.get("type") or ""),
                    value=str(value.get("value") or ""),
                    frames=tuple(
                        SentryFrame(
                            filename=str(f.get("filename") or f.get("module") or f.get("absPath") or "?"),
                            function=str(f.get("function") or "?"),
                            line=f.get("lineNo"),
                            in_app=bool(f.get("inApp")),
                        )
                        for f in frames
                    ),
                ))
        elif kind == "request":
            request = " ".join(x for x in (body.get("method"), body.get("url")) if x) or None
    tags = {str(t.get("key")): str(t.get("value")) for t in data.get("tags") or [] if t.get("key")}
    return SentryEvent(
        id=str(data.get("eventID") or data.get("id") or ""),
        date=_parse_dt(data.get("dateCreated") or data.get("dateReceived")),
        message=str(data.get("message") or data.get("title") or ""),
        exceptions=tuple(exceptions),
        tags=tags,
        request=request,
    )


def _raise(response: httpx.Response) -> None:
    if response.is_success:
        return
    detail = ""
    try:
        detail = str((response.json() or {}).get("detail") or "")
    except Exception:
        detail = response.text[:200]
    status = response.status_code
    hint = None
    if status == 401:
        hint = "El token de Sentry no es válido o expiró: crea otro y guárdalo en Cuentas"
    elif status == 403:
        hint = "El token de Sentry no tiene permiso: necesita org:read, project:read y event:read"
    raise SentryError(f"Sentry {status}: {detail or response.reason_phrase}", status=status, hint=hint)


def _envs(environment: str | list[str] | None) -> list[str]:
    if not environment:
        return []
    return [environment] if isinstance(environment, str) else list(environment)


def _next_cursor(headers: httpx.Headers) -> str | None:
    """Cursor of the next page from Sentry's Link header (only when it has results)."""
    for part in (headers.get("Link") or "").split(","):
        if 'rel="next"' in part and 'results="true"' in part:
            for attr in part.split(";"):
                attr = attr.strip()
                if attr.startswith("cursor="):
                    return attr.split("=", 1)[1].strip('"')
    return None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
