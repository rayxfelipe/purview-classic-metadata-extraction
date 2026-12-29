from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
import re
from typing import Self

from .client import API_VERSION, ApiError, Client
from .settings import ExportError, Json, Settings, object_data, records, required_text


SCHEMA_VERSION = 1
SCHEMA_LINKS = {"tabular_schema", "attachedSchema", "composeSchema"}


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def write_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError):
        raise ExportError(f"invalid JSON in {path.name}") from None


@dataclass
class Archive:
    path: Path
    manifest: Json
    count: int = 0
    checks: list[Json] = field(default_factory=list)

    @classmethod
    def create(cls, root: Path, settings: Settings, mode: str, scope: dict[str, int | None]) -> Self:
        path = root / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        path.mkdir(mode=0o700)
        (path / "raw").mkdir()
        archive = cls(path, {
            "schema_version": SCHEMA_VERSION, "api_version": API_VERSION,
            "source_account": settings.endpoint, "mode": mode,
            "collections": scope, "business_asset_types": settings.business_asset_types,
            "started_at": utc_now(), "state": "collecting",
        })
        archive.save()
        return archive

    def save(self) -> None:
        self.manifest["response_count"] = self.count
        self.manifest["checks"] = self.checks
        write_json(self.path / "run.json", self.manifest)

    def capture(self, operation: str, key: str, body: object) -> None:
        write_json(self.path / "raw" / f"{self.count + 1:08d}.json", {"operation": operation, "key": key, "body": body})
        self.count += 1

    def gap(self, area: str, note: str) -> None:
        self.checks.append({"result": "gap", "area": area, "note": note})


def entity_id(entity: Json) -> str:
    return required_text(entity.get("guid"), "entity ID")


def entity_type(entity: Json) -> str:
    return required_text(entity.get("typeName"), "entity type")


def references(value: object) -> Iterator[Json]:
    if isinstance(value, dict):
        if "guid" in value:
            yield value
    elif isinstance(value, list):
        for item in value:
            yield from references(item)


@dataclass
class Types:
    definitions: dict[str, Json] = field(default_factory=dict)

    @classmethod
    def from_response(cls, response: object) -> Self:
        definitions = object_data(response, "type definitions")
        return cls({required_text(item.get("name"), "definition name"): item
                    for item in records(definitions.get("entityDefs"), "entity type definitions")})

    def ancestors(self, type_name: str) -> Iterator[Json]:
        pending = [type_name]
        seen: set[str] = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            definition = self.definitions.get(name, {})
            yield definition
            pending.extend(definition.get("superTypes") or [])

    def inherits(self, type_name: str, base: str) -> bool:
        return type_name == base or any(base in (item.get("superTypes") or []) for item in self.ancestors(type_name))

    def schema_references(self, entity: Json) -> Iterator[tuple[str, Json]]:
        fields = {"columns", *SCHEMA_LINKS}
        for definition in self.ancestors(entity_type(entity)):
            field_name = (definition.get("options") or {}).get("schemaElementsAttribute")
            if isinstance(field_name, str) and field_name:
                fields.add(field_name)
        for group in ("relationshipAttributes", "attributes"):
            container = entity.get(group) or {}
            for name in sorted(fields):
                for ref in references(container.get(name)):
                    yield name, ref

    def is_schema(self, type_name: str) -> bool:
        return any(self.inherits(type_name, schema) for schema in ("tabular_schema", "tabular_schema_v2"))


def search_ids(entries: Iterable[Json]) -> Iterator[str]:
    for row in entries:
        if not str(row.get("entityType", "")).startswith("AtlasGlossary") and row.get("objectType") != "Glossary terms":
            yield required_text(row.get("id"), "asset search ID")


def bulk_index(body: object) -> tuple[dict[str, Json], dict[str, Json]]:
    response = object_data(body, "entity bulk")
    entities = {entity_id(entity): entity for entity in records(response.get("entities"), "bulk entities")}
    referred = object_data(response.get("referredEntities") or {}, "bulk referred entities")
    return entities, {key: object_data(value, "referred entity") for key, value in referred.items()}


def pick_scope(settings: Settings, all_collections: bool, collections: list[str] | None) -> tuple[str, dict[str, int | None]]:
    if all_collections:
        if not settings.expected_collections or None in settings.expected_collections.values():
            raise ExportError("--all requires an independently verified collection inventory with an exact count for each collection")
        return "full", dict(sorted(settings.expected_collections.items()))
    if not collections or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", item) for item in collections):
        raise ExportError("use --collection with a valid collection ID")
    return "trial", {key: settings.expected_collections.get(key) for key in sorted(set(collections))}


def collect(client: Client, archive: Archive) -> None:
    client.capture = archive.capture
    try:
        collect_responses(client, archive)
        archive.manifest["state"] = "finished"
    finally:
        archive.manifest["ended_at"] = utc_now()
        archive.save()
        client.capture = None


def collect_responses(client: Client, archive: Archive) -> None:
    try:
        types = Types.from_response(client.read("types", params={"includeTermTemplate": "true"}))
    except ExportError as exc:
        types = Types()
        archive.gap("types", str(exc))

    ids: set[str] = set()
    for collection in archive.manifest["collections"]:
        try:
            for page in client.search(collection):
                ids.update(search_ids(page))
        except ExportError as exc:
            archive.gap("search", f"{collection}: {exc}")

    entities: dict[str, Json] = {}
    referred: dict[str, Json] = {}

    def fetch(guids: list[str], purpose: str) -> None:
        for start in range(0, len(guids), client.settings.batch_size):
            batch = guids[start:start + client.settings.batch_size]
            fetch_batch(batch, purpose)

    def fetch_batch(guids: list[str], purpose: str) -> None:
        try:
            main, extra = bulk_index(client.entities(guids, purpose))
            entities.update(main)
            referred.update(extra)
        except ApiError as exc:
            if len(guids) > 1 and exc.status in {400, 404, 414}:
                middle = len(guids) // 2
                fetch_batch(guids[:middle], purpose)
                fetch_batch(guids[middle:], purpose)
            else:
                archive.gap(purpose, f"{len(guids)} requested records: {exc}")
        except ExportError as exc:
            archive.gap(purpose, str(exc))

    fetch(sorted(ids), "assets")
    pending = list(entities.values())
    expanded: set[str] = set()
    while pending:
        missing: set[str] = set()
        for entity in pending:
            guid = entity_id(entity)
            if guid in expanded:
                continue
            expanded.add(guid)
            for _, ref in types.schema_references(entity):
                target = entity_id(ref)
                record = entities.get(target) or referred.get(target)
                if record and record.get("isIncomplete") is not True:
                    if types.is_schema(entity_type(record)) and target not in expanded:
                        pending.append(record)
                elif ref.get("entityStatus") != "DELETED":
                    missing.add(target)
        if not missing:
            break
        fetch(sorted(missing), "schema")
        pending = [entities[key] for key in sorted(missing & entities.keys()) if key not in expanded
                   and types.is_schema(entity_type(entities[key]))]

    try:
        glossaries = list(client.offset_pages("glossaries", ignoreTermsAndCategories="true"))
    except ExportError as exc:
        archive.gap("glossary", str(exc))
        glossaries = []
    for glossary in glossaries:
        guid = entity_id(glossary)
        for operation in ("categories", "terms"):
            try:
                for term in client.offset_pages(operation, guid):
                    if operation == "terms":
                        try:
                            for _ in client.offset_pages("assignments", entity_id(term)):
                                pass
                        except ExportError as exc:
                            archive.gap("assignments", f"{entity_id(term)}: {exc}")
            except ExportError as exc:
                archive.gap(operation, f"{guid}: {exc}")

    detailed: set[str] = set()
    for guid, entity in sorted(entities.items()):
        if guid not in ids or entity.get("status") == "DELETED":
            continue
        name = entity_type(entity)
        if not (types.inherits(name, "DataSet") or types.inherits(name, "Process")):
            continue
        try:
            response = object_data(client.read("lineage", key=guid, params={"direction": "BOTH", "depth": 1}), "lineage")
            entity_map = object_data(response.get("guidEntityMap") or {}, "lineage entity map")
            for edge in records(response.get("relations"), "lineage edges"):
                edge_id = required_text(edge.get("relationshipId"), "lineage relationship ID")
                if edge_id in detailed or edge.get("columnMapping") is not None:
                    continue
                ends = (edge.get("fromEntityId"), edge.get("toEntityId"))
                if any(types.inherits((entity_map.get(end) or entities.get(end) or {}).get("typeName", ""), "Process")
                       for end in ends):
                    continue
                detailed.add(edge_id)
                try:
                    client.read("relationship", key=edge_id)
                except ExportError as exc:
                    archive.gap("relationship", f"{edge_id}: {exc}")
        except ExportError as exc:
            archive.gap("lineage", f"{guid}: {exc}")
