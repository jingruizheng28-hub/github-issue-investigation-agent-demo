"""Static allowlist for the four controlled repositories. Never import a target."""
from pathlib import Path

from .storage import (digest, fields, identifier, load, local, matches, new_directory,
                      read, require, separate, write)


HERE = Path(__file__).absolute().parent
ORDER = {"api": 3, "csv": 3, "uncertain": 2, "environment": 2}
PUBLIC = {
    "api": HERE.parent / "cases/pagination",
    "csv": HERE / "public/t2",
    "uncertain": HERE / "public/t3",
    "environment": HERE / "public/t4",
}
# LF normalized, including the final newline. Pin the ordinary input independently
# of the rubric. Never recursively copy a directory into an investigation.
PINS = {
    "api": {
        "issue.md": "24efae01cb8d93301225798a9143ae2494402dbba0b33c1e52746b96f0919dda",
        "repo/catalog_client.py": "42267514e228c1db0ee8ab1bba969aa1cc4c16f54b45f1a277ef35e9b5d4646a",
        "repo/catalog_service.py": "63e941fc06c77b5078b998cae7d26e9407b72add9defe6f2ce6d08d8ef127517",
        "repo/check_pagination.py": "728c037cb7c8624926d8e87c37943a3bacedf2a40a9dd8970ea7d5138c8bc74c",
    },
    "csv": {
        "issue.md": "ddba0c99f7f00716f57eae11c036f8ec0a56fc1fca57f75fd424a1fea9c4a8f6",
        "repo/csv_parser.py": "cc880f6e33cd196b73fcb6aa183514e99ee642689ec325098eeb2159bdac8560",
    },
    "uncertain": {
        "issue.md": "4794b2ae2b7b75d3764d8fa0dd6162290a4f87a363a9e69a7a726f18ad536f9c",
        "repo/preferences.py": "8b40b77a56f1112cf3b3a3f10300e73fe74545dd60fff8b27560833bc09b88ee",
    },
    "environment": {
        "issue.md": "fa0ca9363705b9759d9c3f8d6fd4be54d1949f6bce89387b72ef16327209b3e8",
        "repo/exporter.py": "3041b702c13f67c68a2cc5e3d53dd2961a507ac2596e94bd382eacd0b5d20a2d",
        "repo/test_exporter.py": "81b548863943ef22049a0e9c75d27b985d9a3c281bbd2fc11660dc253c5b98c2",
    },
}


def _stored(case, relative):
    # The negative test belongs to the target, never to host test discovery.
    return (relative + ".txt" if (case, relative) == ("environment", "repo/test_exporter.py")
            else relative)


def public_file(case, relative):
    require(relative in PINS[case], "outside_approved_sample")
    raw = read(PUBLIC[case] / _stored(case, relative), 32000).replace(b"\r\n", b"\n")
    require(digest(raw) == PINS[case][relative], "public_input_changed")
    return raw.decode("utf-8")


def issue(case):
    title, _, body = public_file(case, "issue.md").partition("\n")
    return {"title": title.removeprefix("# "), "body": body.strip()}


def manifest(case):
    return {p[5:]: h for p, h in PINS[case].items() if p.startswith("repo/")}


def check_destination(path, *, protected=()):
    """Do not put private plans/reports in a sample, archive or another batch."""
    path = local(path)
    for public in (*PUBLIC.values(), *protected):
        separate(path, public)
    for parent in path.parents:
        require(not any((parent / name).is_file() for case in PUBLIC for name in manifest(case)),
                "inside_repository_copy")
        require(not ((parent / "issue.md").is_file() and (parent / "repo").is_dir()),
                "inside_exported_sample")
        require(not ((parent / "plan.json").is_file() and (parent / "seal.json").is_file())
                and not (parent / "run.json").is_file()
                and not ((parent / "REPORT.md").is_file() and (parent / "results.json").is_file()),
                "existing_record_tree")


def cards():
    data = load(HERE / "cards.json")
    require(data["schema_version"] == 1 and data["rubric_version"] == "b8.1"
            and set(data["cards"]) == set(ORDER), "card_schema")
    for name, count in ORDER.items():
        card = data["cards"][name]
        require(card["count"] == count and card["group"] == (
            "root" if name in ("api", "csv") else "guard"), "card_group")
        require({p.name for p in (PUBLIC[name] / "repo").iterdir()} == {
                    _stored(name, "repo/" + p)[5:] for p in manifest(name)},
                "unexpected_sample_file")
        for path in PINS[name]:
            public_file(name, path)
        for location in card["locations"].values():
            lines = public_file(name, "repo/" + location["path"]).splitlines()
            require(all(1 <= i <= len(lines) for i in location["lines"])
                    and any(line.startswith("def " + location["function"] + "(")
                            for line in lines), "bad_card_location")
    return data


def export_sample(case, destination):
    """Write just an ordinary Issue and independently hashed, allowlisted files."""
    require(case in PUBLIC, "unknown_sample")
    check_destination(destination)
    files = {relative: public_file(case, relative) for relative in PINS[case]}
    root = new_directory(destination)
    (root / "repo").mkdir()
    for relative, text in files.items():
        write(root / relative, text)
        require(digest(read(root / relative)) == PINS[case][relative], "export_changed")
    return {"repository_files": manifest(case), "issue_file_sha256": PINS[case]["issue.md"]}


def expected_catalog(card):
    reg = card["registration"]
    return [] if reg is None else [
        {"test_id": reg["id"], "entry": reg["entry"], "cases": reg["allowed"].copy()}
    ]


def relevant_group(card, groups):
    spec = card["registration"]
    if not spec:
        return None
    accepted = {"pagination_repro": r"pagination_repro",
                "adapter_csv": r"adapter_csv(?:_[0-9]{3})?",
                "repo_001": r"repo_[0-9]{3}"}
    found = [key for key, row in groups.items() if row["entry"] == spec["entry"]
             and matches(key, accepted[spec["id"]])]
    require(len(found) == 1, "group_not_registered")
    return found[0]


def case_alias(entry, case_id):
    """Only abbreviate a verified PR3 module + class, never an arbitrary suffix."""
    prefixes = {"check_pagination": "check_pagination.CatalogPaginationTests.",
                "test_exporter": "test_exporter.ExportTests."}
    if entry in prefixes:
        return case_id.removeprefix(prefixes[entry])
    return case_id


def check_catalog(card, catalog):
    """Use the actually selected case subset, never a historical case count."""
    require(type(catalog) is list and len(catalog) <= 100, "catalog_shape")
    groups = {}
    for row in catalog:
        fields(row, ("test_id", "entry", "cases"), "registration_shape", closed=True)
        require(identifier(row["test_id"]) and row["test_id"] not in groups
                and identifier(row["entry"]) and type(row["cases"]) is list
                and 0 < len(row["cases"]) <= 500 and all(map(identifier, row["cases"]))
                and len(set(row["cases"])) == len(row["cases"]), "bad_registration")
        groups[row["test_id"]] = row
    spec = card["registration"]
    if spec:
        row = groups[relevant_group(card, groups)]
        aliases = {case_alias(row["entry"], k) for k in row["cases"]}
        if spec["id"] == "adapter_csv":
            require(row["cases"] == [k for k in spec["allowed"] if k in aliases],
                    "case_not_registered")
        require(len(aliases) == len(row["cases"])
                and set(spec["required"]) <= aliases <= set(spec["allowed"]),
                "case_not_registered")
    return groups
