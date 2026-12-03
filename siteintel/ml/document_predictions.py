import hashlib
import json
import logging
import math
import re
from datetime import datetime, timedelta
from numbers import Real

from flask import current_app

from siteintel.extensions import db
from siteintel.ml.model_registry import MODEL_SPECS, ModelArtifactError
from siteintel.ml.models import DocumentPrediction, PredictionHead
from siteintel.ml.predictors import (
    PredictionInputError,
    predict_cement_demand,
    predict_concrete_strength,
    predict_delay_risk,
)
from siteintel.reports.models import DailyConstructionReport

logger = logging.getLogger(__name__)

MODELS = {
    "cement_demand": ("Cement demand", "tonnes", predict_cement_demand),
    "concrete_strength": ("Concrete strength", "MPa", predict_concrete_strength),
    "delay_risk": ("Construction delay risk", None, predict_delay_risk),
}

# Units and examples follow the existing prediction forms. Concrete feature
# names alone do not identify their units, so OCR values must include units.
FIELDS = {
    "planned_pour_tonnes": ("Planned pour", "tonnes", "40", None),
    "site_rolling_mean_30": ("30-day site demand average", "tonnes", "35", None),
    "rain_mm": ("Rainfall", "mm", "12", None),
    "avg_temp_c": ("Average temperature", "°C", "27", None),
    "cement": ("Cement", "kg/m³", "350", None),
    "slag": ("Slag", "kg/m³", "0", None),
    "water": ("Water", "kg/m³", "180", None),
    "age": ("Concrete age", "days", "28", None),
    "Material_Availability": ("Material availability", None, "Medium", ("Low", "Medium", "High")),
    "Equipment_Availability": ("Equipment availability", None, "High", ("Low", "Medium", "High")),
    "Weather_Risk": ("Weather risk", None, "Medium", ("Low", "Medium", "High")),
    "Supplier_Delay": ("Supplier delay", None, "Yes", ("No", "Yes")),
}
UNITS = {
    "planned_pour_tonnes": {"tonne", "tonnes", "t"},
    "site_rolling_mean_30": {"tonne", "tonnes", "t"},
    "rain_mm": {"mm"},
    "avg_temp_c": {"c", "°c"},
    "cement": {"kg/m3", "kg/m³", "kg/m^3"},
    "slag": {"kg/m3", "kg/m³", "kg/m^3"},
    "water": {"kg/m3", "kg/m³", "kg/m^3"},
    "age": {"day", "days"},
}
_NUMBER = re.compile(r"^([+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(.*?)$")
ALIASES = {
    "planned_pour_tonnes": ("planned pour", "planned pour tonnes", "planned pour volume", "planned pour quantity", "planned concrete pour", "planned concrete pour quantity", "scheduled concrete pour"),
    "site_rolling_mean_30": ("30 day site demand average", "30 day site demand mean", "30 day rolling average", "30 day site rolling mean", "30 day average site demand", "30 day average demand", "30 day demand average", "30 day average cement consumption"),
    "rain_mm": ("rain", "rainfall", "precipitation", "forecast rainfall", "expected rainfall", "daily rainfall"),
    "avg_temp_c": ("average temperature", "avg temperature", "mean temperature", "average temp", "avg temp", "mean temp", "daily average temperature"),
    "cement": ("cement", "cement content"),
    "slag": ("slag", "slag content", "blast furnace slag", "ggbs"),
    "water": ("water", "water content"),
    "age": ("age", "concrete age", "curing age", "test age", "age of concrete"),
    "Material_Availability": ("material availability",),
    "Equipment_Availability": ("equipment availability",),
    "Weather_Risk": ("weather risk",),
    "Supplier_Delay": ("supplier delay",),
}


def _label_key(label):
    return re.sub(r"[\s_.-]+", "", label).casefold()


def _label_parts(label):
    match = re.fullmatch(r"\s*(.*?)\s*\(([^()]*)\)\s*", label)
    return (match.group(1), match.group(2)) if match else (label, "")


def _feature(label):
    name, _ = _label_parts(label)
    key = _label_key(name)
    for feature, aliases in ALIASES.items():
        if key in {_label_key(feature), *(_label_key(alias) for alias in aliases)}:
            return feature
    return None


def _parse_value(feature, value, *, ocr=False):
    options = FIELDS[feature][3]
    if options:
        if not isinstance(value, str):
            raise PredictionInputError(f"{feature} must be one of: {', '.join(options)}.")
        matches = [option for option in options if option.casefold() == value.strip().casefold()]
        if not matches:
            raise PredictionInputError(f"{feature} must be one of: {', '.join(options)}.")
        return matches[0]
    if ocr:
        match = _NUMBER.fullmatch(value.strip()) if isinstance(value, str) else None
        if not match:
            raise PredictionInputError("Expected a number with the indicated unit.")
        unit = match.group(2).casefold().replace(" ", "")
        if (unit and unit not in UNITS[feature]) or (
            not unit and feature in {"cement", "slag", "water", "age"}
        ):
            raise PredictionInputError("The expected unit must be specified and match.")
        value = float(match.group(1).replace(",", ""))
    if isinstance(value, bool) or not isinstance(value, Real):
        raise PredictionInputError(f"{feature} must be a number.")
    try:
        value = float(value)
    except (ValueError, OverflowError) as error:
        raise PredictionInputError(f"{feature} must be finite.") from error
    if not math.isfinite(value) or (feature != "avg_temp_c" and value < 0):
        raise PredictionInputError(f"{feature} must be finite and within the allowed range.")
    return value


def fields_from_text(text):
    """Keep repeated labels so conflicting OCR values cannot be silently selected."""
    from siteintel.reports.extraction import extract_line_fields

    extracted = {}
    for line in text.splitlines():
        for label, value in extract_line_fields(line).items():
            extracted.setdefault(_label_key(label), []).append(value)
    return extracted


def ocr_inputs(model_key, text, corrections=None):
    from siteintel.reports.extraction import extract_line_fields

    corrections = corrections or {}
    labels = {}
    evidence = {}
    for line in text.splitlines():
        for label, value in extract_line_fields(line).items():
            feature = _feature(label)
            if feature is None:
                continue
            corrected = label in corrections
            value = corrections[label] if corrected else value
            _, unit = _label_parts(label)
            labels.setdefault(feature, []).append((value, unit, corrected))
            evidence.setdefault(feature, line.strip()[:300])
    inputs, missing = {}, {}
    for feature in MODEL_SPECS[model_key]["expected_features"]:
        values = [item for item in labels.get(feature, []) if item[0]]
        if not values:
            missing[feature] = "Not found in the report."
            continue
        try:
            parsed = []
            for value, label_unit, _ in values:
                match = _NUMBER.fullmatch(value.strip())
                if label_unit and match and not match.group(2):
                    value = f"{value} {label_unit}"
                elif label_unit and match and match.group(2):
                    if label_unit.casefold().replace(" ", "") != match.group(2).casefold().replace(" ", ""):
                        raise PredictionInputError("The label and value units conflict.")
                parsed.append(_parse_value(feature, value, ocr=True))
            if any(value != parsed[0] for value in parsed[1:]):
                raise PredictionInputError("The report contains conflicting values.")
        except PredictionInputError as error:
            missing[feature] = str(error)
        else:
            inputs[feature] = {
                "value": parsed[0],
                "source": "manual" if any(item[2] for item in values) else "ocr",
                "evidence": evidence[feature],
            }
    return inputs, missing


def create_prediction(document, user_id, model_key, inputs, missing):
    threshold = current_app.config["DELAY_RISK_THRESHOLD"] if model_key == "delay_risk" else None
    registry = current_app.extensions["siteintel_model_registry"]
    version_available = True
    try:
        version = registry.version(model_key)
    except (OSError, ModelArtifactError):
        logger.exception("Could not identify model version %s", model_key)
        version = "unavailable"
        version_available = False
    snapshot = {"inputs": inputs, "missing": missing, "threshold": threshold, "model_version": version}
    digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    existing = db.session.scalar(
        db.select(DocumentPrediction).where(
            DocumentPrediction.document_id == document.id,
            DocumentPrediction.model_key == model_key,
            DocumentPrediction.input_hash == digest,
        )
    )
    if existing is not None and (existing.status != "unavailable" or not version_available):
        return existing
    status, result = "missing_information", None
    if not version_available:
        status = "unavailable"
    elif not missing:
        values = {name: item["value"] for name, item in inputs.items()}
        try:
            predictor = MODELS[model_key][2]
            kwargs = {"registry": registry}
            if threshold is not None:
                kwargs["threshold"] = threshold
            result = predictor(values, **kwargs)
            status = "complete"
        except (ModelArtifactError, PredictionInputError, OSError, ValueError, RuntimeError):
            logger.exception("Document prediction failed for model %s", model_key)
            status = "unavailable"
    if existing is not None:
        existing.status, existing.result = status, result
        return existing
    record = DocumentPrediction(
        document_id=document.id, created_by_id=user_id, model_key=model_key,
        input_hash=digest, status=status, inputs=inputs, missing=missing, result=result,
    )
    db.session.add(record)
    return record


def set_current(record):
    db.session.flush()
    head = db.session.get(PredictionHead, (record.document_id, record.model_key))
    if head is None:
        head = PredictionHead(document_id=record.document_id, model_key=record.model_key)
        db.session.add(head)
    head.prediction_id = record.id


def generate_for_document(document, user_id, text):
    records = []
    for model_key in MODELS:
        inputs, missing = ocr_inputs(model_key, text)
        records.append(create_prediction(document, user_id, model_key, inputs, missing))
    return records


def validated_report_text(fields):
    """Only structured observed model fields may be used for report predictions."""
    lines = []
    for section in fields.get("sections", []):
        for item in section.get("items", []):
            label, value = item.get("label"), item.get("value")
            if (
                isinstance(label, str) and isinstance(value, str)
                and item.get("trust") in ("verified", "unverified", None)
                and _feature(label) is not None
                and "\n" not in label and "\r" not in label
                and "\n" not in value and "\r" not in value
            ):
                lines.append(f"{label}: {value}")
    return "\n".join(lines)


def _report_items(report):
    fields = report.fields if isinstance(report.fields, dict) else {}
    for section in fields.get("sections", []):
        if not isinstance(section, dict):
            continue
        for item in section.get("items", []):
            if isinstance(item, dict):
                yield item


def _prediction_items(report):
    """Do not treat reuploaded generated PDFs as independent dated observations."""
    from sqlalchemy.orm import aliased
    from siteintel.projects.models import Document
    from siteintel.reports.models import DailyConstructionReport

    generated = aliased(Document)
    duplicates = set(db.session.scalars(db.select(Document.id).join(
        generated, (generated.project_id == Document.project_id) & (generated.sha256 == Document.sha256)
    ).join(DailyConstructionReport, DailyConstructionReport.document_id == generated.id).where(
        Document.project_id == report.project_id, Document.category.is_(None),
        Document.sha256.is_not(None),
    )).all())
    for item in _report_items(report):
        additional = [
            source for source in item.get("additional_sources", [])
            if isinstance(source, dict) and source.get("document_id") not in duplicates
        ]
        if item.get("source_document_id") in duplicates:
            if not additional:
                continue
            primary, *additional = additional
            item = {**item, "source_document_id": primary["document_id"],
                    "source_name": primary["file_name"]}
        if "additional_sources" in item:
            item = {**item, "additional_sources": additional}
        yield item


def _parse_observation(feature, item):
    from siteintel.reports.extraction import _convert

    label, value = item.get("label"), item.get("value")
    if not isinstance(label, str) or not isinstance(value, str) or "\n" in value or "\r" in value:
        raise PredictionInputError("The observation is not a single valid measurement.")
    _, label_unit = _label_parts(label)
    match = _NUMBER.fullmatch(value.strip())
    if match and not FIELDS[feature][3]:
        number = float(match.group(1).replace(",", ""))
        value_unit = match.group(2).strip()
        def converted(unit):
            result = _convert(FIELDS[feature][1], number, unit)
            if result is None:
                raise PredictionInputError("The expected unit must be specified and match.")
            return _parse_value(feature, result)

        if label_unit and value_unit:
            first = converted(label_unit)
            second = converted(value_unit)
            if not math.isclose(first, second, rel_tol=1e-9, abs_tol=1e-9):
                raise PredictionInputError("The label and value units conflict.")
            return second
        if value_unit:
            return converted(value_unit)
        if label_unit:
            return converted(label_unit)
    return _parse_value(feature, value, ocr=True)


def _historical_demand_average(report):
    """Derive a daily average only from 30 explicit, verified daily consumption values."""
    from siteintel.reports.models import DailyConstructionReport

    start = report.reporting_date - timedelta(days=30)
    history = db.session.scalars(db.select(DailyConstructionReport).where(
        DailyConstructionReport.project_id == report.project_id,
        DailyConstructionReport.id < report.id,
        DailyConstructionReport.reporting_date >= start,
        DailyConstructionReport.reporting_date < report.reporting_date,
    ).order_by(DailyConstructionReport.id.desc())).all()
    latest_by_day = {}
    for historical in history:
        latest_by_day.setdefault(historical.reporting_date, historical)
    by_day = {}
    aliases = {"cementconsumption", "cementconsumed", "dailycementconsumption", "consumedtonnes"}
    for historical in latest_by_day.values():
        values = []
        source_dates = _source_dates(historical)
        for item in _prediction_items(historical):
            label = item.get("label")
            if not isinstance(label, str) or _label_key(_label_parts(label)[0]) not in aliases:
                continue
            if item.get("trust") != "verified":
                return None
            source_id = item.get("source_document_id")
            if any(day != historical.reporting_date for day in source_dates.get(source_id, set())):
                return None
            value = item.get("value")
            value_match = _NUMBER.fullmatch(value.strip()) if isinstance(value, str) else None
            if not _label_parts(label)[1] and (not value_match or not value_match.group(2).strip()):
                return None
            try:
                values.append(_parse_observation("site_rolling_mean_30", item))
            except PredictionInputError:
                return None
        if not values or any(not math.isclose(value, values[0], rel_tol=1e-9, abs_tol=1e-9) for value in values):
            continue
        if historical.reporting_date in by_day:
            return None
        by_day[historical.reporting_date] = (values[0], historical.id)
    if len(by_day) != 30:
        return None
    return {
        "value": sum(value for value, _ in by_day.values()) / 30,
        "source": "derived", "trust": "verified",
        "evidence": "Average of verified daily cement consumption over the preceding 30 days.",
        "source_date": f"{start.isoformat()} to {(report.reporting_date - timedelta(days=1)).isoformat()}",
        "report_ids": [by_day[day][1] for day in sorted(by_day)],
    }


def _observation_date(value):
    if not isinstance(value, str):
        return None
    for pattern in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(value.strip(), pattern).date()
        except ValueError:
            continue
    return None


def _source_dates(report):
    dates = {}
    for item in _prediction_items(report):
        label, value = item.get("label"), item.get("value")
        if not isinstance(label, str) or _label_key(label) not in {"date", "reportdate", "reportingdate", "workdate"} or not isinstance(value, str):
            continue
        parsed = _observation_date(value)
        if parsed is None:
            continue
        source_ids = [item.get("source_document_id")]
        source_ids.extend(source.get("document_id") for source in item.get("additional_sources", [])
                          if isinstance(source, dict))
        for source_id in source_ids:
            if isinstance(source_id, int):
                dates.setdefault(source_id, set()).add(parsed)
    return dates


def _approved_specification_inputs(report):
    """Find reviewed mix specifications with an explicit, bounded validity period."""
    from siteintel.reports.models import DailyConstructionReport

    history = db.session.scalars(db.select(DailyConstructionReport).where(
        DailyConstructionReport.project_id == report.project_id,
        DailyConstructionReport.id < report.id,
        DailyConstructionReport.reporting_date <= report.reporting_date,
    ).order_by(DailyConstructionReport.id.desc())).all()
    groups = {}
    latest_snapshot = {}
    for snapshot in [report, *history]:
        for item in _prediction_items(snapshot):
            source_id = item.get("source_document_id")
            if not isinstance(source_id, int):
                continue
            latest_snapshot.setdefault(source_id, snapshot.id)
            if latest_snapshot[source_id] != snapshot.id:
                continue
            groups.setdefault((snapshot.id, source_id), []).append(item)

    found = {}
    for (_, source_id), items in groups.items():
        if any(item.get("trust") != "verified" for item in items):
            continue
        labels = {}
        for item in items:
            if isinstance(item.get("label"), str) and isinstance(item.get("value"), str):
                labels.setdefault(_label_key(item["label"]), []).append(item["value"].strip())
        types = labels.get("documenttype", []) + labels.get("specificationtype", [])
        statuses = labels.get("specificationstatus", [])
        if (len(types) != 1 or types[0].casefold() not in {"concrete mix specification", "concrete mix design"}
                or len(statuses) != 1 or statuses[0].casefold() != "approved"):
            continue
        starts = labels.get("validfrom", [])
        ends = labels.get("validuntil", []) + labels.get("validto", [])
        if len(starts) != 1 or len(ends) != 1:
            continue
        start, end = _observation_date(starts[0]), _observation_date(ends[0])
        if start is None or end is None or not start <= report.reporting_date <= end:
            continue
        source_days = {_observation_date(value) for value in labels.get("date", [])}
        if None in source_days or len(source_days) > 1 or any(day > report.reporting_date for day in source_days):
            continue
        for item in items:
            feature = _feature(item.get("label", ""))
            if feature not in {"cement", "water", "slag"}:
                continue
            try:
                value = _parse_observation(feature, item)
            except PredictionInputError:
                continue
            found.setdefault(feature, []).append({
                "value": value, "source": "specification", "trust": "verified",
                "evidence": f"Approved concrete mix specification, valid {start} to {end}.",
                "source_date": next(iter(source_days)).isoformat() if source_days else start.isoformat(),
                "document_ids": [source_id],
            })
    result = {}
    for feature, items in found.items():
        if all(item["value"] == items[0]["value"] for item in items):
            result[feature] = {**items[0], "document_ids": sorted({
                source_id for item in items for source_id in item["document_ids"]
            })}
    return result


def _batch_concentration(report, feature, items, source_dates):
    """Derive a concentration only from matching mass and batch-volume observations."""
    volumes = {}
    for item in _prediction_items(report):
        if item.get("trust") not in ("verified", "unverified", None):
            continue
        label, value = item.get("label"), item.get("value")
        if not isinstance(label, str) or _label_key(_label_parts(label)[0]) not in {
            "batchvolume", "concretebatchvolume", "mixbatchvolume",
        } or not isinstance(value, str):
            continue
        _, label_unit = _label_parts(label)
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(m3|m³|m\^3)?\s*", value, re.I)
        source_id = item.get("source_document_id")
        valid_units = {"m3", "m³", "m^3"}
        if (match and (match.group(2) or label_unit).casefold() in valid_units
                and (not label_unit or label_unit.casefold() in valid_units)
                and isinstance(source_id, int) and float(match.group(1)) > 0):
            volumes.setdefault(source_id, []).append((float(match.group(1)), item))
    derived = []
    for item in items:
        value, source_id = item.get("value"), item.get("source_document_id")
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:kg|kilograms?)\s*", value, re.I) if isinstance(value, str) else None
        candidates = volumes.get(source_id, [])
        if not match or not candidates or any(day != report.reporting_date for day in source_dates.get(source_id, set())):
            return None
        if any(volume != candidates[0][0] for volume, _ in candidates):
            return None
        derived.append((float(match.group(1)) / candidates[0][0], item, candidates[0][1]))
    if not derived or any(value != derived[0][0] for value, _, _ in derived):
        return None
    result = {
        "value": derived[0][0], "source": "derived",
        "trust": "verified" if all(mass.get("trust") == "verified" and volume.get("trust") == "verified"
                                   for _, mass, volume in derived) else "unverified",
        "document_ids": sorted({mass["source_document_id"] for _, mass, _ in derived}),
        "evidence": f"{derived[0][1]['label']}: {derived[0][1]['value']}; "
                    f"{derived[0][2]['label']}: {derived[0][2]['value']}"[:300],
    }
    dates = {day for source_id in result["document_ids"] for day in source_dates.get(source_id, set())}
    if len(dates) == 1:
        result["source_date"] = next(iter(dates)).isoformat()
    return result


def collect_report_inputs(report, model_key):
    """Collect observations from this report and narrowly defined project history."""
    candidates = {}
    source_dates = _source_dates(report)
    specifications = _approved_specification_inputs(report) if model_key == "concrete_strength" else {}
    for item in _prediction_items(report):
        label = item.get("label")
        feature = _feature(label) if isinstance(label, str) else None
        if feature not in MODEL_SPECS[model_key]["expected_features"]:
            continue
        trust = item.get("trust")
        if trust not in ("verified", "unverified", None):
            continue
        candidates.setdefault(feature, []).append(item)
    inputs, missing = {}, {}
    for feature in MODEL_SPECS[model_key]["expected_features"]:
        items = candidates.get(feature, [])
        if not items:
            if feature in specifications:
                inputs[feature] = specifications[feature]
                continue
            rejected = report.fields.get("rejected_observations", []) if isinstance(report.fields, dict) else []
            if any(isinstance(item, dict) and isinstance(item.get("label"), str)
                   and _feature(item["label"]) == feature for item in rejected):
                missing[feature] = "Unverified OCR was excluded as invalid, conflicting, or low-confidence; review the source."
            else:
                missing[feature] = "No matching observation in the current report."
            continue
        source_ids = {
            source_id for item in items
            for source_id in [item.get("source_document_id"), *(
                source.get("document_id") for source in item.get("additional_sources", [])
                if isinstance(source, dict)
            )] if isinstance(source_id, int)
        }
        mismatch = sorted({day.isoformat() for source_id in source_ids for day in source_dates.get(source_id, set())
                           if day != report.reporting_date})
        if mismatch:
            if feature in specifications:
                inputs[feature] = specifications[feature]
                continue
            missing[feature] = (
                f"Source date {', '.join(mismatch)} differs from report date "
                f"{report.reporting_date.isoformat()}; use a source for the reporting date."
            )
            continue
        try:
            values = [_parse_observation(feature, item) for item in items]
            if any(value != values[0] for value in values[1:]):
                raise PredictionInputError("Conflicting observations in the current report.")
        except PredictionInputError as error:
            derived = _batch_concentration(report, feature, items, source_dates) if feature in {"cement", "slag", "water"} else None
            if derived is not None:
                inputs[feature] = derived
                continue
            missing[feature] = str(error)
            continue
        inputs[feature] = {
            "value": values[0], "source": "ocr",
            "trust": "unverified" if any(item.get("trust") != "verified" for item in items) else "verified",
            "evidence": f"{items[0]['label']}: {items[0]['value']}"[:300],
            "document_ids": sorted(source_ids),
        }
        source_day_values = {day for source_id in source_ids for day in source_dates.get(source_id, set())}
        if len(source_day_values) == 1:
            inputs[feature]["source_date"] = next(iter(source_day_values)).isoformat()
        confidence_values = [item["confidence"] for item in items
                             if isinstance(item.get("confidence"), (int, float))
                             and not isinstance(item["confidence"], bool)]
        if confidence_values:
            inputs[feature]["confidence"] = min(confidence_values)
    if model_key == "cement_demand" and "site_rolling_mean_30" in missing and not candidates.get("site_rolling_mean_30"):
        average = _historical_demand_average(report)
        if average:
            inputs["site_rolling_mean_30"] = average
            del missing["site_rolling_mean_30"]
        else:
            missing["site_rolling_mean_30"] = (
                "No reported 30-day average or complete 30 days of verified cement consumption."
            )
    return inputs, missing


def generate_for_review(document, user_id, text, original_fields, reviewed_fields, previous_fields):
    corrections = {label: value for label, value in reviewed_fields.items() if value != original_fields[label]}
    changed = {
        _feature(label) for label in original_fields
        if reviewed_fields[label] != previous_fields[label]
    }
    records = []
    for model_key in MODELS:
        inputs, missing = ocr_inputs(model_key, text, corrections)
        head = db.session.get(PredictionHead, (document.id, model_key))
        latest = head.prediction if head else None
        if latest:
            for feature, item in latest.inputs.items():
                if (
                    item["source"] == "manual"
                    and feature not in {_feature(label) for label in corrections}
                    and feature not in changed
                ):
                    inputs[feature] = item
                    missing.pop(feature, None)
        existing = create_prediction(document, user_id, model_key, inputs, missing)
        set_current(existing)
        records.append(existing)
    return records


def safe_report_prediction(record, report):
    expected, missing = collect_report_inputs(report, record.model_key)
    if set(record.inputs) != set(expected) or record.missing != missing:
        return False
    return all(
        item.get("value") == expected[feature]["value"]
        and item.get("source") == expected[feature]["source"]
        and (item.get("trust") is None or item.get("trust") == expected[feature]["trust"])
        and all(item.get(key) == expected[feature].get(key)
                for key in ("document_ids", "report_ids", "observation_ids", "source_date", "applies_on"))
        for feature, item in record.inputs.items()
    )


def latest_workspace_prediction(report, model_key):
    records = db.session.scalars(db.select(DocumentPrediction).where(
        DocumentPrediction.document_id == report.document_id,
        DocumentPrediction.model_key == model_key,
    ).order_by(DocumentPrediction.id.desc())).all()
    return next((record for record in records if record.inputs and all(
        item.get("workflow") == "report_workspace" for item in record.inputs.values()
    )), None)


def latest_report_predictions(project_id):
    report = db.session.scalar(db.select(DailyConstructionReport).where(
        DailyConstructionReport.project_id == project_id,
    ).order_by(DailyConstructionReport.id.desc()).limit(1))
    if report is None:
        return None, []
    records = []
    for model_key in MODELS:
        manual = latest_workspace_prediction(report, model_key)
        head = db.session.get(PredictionHead, (report.document_id, model_key))
        automatic = head.prediction if head and safe_report_prediction(head.prediction, report) else None
        chosen = manual if manual and manual.status == "complete" else automatic
        if chosen:
            records.append(chosen)
    return report, records


def complete_prediction(record, user_id, values):
    if not isinstance(values, dict) or not values:
        raise PredictionInputError("Provide the missing information as an object.")
    unexpected = set(values) - set(record.missing)
    if unexpected:
        raise PredictionInputError("Only missing fields may be supplied.")
    inputs, missing = dict(record.inputs), dict(record.missing)
    for feature, value in values.items():
        inputs[feature] = {"value": _parse_value(feature, value), "source": "manual"}
        missing.pop(feature)
    return create_prediction(record.document, user_id, record.model_key, inputs, missing)


def serialize(record):
    name, unit, _ = MODELS[record.model_key]
    return {
        "id": record.id, "document_id": record.document_id,
        "document_name": record.document.file_name, "project_id": record.document.project_id,
        "model_key": record.model_key, "model_name": name, "unit": unit,
        "status": record.status, "result": record.result,
        "inputs": {
            feature: {**item, "label": FIELDS[feature][0], "unit": FIELDS[feature][1]}
            for feature, item in record.inputs.items()
        },
        "missing": [
            {"name": feature, "label": FIELDS[feature][0], "unit": FIELDS[feature][1],
             "example": FIELDS[feature][2], "options": FIELDS[feature][3], "reason": reason}
            for feature, reason in record.missing.items()
        ],
        "created_at": record.created_at.isoformat() if record.created_at else None,
    }
