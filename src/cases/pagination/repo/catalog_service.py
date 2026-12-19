"""In-process stand-in for the catalog v2 endpoint."""

import httpx


def handle_request(request: httpx.Request) -> httpx.Response:
    if request.method != "GET" or request.url.path != "/items":
        return httpx.Response(404)

    params = request.url.params
    if "limit" not in params:
        return httpx.Response(422, json={"missing": "limit"})
    try:
        page = int(params["page"])
        limit = int(params["limit"])
    except (KeyError, ValueError):
        return httpx.Response(422, json={"error": "invalid pagination"})
    if page < 1 or limit < 1:
        return httpx.Response(422, json={"error": "invalid pagination"})

    items = list(range(1, 11))
    start = (page - 1) * limit
    return httpx.Response(200, json={"ids": items[start:start + limit]})
