"""Unit tests for BaiduCookieClient pagination query parameters via httpx.MockTransport."""
from __future__ import annotations

import httpx

from baidu_photo_manager.adapters.baidu_cookie import BaiduCookieClient


def test_baidu_cookie_client_uses_one_based_page_param():
    seen_queries: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(dict(request.url.params))
        if request.url.path == "/api/categorylist":
            return httpx.Response(
                200,
                json={
                    "errno": 0,
                    "info": [
                        {
                            "fs_id": int(request.url.params["page"]),
                            "path": f"/a/{request.url.params['page']}.jpg",
                            "server_filename": f"{request.url.params['page']}.jpg",
                            "size": 1000,
                            "isdir": 0,
                            "category": 3,
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "list": [
                    {
                        "fs_id": 10 + int(request.url.params["page"]),
                        "path": f"/dir/{request.url.params['page']}.jpg",
                        "server_filename": f"{request.url.params['page']}.jpg",
                        "size": 1000,
                        "isdir": 0,
                    }
                ],
            },
        )

    client = BaiduCookieClient("fake_bduss", "fake_stoken", transport=httpx.MockTransport(handler))
    try:
        items1, more1 = client.list_category(3, start=0, num=5)
        items2, more2 = client.list_category(3, start=5, num=5)
        d1, dmore1 = client.list_dir("/dir", start=0, num=5)
        d2, dmore2 = client.list_dir("/dir", start=5, num=5)
    finally:
        client.close()

    assert seen_queries[0]["page"] == "1" and "start" not in seen_queries[0]
    assert seen_queries[1]["page"] == "2" and "start" not in seen_queries[1]
    assert seen_queries[2]["page"] == "1" and "start" not in seen_queries[2]
    assert seen_queries[3]["page"] == "2" and "start" not in seen_queries[3]
    assert len(items1) == 1 and more1 is False
    assert len(items2) == 1 and more2 is False
    assert len(d1) == 1 and dmore1 is False
    assert len(d2) == 1 and dmore2 is False
