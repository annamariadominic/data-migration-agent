"""What a benchmark run needs besides the labels: executable chains, quality rules, and the
per-source adjustments (ADR-0021).

Reference mappings name coarse transform classes; a run needs operator chains with arguments.
`BenchmarkPrerequisites` holds, per reference mapping id, the chain that carries out the
approved transform policy; the quality rules that fault expectations depend on (a fault such as
a null key is caught only by a declared rule); and named profiles, one per benchmark source,
that replace chains or mark mappings unsupported where that source differs from the one the
labels were written for (a number held as a string, an attribute the source never has).

`executable_spec` turns the suite and one profile into a `MigrationSpec` that readiness and
code generation can take; `prerequisite_findings` checks the prerequisites against the suite.
This is the run's input, not its scoring.
"""

from __future__ import annotations

from typing import Literal

import yaml

from dma.evaluation.reference import ReferenceSuite, class_matches
from dma.spec.base import StrictModel
from dma.spec.models import Mapping, MigrationSpec, QualityRule, Review, Source
from dma.spec.names import Name
from dma.spec.operators import OperatorCall

_OUTCOME_SEVERITY = {"quarantined": "quarantine", "table_failed": "fail", "warned": "warn"}


class BenchmarkProfile(StrictModel):
    description: str = ""
    chains: dict[str, tuple[OperatorCall, ...]] = {}
    """Reference mapping id -> the chain used on this source instead of the reference chain."""
    unsupported: dict[str, str] = {}
    """Reference mapping id -> why this source cannot fill it (its column stays null)."""


class BenchmarkPrerequisites(StrictModel):
    version: Literal[1] = 1
    chains: dict[str, tuple[OperatorCall, ...]]
    """Reference mapping id -> the chain that carries out its label; empty is identity."""
    rules: tuple[QualityRule, ...] = ()
    """The quality rules the fault expectations need."""
    profiles: dict[Name, BenchmarkProfile]


def load_prerequisites(text: str) -> BenchmarkPrerequisites:
    return BenchmarkPrerequisites.model_validate(yaml.safe_load(text))


def prerequisite_findings(suite: ReferenceSuite, pre: BenchmarkPrerequisites) -> list[str]:
    """Every way the prerequisites disagree with the suite: a labelled mapping without a chain,
    a chain whose operators do not fit the label's transform class (a profile's chain may fit an
    alternative instead), an unknown mapping id, a rule on an unknown column, or a fault whose
    expected rule and outcome no declared rule provides."""
    out: list[str] = []
    labels = {m.id: m for m in suite.mappings.mappings}
    for mid in sorted(set(pre.chains) - set(labels)):
        out.append(f"chain for unknown reference mapping {mid}")
    for m in suite.mappings.mappings:
        if m.no_match:
            if m.id in pre.chains:
                out.append(f"{m.id} is no_match, so it takes no chain")
            continue
        if m.id not in pre.chains:
            out.append(f"{m.id}: no chain")
        elif not class_matches(m.transform_class, _ops(pre.chains[m.id])):
            out.append(f"{m.id}: chain {_ops(pre.chains[m.id])} does not fit {m.transform_class}")
    for name, profile in sorted(pre.profiles.items()):
        for mid, chain in sorted(profile.chains.items()):
            label = labels.get(mid)
            if label is None:
                out.append(f"profile {name}: chain for unknown reference mapping {mid}")
                continue
            classes = [label.transform_class, *(a.transform_class for a in label.alternatives)]
            if not any(class_matches(c, _ops(chain)) for c in classes):
                out.append(f"profile {name}: {mid} chain fits neither its label nor an alternative")
        for mid in sorted(set(profile.unsupported) - set(labels)):
            out.append(f"profile {name}: unknown reference mapping {mid}")
        for mid in sorted(set(profile.chains) & set(profile.unsupported)):
            out.append(f"profile {name}: {mid} is both replaced and unsupported")
    columns = suite.design.columns()
    out += [
        f"rule {r.rule_id}: {r.target} is not a column"
        for r in pre.rules
        if r.target not in columns
    ]
    for f in suite.faults.faults:
        severity = _OUTCOME_SEVERITY.get(f.expected_outcome)
        if f.expected_rule in ("parse", "dedup") or severity is None:
            continue
        if not any(
            r.kind == f.expected_rule and r.target == f.target and r.severity == severity
            for r in pre.rules
        ):
            out.append(f"{f.id}: no {f.expected_rule} rule on {f.target} with severity {severity}")
    return out


def executable_spec(
    suite: ReferenceSuite, pre: BenchmarkPrerequisites, profile: str, *, source: Source
) -> MigrationSpec:
    """The reference design with every labelled mapping as an executable mapping, adjusted for
    `profile`, plus the declared rules: what a fixed-target benchmark run executes."""
    adjust = pre.profiles[profile]
    design_version = suite.design.design.design_version
    mappings = []
    for m in suite.mappings.mappings:
        if m.no_match:
            continue
        common = {
            "mapping_id": "m-" + m.id.removeprefix("rm-"),
            "target": m.target,
            "design_version": design_version,
            "source_paths": m.source_paths,
            "rationale": m.note or None,
            "review": Review(status="approved", reviewer="reference"),
        }
        if m.id in adjust.unsupported:
            mappings.append(Mapping(**common, unsupported=adjust.unsupported[m.id]))
        else:
            chain = adjust.chains.get(m.id, pre.chains[m.id])
            mappings.append(Mapping(**common, transform=chain))
    return MigrationSpec(
        spec_version=1,
        status="approved",
        origin="reference",
        source=source,
        design=suite.design.design,
        mappings=tuple(mappings),
        rules=pre.rules,
    )


def _ops(chain: tuple[OperatorCall, ...]) -> list[str]:
    return [call.op for call in chain]
