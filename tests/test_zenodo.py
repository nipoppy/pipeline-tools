"""Tests for nipoppy_pipeline_tools.zenodo, with Zenodo mocked by httpx."""

import hashlib
import time

import httpx
import pytest
from nipoppy.zenodo_api import ChecksumError, ZenodoAPIError

from nipoppy_pipeline_tools import zenodo
from nipoppy_pipeline_tools.zenodo import (
    ZenodoClient,
    get_communities,
    get_file_checksums,
)

CONTENT = b'{"NAME": "fmriprep"}'


def make_record(record_id, concept_id="100", keywords=None, communities=()):
    return {
        "id": int(record_id),
        "conceptrecid": concept_id,
        "doi": f"10.5281/zenodo.{record_id}",
        "metadata": {
            "keywords": keywords
            if keywords is not None
            else [
                "Nipoppy",
                "pipeline_type:processing",
                "pipeline_name:fmriprep",
                "pipeline_version:24.1.1",
                "schema_version:1",
            ],
            "communities": [{"id": c} for c in communities],
        },
        "files": [
            {
                "key": "config.json",
                "size": len(CONTENT),
                "checksum": "md5:" + hashlib.md5(CONTENT).hexdigest(),
            }
        ],
    }


def make_client(handler, **kwargs):
    client = ZenodoClient(**kwargs)
    client.client = httpx.Client(
        base_url=client.api_endpoint, transport=httpx.MockTransport(handler)
    )
    client.client.event_hooks["response"].append(client._wait_for_rate_limit)
    return client


def search_handler(records, requests):
    def handler(request):
        requests.append(request)
        size = int(request.url.params["size"])
        page = int(request.url.params["page"])
        hits = records[(page - 1) * size : page * size]
        return httpx.Response(200, json={"hits": {"hits": hits, "total": len(records)}})

    return handler


class TestSearch:
    def test_search_all_records_reads_every_page(self):
        records = [make_record(i) for i in range(205, 200, -1)]
        requests = []
        client = make_client(search_handler(records, requests))

        result = client.search_all_records(keywords=["Nipoppy"], size=2)

        assert [r["id"] for r in result] == [201, 202, 203, 204, 205]
        assert len(requests) == 3
        params = requests[0].url.params
        assert params["q"] == 'metadata.subjects.subject:"Nipoppy"'
        assert params["allversions"] == "true"
        assert params["sort"] == "oldest"
        assert requests[0].url.path == "/api/records"

    def test_search_all_records_community_and_latest_only(self):
        requests = []
        client = make_client(search_handler([make_record(1)], requests))

        client.search_all_records(
            query="fmriprep",
            keywords=["a", "b"],
            community_id="nipoppy",
            all_versions=False,
        )

        params = requests[0].url.params
        assert requests[0].url.path == "/api/communities/nipoppy/records"
        assert "allversions" not in params
        assert params["q"] == (
            'fmriprep AND metadata.subjects.subject:"a" '
            'AND metadata.subjects.subject:"b"'
        )

    def test_search_all_records_sandbox(self):
        requests = []
        client = make_client(search_handler([], requests), sandbox=True)
        assert client.search_all_records() == []
        assert requests[0].url.host == "sandbox.zenodo.org"

    def test_search_all_records_error(self):
        client = make_client(lambda request: httpx.Response(500, text="boom"))
        with pytest.raises(ZenodoAPIError, match="boom"):
            client.search_all_records()

    def test_search_all_records_incomplete(self):
        def handler(request):
            return httpx.Response(200, json={"hits": {"hits": [], "total": 3}})

        with pytest.raises(ZenodoAPIError, match="expected 3"):
            make_client(handler).search_all_records()

    def test_search_all_records_bad_size(self):
        with pytest.raises(ValueError):
            make_client(lambda request: httpx.Response(200)).search_all_records(size=0)


class TestRecords:
    def test_download_checksum_reused(self, tmp_path):
        record = make_record("300")

        def handler(request):
            if request.url.path == "/api/records/300":
                return httpx.Response(200, json=record)
            return httpx.Response(200, content=b"tampered")

        with pytest.raises(ChecksumError):
            make_client(handler).download_record_files("300", tmp_path)


class TestRateLimit:
    def test_rate_limit_wait(self, monkeypatch):
        waits = []
        monkeypatch.setattr(time, "sleep", waits.append)
        monkeypatch.setattr(time, "time", lambda: 1000.0)

        def handler(request):
            remaining = request.url.params["remaining"]
            headers = {"x-ratelimit-remaining": remaining, "x-ratelimit-reset": "1010"}
            return httpx.Response(200, json={}, headers=headers)

        client = make_client(handler)
        client.client.get("/x", params={"remaining": "50"})
        assert waits == []
        client.client.get("/x", params={"remaining": "0"})
        assert waits == [11.0]


class TestRecordHelpers:
    def test_communities_and_checksums(self):
        record = make_record(1, communities=["nipoppy", "other"])
        assert get_communities(record) == ["nipoppy", "other"]
        assert get_communities({}) == []
        assert get_file_checksums(record) == {
            "config.json": (len(CONTENT), hashlib.md5(CONTENT).hexdigest())
        }


class TestRequestInclusion:
    def test_requests_each_community_and_closes(self, monkeypatch, tmp_path):
        calls = []

        class FakeAPI:
            def __init__(self, password_file):
                calls.append(("token", password_file))

            def request_community_inclusion(self, record_id, community_id):
                calls.append((record_id, community_id))

            def close(self):
                calls.append("closed")

        monkeypatch.setattr(zenodo, "ZenodoAPI", FakeAPI)
        ids = [
            "3f8c1e2a-1b2c-4d5e-8f90-a1b2c3d4e5f6",
            "00000000-0000-4000-8000-000000000000",
        ]
        zenodo.request_inclusion("12", ids, tmp_path / "token")
        assert calls == [
            ("token", tmp_path / "token"),
            ("12", ids[0]),
            ("12", ids[1]),
            "closed",
        ]

    def test_refuses_community_names(self, tmp_path):
        with pytest.raises(ValueError, match="isn't a Zenodo community id"):
            zenodo.request_inclusion("12", ["nipoppy"], tmp_path / "token")
