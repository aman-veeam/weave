"""Agent finish reports as Pydantic models: the typed form of the *_SCHEMA strings in agents.py.

The deep agent runtime (weave/graph/deep_agent.py) hands one of these to the model as its structured-output tool,
so a report that does not validate goes back to the model with the validation error instead of reaching the
change graph. Models stay lenient where the change graph already normalizes (schema.report, schema.plan): extra
keys are kept, list and text fields default to empty. The enums the change graph branches on (verdicts,
severities, task agents) are strict, because a misspelled verdict would silently change the routing.
"""
from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, create_model

# Repository-relative path. Deep Agents' file tools show paths as "/src/app.py"; the change graph compares report
# paths with git paths ("src/app.py"), so the leading "/" is dropped here.
RepoPath = Annotated[str, AfterValidator(lambda p: p.lstrip("/"))]


class Report(BaseModel):
    model_config = ConfigDict(extra="allow")


class _Item(BaseModel):
    model_config = ConfigDict(extra="allow")


# ---- development -----------------------------------------------------------------------------------------------

class FindingResponse(_Item):
    finding: str = Field(description="id of the review or security finding, e.g. F1 or S1")
    action: Literal["fixed", "disagree"]
    note: str = ""


class DevelopmentReport(Report):
    """Your Development handoff. Calling this ends your task."""
    summary: str
    requirements: dict[str, str] = Field(default_factory=dict, description='{"R1": "how it is addressed, file:line"}')
    decisions: list[str] = Field(default_factory=list)
    alternatives_rejected: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    known_gaps: list[str] = Field(default_factory=list)
    files: list[RepoPath] = Field(default_factory=list, description="files you changed")
    confidence: dict[str, float] = Field(default_factory=dict, description='{"R1": 0.0-1.0}')
    responses: list[FindingResponse] = Field(default_factory=list, description="one per finding you were given")


# ---- test --------------------------------------------------------------------------------------------------------

class TestCase(_Item):
    __test__ = False  # not a pytest class
    name: str
    file: RepoPath = ""
    requirement: str = Field(default="", description="requirement id, e.g. R1")
    criterion: str = ""


class TestReport(Report):
    """Your Test handoff. Calling this ends your task."""
    __test__ = False
    summary: str
    tests: list[TestCase] = Field(default_factory=list)
    expected_failures: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


# ---- review ------------------------------------------------------------------------------------------------------

class ReviewFinding(_Item):
    id: str = Field(description="F1, F2, ...")
    severity: Literal["blocker", "major", "minor", "nit"]
    file: RepoPath = ""
    line: int | None = None
    comment: str
    suggestion: str = ""


class ReviewReport(Report):
    """Your code review. Calling this ends your task. verdict is request_changes only with a blocker or major."""
    verdict: Literal["approve", "request_changes"]
    summary: str = ""
    findings: list[ReviewFinding]


# ---- validation --------------------------------------------------------------------------------------------------

class RequirementVerdict(_Item):
    id: str = Field(description="requirement id, e.g. R1")
    verdict: Literal["met", "partial", "not_met", "unverifiable"]
    evidence: list[str] = Field(default_factory=list, description="file:line, test names, test results")
    note: str = ""


class ValidationReport(Report):
    """Your requirements validation. Calling this ends your task."""
    summary: str = ""
    requirements: list[RequirementVerdict]
    scope_creep: list[str] = Field(default_factory=list)
    constraint_violations: list[str] = Field(default_factory=list)


# ---- security ----------------------------------------------------------------------------------------------------

class SecurityFinding(_Item):
    id: str = Field(description="S1, S2, ...")
    severity: Literal["critical", "high", "medium", "low"]
    cwe: str = ""
    file: RepoPath = ""
    line: int | None = None
    comment: str
    suggestion: str = ""


class SecurityReport(Report):
    """Your security audit. Calling this ends your task. verdict is block only with a critical or high finding."""
    verdict: Literal["pass", "block"]
    summary: str = ""
    findings: list[SecurityFinding]


# ---- plan --------------------------------------------------------------------------------------------------------

class PlanTask(_Item):
    id: str = Field(description="T1, T2, ...")
    agent: Literal["development", "test"]
    title: str
    requirements: list[str] = Field(default_factory=list)
    files: list[RepoPath] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)


class Contract(_Item):
    name: str
    signature: str
    semantics: str = ""


class PlanReport(Report):
    """Your plan: the task DAG and interface contracts. Calling this ends your task."""
    tasks: list[PlanTask]
    contracts: list[Contract] = Field(default_factory=list)
    design_notes: str = ""
    risks: list[str] = Field(default_factory=list)


@lru_cache(maxsize=64)
def generic(required: tuple[str, ...]) -> type[Report]:
    """A report model for a schema with no typed model: only the required keys are checked."""
    return create_model("FinishReport", __base__=Report, __doc__="Your final report. Calling this ends your task.",
                        **{k: (Any, ...) for k in required})


def dump(report: BaseModel | dict) -> dict:
    """The handoff record the change graph stores: plain JSON types, extra keys kept."""
    return report.model_dump(mode="json") if isinstance(report, BaseModel) else dict(report)
