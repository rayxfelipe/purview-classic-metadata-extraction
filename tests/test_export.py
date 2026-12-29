import csv
import json
from pathlib import Path
from urllib.parse import urlsplit

from azure.core.credentials import AccessToken
import pytest
import requests
import yaml

from purview_export import __main__, client
from purview_export.settings import ExportError, Settings


class FixtureCredential:
    def get_token(self, scope, **kwargs):
        assert scope == "https://purview.azure.net/.default"
        return AccessToken("fixture-token", 2_000_000_000)


def entity(guid, kind, collection="finance", **fields):
    return {
        "guid": guid, "typeName": kind, "collectionId": collection, "status": "ACTIVE",
        "attributes": {"name": guid, "qualifiedName": f"example/{guid}"},
        **fields,
    }


class Catalog:
    def __init__(self):
        self.note = "Staff description"
        self.deny_glossary = False
        self.drop_entity = False
        self.search_ceiling = False
        self.throttle = False
        self.repeated_page = False
        self.calls = []

    def request(self, method, url, *, params, json, auth, headers, allow_redirects, timeout):
        path = urlsplit(url).path
        assert url.startswith("https://contoso.purview.azure.com/")
        assert not allow_redirects
        request = requests.Request(method, url, headers=headers, auth=auth).prepare()
        assert request.headers["Authorization"] == "Bearer fixture-token"
        assert method == ("POST" if path.endswith("/search/query") else "GET")
        self.calls.append((path, json))
        if path.endswith("/search/query") and self.throttle:
            self.throttle = False
            response = requests.Response()
            response.status_code = 429
            response.headers["Retry-After"] = "7"
            return response
        if path.endswith("/glossary") and self.deny_glossary:
            response = requests.Response()
            response.status_code = 403
            return response
        body = self.payload(path, params, json)
        response = requests.Response()
        response.status_code = 200
        response._content = encode(body)
        return response

    def payload(self, path, params, payload):
        if path.endswith("/search/query"):
            query = payload["filter"]
            if "and" in query:
                query = query["and"][0]
            collection = query["collectionId"]
            if self.search_ceiling:
                return {"value": [], "@search.count": 100_000, "@search.count.approximate": True}
            if collection == "root":
                return {"value": [{"id": "agreement", "name": "agreement", "entityType": "dsa"}], "@search.count": 1}
            if payload.get("continuationToken") and not self.repeated_page:
                return {"value": [{"id": "destination", "entityType": "table"}], "@search.count": 2}
            return {"value": [{"id": "orders", "entityType": "table"}], "@search.count": 2, "continuationToken": "more"}
        if path.endswith("/types/typedefs"):
            return {"entityDefs": [
                {"name": "dsa"}, {"name": "column"}, {"name": "tabular_schema"},
                {"name": "table", "superTypes": ["DataSet"], "options": {"schemaElementsAttribute": "fields"}},
            ]}
        if path.endswith("/entity/bulk"):
            catalog = {
                "agreement": entity("agreement", "dsa", "root", relationshipAttributes={
                    "covers": [
                        {"guid": "orders", "typeName": "table", "relationshipGuid": "rel-a"},
                        {"guid": "email", "typeName": "column", "relationshipGuid": "rel-b"},
                    ],
                }),
                "orders": entity("orders", "table", attributes={
                    "name": "Orders", "qualifiedName": "example/Orders",
                    "description": "Scanned description", "userDescription": self.note,
                }, relationshipAttributes={"fields": [{"guid": "schema", "typeName": "tabular_schema"}]}),
                "email": entity("email", "column", labels=["curated"],
                                relationshipAttributes={"meanings": [{"guid": "term", "displayText": "Customer"}]}),
                "destination": entity("destination", "table"),
            }
            if self.drop_entity:
                del catalog["destination"]
            return {
                "entities": [catalog[guid] for guid in params["guid"] if guid in catalog],
                "referredEntities": {"schema": entity("schema", "tabular_schema", relationshipAttributes={
                    "columns": [{"guid": "email", "typeName": "column"}],
                })} if "orders" in params["guid"] else {},
            }
        if "/glossary" in path:
            if params.get("offset"):
                return []
            if path.endswith("/glossary"):
                return [{"guid": "glossary"}]
            if path.endswith("/terms"):
                return [
                    {"guid": "term", "name": "Customer", "shortDescription": "Short definition",
                     "synonyms": [{"termGuid": "term-2", "relationGuid": "synonym"}]},
                    {"guid": "term-2", "name": "Client"},
                ]
            if path.endswith("/categories"):
                return [{"guid": "category", "name": "Group"}]
            if path.endswith("/terms/term/assignedEntities"):
                return [{"guid": "email", "relationshipGuid": "assignment"}]
            if path.endswith("/terms/term-2/assignedEntities"):
                return []
            raise AssertionError(path)
        if "/lineage/" in path:
            return {"relations": [
                {"relationshipId": "lineage", "fromEntityId": "orders", "toEntityId": "destination",
                 "columnMapping": '[{"Source":"email","Sink":"address"}]'}
            ]}
        raise AssertionError(path)


def encode(body):
    return json.dumps(body).encode()


@pytest.fixture
def trial(tmp_path, monkeypatch):
    stub = Catalog()
    output = tmp_path / "approved"
    output.mkdir()
    config = tmp_path / "settings.yaml"
    config.write_text(yaml.safe_dump({
        "cloud": "commercial", "purview_endpoint": "https://contoso.purview.azure.com/datamap",
        "output_folder": str(output), "expected_collections": {"root": 1, "finance": 2},
        "business_asset_types": ["dsa"],
    }), encoding="utf-8")
    monkeypatch.setattr(__main__, "service_principal", lambda _: FixtureCredential())
    monkeypatch.setattr(requests.Session, "request", lambda _, *args, **kwargs: stub.request(*args, **kwargs))
    monkeypatch.setattr(client, "sleep", lambda _: None)
    return stub, config, output


def table(run: Path, name: str):
    with (run / "csv" / f"{name}.csv").open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def invoke(trial, *args):
    _, config, output = trial
    before = set(output.iterdir())
    status = __main__.main(["--settings", str(config), *args])
    return status, next(iter(set(output.iterdir()) - before), None)


def test_full_export_rebuilds_and_verifies_without_network(trial, monkeypatch):
    stub, _, _ = trial
    stub.note = "=Staff-authored example"
    assert invoke(trial, "check", "--collection", "root") == (0, None)
    assert invoke(trial, "find", "agreement", "--collection", "root") == (0, None)
    code, run = invoke(trial, "run", "--all")
    assert code == 0
    assert run is not None
    assert any(payload and payload.get("continuationToken") == "more" for _, payload in stub.calls)
    assert {row["id"] for row in table(run, "assets")} == {"orders", "destination", "agreement"}
    assert table(run, "business_assets")[0]["id"] == "agreement"
    assert {(row["from_id"], row["to_id"]) for row in table(run, "relationships")} == {
        ("agreement", "orders"), ("agreement", "email"),
    }
    assert [row["asset_id"] for row in table(run, "columns")] == ["orders"]
    assert table(run, "lineage")[0]["to_id"] == "destination"
    assert table(run, "term_relationships")[0]["kind"] == "synonyms"
    assert table(run, "glossary_terms")[0]["definition"] == "Short definition"
    assert table(run, "term_assignments")[0]["record_id"] == "email"
    orders = next(row for row in table(run, "assets") if row["id"] == "orders")
    assert orders["description"] == "'=Staff-authored example"
    assert orders["scanned_description"] == "Scanned description"
    assert "fixture-token" not in "".join(path.read_text(encoding="utf-8") for path in run.rglob("*.json"))
    assert any("=Staff-authored example" in path.read_text(encoding="utf-8") for path in (run / "raw").glob("*.json"))

    def offline(*args, **kwargs):
        pytest.fail("offline commands attempted a network request")

    monkeypatch.setattr(requests.Session, "request", offline)
    path = run / "csv" / "assets.csv"
    original = path.read_bytes()
    path.write_text("changed", encoding="utf-8")
    assert __main__.main(["verify", "--run", str(run)]) == 1
    assert __main__.main(["tables", "--run", str(run)]) == 0
    assert path.read_bytes() == original


def test_trial_marks_cross_collection_references_without_escaping_scope(trial):
    stub, _, _ = trial
    code, run = invoke(trial, "run", "--collection", "root")
    assert code == 0
    assert run is not None
    assert {row["to_id"] for row in table(run, "external_references")} == {"orders", "email"}
    assert table(run, "assets")[0]["collection_id"] == "root"
    assert all(not query or query["filter"]["collectionId"] == "root" for _, query in stub.calls)


def test_refusal_and_missing_entities_are_full_run_gaps(trial):
    stub, _, _ = trial
    stub.deny_glossary = True
    stub.drop_entity = True
    code, run = invoke(trial, "run", "--all")
    assert code == 1
    assert run is not None
    gaps = [row for row in table(run, "run_log") if row["result"] == "gap"]
    assert any(row["area"] == "glossary" and "HTTP 403" in row["note"] for row in gaps)
    assert any("destination" in row["note"] for row in gaps if row["area"] == "assets")
    assert __main__.main(["compare", "--run", str(run), "--with", str(run)]) == 2


def test_full_run_count_and_compare_gate(trial):
    stub, config, _ = trial
    old_status, old = invoke(trial, "run", "--all")
    assert old_status == 0
    stub.note = "Updated description"
    new_status, new = invoke(trial, "run", "--all")
    assert new_status == 0
    assert __main__.main(["compare", "--run", str(new), "--with", str(old)]) == 0
    assert [(row["file"], row["change"]) for row in table(new, "changes")] == [("assets", "changed")]
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["expected_collections"]["finance"] += 1
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    gap_status, gap = invoke(trial, "run", "--all")
    assert gap_status == 1
    assert any(row["area"] == "inventory" and "3 vs 2" in row["note"] for row in table(gap, "run_log"))


def test_retry_and_stop_at_ceiling_or_nonadvancing_token(trial, monkeypatch):
    stub, config, _ = trial
    delays = []
    monkeypatch.setattr(client, "sleep", delays.append)
    api = client.Client(Settings.load(config), FixtureCredential(), requests.Session())
    stub.throttle = True
    assert len(list(api.search("finance"))) == 2
    assert 7 in delays
    stub.search_ceiling = True
    with pytest.raises(ExportError, match="100,000"):
        list(api.search("finance"))
    stub.search_ceiling = False
    stub.repeated_page = True
    with pytest.raises(ExportError, match="did not advance"):
        list(api.search("finance"))


def test_requires_confirmed_government_scope_and_rejects_non_purview_host(trial):
    _, config, _ = trial
    data = {"cloud": "government", "purview_endpoint": "https://contoso.purview.azure.us"}
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ExportError, match="purview_token_scope"):
        Settings.load(config)
    data["purview_endpoint"] = "https://contoso.example"
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ExportError, match="Purview|purview_endpoint"):
        Settings.load(config)
