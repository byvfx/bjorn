"""Acceptance criterion 1 (Python half): every shared fixture gets the same verdict from the
JSON Schema (jsonschema) and from the pydantic model, and that verdict is the one its folder
states. schema_parity.test.ts holds zod and ajv to the same files."""

from __future__ import annotations

from typing import get_args

import pytest
import vfx_contracts
from conftest import Fixture, load_fixtures
from vfx_contracts import MODEL_REGISTRY, SCHEMA_FILES, definition_names, load_schema
from vfx_contracts.audit_entry import AuditKind
from vfx_contracts.event_envelope import APPROVAL_TOPICS, Governance, effective_routing_policy
from vfx_contracts.rpc_protocol import PARAMS_MODELS, REQUEST_METHODS, RESULT_MODELS, ErrorCode

FIXTURES = load_fixtures()


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f"{f.kind}/{f.name}")
def test_fixture_verdict(fixture: Fixture) -> None:
    expected = fixture.kind == "valid"
    verdicts = {
        "schema": vfx_contracts.validate_with_schema(
            fixture.schema, fixture.definition, fixture.data
        ),
        "model": vfx_contracts.validate_with_model(
            fixture.schema, fixture.definition, fixture.data
        ),
    }
    assert verdicts == {"schema": expected, "model": expected}, fixture.why


def test_there_are_fixtures_of_both_kinds_for_each_schema_file() -> None:
    for file in SCHEMA_FILES:
        for kind in ("valid", "invalid"):
            assert any(f.schema == file and f.kind == kind for f in FIXTURES), (file, kind)


@pytest.mark.parametrize("file", SCHEMA_FILES)
def test_one_model_per_definition_under_the_same_name(file: str) -> None:
    assert sorted(MODEL_REGISTRY[file]) == sorted(definition_names(file))


def test_a_definition_in_several_schema_files_is_the_same_in_each() -> None:
    """Descriptions aside."""
    seen: dict[str, tuple[str, dict[str, object]]] = {}
    for file in SCHEMA_FILES:
        for name, definition in load_schema(file)["$defs"].items():
            body = {key: value for key, value in definition.items() if key != "description"}
            if name in seen:
                assert body == seen[name][1], (name, file, seen[name][0])
            else:
                seen[name] = (file, body)
    assert "Timestamp" in seen


def test_all_eight_audit_kinds_have_a_valid_fixture() -> None:
    kinds = {f.data["kind"] for f in FIXTURES if f.kind == "valid" and f.definition == "AuditEntry"}
    assert kinds == set(get_args(AuditKind))


def test_error_code_enum_is_the_schema_list_name_for_name() -> None:
    listed = load_schema("rpc_protocol.v1.json")["$defs"]["ErrorCode"]["oneOf"]
    assert {entry["title"]: entry["const"] for entry in listed} == {
        code.name: code.value for code in ErrorCode
    }
    assert {code.value for code in ErrorCode} >= set(range(-32008, -32000))


def test_request_methods_are_the_schema_list() -> None:
    defs = load_schema("rpc_protocol.v1.json")["$defs"]
    methods = [
        defs[entry["$ref"].rsplit("/", 1)[1]]["properties"]["method"]["const"]
        for entry in defs["JsonRpcRequest"]["oneOf"]
    ]
    assert tuple(methods) == REQUEST_METHODS
    assert set(PARAMS_MODELS) == set(RESULT_MODELS) == set(REQUEST_METHODS)


def test_approval_topics_are_the_schema_list() -> None:
    conditions = load_schema("event_envelope.v1.json")["$defs"]["EventEnvelope"]["allOf"]
    assert list(APPROVAL_TOPICS) in [
        condition["if"]["properties"].get("topic", {}).get("enum") for condition in conditions
    ]


def _governance(policy: str, flags: list[str]) -> Governance:
    return Governance(
        initiator="schedule:test",
        auth_scope=[],
        requires_approval=False,
        routing_policy=policy,
        content_flags=flags,
    )


def test_any_content_flag_forces_local_only() -> None:
    """Guardrail 5 (ADR-017)."""
    assert effective_routing_policy(_governance("allow_cloud_escalation", ["gore"])) == "local_only"


def test_without_flags_the_stated_policy_stands() -> None:
    assert (
        effective_routing_policy(_governance("allow_cloud_escalation", []))
        == "allow_cloud_escalation"
    )
    assert effective_routing_policy(_governance("local_only", [])) == "local_only"


def test_to_wire_round_trips_and_leaves_absent_fields_out() -> None:
    """What a model sends is what it accepts: aliases applied, optional fields left out, and
    the fields that are null on the wire kept."""
    for fixture in FIXTURES:
        if fixture.kind != "valid" or not isinstance(fixture.data, dict):
            continue
        adapter = vfx_contracts.model_adapter(fixture.schema, fixture.definition)
        parsed = adapter.validate_python(fixture.data, strict=True)
        assert adapter.dump_python(parsed, mode="json", by_alias=True) == fixture.data, fixture.name
