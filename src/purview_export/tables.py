from collections import defaultdict
import csv
import json
from pathlib import Path

from .client import SEARCH_LIMIT
from .collect import (
    SCHEMA_LINKS, SCHEMA_VERSION, Types, bulk_index, entity_id, entity_type, read_json, references, search_ids, utc_millis,
)
from .settings import ExportError, Json, object_data, records, required_text


ENTITY_FIELDS = "id type name full_name collection_id status description scanned_description updated_at"
FIELDS = {
    "assets": "source_account " + ENTITY_FIELDS,
    "business_assets": "source_account " + ENTITY_FIELDS,
    "columns": "source_account asset_id " + ENTITY_FIELDS + " data_type",
    "relationships": "link_id from_id to_id to_type link_name link_type status attributes",
    "glossary_terms": "source_account id glossary_id full_name name display_name definition short_description long_description status templates hierarchy_info updated_at",
    "glossary_categories": "source_account id glossary_id parent_id full_name name description",
    "term_relationships": "from_id kind to_id link_id",
    "term_assignments": "term_id record_id link_id status",
    "tags": "record_id kind name value",
    "custom_fields": "record_id group field value",
    "people": "record_id role account_id",
    "lineage": "link_id from_id to_id link_type column_mapping",
    "external_references": "area from_id to_id",
    "run_log": "result area note",
}
KEYS = {
    "assets": "id",
    "business_assets": "id",
    "columns": "asset_id id",
    "relationships": "from_id to_id link_name link_id",
    "glossary_terms": "id",
    "glossary_categories": "id",
    "term_relationships": "from_id kind to_id link_id",
    "term_assignments": "term_id record_id link_id",
    "tags": "record_id kind name value",
    "custom_fields": "record_id group field",
    "people": "record_id role account_id",
    "lineage": "link_id",
    "external_references": "area from_id to_id",
}
TERM_LINKS = (
    "antonyms", "childrenTerms", "classifies", "isA", "preferredTerms", "preferredToTerms", "replacedBy",
    "replacementTerms", "seeAlso", "synonyms", "translatedTerms", "translationTerms", "validValues", "validValuesFor",
)


def cell(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def write_csv(path: Path, fields: str, rows: list[Json]) -> None:
    temporary = path.with_suffix(".tmp")
    columns = fields.split()
    with temporary.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=columns, lineterminator="\r\n")
        writer.writeheader()
        writer.writerows({key: cell(row.get(key)) for key in columns} for row in rows)
    temporary.replace(path)


def csv_rows(path: Path, fields: str) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file, strict=True)
        if reader.fieldnames != fields.split():
            raise ExportError("wrong CSV columns")
        return list(reader)


def asset_row(source: str, entity: Json) -> Json:
    attrs = entity.get("attributes") or {}
    return {
        "source_account": source, "id": entity_id(entity), "type": entity_type(entity), "name": attrs.get("name"),
        "full_name": attrs.get("qualifiedName"), "collection_id": entity.get("collectionId"),
        "status": entity.get("status"), "description": attrs.get("userDescription") or attrs.get("description"),
        "scanned_description": attrs.get("description"), "updated_at": utc_millis(entity.get("updateTime")),
    }


class Projection:
    def __init__(self, path: Path):
        self.path = path
        self.manifest = object_data(read_json(path / "run.json"), "run manifest")
        if self.manifest.get("schema_version") != SCHEMA_VERSION:
            raise ExportError("unsupported archive schema version")
        self.full = self.manifest.get("mode") == "full"
        self.source = required_text(self.manifest.get("source_account"), "source account")
        self.scope = object_data(self.manifest.get("collections"), "run collection inventory")
        self.rows: dict[str, list[Json]] = {key: [] for key in FIELDS}
        self.rows["run_log"].extend(records(self.manifest.get("checks"), "acquisition checks"))
        self.known_records: set[str] = set()
        self.excluded_deleted: set[str] = set()
        self.assigned: set[tuple[str, str]] = set()
        self.term_tags: set[tuple[str, str]] = set()

    def check(self, area: str, note: str, level: str = "gap") -> None:
        self.rows["run_log"].append({"result": level, "area": area, "note": note})

    def build(self) -> None:
        if self.manifest.get("state") != "finished":
            self.check("capture", "collection did not finish")
        raw = sorted((self.path / "raw").glob("*.json"))
        if self.manifest.get("response_count") != len(raw) or any(
            item.stem != f"{index:08d}" for index, item in enumerate(raw, 1)
        ):
            self.check("capture", "raw response count or sequence does not match the manifest")
        data: dict[str, list[tuple[str, object]]] = defaultdict(list)
        for item in raw:
            response = object_data(read_json(item), "raw response")
            data[required_text(response.get("operation"), "operation")].append((response["key"], response["body"]))
        ids = self.verify_search(data["search"])
        types = Types()
        if data["types"]:
            types = Types.from_response(data["types"][0][1])
        else:
            self.check("types", "no type definition response")
        primary: dict[str, Json] = {}
        selected: dict[str, Json] = {}
        referred: dict[str, Json] = {}
        for purpose, body in data["entities"]:
            batch = bulk_index(body, types)
            for gap in batch.gaps:
                self.check(purpose, gap)
            primary.update(batch.entities)
            referred.update(batch.referred)
            if purpose == "assets":
                selected.update(batch.entities)
        for guid, collection in sorted(ids.items()):
            record = selected.get(guid)
            if record is None or record.get("isIncomplete") is True:
                self.check("assets", f"{guid}: no complete entity for search hit")
                selected.pop(guid, None)
            elif record.get("collectionId") != collection:
                self.check("assets", f"{guid}: entity collection disagrees with search scope")
                selected.pop(guid, None)
        selected = {guid: row for guid, row in selected.items() if guid in ids}
        for guid, entity in selected.items():
            if entity_type(entity) not in types.definitions:
                self.check("types", f"{guid}: entity type definition was not captured")
        self.build_entities(types, selected, {**referred, **primary})
        self.build_glossary(data)
        self.build_lineage(types, data, selected)
        for term, record in sorted(self.assigned ^ self.term_tags):
            if record in self.known_records and record not in self.excluded_deleted:
                self.check("term_assignments", f"{term} -> {record}: assignment and entity tag disagree")
        for name, from_key, to_key in (
            ("relationships", "from_id", "to_id"), ("lineage", "from_id", "to_id"),
            ("term_assignments", "term_id", "record_id"), ("term_relationships", "from_id", "to_id"),
        ):
            for row in self.rows[name]:
                if row.get("status") == "DELETED":
                    continue
                origin, target = row[from_key], row[to_key]
                for missing in sorted({origin, target} - self.known_records):
                    self.rows["external_references"].append({"area": name, "from_id": origin, "to_id": missing})
                    self.check(name, f"{origin} -> {target}: unresolved endpoint {missing}", "gap" if self.full else "note")
        if not self.full:
            self.check("scope", "trial only; explicitly selected collections, with account-wide glossary", "note")
        self.check("coverage", "mechanical checks only; business and hierarchy sign-off is external", "note")

    def verify_search(self, data: list[tuple[str, object]]) -> dict[str, str]:
        pages: dict[str, list[Json]] = defaultdict(list)
        for collection, body in data:
            if collection not in self.scope:
                self.check("search", "response for an unexpected collection")
                continue
            pages[collection].append(object_data(body, "search"))
        ids: dict[str, str] = {}
        for collection, expected in self.scope.items():
            responses = pages[collection]
            search_ok = bool(responses) and responses[-1].get("continuationToken") in (None, "")
            if not search_ok:
                self.check("search", f"{collection}: no terminating search page")
            entries = [item for page in responses for item in records(page.get("value"), "search items")]
            hit_ids = {required_text(row.get("id"), "asset search ID") for row in entries}
            actual = len(hit_ids)
            if actual != len(entries):
                self.check("search", f"{collection}: duplicate search results")
                search_ok = False
            if actual >= SEARCH_LIMIT:
                self.check("search", f"{collection}: results reach the search ceiling")
                search_ok = False
            for page in responses:
                count = page.get("@search.count")
                if type(count) is int and (count >= SEARCH_LIMIT or (count != actual and not page.get("@search.count.approximate"))):
                    self.check("search", f"{collection}: service returned {count} vs {actual} distinct hits")
                    search_ok = False
                    break
            if expected is not None and actual != expected:
                self.check("inventory", f"{collection}: independent count {expected} vs {actual} distinct hits")
            elif self.full and expected is None:
                self.check("inventory", f"{collection}: no independent count")
            elif search_ok and actual == 0:
                if expected == 0:
                    self.check("search", f"{collection}: expected empty (0 distinct hits)", "ok")
                else:
                    self.check("inventory", f"{collection}: no hits; confirm the collection ID, access and expected count", "note")
            elif search_ok:
                self.check("search", f"{collection}: {actual} distinct hits", "ok")
            for guid in search_ids(entries):
                if guid in ids and ids[guid] != collection:
                    self.check("search", f"{guid}: hit returned in more than one collection")
                ids[guid] = collection
        if not self.scope:
            self.check("scope", "no collections recorded in the manifest")
        return ids

    def build_entities(self, types: Types, selected: dict[str, Json], all_entities: dict[str, Json]) -> None:
        columns: dict[tuple[str, str], Json] = {}
        containment: set[tuple[str, str, str]] = set()
        schemas: set[str] = set()
        business = set(self.manifest.get("business_asset_types", []))
        for asset, entity in selected.items():
            kind = entity_type(entity)
            if kind in business or types.is_schema(kind) or kind.lower().endswith("column"):
                continue
            pending = [entity]
            visited: set[str] = set()
            while pending:
                parent = pending.pop()
                parent_id = entity_id(parent)
                if parent_id in visited:
                    continue
                visited.add(parent_id)
                for name, ref in types.schema_references(parent):
                    target = entity_id(ref)
                    containment.add((parent_id, name, target))
                    if ref.get("entityStatus") == "DELETED" and target not in all_entities:
                        continue
                    record = all_entities.get(target)
                    if record is None or record.get("isIncomplete") is True:
                        self.check("columns", f"{parent_id} -> {target}: schema member not captured")
                    elif types.is_schema(entity_type(record)) or name in SCHEMA_LINKS:
                        schemas.add(target)
                        pending.append(record)
                    else:
                        columns[asset, target] = record

        column_ids = {guid for _, guid in columns}
        for (asset, guid), entity in columns.items():
            attrs = entity.get("attributes") or {}
            self.rows["columns"].append({
                **asset_row(self.source, entity), "asset_id": asset,
                "data_type": attrs.get("data_type") or attrs.get("type"),
            })
        representatives = {guid: entity for (_, guid), entity in columns.items()}
        for guid, entity in selected.items():
            if guid in column_ids or guid in schemas or types.is_schema(entity_type(entity)):
                continue
            row = asset_row(self.source, entity)
            self.rows["assets"].append(row)
            if entity_type(entity) in business:
                self.rows["business_assets"].append(row)
            representatives[guid] = entity
        for guid, entity in representatives.items():
            self.known_records.add(guid)
            if entity.get("status") == "DELETED":
                self.excluded_deleted.add(guid)
            self.metadata(guid, entity, business)
            for name, value in (entity.get("relationshipAttributes") or {}).items():
                if name == "meanings" or (
                    name in {"inputToProcesses", "outputFromProcesses"} and types.inherits(entity_type(entity), "DataSet")
                ) or (
                    name in {"inputs", "outputs"} and types.inherits(entity_type(entity), "Process")
                ):
                    continue
                for ref in references(value):
                    target = entity_id(ref)
                    if (guid, name, target) in containment or target in schemas or (
                        guid in column_ids and name in {"table", "schema", "parent", "composeSchema"}
                    ):
                        continue
                    detail = ref.get("relationshipAttributes") or {}
                    self.rows["relationships"].append({
                        "link_id": ref.get("relationshipGuid"), "from_id": guid, "to_id": target,
                        "to_type": ref.get("typeName"), "link_name": name,
                        "link_type": ref.get("relationshipType") or detail.get("typeName"),
                        "status": ref.get("relationshipStatus"), "attributes": detail.get("attributes"),
                    })

    def metadata(self, guid: str, record: Json, business: set[str] | None = None) -> None:
        def tag(kind: str, name: object, value: object = None) -> None:
            self.rows["tags"].append({"record_id": guid, "kind": kind, "name": name, "value": value})

        for item in records(record.get("classifications") or [], "classifications"):
            tag("classification", item.get("typeName"), item.get("attributes"))
        for label in record.get("labels") or []:
            tag("label", label)
        for term in references((record.get("relationshipAttributes") or {}).get("meanings")):
            term_id = entity_id(term)
            if term.get("relationshipStatus") != "DELETED":
                tag("term", term.get("displayText"), term_id)
                self.term_tags.add((term_id, guid))
        for group, values in (record.get("businessAttributes") or {}).items():
            for name, value in values.items():
                tag("managed_attribute", f"{group}.{name}", value)
        for role, entries in (record.get("contacts") or {}).items():
            for item in records(entries, "contacts"):
                self.rows["people"].append({
                    "record_id": guid, "role": role, "account_id": required_text(item.get("id"), "contact ID"),
                })
        attrs = record.get("attributes") or {}
        groups = {"customAttributes": record.get("customAttributes") or {}}
        if business and record.get("typeName") in business:
            groups["attributes"] = {name: value for name, value in attrs.items()
                                    if name not in {"name", "qualifiedName", "userDescription", "description"}}
        elif business is None:
            for template, values in attrs.items():
                groups[template] = object_data(values, "term template fields")
        for group, values in groups.items():
            for name, value in values.items():
                self.rows["custom_fields"].append({"record_id": guid, "group": group, "field": name, "value": value})

    def build_glossary(self, data: dict[str, list[tuple[str, object]]]) -> None:
        if not data["glossaries"]:
            self.check("glossary", "no glossary listing response")
        for glossary, payload in data["categories"]:
            for entry in records(payload, "categories"):
                guid = entity_id(entry)
                self.known_records.add(guid)
                self.rows["glossary_categories"].append({
                    "source_account": self.source, "id": guid, "glossary_id": glossary,
                    "parent_id": (entry.get("parentCategory") or {}).get("categoryGuid"),
                    "full_name": entry.get("qualifiedName"), "name": entry.get("name"),
                    "description": entry.get("longDescription") or entry.get("shortDescription"),
                })
        for glossary, payload in data["terms"]:
            for term in records(payload, "terms"):
                guid = entity_id(term)
                self.known_records.add(guid)
                self.rows["glossary_terms"].append({
                    "source_account": self.source, "id": guid, "glossary_id": glossary,
                    "full_name": term.get("qualifiedName"), "name": term.get("name"), "display_name": term.get("nickName"),
                    "definition": term.get("longDescription") or term.get("shortDescription"),
                    "short_description": term.get("shortDescription"), "long_description": term.get("longDescription"),
                    "status": term.get("status"), "templates": term.get("templateName"),
                    "hierarchy_info": term.get("hierarchyInfo"), "updated_at": utc_millis(term.get("updateTime")),
                })
                self.metadata(guid, term)
                for kind in (*TERM_LINKS, "categories"):
                    for link in records(term.get(kind) or [], "term relationships"):
                        target = link.get("termGuid") or link.get("categoryGuid") or link.get("guid")
                        self.rows["term_relationships"].append({
                            "from_id": guid, "kind": kind, "to_id": required_text(target, "term relationship target"),
                            "link_id": link.get("relationGuid"),
                        })
        for term, payload in data["assignments"]:
            for entry in records(payload, "term assignments"):
                guid = entity_id(entry)
                status = entry.get("relationshipStatus")
                if status != "DELETED" and entry.get("entityStatus") != "DELETED":
                    self.assigned.add((term, guid))
                self.rows["term_assignments"].append({
                    "term_id": term, "record_id": guid, "link_id": entry.get("relationshipGuid"),
                    "status": "DELETED" if entry.get("entityStatus") == "DELETED" else status,
                })

    def build_lineage(self, types: Types, data: dict[str, list[tuple[str, object]]], entities: dict[str, Json]) -> None:
        details: dict[str, Json] = {}
        for key, body in data["relationship"]:
            details[key] = object_data(object_data(body, "relationship").get("relationship"), "relationship details")
        edges: dict[str, Json] = {}
        for _, body in data["lineage"]:
            response = object_data(body, "lineage")
            headers = object_data(response.get("guidEntityMap") or {}, "lineage entity map")
            for edge in records(response.get("relations"), "lineage edges"):
                guid = required_text(edge.get("relationshipId"), "lineage relationship ID")
                origin = required_text(edge.get("fromEntityId"), "lineage source ID")
                target = required_text(edge.get("toEntityId"), "lineage target ID")
                mapping = edge.get("columnMapping")
                detail = details.get(guid, {})
                link_type = detail.get("typeName") or "direct_lineage_dataset_dataset"
                for key, direction in ((origin, "process_dataset_outputs"), (target, "dataset_process_inputs")):
                    entity = entities.get(key) or headers.get(key) or {}
                    if types.inherits(entity.get("typeName", ""), "Process"):
                        link_type = direction
                        if mapping is None:
                            mapping = (entity.get("attributes") or {}).get("columnMapping")
                        break
                if mapping is None:
                    mapping = (detail.get("attributes") or {}).get("columnMapping")
                row = {"link_id": guid, "from_id": origin, "to_id": target, "link_type": link_type, "column_mapping": mapping}
                prior = edges.get(guid)
                if prior and (prior["from_id"], prior["to_id"]) != (origin, target):
                    self.check("lineage", f"{guid}: conflicting relationship endpoints")
                elif not prior or prior["column_mapping"] is None:
                    edges[guid] = row
        self.rows["lineage"].extend(edges.values())

    def csv_content(self, name: str) -> list[dict[str, str]]:
        return [{field: cell(row.get(field)) for field in FIELDS[name].split()} for row in self.rows[name]]

    def write(self) -> None:
        folder = self.path / "csv"
        folder.mkdir(exist_ok=True)
        for name in KEYS:
            write_csv(folder / f"{name}.csv", FIELDS[name], self.rows[name])

    def check_tables(self) -> None:
        folder = self.path / "csv"
        if not folder.is_dir():
            raise ExportError("no CSV directory; rebuild it with tables first")
        for name in KEYS:
            try:
                actual = csv_rows(folder / f"{name}.csv", FIELDS[name])
            except (OSError, UnicodeError, csv.Error, ExportError):
                self.check("csv", f"{name}.csv is missing or invalid")
                continue
            if actual != self.csv_content(name):
                self.check("csv", f"{name}.csv does not match the saved responses")

    def verify(self) -> int:
        self.check_tables()
        write_csv(self.path / "csv" / "run_log.csv", FIELDS["run_log"], self.rows["run_log"])
        return self.exit_code()

    def exit_code(self) -> int:
        return int(any(row["result"] == "gap" for row in self.rows["run_log"]))


def compare(new: Path, old: Path) -> int:
    projections = [Projection(path) for path in (new, old)]
    for projection in projections:
        projection.build()
        projection.check_tables()
        if not projection.full or projection.exit_code() != 0:
            raise ExportError("compare requires two full exports with no verification gaps")
    scope_keys = ("source_account", "business_asset_types")
    first, second = projections
    if first.scope.keys() != second.scope.keys() or any(
        first.manifest.get(key) != second.manifest.get(key) for key in scope_keys
    ):
        raise ExportError("compare requires the same source account, collections and business asset types")
    changes: list[Json] = []
    for name, keys in KEYS.items():
        key_fields = keys.split()
        indexed = []
        for projection in projections:
            rows_by_key: dict[tuple[str, ...], Json] = {}
            for row in projection.rows[name]:
                key = tuple(json.dumps(row.get(field), ensure_ascii=False, sort_keys=True) for field in key_fields)
                previous = rows_by_key.get(key)
                if previous is not None and previous != row:
                    raise ExportError(f"compare found conflicting records with the same key in {name}")
                rows_by_key[key] = row
            indexed.append(rows_by_key)
        new_rows, old_rows = indexed
        for key in sorted(new_rows.keys() | old_rows.keys()):
            before, after = old_rows.get(key), new_rows.get(key)
            if before != after:
                change = "added" if before is None else "removed" if after is None else "changed"
                fields = [] if before is None or after is None else [field for field in before if before[field] != after[field]]
                changes.append({"file": name, "change": change, "key": [json.loads(part) for part in key], "fields": fields})
    write_csv(new / "csv" / "changes.csv", "file change key fields", changes)
    return 0
