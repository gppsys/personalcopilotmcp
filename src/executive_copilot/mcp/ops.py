"""MCP tools for production operations (stored AWS reading) and application errors (Sentry)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

from executive_copilot.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable

logger = get_logger(__name__)


def register_ops_tools(mcp: FastMCP, config: Any, credentials: Any) -> None:
    async def run(call: Awaitable[dict[str, Any]], what: str) -> dict[str, Any]:
        try:
            return await call
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            logger.warning(f"{what} call failed", error=str(exc))
            hint = getattr(exc, "hint", None)
            return {"error": hint or f"{what} unavailable: {type(exc).__name__}: {str(exc)[:200]}"}

    def ops() -> Any:
        from executive_copilot.services.ops import OpsService

        return OpsService(config, credentials)

    def sentry() -> Any:
        from executive_copilot.services.sentry import SentryService

        return SentryService(config, credentials)

    @mcp.tool()
    async def operations_overview(
        service: str | None = None,
        days: int | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Health of production (the workspace's Operación view): uptime, 5xx errors, latency, incidents.

        Built from the last AWS CloudWatch reading (plus GitHub deploys and Sentry errors),
        so it is fast and free. Gives availability, host uptime, p95, a line per day,
        detected incidents with the changes and new Sentry issues right before them,
        monitoring gaps/risks, dependencies (DB, server, cache) and recent deploys.

        Args:
            service: Service name (default: the first configured one)
            days: Only the last N days of the reading
            from_date: First local day YYYY-MM-DD (instead of days)
            to_date: Last local day YYYY-MM-DD, inclusive
            refresh: Read AWS now first (~20 s); only when the user wants current numbers

        Returns:
            Summary, days, incidents, gaps, dependencies, changes and Sentry, with read_from_aws_at
        """
        return await run(ops().digest(service, days, from_date, to_date, refresh), "Operations")

    @mcp.tool()
    async def sentry_issues(
        query: str | None = None, project: str | None = None, days: int = 14, limit: int = 10, sort: str = "freq"
    ) -> dict[str, Any]:
        """Application errors in Sentry: issues matching a search, most frequent first.

        Default search is "is:unresolved". Sentry syntax works, e.g.
        "is:unresolved level:error", "firstSeen:-24h" (new today),
        "TimeoutException", "url:*checkout*", "release:1.4.2".

        Args:
            query: Sentry search (default is:unresolved)
            project: Project slug (default: all projects)
            days: Window for counts and matching (1-90, default 14)
            limit: Max issues (default 10, max 50)
            sort: freq | date (last seen) | new (first seen) | user | trends

        Returns:
            total matches and issues: short_id, title, culprit, events, users, first/last seen, url
        """
        return await run(sentry().issues(query, project, days, limit, sort), "Sentry")

    @mcp.tool()
    async def sentry_issue(issue: str) -> dict[str, Any]:
        """One Sentry issue with the stack trace (application frames first) and tags of its latest event.

        Args:
            issue: Numeric id or short id (e.g. PAYCODE-API-1A2)

        Returns:
            Issue counts, status, and the latest event's exception, frames, request and tags
        """
        return await run(sentry().issue(issue), "Sentry")

    @mcp.tool()
    async def sentry_projects() -> dict[str, Any]:
        """Sentry projects of the organization (slugs to filter sentry_issues)."""
        return await run(sentry().projects(), "Sentry")
