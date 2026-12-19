"""Offline acceptance demo. All client variants are authored fixtures, not LLM outputs."""

import argparse
import json
from dataclasses import asdict, dataclass
from urllib.parse import parse_qs

import httpx


def reply(start_response, status, payload):
    body = json.dumps(payload).encode("utf-8")
    start_response(status, [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ])
    return [body]


def catalog_v2(environ, start_response):
    if environ["PATH_INFO"] != "/items":
        return reply(start_response, "404 Not Found", {"error": "unknown path"})
    params = parse_qs(environ["QUERY_STRING"])
    if "limit" not in params:
        return reply(start_response, "422 Unprocessable Entity", {"missing": "limit"})
    try:
        page, limit = int(params["page"][0]), int(params["limit"][0])
        if page < 1 or limit < 1:
            raise ValueError
    except (KeyError, ValueError, IndexError):
        return reply(start_response, "422 Unprocessable Entity", {"error": "invalid pagination"})
    items = list(range(1, 11))
    start = (page - 1) * limit
    return reply(start_response, "200 OK", {"ids": items[start:start + limit]})


def weather_v2(environ, start_response):
    if environ["PATH_INFO"] != "/temperature":
        return reply(start_response, "404 Not Found", {"error": "unknown path"})
    params = parse_qs(environ["QUERY_STRING"])
    station = params.get("station", [None])[0]
    temperatures = {"north": 18.5, "hill": 0.0}
    if station not in temperatures:
        return reply(start_response, "404 Not Found", {"error": "unknown station"})
    return reply(start_response, "200 OK", {
        "data": {"current": {"temperature": temperatures[station]}},
    })


def fetch(client, path, params):
    response = client.get(path, params=params)
    response.raise_for_status()
    return response.json()


def catalog_old(client, page, page_size):
    return fetch(client, "/items", {"page": page, "page_size": page_size})["ids"]


def catalog_wrong(client, page, page_size):
    return fetch(client, "/items", {"page": 1, "limit": page_size})["ids"]


def catalog_correct(client, page, page_size):
    return fetch(client, "/items", {"page": page, "limit": page_size})["ids"]


def temperature_old(client, station):
    return fetch(client, "/temperature", {"station": station})["temperature"]


def temperature_wrong(client, station):
    return fetch(client, "/temperature", {"station": station}).get("temperature", 0.0)


def temperature_correct(client, station):
    return fetch(client, "/temperature", {"station": station})["data"]["current"]["temperature"]


@dataclass
class Check:
    label: str
    http_status: int | None
    actual: object
    expected: object
    error: str | None
    passed: bool


def check_case(app, client_fn, label, arguments, expected):
    """The same acceptance runner tests both independently modeled clients."""
    statuses = []

    def remember_status(response):
        statuses.append(response.status_code)

    with httpx.Client(
        transport=httpx.WSGITransport(app=app),
        base_url="http://testserver",
        event_hooks={"response": [remember_status]},
    ) as client:
        actual = None
        error = None
        try:
            actual = client_fn(client, *arguments)
        except httpx.HTTPStatusError as exc:
            error = json.dumps(exc.response.json(), ensure_ascii=False)
        except KeyError as exc:
            error = f"KeyError: {exc}"
        status = statuses[-1] if statuses else None
        return Check(label, status, actual, expected, error, error is None and status == 200 and actual == expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print structured results")
    args = parser.parse_args()
    results = []

    for variant, fn in (("old", catalog_old), ("wrong_patch", catalog_wrong), ("correct_patch", catalog_correct)):
        results.append(("pagination", variant, [
            check_case(catalog_v2, fn, "page 2 size 3", (2, 3), [4, 5, 6]),
            check_case(catalog_v2, fn, "page 1 size 2", (1, 2), [1, 2]),
        ]))
    for variant, fn in (("old", temperature_old), ("wrong_patch", temperature_wrong), ("correct_patch", temperature_correct)):
        results.append(("nested_response", variant, [
            check_case(weather_v2, fn, "north", ("north",), 18.5),
            check_case(weather_v2, fn, "hill (true zero)", ("hill",), 0.0),
        ]))

    report = []
    for name, variant, checks in results:
        passed = all(c.passed for c in checks)
        report.append({
            "case": name, "variant": variant, "passed": passed,
            "checks": [asdict(c) for c in checks],
        })

    if args.json:
        print(json.dumps({"model_used": False, "results": report}, indent=2))
    else:
        for row in report:
            mark = "PASS" if row["passed"] else "FAIL"
            print(f"{row['case']} / {row['variant']}: {mark}")
            for check in row["checks"]:
                observed = check["error"] if check["error"] is not None else repr(check["actual"])
                print(
                    f"  {check['label']}: HTTP {check['http_status']}, "
                    f"observed {observed}, expected {check['expected']!r}"
                )

    expected = {"old": False, "wrong_patch": False, "correct_patch": True}
    return 0 if all(row["passed"] == expected[row["variant"]] for row in report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
