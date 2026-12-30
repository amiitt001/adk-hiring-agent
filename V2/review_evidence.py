"""Validate model references against the approved, job-specific evidence anchors."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

Label = Literal["implemented", "mentioned", "unknown"]
PositiveLabel = Literal["implemented", "mentioned"]
SCORING_VERSION = "anchored-lines-2"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Criterion(StrictModel):
    criterion_id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    description: str = Field(min_length=1)
    max_points: float = Field(gt=0)
    points: dict[PositiveLabel, float]
    # Full-line examples approved by a human. Novel phrasing goes to review.
    anchors: dict[PositiveLabel, list[str]]

    @model_validator(mode="after")
    def check_points(self):
        if any(not 0 <= p <= self.max_points for p in self.points.values()):
            raise ValueError("points outside approved range")
        return self


class Rubric(RootModel[list[Criterion]]):
    @model_validator(mode="after")
    def unique_criteria(self):
        if not self.root or len({c.criterion_id for c in self.root}) != len(self.root):
            raise ValueError("expected distinct criteria")
        return self


class Evidence(StrictModel):
    criterion_id: str
    lines: list[str]
    evidence: Label


class Extraction(RootModel[list[Evidence]]):
    def resolve(self, rubric, document):
        by_id = {row.criterion_id: row for row in self.root}
        if len(by_id) != len(self.root) or set(by_id) != {c.criterion_id for c in rubric.root}:
            raise ValueError("missing, duplicate or unexpected criteria")
        for row in self.root:
            if (len(set(row.lines)) != len(row.lines) or
                    not set(row.lines) <= document.lines.keys() or
                    (row.evidence == "unknown") != (not row.lines)):
                raise ValueError("invalid evidence references")
        return by_id


# Context around an otherwise positive anchor can reverse attribution or
# polarity. Conservative false positives are left for the human reviewer.
QUALIFIER = re.compile(r"\b(no|not|never|without|didn.t|planned|hypothetical|"
                       r"aspirational|team.only|denied|example|requirements?)\b", re.I)


def normalized(text):
    return " ".join(text.casefold().split())


def assess(raw, rubric, document):
    rows = Extraction.model_validate_json(raw).resolve(rubric, document)
    earned = assessed = missing = unsupported = 0
    details = []
    document_claims = {normalized(line) for line in document.lines.values()}
    for c in rubric.root:
        row = rows[c.criterion_id]
        anchors = {normalized(s) for s in c.anchors.get(row.evidence, [])}
        points = c.points.get(row.evidence)
        supported = bool(row.lines)
        for ref in row.lines:
            page, number = ref.split("-l")
            context = " ".join(document.lines.get(f"{page}-l{i}", "")
                               for i in range(int(number) - 1, int(number) + 2))
            if normalized(document.lines[ref]) not in anchors or QUALIFIER.search(context):
                supported = False
        if row.evidence == "unknown":
            status = "unscored (no cited evidence)"
            if any(normalized(a) in document_claims for examples in c.anchors.values() for a in examples):
                status = "unscored (possible overlooked evidence requires human review)"
            missing += 1
        elif not supported:
            status = "unscored (human review of evidence required)"
            unsupported += 1
        elif points is None:
            status = "unscored (no approved points rule)"
        else:
            status = f"{points:g}/{c.max_points:g} ({row.evidence})"
            earned += points
            assessed += c.max_points
        details.append(f"{c.description} — {status}")
        for ref in row.lines:
            excerpt = document.lines[ref]
            ticks = max((len(run) for run in re.findall(r"`+", excerpt)), default=0) + 1
            fence = "`" * ticks
            details.append(f"  [{ref}] {fence} {excerpt} {fence}")
    total = sum(c.max_points for c in rubric.root)
    report = [f"{earned:g}/{assessed:g} assessed, {100 * assessed / total:g}% coverage", *details]
    if document.ocr_pages:
        report.append(f"Verify the extracted text against the original scan ({document.ocr_pages} OCR pages).")
    if document.github:
        report.append("Optional GitHub links supplied in the résumé: " +
                      ", ".join(f"https://github.com/{name}" for name in document.github))
    report.append("A human reviewer must verify these résumé claims and make any employment decision.")
    return "\n".join(report), missing, unsupported
