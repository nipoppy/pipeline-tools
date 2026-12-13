"""Zenodo access on top of Nipoppy's ``ZenodoAPI``.

``ZenodoClient`` adds only what ``ZenodoAPI`` lacks; it is meant to move into
Nipoppy. The helpers read fields of a record as served by ``/api/records``
(Zenodo's default JSON serialization).
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import httpx
from nipoppy.env import ZENODO_COMMUNITY_ID
from nipoppy.zenodo_api import ZenodoAPI, ZenodoAPIError

NIPOPPY_KEYWORD = "Nipoppy"
NIPOPPY_COMMUNITY = "nipoppy"
NIPOPPY_COMMUNITY_ID = ZENODO_COMMUNITY_ID

COMMUNITY_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)

# Largest page size Zenodo accepts for unauthenticated searches.
MAX_PAGE_SIZE = 25

# Longest wait for the rate limit to reset, in seconds.
_MAX_RATE_LIMIT_WAIT = 60.0


class ZenodoClient(ZenodoAPI):
    """``ZenodoAPI`` with full searches and public access to whole records.

    It waits for Zenodo's rate limit to reset when fewer than
    ``rate_limit_margin`` requests are left.
    """

    def __init__(self, *args: Any, rate_limit_margin: int = 2, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.rate_limit_margin = rate_limit_margin
        self.client.event_hooks["response"].append(self._wait_for_rate_limit)

    def _wait_for_rate_limit(self, response: httpx.Response) -> None:
        remaining = response.headers.get("x-ratelimit-remaining")
        reset = response.headers.get("x-ratelimit-reset")
        if remaining is None or reset is None:
            return
        if int(remaining) >= self.rate_limit_margin:
            return
        wait = min(max(float(reset) - time.time(), 0.0) + 1, _MAX_RATE_LIMIT_WAIT)
        self.logger.info(f"Zenodo rate limit reached, waiting {wait:.0f} s")
        time.sleep(wait)

    def search_all_records(
        self,
        query: str = "",
        keywords: list[str] | None = None,
        community_id: str | None = None,
        all_versions: bool = True,
        size: int = MAX_PAGE_SIZE,
    ) -> list[dict]:
        """Search Zenodo and return the records on every page of results.

        Parameters
        ----------
        query : str
            Search query, combined with ``keywords``.
        keywords : list[str] | None
            Keywords (Zenodo subjects) that every record must have.
        community_id : str | None
            Community slug or id to search in.
        all_versions : bool
            Return every version of each record, not only the latest.
        size : int
            Number of records per page.

        Returns
        -------
        list[dict]
            Records, oldest first, as served by ``/api/records/<id>``.

        Raises
        ------
        ZenodoAPIError
            A request failed, or the pages didn't add up to the reported total.
        """
        if size < 1:
            raise ValueError(f"size must be greater than 0, got {size}.")
        terms = [query] if query else []
        terms += [
            f'metadata.subjects.subject:"{keyword}"' for keyword in keywords or []
        ]
        full_query = " AND ".join(terms)
        self.logger.debug(f'Using Zenodo query string: "{full_query}"')

        # Oldest first, so that records published during the search are added
        # to the last page instead of shifting earlier pages.
        params: dict[str, Any] = {"q": full_query, "size": size, "sort": "oldest"}
        if all_versions:
            params["allversions"] = "true"

        records: dict[str, dict] = {}
        page = 1
        while True:
            response = self.client.get(
                self._get_api_endpoint(community_id), params={**params, "page": page}
            )
            if response.status_code != 200:
                raise ZenodoAPIError(
                    f"Failed to search records (page {page}): {response.text}"
                )
            hits = response.json()["hits"]
            for hit in hits["hits"]:
                records[str(hit["id"])] = hit
            if not hits["hits"] or page * size >= hits["total"]:
                break
            page += 1

        if len(records) != hits["total"]:
            raise ZenodoAPIError(
                f"Search returned {len(records)} records, expected {hits['total']}"
            )
        return sorted(records.values(), key=lambda record: int(record["id"]))


def get_communities(record: dict) -> list[str]:
    """Return the slugs of the communities a Zenodo record is in."""
    return [
        community["id"]
        for community in record.get("metadata", {}).get("communities", [])
    ]


def get_file_checksums(record: dict) -> dict[str, tuple[int, str]]:
    """Return the size and MD5 checksum of each file of a record, by file name."""
    return {
        file["key"]: (int(file["size"]), file["checksum"].removeprefix("md5:"))
        for file in record.get("files", [])
    }


def check_community_id(community_id: str) -> str:
    """Return ``community_id`` if it is a Zenodo community's id (a UUID).

    Raises ValueError otherwise, e.g. for the community's name.
    """
    if not COMMUNITY_ID.fullmatch(community_id):
        raise ValueError(
            f"{community_id!r} isn't a Zenodo community id. Use the community's "
            "UUID, the id in https://zenodo.org/api/communities/<name>."
        )
    return community_id


def request_inclusion(
    record_id: str, community_ids: list[str], token_file: Path
) -> None:
    """Ask each community in ``community_ids`` to include Zenodo record ``record_id``.

    A record that is already included, or already requested, is skipped with a
    warning. Raises ZenodoAPIError if a request fails.
    """
    for community_id in community_ids:
        check_community_id(community_id)
    api = ZenodoAPI(password_file=token_file)
    try:
        for community_id in community_ids:
            api.request_community_inclusion(record_id, community_id)
    finally:
        api.close()
