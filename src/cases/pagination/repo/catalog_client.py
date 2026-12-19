"""Python client for the catalog service."""

import httpx


def fetch_page(client: httpx.Client, page: int, page_size: int) -> list[int]:
    response = client.get("/items", params={"page": page, "page_size": page_size})
    response.raise_for_status()
    return response.json()["ids"]
