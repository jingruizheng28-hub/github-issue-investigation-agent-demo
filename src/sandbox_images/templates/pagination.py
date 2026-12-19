"""Offline catalog contract. Validate the emitted request verbatim and the returned IDs."""
import unittest

import httpx


class Pagination(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.origin = httpx.URL(self.protocol.origin) if self.protocol.origin else None
        self.client = self.enterContext(httpx.Client(
            base_url=self.protocol.origin or "https://catalog.test",
            transport=httpx.MockTransport(self.handle)))

    def verify_request(self, call):
        method, origin, path, params = call
        self.assertEqual(method, "GET")
        self.assertEqual(path, "/items")
        if self.origin:
            self.assertEqual(origin, (self.origin.scheme, self.origin.host, self.origin.port))
        expected = [("limit", str(self.size)), ("page", str(self.page))]
        if self.protocol.sort:
            expected.append(("sort", self.protocol.sort))
        self.assertEqual(params, tuple(expected))

    def handle(self, request):
        # Store values at dispatch. Request objects and the client's base_url
        # may have changed by the time a fallback returns.
        url = request.url
        call = (request.method, (url.scheme, url.host, url.port), url.path,
                tuple(sorted(url.params.multi_items())))
        self.calls.append(call)
        self.verify_request(call)
        params = dict(call[-1])
        size, page = int(params["limit"]), int(params["page"])
        start = (page - 1) * size
        ids = list(range(1, 11))[start:start + size]
        if self.protocol.response == "results":
            return httpx.Response(200, json={"results": [{"id": i} for i in ids]})
        return httpx.Response(200, json={"ids": ids})

    def check(self, page, size, expected):
        self.page, self.size = page, size
        before = len(self.calls)
        actual = self.invoke(client=self.client, page=page, size=size)
        self.assertEqual(len(self.calls) - before, 1)
        self.verify_request(self.calls[before])
        self.assertIs(type(actual), list)
        self.assertTrue(all(type(value) is int for value in actual))
        self.assertEqual(actual, expected, f"page={page} limit={size}")
        return actual

    def first_page(self):
        self.check(1, 2, [1, 2])

    def page_offset(self):
        self.check(2, 3, [4, 5, 6])

    def resize(self):
        self.check(2, 2, [3, 4])
        self.check(2, 3, [4, 5, 6])

    def last_page(self):
        self.check(3, 4, [9, 10])

    def sequence(self):
        ids = []
        for page, expected in enumerate(([1, 2, 3, 4], [5, 6, 7, 8], [9, 10]), start=1):
            ids.extend(self.check(page, 4, expected))
        self.assertEqual(ids, list(range(1, 11)))
