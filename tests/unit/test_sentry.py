"""Sentry provider and service: issues, error volume, latest event, project lookup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from executive_copilot.config.models import SentryConfig
from executive_copilot.providers.monitoring import sentry as sentry_module
from executive_copilot.providers.monitoring.sentry import SentryError, SentryProvider
from executive_copilot.services.sentry import SentryService, issues_near, sentry_health

START = datetime(2026, 11, 10, 6, tzinfo=UTC)

ISSUE = {
    "id": "101", "shortId": "API-7", "title": "TimeoutError: SPEI gateway", "culprit": "app/Spei.php in send",
    "level": "error", "status": "unresolved", "substatus": "new", "count": "42", "userCount": 3,
    "firstSeen": "2026-11-10T08:30:00Z", "lastSeen": "2026-11-11T10:00:00Z",
    "project": {"slug": "api"}, "permalink": "https://sentry.test/issues/101/", "isUnhandled": True,
    "metadata": {"type": "TimeoutError", "value": "SPEI gateway"},
}
EVENT = {
    "eventID": "e1", "dateCreated": "2026-11-11T10:00:00Z",
    "entries": [
        {"type": "exception", "data": {"values": [{
            "type": "TimeoutError", "value": "SPEI gateway timed out",
            "stacktrace": {"frames": [
                {"filename": "vendor/guzzle/Client.php", "function": "send", "lineNo": 10, "inApp": False},
                {"filename": "app/Spei.php", "function": "transfer", "lineNo": 55, "inApp": True},
                {"filename": "app/Spei.php", "function": "send", "lineNo": 80, "inApp": True},
            ]},
        }]}},
        {"type": "request", "data": {"method": "POST", "url": "https://api.test/spei"}},
    ],
    "tags": [{"key": "environment", "value": "production"}, {"key": "user.email", "value": "x@y.z"}],
}


class FakeCredentials:
    def get_credential(self, ptype: str, pname: str, account: str) -> dict[str, Any] | None:
        assert (ptype, pname) == ("monitoring", "sentry")
        return {"access_token": "tok"}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Route the provider's calls to a fake Sentry; ``state['stats_v2']`` switches that endpoint off."""
    state: dict[str, Any] = {"seen": [], "stats_v2": True}

    def handler(request: httpx.Request) -> httpx.Response:
        state["seen"].append(request)
        path, params = request.url.path, request.url.params
        if request.headers.get("Authorization") != "Bearer tok":
            return httpx.Response(401, json={"detail": "Invalid token"})
        if path == "/api/0/organizations/":
            return httpx.Response(200, json=[{"slug": "paycode"}])
        if path == "/api/0/organizations/paycode/projects/":
            if params.get("cursor") == "2":
                return httpx.Response(200, json=[{"id": "2", "slug": "web", "name": "Web"}])
            return httpx.Response(
                200, json=[{"id": "1", "slug": "api", "name": "API", "platform": "php"}],
                headers={"Link": '<x>; rel="previous"; results="false"; cursor="0", <y>; rel="next"; results="true"; cursor="2"'},
            )
        if path == "/api/0/organizations/paycode/issues/":
            if state.get("issues_403"):
                return httpx.Response(403, json={"detail": "You do not have permission to perform this action."})
            hits = "1" if params.get("query", "").startswith("firstSeen") else "17"
            return httpx.Response(200, json=[ISSUE], headers={"X-Hits": hits})
        if path == "/api/0/organizations/paycode/shortids/API-7/":
            return httpx.Response(200, json={"group": ISSUE, "groupId": "101"})
        if path == "/api/0/organizations/paycode/issues/101/events/latest/":
            return httpx.Response(200, json=EVENT)
        if path == "/api/0/organizations/paycode/stats_v2/":
            if not state["stats_v2"]:
                return httpx.Response(403, json={"detail": "no"})
            return httpx.Response(200, json={
                "intervals": [(START + timedelta(hours=h)).isoformat().replace("+00:00", "Z") for h in range(3)],
                "groups": [
                    {"by": {"outcome": "accepted"}, "series": {"sum(quantity)": [5, 0, 7]}},
                    {"by": {"outcome": "filtered"}, "series": {"sum(quantity)": [100, 100, 100]}},
                ],
            })
        if path == "/api/0/organizations/paycode/events-stats/":
            if state.get("discover_403"):
                return httpx.Response(403, json={"detail": "no"})
            ts = int(START.timestamp())
            return httpx.Response(200, json={"data": [[ts, [{"count": 2}]], [ts + 3600, [{"count": 4}]]]})
        return httpx.Response(404, json={"detail": "not found"})

    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(sentry_module.httpx, "AsyncClient", client)
    return state


def service(**kw: Any) -> SentryService:
    settings = SentryConfig(enabled=True, base_url="https://sentry.test", **kw)
    return SentryService(SimpleNamespace(sentry=settings), FakeCredentials())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_issues_find_the_org_map_project_slugs_and_report_total(api: dict[str, Any]) -> None:
    result = await service().issues(project="web", days=7)
    assert result["organization"] == "paycode" and result["total"] == 17
    issue = result["issues"][0]
    assert issue["short_id"] == "API-7" and issue["events"] == 42 and issue["unhandled"] is True
    request = api["seen"][-1]
    assert request.url.params.get_list("project") == ["2"]  # slug resolved through the second page
    assert request.url.params["statsPeriod"] == "7d" and request.url.params["query"] == "is:unresolved"


@pytest.mark.asyncio
async def test_unknown_project_lists_the_known_ones(api: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="api, web"):
        await service(organization="paycode").issues(project="nope")


@pytest.mark.asyncio
async def test_issue_by_short_id_keeps_app_frames_newest_first_and_drops_other_tags(api: dict[str, Any]) -> None:
    result = await service(organization="paycode").issue("API-7")
    latest = result["latest_event"]
    assert result["substatus"] == "new"
    assert latest["request"] == "POST https://api.test/spei"
    assert latest["tags"] == {"environment": "production"}  # user.email never leaves
    assert latest["exceptions"][0]["frames"] == ["app/Spei.php:80 in send", "app/Spei.php:55 in transfer"]


@pytest.mark.asyncio
async def test_error_counts_use_accepted_events_and_fall_back_to_events_stats(api: dict[str, Any]) -> None:
    provider = SentryProvider(FakeCredentials(), "paycode", "https://sentry.test")  # type: ignore[arg-type]
    counts, filtered = await provider.error_counts(["1"], START, START + timedelta(hours=3))
    assert [c for _, c in counts] == [5, 0, 7] and filtered
    api["stats_v2"] = False
    counts, _ = await provider.error_counts(["1"], START, START + timedelta(hours=3))
    assert counts == [(START, 2), (START + timedelta(hours=1), 4)]


@pytest.mark.asyncio
async def test_filtered_error_counts_go_to_discover_and_say_when_they_could_not(api: dict[str, Any]) -> None:
    provider = SentryProvider(FakeCredentials(), "paycode", "https://sentry.test")  # type: ignore[arg-type]
    counts, filtered = await provider.error_counts(
        ["1"], START, START + timedelta(hours=3), environments=["production"], query="level:[error,fatal]"
    )
    request = api["seen"][-1]
    assert filtered and [c for _, c in counts] == [2, 4]
    assert request.url.params.get_list("environment") == ["production"]
    assert request.url.params["query"] == "event.type:error level:[error,fatal]"
    api["discover_403"] = True
    counts, filtered = await provider.error_counts(["1"], START, START + timedelta(hours=3), environments=["production"])
    assert not filtered and [c for _, c in counts] == [5, 0, 7]  # usage stats, all environments


@pytest.mark.asyncio
async def test_service_reading_counts_only_production_error_issues(api: dict[str, Any]) -> None:
    reading = await service(organization="paycode").service_reading(
        ["api"], START, START + timedelta(hours=4), ["production"]
    )
    assert reading["hourly"] == [2, 4, 0, 0] and reading["events"] == 6 and "volume_unfiltered" not in reading
    assert reading["unresolved"] == 17 and reading["new_issues"] == 1 and reading["regressed"] == 17
    assert reading["issues"][0]["substatus"] == "new" and reading["issues_readable"]
    assert reading["reference"] == {"good": 1.0, "acceptable": 10.0}
    assert "project=1" in reading["url"] and "environment=production" in reading["url"]
    issue_calls = [r for r in api["seen"] if r.url.path.endswith("/issues/")]
    assert all("issue.category:error level:[error,fatal]" in r.url.params["query"] for r in issue_calls)
    assert all(r.url.params.get_list("environment") == ["production"] for r in issue_calls)
    assert any("is:regressed" in r.url.params["query"] for r in issue_calls)


@pytest.mark.asyncio
async def test_bad_token_explains_the_fix(api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FakeCredentials, "get_credential", lambda *_: {"access_token": "wrong"})
    with pytest.raises(SentryError) as error:
        await service(organization="paycode").issues()
    assert error.value.status == 401 and "Cuentas" in (error.value.hint or "")


def test_issues_near_an_incident() -> None:
    issues = [
        {"short_id": "A", "title": "a", "events": 1, "url": "", "first_seen": "2026-11-10T02:59:00+00:00"},
        {"short_id": "B", "title": "b", "events": 1, "url": "", "first_seen": "2026-11-10T09:30:00+00:00"},
        {"short_id": "C", "title": "c", "events": 1, "url": "", "first_seen": None},
    ]
    near = issues_near(issues, START + timedelta(hours=3), START + timedelta(hours=5), timedelta(hours=6))
    assert [i["short_id"] for i in near] == ["B"]



@pytest.mark.asyncio
async def test_token_without_event_read_still_counts_errors(api: dict[str, Any]) -> None:
    api["issues_403"] = True
    reading = await service(organization="paycode").service_reading(["api"], START, START + timedelta(hours=4))
    assert reading["events"] == 6 and reading["issues"] == [] and "Issue & Event" in reading["warning"]
    assert reading["issues_readable"] is False


def _hours(errors_per_day: list[int], requests_per_hour: int = 1000) -> list[dict[str, Any]]:
    """Hours of ``len(errors_per_day)`` days, each day's errors in its first hour."""
    out = []
    for d, errors in enumerate(errors_per_day):
        for h in range(24):
            t = START + timedelta(days=d, hours=h)
            out.append({"t": t.isoformat(), "requests": requests_per_hour, "sentry_events": errors if h == 0 else 0})
    return out


def _issue(short_id: str, when: datetime, **kw: Any) -> dict[str, Any]:
    return {"short_id": short_id, "title": "Boom", "level": "error", "first_seen": when.isoformat(),
            "last_seen": when.isoformat(), **kw}


def test_health_is_ok_when_the_rate_is_usual_and_nothing_is_new() -> None:
    health = sentry_health(_hours([24, 20, 30, 24]), [], {"new": [], "regressed_issues": [], "issues_readable": True})
    assert health["level"] == "ok" and health["rate_24h"] == 10.0 and health["usual_rate"] == 10.0  # 24 per 24 000 req
    assert health["errors_24h"] == 24


def test_health_warns_on_a_doubled_rate_or_a_new_issue_and_ignores_tiny_volumes() -> None:
    assert sentry_health(_hours([24, 24, 60]), [], {})["level"] == "warn"
    assert sentry_health(_hours([2, 2, 8]), [], {})["level"] == "ok"  # 8 errors: under min_errors
    last_day = START + timedelta(days=2, hours=3)
    health = sentry_health(_hours([24, 24, 24]), [], {"new": [_issue("A-1", last_day)]})
    assert health["level"] == "warn" and health["new_24h"] == 1


def test_health_is_bad_on_a_fivefold_rate_an_unhandled_new_issue_or_a_5xx_incident() -> None:
    assert sentry_health(_hours([20, 20, 120]), [], {})["level"] == "bad"
    last_day = START + timedelta(days=2, hours=3)
    health = sentry_health(_hours([24, 24, 24]), [], {"regressed_issues": [_issue("A-2", last_day, unhandled=True)]})
    assert health["level"] == "bad" and health["serious_24h"] == ["A-2 Boom"]
    incident = {"level": "bad", "sentry_events": 5, "end": (last_day + timedelta(hours=1)).isoformat()}
    assert sentry_health(_hours([24, 24, 24]), [incident], {})["level"] == "bad"


def test_health_without_issue_access_says_so() -> None:
    health = sentry_health(_hours([24, 24]), [], {"issues_readable": False})
    assert health["level"] == "warn" and "Sin acceso a issues" in health["reasons"][0]


def test_health_rates_the_error_rate_against_the_slo_references() -> None:
    assert sentry_health(_hours([24, 24, 24]), [], {})["rating"] == "acceptable"  # 10 per 10k
    assert sentry_health(_hours([2, 2, 2]), [], {})["rating"] == "good"
    high = sentry_health(_hours([30, 30, 30]), [], {})  # 12.5 per 10k, steady: only over the reference
    assert high["rating"] == "high" and high["level"] == "warn" and "más de lo aceptable" in high["reasons"][0]
