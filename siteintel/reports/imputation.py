"""Conservative weather-field estimates from prior reviewed project reports."""

from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from statistics import mean

from siteintel.extensions import db
from siteintel.ml.document_predictions import (
    FIELDS,
    _NUMBER,
    _feature,
    _label_parts,
    _parse_value,
)
from siteintel.ml.predictors import PredictionInputError
from siteintel.projects.models import Document
from siteintel.reports.models import ReportReview


_WEATHER_FIELDS = ("avg_temp_c", "Weather_Risk")


def _observed_features(observed_fields: Iterable[dict]) -> set[str]:
    if isinstance(observed_fields, Mapping):
        observed_fields = (observed_fields,)

    present = set()
    for fields in observed_fields:
        if not isinstance(fields, Mapping):
            continue
        present.update(
            feature
            for label in fields
            if isinstance(label, str)
            and (feature := _feature(label)) in _WEATHER_FIELDS
        )
    return present


def _reviewed_value(fields: Mapping, feature: str):
    matches = [
        (label, value)
        for label, value in fields.items()
        if isinstance(label, str) and _feature(label) == feature
    ]
    if len(matches) != 1:
        return None

    label, value = matches[0]
    if feature == "avg_temp_c":
        if not isinstance(value, str):
            return None
        match = _NUMBER.fullmatch(value.strip())
        if not match:
            return None
        label_unit = _label_parts(label)[1].casefold().replace(" ", "")
        value_unit = match.group(2).casefold().replace(" ", "")
        if not label_unit and not value_unit and label.strip().casefold() != "avg_temp_c":
            return None
        if label_unit and value_unit and label_unit != value_unit:
            try:
                _parse_value(feature, f"0 {label_unit}", ocr=True)
                _parse_value(feature, f"0 {value_unit}", ocr=True)
            except PredictionInputError:
                return None
        if label_unit and not value_unit:
            value = f"{value.strip()} {_label_parts(label)[1]}"
        try:
            return _parse_value(feature, value, ocr=True)
        except PredictionInputError:
            return None

    try:
        return _parse_value(feature, value, ocr=True)
    except PredictionInputError:
        return None


def _prior_reviews(project_id: int, reporting_date: date):
    rows = db.session.execute(
        db.select(ReportReview, Document)
        .join(Document, ReportReview.document_id == Document.id)
        .where(
            Document.project_id == project_id,
            Document.reporting_date.is_not(None),
            Document.reporting_date < reporting_date,
            Document.reports_only(),
        )
        .order_by(
            Document.reporting_date,
            Document.id,
            ReportReview.id.desc(),
        )
    )
    seen_documents = set()
    for review, document in rows:
        if document.id in seen_documents:
            continue
        seen_documents.add(document.id)
        if isinstance(review.fields, Mapping):
            yield review, review.fields


def estimate_weather(
    project_id: int,
    reporting_date: date,
    observed_fields: Iterable[dict],
) -> list[dict]:
    """Estimate only missing average temperature and weather risk.

    A source is the latest human review for a distinct, earlier report document
    in the same project. Invalid and ambiguous historical values are ignored.
    """
    if (
        not isinstance(reporting_date, date)
        or isinstance(reporting_date, datetime)
        or isinstance(project_id, bool)
        or not isinstance(project_id, int)
    ):
        return []

    observed = _observed_features(observed_fields)
    needed = set(_WEATHER_FIELDS) - observed
    if not needed:
        return []

    values = {feature: [] for feature in needed}
    for review, fields in _prior_reviews(project_id, reporting_date):
        for feature in needed:
            value = _reviewed_value(fields, feature)
            if value is not None:
                values[feature].append((review.id, value))

    estimates = []
    for feature in _WEATHER_FIELDS:
        if feature not in needed or len(values[feature]) < 3:
            continue
        sources = values[feature]
        if feature == "avg_temp_c":
            estimate = mean(value for _, value in sources)
            label, units, method = "Average temperature (°C)", "°C", "mean"
        else:
            counts = Counter(value for _, value in sources)
            options = FIELDS[feature][3]
            estimate = min(
                (value for value, count in counts.items() if count == max(counts.values())),
                key=options.index,
            )
            label, method = FIELDS[feature][0], "mode"

        result = {
            "label": label,
            "original_value": None,
            "value": estimate,
            "method": method,
            "source_review_ids": [review_id for review_id, _ in sources],
            "is_imputed": True,
        }
        if feature == "avg_temp_c":
            result["units"] = units
        estimates.append(result)
    return estimates
