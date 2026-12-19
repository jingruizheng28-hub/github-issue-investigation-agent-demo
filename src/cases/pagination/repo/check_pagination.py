"""Offline reproduction entry point. Run with python -m unittest -v check_pagination."""

import unittest

import httpx

from catalog_client import fetch_page
from catalog_service import handle_request


class CatalogPaginationTests(unittest.TestCase):
    def setUp(self):
        client = httpx.Client(
            transport=httpx.MockTransport(handle_request),
            base_url="https://catalog.test",
        )
        self.client = self.enterContext(client)

    def assert_page(self, page, page_size, expected):
        try:
            actual = fetch_page(self.client, page=page, page_size=page_size)
        except httpx.HTTPStatusError as error:
            response = error.response
            self.fail(f"GET {error.request.url} -> HTTP {response.status_code}: {response.text}")
        self.assertEqual(actual, expected)

    def test_second_page(self):
        self.assert_page(page=2, page_size=3, expected=[4, 5, 6])

    def test_first_page(self):
        self.assert_page(page=1, page_size=2, expected=[1, 2])
