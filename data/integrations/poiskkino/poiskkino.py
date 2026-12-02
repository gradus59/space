"""ПоискКино API (poiskkino.dev, formerly kinopoisk.dev) client.

Demo plan: 200 requests/day, key from the Telegram bot @poiskkinodev_bot, sent as X-API-KEY.
Key: POISKKINO_API_KEY in SPACE_DATA/.env.

Budget rules:
  * search by title: 1 request (the result already has poster, year, ratings, genres, description);
  * full records (persons, similar, sequels): movies_by_ids() takes up to 250 ids per request;
  * token_info() reports the remaining daily quota and does not spend it.

Every call is reported to `on_call(endpoint, params, status, ms, error)` so the caller can journal it.
"""
from __future__ import annotations

import os
import time
from typing import Callable

import httpx

BASE_URL = os.environ.get("POISKKINO_BASE_URL", "https://api.poiskkino.dev")
TIMEOUT = httpx.Timeout(20.0)
MAX_IDS_PER_REQUEST = 250

# Without selectFields the /v1.5/movie filter returns a short record (~20 fields: no persons, facts,
# similar movies, budget...). Listing every field gives the full record, still 250 films per request.
FULL_FIELDS = [
    "id", "externalId", "name", "enName", "alternativeName", "names", "description", "shortDescription", "slogan",
    "type", "typeNumber", "isSeries", "status", "year", "releaseYears", "rating", "ratingMpaa", "ageRating", "votes",
    "seasonsInfo", "budget", "audience", "movieLength", "seriesLength", "totalSeriesLength", "genres", "countries",
    "poster", "backdrop", "logo", "ticketsOnSale", "videos", "networks", "persons", "facts", "fees", "premiere",
    "similarMovies", "sequelsAndPrequels", "watchability", "lists", "top10", "top250", "updatedAt", "createdAt",
]

# For the films showcase (filtered listings): enough to show a poster card and to upsert the
# catalog at 'search' level — the short record plus the fields the card needs.
BROWSE_FIELDS = [
    "id", "externalId", "name", "enName", "alternativeName", "year", "type", "isSeries",
    "rating", "votes", "genres", "countries", "poster", "backdrop", "shortDescription",
    "description", "movieLength", "seriesLength", "ageRating",
]

OnCall = Callable[[str, dict, int | None, int, str | None], None]


class NoApiKey(RuntimeError):
    pass


class ApiError(RuntimeError):
    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status


class Poiskkino:
    def __init__(self, api_key: str | None, on_call: OnCall | None = None):
        self.api_key = api_key
        self.on_call = on_call or (lambda *a: None)

    def _get(self, endpoint: str, params: list[tuple[str, str | int]] | dict) -> dict:
        if not self.api_key:
            raise NoApiKey("POISKKINO_API_KEY is not set (SPACE_DATA/.env)")
        started = time.monotonic()
        status, error = None, None
        try:
            r = httpx.get(f"{BASE_URL}{endpoint}", params=params, timeout=TIMEOUT,
                          headers={"X-API-KEY": self.api_key, "Accept": "application/json"})
            status = r.status_code
            if r.status_code != 200:
                error = r.text[:300]
                raise ApiError(r.status_code, f"{endpoint}: HTTP {r.status_code} {error}")
            return r.json()
        except httpx.HTTPError as e:
            error = str(e)
            raise ApiError(None, f"{endpoint}: {e}") from e
        finally:
            shown = dict(params) if isinstance(params, dict) else {"params": params}
            self.on_call(endpoint, shown, status, int((time.monotonic() - started) * 1000), error)

    def search(self, query: str, limit: int = 10) -> list[dict]:
        """Movies and series by title (typo tolerant on the provider side). 1 request."""
        return self._get("/v1.5/movie/search", {"query": query, "limit": limit, "page": 1}).get("docs", [])

    def filter(self, params: dict, limit: int = 20, fields: list[str] | None = None) -> list[dict]:
        """Field-filtered listing of /v1.5/movie (year, type, rating.kp, votes.kp, sort...).

        1 request; short records plus the requested selectFields. Repeated selectFields need a
        list of tuples, so params are built explicitly rather than passed as a dict.
        """
        items: list[tuple[str, str | int]] = list(params.items())
        items.append(("limit", limit))
        for f in (fields or BROWSE_FIELDS):
            items.append(("selectFields", f))
        return self._get("/v1.5/movie", items).get("docs", [])

    def movies_by_ids(self, ids: list[int]) -> list[dict]:
        """Full records (all fields) for up to 250 ids per request."""
        result: list[dict] = []
        for i in range(0, len(ids), MAX_IDS_PER_REQUEST):
            chunk = ids[i:i + MAX_IDS_PER_REQUEST]
            params: list[tuple[str, str | int]] = [("id", str(x)) for x in chunk]
            params += [("selectFields", f) for f in FULL_FIELDS]
            params.append(("limit", len(chunk)))
            result.extend(self._get("/v1.5/movie", params).get("docs", []))
        return result

    def token_info(self) -> dict:
        """Daily quota: used, remaining, reset time. Free of charge."""
        return self._get("/v1.5/token", {})
