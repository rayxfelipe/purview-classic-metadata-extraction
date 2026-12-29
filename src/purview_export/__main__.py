import argparse
from collections.abc import Callable
import csv
import json
from pathlib import Path
import sys

import requests

from .client import Client
from .collect import Archive, Types, bulk_index, collect, entity_id, entity_type, pick_scope, search_ids
from .settings import ExportError, Json, Settings, records, service_principal
from .tables import Projection, compare


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export metadata from classic Microsoft Purview without modifying it.")
    parser.add_argument("--settings", type=Path, default=Path("settings.yaml"), help="live command configuration")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="probe catalog access without writing an archive")
    check.add_argument("--collection", required=True, help="known nonempty collection ID")
    find = commands.add_parser("find", help="show matching asset metadata on the local console")
    find.add_argument("name")
    find.add_argument("--collection", action="append", required=True, help="collection ID; may be repeated")
    run = commands.add_parser("run", help="capture responses, write CSVs, and verify")
    scope = run.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all", action="store_true", help="all collections in the independent inventory")
    scope.add_argument("--collection", action="append", help="exact collection ID; may be repeated")
    for name, description in (
        ("tables", "rebuild the CSVs offline"),
        ("verify", "check an existing archive offline"),
        ("compare", "compare two verified full exports offline"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("--run", type=Path, required=True)
        if name == "compare":
            command.add_argument("--with", dest="previous", type=Path, required=True)
    return parser.parse_args(argv)


def check_access(client: Client, collection: str) -> int:
    gaps = 0

    def probe[T](label: str, action: Callable[[], T]) -> T | None:
        nonlocal gaps
        try:
            result = action()
        except ExportError as exc:
            print(f"{label}: {exc}", file=sys.stderr)
            gaps += 1
            return None
        print(f"{label}: readable")
        return result

    def sample() -> str:
        page = next(client.search(collection, limit=1))
        guid = next(search_ids(page), None)
        if guid is None:
            raise ExportError("no sample asset visible; use a known nonempty collection")
        return guid

    def full_read(guid: str) -> Json:
        entities, _ = bulk_index(client.entities([guid], "check"))
        if guid not in entities or entities[guid].get("collectionId") != collection:
            raise ExportError("sample entity missing or in an unexpected collection")
        return entities[guid]

    guid = probe("Asset search", sample)
    record = probe("Full entity", lambda: full_read(guid)) if guid is not None else None
    types = probe("Type definitions", lambda: Types.from_response(client.read("types", params={"includeTermTemplate": "true"})))
    glossaries = probe("Glossary listing", lambda: records(
        client.read("glossaries", params={"limit": 1, "ignoreTermsAndCategories": "true"}), "glossaries",
    ))
    if glossaries:
        probe("Glossary terms", lambda: records(
            client.read("terms", key=entity_id(glossaries[0]), params={"limit": 1}), "terms",
        ))
    else:
        print("Glossary terms: not exercised")
    if record and types and (types.inherits(entity_type(record), "DataSet") or types.inherits(entity_type(record), "Process")):
        probe("Lineage", lambda: client.read("lineage", key=entity_id(record), params={"direction": "BOTH", "depth": 1}))
    else:
        print("Lineage: not exercised; choose a collection whose first hit has lineage or perform a scoped trial")
    return int(bool(gaps))


def find(client: Client, name: str, collections: list[str]) -> int:
    ids: set[str] = set()
    for collection in sorted(set(collections)):
        for page in client.search(collection, name=name):
            ids.update(search_ids(row for row in page if str(row.get("name", "")).casefold() == name.casefold()))
    if not ids:
        print("No matching asset was visible.", file=sys.stderr)
        return 1
    batch_size = client.settings.batch_size
    ordered = sorted(ids)
    matches = set()
    for start in range(0, len(ordered), batch_size):
        batch = ordered[start:start + batch_size]
        entities, _ = bulk_index(client.entities(batch, "find"))
        for guid in batch:
            if guid in entities:
                print(json.dumps(entities[guid], indent=2))
                matches.add(guid)
    if matches != ids:
        print("One or more search hits could not be fetched in full.", file=sys.stderr)
        return 1
    return 0


def execute(args: argparse.Namespace) -> int:
    if args.command == "compare":
        return compare(args.run, args.previous)
    if args.command in {"tables", "verify"}:
        export = Projection(args.run)
        export.build()
        if args.command == "tables":
            export.write()
        result = export.verify()
        print("Verification gaps; see csv/run_log.csv." if result else "Mechanical checks passed; steward sign-off is separate.")
        return result

    settings = Settings.load(args.settings)
    with requests.Session() as session:
        client = Client(settings, service_principal(settings), session)
        if args.command == "check":
            return check_access(client, args.collection)
        if args.command == "find":
            return find(client, args.name, args.collection)
        mode, inventory = pick_scope(settings, args.all, args.collection)
        root = settings.output_root(args.settings)
        archive = Archive.create(root, settings, mode, inventory)
        print(f"Run folder: {archive.path}", flush=True)
        collect(client, archive)
        export = Projection(archive.path)
        export.build()
        export.write()
        result = export.verify()
        print("Verification gaps; see csv/run_log.csv." if result else "Mechanical checks passed; steward sign-off is separate.")
        return result


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return execute(args)
    except ExportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except (OSError, UnicodeError, csv.Error):
        print("Error: could not read or write a local file; check paths, permissions and encoding.", file=sys.stderr)
    except KeyboardInterrupt:
        print("Error: interrupted; any partial run is not valid for migration.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
