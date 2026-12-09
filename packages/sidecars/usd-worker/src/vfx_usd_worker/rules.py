"""The rules ``scene.validate`` knows for a stage (section 6.9, ADR-030).

Three rules, each with its own ground, so a problem is reported once however many are asked:

* ``composition_arcs``: a reference, payload or sublayer that cannot be loaded (``BROKEN_ARC``),
  as USD reports its composition errors.
* ``asset_paths``: an asset-valued attribute whose file does not resolve
  (``UNRESOLVED_ASSET_PATH``).
* ``compliance``: every other validator of USD's validation framework (``pxr.UsdValidation``):
  stage metadata, schema and encapsulation rules, and so on (``COMPLIANCE_FAILED``).

``pxr.UsdValidation`` is what OpenUSD has in place of ``UsdUtils.ComplianceChecker``, which the
``usd-core`` this worker is pinned to no longer ships.

A validator's warning is reported beside the errors but does not fail the call by itself.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import cache
from typing import Any

from pxr import Sdf, Usd, UsdShade, UsdValidation
from vfx_contracts.rpc_protocol import ValidationIssue

__all__ = ["RULES", "check"]

RULES = ("compliance", "asset_paths", "composition_arcs")

_COMPOSITION = "usdValidation:CompositionErrorTest"
# What does not load or resolve is the ground of the other two rules.
_NOT_COMPLIANCE = frozenset({_COMPOSITION, "usdUtilsValidators:MissingReferenceValidator"})

_SEVERITY = {
    UsdValidation.ValidationErrorType.Error: "error",
    UsdValidation.ValidationErrorType.Warn: "warning",
}


@cache
def _validators() -> tuple[Any, ...]:
    """Every validator the installed USD has. Loading them loads their plugins: once."""
    return tuple(UsdValidation.ValidationRegistry().GetOrLoadAllValidators())


def _name(validator: Any) -> str:
    return str(validator.GetMetadata().name)


def _target(error: Any) -> str:
    """Where a validator's error points: a prim, a property, or a layer."""
    for site in error.GetSites():
        if site.IsProperty():
            return str(site.GetProperty().GetPath())
        if site.IsPrim():
            return str(site.GetPrim().GetPath())
        layer = site.GetLayer()
        if layer:
            return layer.identifier
    return "/"


def _run(stage: Usd.Stage, validators: Iterable[Any], rule: str, code: str) -> list[ValidationIssue]:
    issues = []
    for error in UsdValidation.ValidationContext(list(validators)).Validate(stage):
        severity = _SEVERITY.get(error.GetType())
        if severity is None:  # information, or no error at all
            continue
        issues.append(
            ValidationIssue(
                rule=rule,
                severity=severity,
                target=_target(error),
                code=code,
                detail=f"{error.GetName()}: {error.GetMessage()}",
            )
        )
    return issues


def _composition_arcs(stage: Usd.Stage) -> list[ValidationIssue]:
    validators = [each for each in _validators() if _name(each) == _COMPOSITION]
    return _run(stage, validators, "composition_arcs", "BROKEN_ARC")


def _compliance(stage: Usd.Stage) -> list[ValidationIssue]:
    validators = [each for each in _validators() if _name(each) not in _NOT_COMPLIANCE]
    return _run(stage, validators, "compliance", "COMPLIANCE_FAILED")


def _unresolved(attribute: Usd.Attribute) -> list[str]:
    """The asset paths an attribute holds that name no file: its value, or when it is
    animated every sample's."""
    values = [attribute.Get(time) for time in attribute.GetTimeSamples()] or [attribute.Get()]
    assets = []
    for value in values:
        if value is not None:
            assets += list(value) if attribute.GetTypeName().isArray else [value]
    missing: list[str] = []
    for asset in assets:
        if not asset.path or asset.path in missing:
            continue
        if UsdShade.UdimUtils.IsUdimIdentifier(asset.path):
            # One file per tile: resolved when any tile is there.
            stack = attribute.GetPropertyStack(Usd.TimeCode.Default())
            layer = stack[0].layer if stack else None
            resolved = UsdShade.UdimUtils.ResolveUdimPath(asset.path, layer)
        else:
            resolved = asset.resolvedPath
        if not resolved:
            missing.append(asset.path)
    return missing


def _asset_paths(stage: Usd.Stage) -> list[ValidationIssue]:
    issues = []
    seen: set[tuple[str, Sdf.Path]] = set()
    # Instance proxies too: an instanced asset's textures are checked where the stage shows
    # them. A thousand instances share one authored path, which is one problem: it is reported
    # at the first of them.
    for prim in stage.Traverse(Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)):
        for attribute in prim.GetAuthoredAttributes():
            if attribute.GetTypeName().scalarType != Sdf.ValueTypeNames.Asset:
                continue
            if prim.IsInstanceProxy():
                stack = attribute.GetPropertyStack(Usd.TimeCode.Default())
                authored = (stack[0].layer.identifier, stack[0].path) if stack else None
                if authored in seen:
                    continue
                if authored is not None:
                    seen.add(authored)
            for path in _unresolved(attribute):
                issues.append(
                    ValidationIssue(
                        rule="asset_paths",
                        severity="error",
                        target=str(attribute.GetPath()),
                        code="UNRESOLVED_ASSET_PATH",
                        detail=f"the asset path {path} does not resolve to a file",
                    )
                )
    return issues


_CHECKS = {
    "compliance": _compliance,
    "asset_paths": _asset_paths,
    "composition_arcs": _composition_arcs,
}


def check(stage: Usd.Stage, rules: Iterable[str]) -> list[ValidationIssue]:
    """The issues of ``rules`` (each one of :data:`RULES`) on ``stage``: errors first, then in
    the order the rules were asked, each rule's by target."""
    issues: list[ValidationIssue] = []
    for rule in dict.fromkeys(rules):
        issues += sorted(_CHECKS[rule](stage), key=lambda issue: (issue.target, issue.detail))
    # A stable sort: the errors first, the order above kept among them and among the warnings.
    return sorted(issues, key=lambda issue: issue.severity != "error")
