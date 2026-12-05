"""MCP tools for the local music library (file tags) and listening history (Swinsian)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

from executive_copilot.logging import get_logger
from executive_copilot.services.music_index import MusicIndex, MusicIndexError, build_music_index

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger(__name__)


def register_music_tools(mcp: FastMCP, config: Any, credentials: Any) -> None:
    async def run(call: Callable[[MusicIndex], dict[str, Any]]) -> dict[str, Any]:
        try:
            index = build_music_index(config)
            return await asyncio.to_thread(call, index)
        except MusicIndexError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            logger.warning("Music call failed", error=str(exc))
            return {"error": f"Music index unavailable: {type(exc).__name__}"}

    @mcp.tool()
    async def music_overview() -> dict[str, Any]:
        """Map of the user's own music library and listening habits. Start here for music questions.

        Totals (tracks, albums, artists, hours, GB), formats and lossless share,
        decades, top genres, artists with most tracks, most played artists,
        recently added albums, recently played tracks, playlists and since when
        the dated listening history exists.

        Returns:
            Compact summary of the library and its index
        """
        return await run(lambda index: index.overview())

    @mcp.tool()
    async def search_music(
        query: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        genre: str | None = None,
        year_from: int | None = None,
        year_to: int | None = None,
        lossless: bool | None = None,
        min_rating: float | None = None,
        played: bool | None = None,
        playlist: str | None = None,
        added_days: int | None = None,
        sort: str = "relevance",
        group: str = "track",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search the user's music files by words and filters (tags of mp3/flac/m4a/aiff...).

        Words match title, artist, album, album artist, genre, composer and folder
        (accent-insensitive, prefix). Filters combine with AND; artist/album/genre
        are partial matches. Use group="album" or "artist" to explore, and
        sort="plays" for favourites, "random" for suggestions.

        Args:
            query: Free words, e.g. "zimmer interstellar" or "bossa nova"
            artist: Track or album artist contains
            album: Album contains
            genre: Genre contains, e.g. "jazz", "soundtrack"
            year_from: Release year from (inclusive)
            year_to: Release year to (inclusive)
            lossless: true = flac/aiff/alac only, false = lossy only
            min_rating: Swinsian rating 0-5
            played: true = played at least once, false = never played
            playlist: Only tracks in this Swinsian playlist (name contains)
            added_days: Only added to the library in the last N days
            sort: relevance | artist | plays | recent (last played) | added | year | newest | random
            group: track | album | artist
            limit: Max results (default 20, max 50)

        Returns:
            matched_tracks and results (tracks, albums or artists) with format and plays
        """
        return await run(lambda index: index.search(
            query, artist, album, genre, year_from, year_to, lossless, min_rating,
            played, playlist, added_days, sort, group, limit,
        ))

    @mcp.tool()
    async def music_detail(artist: str | None = None, album: str | None = None) -> dict[str, Any]:
        """An album's track list, or an artist's albums in the user's library.

        With album (and optionally artist): tracks, durations, plays, label,
        quality and folder. With only artist: albums by year, genres, total
        plays, most played tracks and when they first appear in the history,
        plus a "context" block when the artist or composer has a cached profile:
        who they were (Wikipedia/Wikidata), approximate period and its traits,
        forms and catalogue numbers found in the titles. Also matches the
        composer tag. If several albums match, returns candidates to pick from.

        Args:
            artist: Artist name (partial, accent-insensitive)
            album: Album name (partial, accent-insensitive)

        Returns:
            Album with tracks, artist with albums, or candidates
        """
        return await run(lambda index: index.detail(artist, album))

    @mcp.tool()
    async def listening_history(
        days: int | None = 30,
        from_date: str | None = None,
        to_date: str | None = None,
        by: str = "artist",
        limit: int = 15,
    ) -> dict[str, Any]:
        """What the user listened to in a period (local music played in Swinsian).

        Totals (plays, minutes, tracks, artists), the top of the period grouped
        by artist, album, track or genre (or plays per day), and artists heard
        for the first time. Compare periods by calling twice.

        Args:
            days: Last N days, today included (default 30)
            from_date: First day YYYY-MM-DD (instead of days)
            to_date: Last day YYYY-MM-DD, inclusive (default today)
            by: artist | album | track | genre | day
            limit: Size of the top list (default 15, max 50)

        Returns:
            Period totals, top list, new artists and since when history is dated
        """
        return await run(lambda index: index.history(days, from_date, to_date, by, limit))
