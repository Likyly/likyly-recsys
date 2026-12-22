"""The OpenAPI document is a product surface (docs, SDK generation): check it says what the
backend actually does, in the new vocabulary."""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HTTP_METHODS = {"get", "put", "post", "delete", "patch"}


@pytest.fixture(scope="module")
def spec(http):
    return http.get("/openapi.json").json()


def operations(spec):
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method in HTTP_METHODS:
                yield path, method, operation


def test_committed_openapi_json_is_up_to_date(spec):
    committed = json.loads((ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
    assert committed == spec, "docs/openapi.json is stale - run scripts/export_openapi.py"


def test_the_existing_api_was_modified_not_paralleled(spec):
    assert not any(path.startswith("/v1") for path in spec["paths"])
    assert {"/getRec", "/getRec/popular/{count}", "/events/{event_type}", "/items", "/users"} <= spec["paths"].keys()
    # One server: the relative "/recsys-api" FastAPI adds from root_path made the docs offer two.
    assert [s["url"] for s in spec["servers"]] == ["https://api.likyly.com"]


def test_each_operation_says_which_key_it_takes(spec):
    """The docs' reader sees the key on the endpoint itself, not only in the introduction."""
    for path, method, operation in operations(spec):
        level = operation.get("x-required-key")
        first_line = (operation.get("description") or "").split("\n", 1)[0]
        if level == "secret":
            assert first_line.startswith("**Key:** your secret key"), f"{method} {path}"
        elif level == "public":
            assert first_line.startswith("**Key:** your public key"), f"{method} {path}"
        elif level and level.startswith("scope:"):
            assert f"`{level[6:]}` scope" in first_line, f"{method} {path}"
        elif operation.get("security") == [{"bearerAuth": []}]:
            assert first_line.startswith("**Auth:**"), f"{method} {path}"
    assert "account/keys" in spec["components"]["securitySchemes"]["APIKeyHeader"]["description"]


def test_sdk_examples_and_limits_are_in_the_docs(spec):
    by_id = {operation["operationId"]: operation for _, _, operation in operations(spec)}
    for operation_id in ("recommend", "recommendations_get", "items_upsert", "items_get", "events_track"):
        samples = by_id[operation_id]["x-codeSamples"]
        assert [s["label"] for s in samples] == ["Node.js SDK", "Python SDK", "PHP SDK"], operation_id
        assert all("LIKYLY_" in s["source"] for s in samples)
    assert "LIKYLY_PUBLIC_KEY" in by_id["recommend"]["x-codeSamples"][0]["source"]
    assert "LIKYLY_SECRET_KEY" in by_id["items_get"]["x-codeSamples"][0]["source"]
    description = spec["info"]["description"]
    for text in ("/placements/{slug}/recommend", "| all other paths | IP + key | 20 | 10 | 3,000 |", "| Products (all catalogs together) | 50 | 2,000 | 10,000 |", "https://www.likyly.com/account/keys"):
        assert text in description, text


def test_docs_page_configures_scalar(http):
    page = http.get("/docs").text
    assert "data-configuration=" in page and "persistAuth" in page and "shell/curl" in page
    assert "<script>" not in page  # the CSP allows no inline script


def test_every_operation_has_summary_description_tag_and_documented_errors(api, spec):
    for route in api.iter_api_routes(api.app.routes):
        if route.include_in_schema:
            assert route.summary, f"{route.methods} {route.path} has no explicit summary"
    for path, method, operation in operations(spec):
        where = f"{method.upper()} {path}"
        assert operation.get("summary"), where
        assert (operation.get("description") or "").strip(), where
        assert operation.get("tags"), where
        assert operation.get("responses"), where
        if operation.get("x-required-key") or operation.get("security"):
            assert "401" in operation["responses"], f"{where}: 401 not documented"
        required_key = operation.get("x-required-key")
        if required_key == "secret" or (required_key or "").startswith("scope:"):
            assert "403" in operation["responses"], f"{where}: 403 not documented"
        if operation.get("parameters") or operation.get("requestBody"):
            assert "422" in operation["responses"], f"{where}: 422 not documented"


def test_operation_ids_are_unique_and_meaningful(spec):
    ids = [operation["operationId"] for _, _, operation in operations(spec)]
    assert len(ids) == len(set(ids))
    assert {"recommendations_get", "items_upsert", "items_list", "items_get", "items_delete", "items_import",
            "users_upsert", "users_get", "users_list", "users_delete", "users_import",
            "events_track", "events_batch"} <= set(ids)
    assert not any(re.search(r"_(get|post|put|delete)$", i) and "_" in i and i.count("_") > 4 for i in ids)


def test_security_is_declared_for_every_protected_operation(spec):
    assert spec["components"]["securitySchemes"]["APIKeyHeader"]["name"] == "X-API-Key"
    assert spec["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"
    # The push ingress isn't authenticated with a tenant API key at all - it's a per-source
    # shared secret (X-Push-Secret), issued when a webhook/push data source is created. It
    # deliberately carries neither security scheme.
    # Same for the Shopify app's claim of a one-click connection: the app's own secret
    # (X-Likyly-App-Secret), before it has any key of the workspace.
    # And the performance report's PDF: a link signed for one workspace and window (see
    # performance_report.py), meant to be opened from a chat or an email, without a key.
    no_api_key = {"/data-sources/{data_source_id}/push", "/integrations/shopify/claim", "/analytics/report/pdf/{token}"}
    for path, method, operation in operations(spec):
        if path in ("/openapi.json", "/docs") or path in no_api_key:
            continue
        if path.startswith("/clients/me") or path.startswith("/admin"):
            assert operation["security"] == [{"bearerAuth": []}], f"{method} {path}"
        else:
            assert operation.get("security") == [{"APIKeyHeader": []}], f"{method} {path}"
            required_key = operation["x-required-key"]
            # "secret"/"public" - the original two-key model. "scope:<name>" - the secret key
            # or a developer key carrying that scope (see /data-sources*'s require_scope).
            # "any" - any of the three key kinds, no specific scope (see GET /data-sources/types).
            assert required_key in ("secret", "public", "any") or required_key.startswith("scope:"), f"{method} {path}: {required_key}"


def test_deprecations_are_declared(spec):
    deprecated = {(m.upper(), p) for p, m, o in operations(spec) if o.get("deprecated")}
    # the deprecated routes are gone, not just flagged
    assert not [p for p in spec["paths"] if p.startswith(("/products", "/usersPurchases", "/usersRatings", "/usersPageViews"))]
    assert not [p for p in spec["paths"] if p.startswith("/getRec/contentVec")]  # Pinecone routes removed (2026-12)
    assert deprecated == set()
    for path in ("/items", "/items/{item_id}", "/getRec", "/events/{event_type}", "/users/{user_id}"):
        for method, operation in spec["paths"][path].items():
            assert not operation.get("deprecated"), f"{method} {path}"


def test_work_id_only_survives_as_a_deprecated_field(spec):
    for name, schema in spec["components"]["schemas"].items():
        for prop_name, prop in schema.get("properties", {}).items():
            if prop_name in ("work_id", "shared_work_ids", "source_work_ids"):
                assert prop.get("deprecated") is True, f"{name}.{prop_name} must be marked deprecated"
    for _path, _method, operation in operations(spec):
        for parameter in operation.get("parameters", []):
            if parameter["name"] == "viewed_work_ids":
                assert parameter.get("deprecated") is True
    # the canonical fields exist on every public schema that used to say work_id
    for name in ("RecommendedProduct",):
        assert "item_id" in spec["components"]["schemas"][name]["properties"]


def test_ids_are_strings_on_output_and_string_or_integer_on_input(spec):
    schemas = spec["components"]["schemas"]
    for name in ("Item", "RecommendedItem", "RecommendedProduct"):
        assert schemas[name]["properties"]["item_id"]["type"] == "string", name
    assert schemas["User"]["properties"]["user_id"]["type"] == "string"
    event = schemas["Event"]["properties"]
    for field in ("item_id", "user_id"):
        any_of = [option for option in event[field]["anyOf"] if option.get("type") != "null"]
        # [string-or-integer union, ...] flattened by the nullable wrapper
        assert any(o.get("type") == "string" for o in json.loads(json.dumps(any_of)) + [a for o in any_of for a in o.get("anyOf", [])]), field
        assert any(o.get("type") == "integer" and o.get("deprecated") for o in [a for o in any_of for a in o.get("anyOf", [])] + any_of), field


def test_public_json_is_snake_case(spec):
    for name, schema in spec["components"]["schemas"].items():
        for prop_name in schema.get("properties", {}):
            assert re.fullmatch(r"[a-z][a-z0-9_]*", prop_name), f"{name}.{prop_name}"
    header_names = {"X-API-Key", "X-Push-Secret", "X-Workspace-Id", "X-Likyly-App-Secret"}
    for path, _method, operation in operations(spec):
        for parameter in operation.get("parameters", []):
            assert re.fullmatch(r"[a-z][a-z0-9_]*", parameter["name"]) or parameter["name"] in header_names, f"{path}: {parameter['name']}"


def test_request_and_response_schemas_carry_examples(spec):
    schemas = spec["components"]["schemas"]
    for name in ("Event", "EventBatch", "ItemImportRequest", "UserImportRequest", "RecommendationRequest",
                 "RecommendationResponse", "Item", "User", "EventResult", "EventBatchResult", "BatchResult"):
        assert schemas[name].get("examples"), f"{name} has no example"
    event_example = schemas["Event"]["examples"][0]
    assert {"user_id", "session_id", "item_id", "recommendation_id", "placement", "quantity", "occurred_at", "properties"} <= event_example.keys()
    assert "work_id" not in json.dumps([schemas[n]["examples"] for n in ("Event", "RecommendationRequest", "RecommendationResponse")])


def test_placement_is_a_free_string_never_an_enum_or_a_resource(spec):
    # Historically true without exception (no /placements* resource existed). Deliberately no
    # longer absolute: /placements* IS now a resource (Placement - the recommended
    # orchestration abstraction, see docs/placements.md), and /clients/me/placements* is that
    # same resource's read-only dashboard mirror (Supabase-session-gated, see
    # list_my_placements/get_my_placement_health) - not a new "placement" attribution field.
    # The *attribution* field this test actually guards (Event/RecommendationRequest/
    # RecommendationResponse's free-string `placement`, and the query param of the same name
    # on the legacy strategy-specific endpoints) is untouched and still never an enum, which
    # is what the rest of this test checks below.
    # /analytics/placements is a read-only report grouped by that same attribution field (no
    # new placement resource, no enum) - exempt for the same reason.
    exempt_prefixes = ("/placements", "/clients/me/placements", "/analytics/placements")
    assert not any("placement" in path.lower() for path in spec["paths"] if not path.startswith(exempt_prefixes))
    for name in ("Event", "RecommendationRequest", "RecommendationResponse"):
        placement = spec["components"]["schemas"][name]["properties"]["placement"]
        assert "enum" not in json.dumps(placement)
    shapes = {json.dumps(p.get("schema", {}).get("anyOf", p.get("schema"))) for _, _, o in operations(spec) for p in o.get("parameters", []) if p["name"] == "placement"}
    assert shapes and "enum" not in "".join(shapes)


def test_placement_is_accepted_by_every_recommendation_entry_point(spec):
    assert "placement" in spec["components"]["schemas"]["RecommendationRequest"]["properties"]
    for path in spec["paths"]:
        if path.startswith("/getRec/"):
            names = {p["name"] for p in spec["paths"][path]["get"]["parameters"]}
            assert {"placement", "session_id", "response_format"} <= names, path


def test_the_generic_event_route_remains_and_batch_is_documented(spec):
    assert "post" in spec["paths"]["/events/{event_type}"] and "post" in spec["paths"]["/events/batch"]
    assert not [p for p in spec["paths"] if p.startswith("/events/") and p not in ("/events/purchase", "/events/view", "/events/batch", "/events/identify", "/events/{event_type}")]


def test_docs_page_and_schema_endpoints_are_served(http):
    assert http.get("/docs").status_code == 200
    assert http.get("/openapi.json").status_code == 200


def test_every_answer_has_the_closed_security_headers(http):
    for path in ("/", "/openapi.json", "/pixel/shopify.js", "/no-such-route"):
        response = http.get(path)
        assert response.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'", path
        assert response.headers["x-content-type-options"] == "nosniff", path
        assert response.headers["x-frame-options"] == "DENY", path
        assert response.headers["referrer-policy"] == "no-referrer", path
        assert "max-age=" in response.headers["strict-transport-security"], path
    # The shops' pages load the pixel from their own origin: no Cross-Origin-Resource-Policy.
    assert "cross-origin-resource-policy" not in http.get("/pixel/shopify.js").headers


def test_docs_page_has_its_own_policy_and_a_pinned_scalar(http):
    response = http.get("/docs")
    csp = response.headers["content-security-policy"]
    assert "script-src https://cdn.jsdelivr.net/npm/@scalar/api-reference@" in csp and "frame-ancestors 'none'" in csp
    assert "connect-src 'self'" in csp and "scalar.com" not in csp
    assert 'integrity="sha384-' in response.text and "@scalar/api-reference@" in response.text
    # The script's version in the page is the one the policy allows.
    version = response.text.split("@scalar/api-reference@")[1].split("/")[0]
    assert f"@scalar/api-reference@{version}/" in csp
    assert response.headers["x-content-type-options"] == "nosniff"
