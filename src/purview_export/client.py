from collections.abc import Callable, Iterator
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import re
from time import monotonic, sleep, time
from urllib.parse import parse_qs, urljoin, urlsplit

from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError
import requests

from .settings import ExportError, Json, Settings, collection_id, object_data, records, required_text


ATLAS = "/datamap/api/atlas/v2"
API_VERSION = "2023-09-01"
COLLECTIONS_API_VERSION = "2019-11-01-preview"
COLLECTIONS_ROUTE = "/account/collections"
SEARCH_LIMIT = 100_000
PAGE_SIZE = 1000
OPERATIONS = {
    "collections": ("GET", COLLECTIONS_ROUTE),
    "search": ("POST", "/datamap/api/search/query"),
    "entities": ("GET", f"{ATLAS}/entity/bulk"),
    "types": ("GET", f"{ATLAS}/types/typedefs"),
    "glossaries": ("GET", f"{ATLAS}/glossary"),
    "terms": ("GET", f"{ATLAS}/glossary/{{key}}/terms"),
    "categories": ("GET", f"{ATLAS}/glossary/{{key}}/categories"),
    "assignments": ("GET", f"{ATLAS}/glossary/terms/{{key}}/assignedEntities"),
    "lineage": ("GET", f"{ATLAS}/lineage/{{key}}"),
    "relationship": ("GET", f"{ATLAS}/relationship/guid/{{key}}"),
}
type Capture = Callable[[str, str, object], None]


@dataclass(frozen=True)
class Collection:
    name: str | None
    parent_id: str | None


class ApiError(ExportError):
    def __init__(self, operation: str, reason: str, status: int | None = None):
        super().__init__(f"{operation}: {reason}")
        self.status = status


class BearerAuth(requests.auth.AuthBase):
    def __init__(self, token: str):
        self.token = token

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        request.headers["Authorization"] = f"Bearer {self.token}"
        return request


class Client:
    def __init__(self, settings: Settings, credential: TokenCredential, session: requests.Session):
        self.settings = settings
        self.credential = credential
        self.session = session
        self.next_request = 0.0
        self.capture: Capture | None = None

    def read(self, operation: str, *, key: str = "", capture_key: str = "", params: Json | None = None,
             payload: Json | None = None) -> object:
        if operation not in OPERATIONS:
            raise ExportError("unsupported operation")
        method, route = OPERATIONS[operation]
        if "{key}" in route:
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
                raise ExportError(f"{operation}: invalid resource ID")
            route = route.format(key=key)
        version = COLLECTIONS_API_VERSION if operation == "collections" else API_VERSION
        query = {**(params or {}), "api-version": version}
        for attempt in range(6):
            try:
                token = self.credential.get_token(self.settings.scope).token
            except (AzureError, ValueError):
                raise ApiError(operation, "token acquisition failed; verify tenant, credential, authority and scope") from None
            sleep(max(0.0, self.next_request - monotonic()))
            self.next_request = monotonic() + 1 / self.settings.requests_per_second
            retry_after = None
            try:
                response = self.session.request(
                    method, self.settings.endpoint + route, params=query, json=payload,
                    auth=BearerAuth(token), headers={"Accept": "application/json"},
                    allow_redirects=False, timeout=(10, 60),
                )
            except (requests.Timeout, requests.ConnectionError):
                failure = ApiError(operation, "connection or timeout; check the approved network and private DNS")
            except requests.RequestException:
                raise ApiError(operation, "request failed") from None
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        result = response.json()
                    except ValueError:
                        raise ApiError(operation, "response is not JSON", status) from None
                    if self.capture:
                        self.capture(operation, capture_key or key, result)
                    return result
                explanation = {
                    401: "authentication rejected: confirm the token audience and cloud",
                    403: "read refused: confirm the data-plane role and collection access",
                }.get(status, "request rejected")
                failure = ApiError(operation, f"HTTP {status}, {explanation}", status)
                if status not in {429, 500, 502, 503, 504}:
                    raise failure
                retry_after = response.headers.get("Retry-After")
            if attempt == 5:
                raise failure
            wait = retry_delay(retry_after, attempt)
            if wait > 120:
                raise ApiError(operation, "Retry-After exceeds 120 seconds; rerun during a quieter window", failure.status)
            sleep(wait)
        raise AssertionError("bounded retry loop exhausted")

    def collections(self) -> dict[str, Collection]:
        found: dict[str, Collection] = {}
        seen_tokens: set[str] = set()
        params: Json = {}
        while True:
            response = object_data(self.read("collections", params=params), "collections")
            page = records(response.get("value"), "collection list")
            for entry in page:
                key = collection_id(entry.get("name"), "collection name field")
                if key in found:
                    raise ExportError("collections: duplicate collection ID")
                name = entry.get("friendlyName")
                parent = entry.get("parentCollection")
                found[key] = Collection(
                    required_text(name, "collection display name") if name is not None else None,
                    collection_id(object_data(parent, "parent collection").get("referenceName"), "parent collection ID")
                    if parent is not None else None,
                )
            next_link = response.get("nextLink")
            if next_link is None or next_link == "":
                return found
            token = self.collection_page_token(required_text(next_link, "collections nextLink"))
            if not page or token in seen_tokens:
                raise ExportError("collections: pagination did not advance")
            seen_tokens.add(token)
            params = {"$skipToken": token}

    def collection_page_token(self, next_link: str) -> str:
        expected = self.settings.endpoint + COLLECTIONS_ROUTE
        try:
            link = urlsplit(urljoin(expected, next_link))
            query = parse_qs(link.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise ExportError("collections: invalid nextLink") from None
        if link._replace(query="").geturl() != expected:
            raise ExportError("collections: nextLink is not on the configured account collections URL")
        versions = query.pop("api-version", [COLLECTIONS_API_VERSION])
        tokens = query.pop("$skipToken", [])
        if query or versions != [COLLECTIONS_API_VERSION] or len(tokens) != 1:
            raise ExportError("collections: invalid nextLink pagination parameters")
        # Replay only the token on the fixed, allowlisted route.
        return required_text(tokens[0], "collections skip token")

    def search(self, collection: str, *, name: str | None = None, limit: int = PAGE_SIZE) -> Iterator[list[Json]]:
        filters: list[Json] = [{"collectionId": collection}]
        if name is not None:
            filters.append({"attributeName": "name", "operator": "eq", "attributeValue": name})
        payload: Json = {"limit": limit, "filter": filters[0] if name is None else {"and": filters}}
        seen_tokens: set[str] = set()
        size = 0
        while True:
            result = object_data(self.read("search", capture_key=collection, payload=payload), "search")
            page = records(result.get("value"), "search items")
            size += len(page)
            count = result.get("@search.count")
            # A result at the ceiling is indistinguishable from a truncated result.
            if size >= SEARCH_LIMIT or (type(count) is int and count >= SEARCH_LIMIT):
                raise ExportError("search reached the 100,000-result ceiling; no full export can be certified")
            yield page
            token = result.get("continuationToken")
            if token is None or token == "":
                return
            token = required_text(token, "search continuation token")
            if not page or token in seen_tokens:
                raise ExportError("search continuation did not advance")
            seen_tokens.add(token)
            payload = {**payload, "continuationToken": token}

    def offset_pages(self, operation: str, key: str = "", **extra: object) -> Iterator[Json]:
        seen_ids: set[str] = set()
        offset = 0
        while True:
            page = records(self.read(operation, key=key, params={"limit": PAGE_SIZE, "offset": offset, **extra}), operation)
            if not page:
                return
            for entry in page:
                guid = required_text(entry.get("guid"), f"{operation} item ID")
                if guid in seen_ids:
                    raise ExportError(f"{operation}: duplicate item or pagination did not advance")
                seen_ids.add(guid)
                yield entry
            offset += len(page)

    def entities(self, guids: list[str], purpose: str) -> object:
        return self.read(
            "entities", capture_key=purpose,
            params={"guid": guids, "minExtInfo": "false", "ignoreRelationships": "false"},
        )


def retry_delay(value: str | None, attempt: int) -> float:
    if value:
        if value.isascii() and value.isdigit():
            return float(value)
        try:
            deadline = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            pass
        else:
            if deadline.tzinfo is not None:
                return max(0.0, deadline.timestamp() - time())
    return 2.0 ** (attempt + 1)
