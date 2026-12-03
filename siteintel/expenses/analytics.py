"""Chart data built from current daily reports and reviewed finance records.

Every parser is deliberately strict: a value that is not clearly a number
(with a unit where one is required) is skipped, never guessed.
"""
import re
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func

from siteintel.extensions import db
from siteintel.ml.document_predictions import _source_dates
from siteintel.projects.models import Document, FinancialObservation
from siteintel.reports.models import DailyConstructionReport

NUMBER = r"\d[\d,]*(?:\.\d+)?"
QUANTITY = re.compile(
    rf"^\s*({NUMBER})\s*(kg|kgs|bags?|m3|m³|cum|cft|sqft|sft|pcs|nos|tons?|tonnes?|ltr|litres?|liters?|bundles?)\s*\.?\s*$",
    re.I,
)
COUNT = re.compile(r"^\s*(\d{1,4})\s*\.?\s*$")
TEMPERATURE = re.compile(r"(-?\d{1,2}(?:\.\d+)?)\s*°\s*C\b|(-?\d{1,2}(?:\.\d+)?)\s*(?:deg(?:rees?)?\s*)?C\b", re.I)
RAINFALL = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*mm\s*\.?\s*$", re.I)
PERCENT = re.compile(r"^\s*(\d{1,3}(?:\.\d+)?)\s*%\s*$")
TRADES = {
    "mason": "Mason", "masons": "Mason", "helper": "Helper", "helpers": "Helper",
    "rod binder": "Rod binder", "rod binders": "Rod binder", "electrician": "Electrician",
    "electricians": "Electrician", "carpenter": "Carpenter", "carpenters": "Carpenter",
    "plumber": "Plumber", "plumbers": "Plumber", "painter": "Painter", "painters": "Painter",
    "welder": "Welder", "welders": "Welder", "labourer": "Labourer", "labourers": "Labourer",
    "laborer": "Labourer", "laborers": "Labourer", "steel fixer": "Steel fixer",
    "steel fixers": "Steel fixer", "shuttering": "Shuttering carpenter",
}
EQUIPMENT_WORDS = ("pump", "machine", "mixer", "vibrator", "excavator", "crane", "roller",
                   "loader", "generator", "compressor", "cutter", "grinder", "drill", "scaffold")
OPERATIONAL = ("operational", "working", "available", "running", "in use", "good condition")
ATTENTION = ("maintenance", "repair", "broken", "breakdown", "faulty", "out of service", "not working")
COMPLETION_HEADINGS = {"completed", "work done today", "work completed", "done today", "completed today"}
HEADING = re.compile(r"^[A-Za-z][A-Za-z ./&-]{1,40}:\s*$")
BULLET = re.compile(r"^\s*(?:[-•*]|\d+[.)])\s+(.+)$")
ASSUMED_SOURCE = re.compile(
    r"\ball (?:other |remaining )?(?:values|figures|inputs|parameters) "
    r"(?:are|were) (?:assumed|estimated|sample|placeholder)\b",
    re.I,
)


def _number(text):
    return float(text.replace(",", ""))


def _eligible_source(item, eligible_sources):
    source_ids = [item.get("source_document_id")]
    source_ids.extend(source.get("document_id") for source in item.get("additional_sources", [])
                      if isinstance(source, dict))
    for source_id in source_ids:
        if source_id is not None and (
            eligible_sources is None or source_id not in eligible_sources or eligible_sources[source_id]
        ):
            return source_id
    return None


def _item_source_and_trust(item, eligible_sources):
    source_id = _eligible_source(item, eligible_sources)
    if source_id is None and item.get("source_document_id") is not None:
        return item.get("source_document_id"), "report_only"
    return source_id, item.get("trust", "verified")


def _items(report, trust="verified", eligible_sources=None):
    for section in (report.fields or {}).get("sections", []):
        for item in section.get("items", []):
            source_id, item_trust = _item_source_and_trust(item, eligible_sources)
            if item_trust != trust:
                continue
            label, value = str(item.get("label", "")).strip(), str(item.get("value", "")).strip()
            if label and value:
                try:
                    source = int(source_id or 0)
                except (TypeError, ValueError):
                    source = 0
                yield section.get("name", ""), label, value, source, item_trust


def _latest(values):
    """Keep one value per key; the highest source document wins, deterministically."""
    chosen = {}
    for key, source, value in values:
        if key not in chosen or source >= chosen[key][0]:
            chosen[key] = (source, value)
    return {key: value for key, (_, value) in chosen.items()}


def _materials(report, trust="verified", eligible_sources=None):
    rows, current = [], {}
    for section, label, value, source, _trust in _items(report, trust, eligible_sources):
        if section != "Materials and quantities":
            continue
        name = None
        if label.lower() == "material":
            current[source] = value
            continue
        if label.lower() == "quantity":
            name = current.get(source)
        elif not label.lower().startswith(("note", "remark", "supplier", "vendor")):
            name = label
        match = QUANTITY.match(value)
        if name and match and len(name) <= 60:
            rows.append(((name.strip().title(), match.group(2).lower().rstrip("s")), source, _number(match.group(1))))
    return _latest(rows)


def _labour(report, trust="verified", eligible_sources=None):
    rows = []
    for _section, label, value, source, _trust in _items(report, trust, eligible_sources):
        trade = TRADES.get(label.lower().rstrip(":"))
        match = COUNT.match(value)
        if trade and match:
            rows.append((trade, source, int(match.group(1))))
    return _latest(rows)


def _equipment(report, trust="verified", eligible_sources=None):
    rows = []
    for _section, label, value, source, _trust in _items(report, trust, eligible_sources):
        low = value.lower()
        if len(label) > 50 or not any(word in label.lower() for word in EQUIPMENT_WORDS):
            continue
        if any(word in low for word in ATTENTION):
            rows.append((label.title(), source, "attention"))
        elif any(word in low for word in OPERATIONAL):
            rows.append((label.title(), source, "operational"))
    return _latest(rows)


def _weather(report, trust="verified", eligible_sources=None):
    temperature = rainfall = None
    for _section, label, value, _source, _trust in _items(report, trust, eligible_sources):
        if temperature is None and "temperature" in label.lower() and len(value) <= 20:
            match = TEMPERATURE.search(value)
            if match:
                temperature = float(match.group(1) or match.group(2))
        rainfall_label = re.sub(r"\s*\(\s*mm\s*\)\s*$", "", label, flags=re.I).strip().casefold()
        if rainfall is None and rainfall_label in {"rainfall", "daily rainfall", "total rainfall"}:
            match = RAINFALL.fullmatch(value)
            if match:
                rainfall = float(match.group(1))
    return temperature, rainfall


def _progress(report, trust="verified", eligible_sources=None):
    activities, percent = {}, None
    for _section, label, value, _source, _trust in _items(report, trust, eligible_sources):
        if "progress" in label.lower():
            match = PERCENT.match(value)
            if match and float(match.group(1)) <= 100:
                percent = float(match.group(1))
        collecting = False
        for line in value.splitlines():
            stripped = line.strip()
            if HEADING.match(stripped):
                collecting = stripped.rstrip(":").strip().lower() in COMPLETION_HEADINGS
                continue
            bullet = BULLET.match(stripped)
            if collecting and bullet:
                text = re.sub(r"\s+", " ", bullet.group(1)).strip().lower().rstrip(".")
                activities[text] = True
    return len(activities), percent


def _expense_series(project_id, conditions):
    rows = db.session.execute(
        db.select(FinancialObservation.currency, FinancialObservation.observed_date,
                  func.sum(FinancialObservation.amount))
        .join(Document).where(*conditions, FinancialObservation.kind.in_(("invoice_total", "direct_expense")),
                              FinancialObservation.observed_date.is_not(None))
        .group_by(FinancialObservation.currency, FinancialObservation.observed_date)
        .order_by(FinancialObservation.observed_date)
    ).all()
    by_currency = defaultdict(list)
    for currency, day, amount in rows:
        by_currency[currency].append((day, float(amount)))
    if not by_currency:
        return {"dates": [], "series": [], "unit": ""}
    currency = max(by_currency, key=lambda key: (len(by_currency[key]), key))
    points = by_currency[currency]
    return {"dates": [day.isoformat() for day, _ in points], "unit": currency,
            "series": [{"name": "Recorded expense", "values": [amount for _, amount in points],
                        "trust": "verified", "label": "Verified · Recorded expense"}],
            "other_currencies": sorted(set(by_currency) - {currency})}


def _align(dates, per_date, names):
    return [{"name": name, "values": [per_date[day].get(name) for day in dates]} for name in names]


def _include_report_expenses(expense, reports, conditions, eligibility):
    verified = db.session.execute(
        db.select(FinancialObservation.observed_date, FinancialObservation.kind,
                  FinancialObservation.label, FinancialObservation.amount,
                  FinancialObservation.currency)
        .join(Document).where(*conditions, FinancialObservation.kind.in_(("invoice_total", "direct_expense")))
    ).all()
    verified_keys = {
        (day.isoformat(), kind, label.casefold(), amount, currency)
        for day, kind, label, amount, currency in verified if day and label
    }
    historical_verifications = set()
    if reports:
        rows = db.session.execute(
            db.select(FinancialObservation, DailyConstructionReport)
            .join(DailyConstructionReport, DailyConstructionReport.document_id == FinancialObservation.document_id)
            .where(
                FinancialObservation.project_id == reports[0].project_id,
                FinancialObservation.status == "confirmed",
                DailyConstructionReport.project_id == reports[0].project_id,
                DailyConstructionReport.is_current.is_(False),
            )
        ).all()
        for observation, old_report in rows:
            source_line = " ".join((observation.source_text or "").split()).casefold()
            for section in (old_report.fields or {}).get("sections", []):
                for item in section.get("items", []):
                    item_line = " ".join(f"{item.get('label', '')}: {item.get('value', '')}".split()).casefold()
                    if item_line == source_line:
                        historical_verifications.add((
                            old_report.reporting_date.isoformat(), item.get("source_document_id"),
                            observation.kind, observation.amount, observation.currency, item_line,
                        ))
    candidates = {}
    for report in reports:
        evidence_lines = {
            (item.get("source_document_id"), item.get("label", "").casefold()):
                " ".join(f"{item.get('label', '')}: {item.get('value', '')}".split()).casefold()
            for section in (report.fields or {}).get("sections", [])
            for item in section.get("items", [])
        }
        for item in (report.fields or {}).get("financial_observations", []):
            source_id = item.get("source_document_id")
            trust = item.get("trust")
            if trust not in {"verified", "unverified"}:
                continue
            report_only = source_id is not None and not eligibility[report.id].get(source_id, True)
            if report_only:
                item = {**item, "trust": "report_only"}
                trust = "report_only"
            try:
                amount = Decimal(item["amount"])
                key = (item["reporting_date"], item["kind"], item["label"].casefold(),
                       amount, item["currency"])
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            line = evidence_lines.get((item.get("source_document_id"), item["label"].casefold()))
            if not report_only and (key[0], item.get("source_document_id"), key[1], amount, key[4], line) in historical_verifications:
                item = {**item, "trust": "verified"}
                trust = "verified"
            if key not in verified_keys and amount.is_finite() and amount > 0:
                previous = candidates.get(key)
                ranks = {"report_only": 0, "unverified": 1, "verified": 2}
                if previous is None or ranks[trust] > ranks[previous["trust"]]:
                    candidates[key] = item
    if not candidates:
        return expense
    unit = expense["unit"] or max(
        {key[4] for key in candidates},
        key=lambda currency: sum(1 for key in candidates if key[4] == currency),
    )
    totals = {trust: defaultdict(Decimal) for trust in ("verified", "unverified", "report_only")}
    provenance = []
    for key, item in candidates.items():
        if key[4] == unit:
            totals[item["trust"]][key[0]] += key[3]
            provenance.append(item)
    old_dates = expense["dates"]
    dates = sorted(set(old_dates) | set(totals["verified"]) | set(totals["unverified"]) | set(totals["report_only"]))
    for series in expense["series"]:
        values = dict(zip(old_dates, series["values"]))
        series["values"] = [values.get(day) for day in dates]
    if totals["verified"]:
        series = next((item for item in expense["series"] if item["trust"] == "verified"), None)
        if series is None:
            series = {"name": "Recorded expense", "label": "Verified · Recorded expense",
                      "trust": "verified", "values": [None] * len(dates)}
            expense["series"].append(series)
        series["values"] = [
            (value or 0) + float(totals["verified"].get(day, 0))
            if value is not None or day in totals["verified"] else None
            for day, value in zip(dates, series["values"])
        ]
    if totals["unverified"]:
        expense["series"].append({
            "name": "Recorded expense", "label": "Unverified · Recorded expense",
            "trust": "unverified",
            "values": [float(totals["unverified"][day]) if day in totals["unverified"] else None for day in dates],
        })
    if totals["report_only"]:
        expense["series"].append({
            "name": "Recorded expense", "label": "Report only · Recorded expense",
            "trust": "report_only",
            "values": [float(totals["report_only"][day]) if day in totals["report_only"] else None for day in dates],
        })
    expense.update(dates=dates, unit=unit, provenance=provenance,
                   unverified_provenance=[item for item in provenance if item["trust"] == "unverified"])
    return expense


def _source_eligibility(reports):
    dates_by_hash, report_days_by_hash = defaultdict(set), defaultdict(set)
    report_dates = {}
    generated_hashes = set()
    if reports:
        generated_hashes = set(db.session.scalars(
            db.select(Document.sha256).join(
                DailyConstructionReport, DailyConstructionReport.document_id == Document.id,
            ).where(DailyConstructionReport.project_id == reports[0].project_id,
                    Document.sha256.is_not(None))
        ).all())
    for report in reports:
        source_dates = _source_dates(report)
        report_dates[report.id] = source_dates
        for source in report.source_documents:
            if source.sha256:
                dates_by_hash[source.sha256].update(source_dates.get(source.id, set()))
                report_days_by_hash[source.sha256].add(report.reporting_date)

    eligibility = {}
    for report in reports:
        assumed_sources = set()
        for section in (report.fields or {}).get("sections", []):
            for item in section.get("items", []):
                text = " ".join(str(item.get("value", "")).casefold().split())
                if ASSUMED_SOURCE.search(text):
                    assumed_sources.add(item.get("source_document_id"))
                    assumed_sources.update(source.get("document_id")
                                           for source in item.get("additional_sources", [])
                                           if isinstance(source, dict))
        sources = {}
        for source in report.source_documents:
            known_dates = report_dates[report.id].get(source.id, set())
            if source.sha256:
                known_dates = known_dates | dates_by_hash[source.sha256]
            if source.id in assumed_sources or (source.sha256 and source.sha256 in generated_hashes):
                sources[source.id] = False
            elif known_dates:
                sources[source.id] = known_dates == {report.reporting_date}
            elif source.sha256 and len(report_days_by_hash[source.sha256]) > 1:
                sources[source.id] = report.reporting_date == min(report_days_by_hash[source.sha256])
            else:
                sources[source.id] = True
        eligibility[report.id] = sources
    return eligibility


def build(project_id, dates, expense_conditions):
    query = db.select(DailyConstructionReport).where(
        DailyConstructionReport.project_id == project_id,
        DailyConstructionReport.is_current.is_(True),
    )
    all_reports = db.session.scalars(query.order_by(DailyConstructionReport.reporting_date)).all()
    eligibility = _source_eligibility(all_reports)
    reports = [report for report in all_reports
               if ("start" not in dates or report.reporting_date >= dates["start"])
               and ("end" not in dates or report.reporting_date <= dates["end"])]

    trusts = ("verified", "unverified", "report_only")
    metrics = {
        trust: {
            "material": {}, "labour": {}, "equipment": {}, "progress": {},
            "temperature": {}, "rainfall": {}, "percent": {},
        }
        for trust in trusts
    }
    provenance = []
    for report in reports:
        day = report.reporting_date.isoformat()
        fields = report.fields or {}
        for section in fields.get("sections", []):
            for item in section.get("items", []):
                source_id, trust = _item_source_and_trust(item, eligibility[report.id])
                if trust not in trusts:
                    continue
                label = str(item.get("label", "")).strip()
                value = str(item.get("value", "")).strip()
                if not label or not value:
                    continue
                try:
                    source = int(source_id or 0) or None
                except (TypeError, ValueError):
                    source = None
                provenance.append({
                    "report_date": day,
                    "source_document_id": source,
                    "additional_sources": [
                        additional for additional in item.get("additional_sources", [])
                        if isinstance(additional, dict)
                        and additional.get("document_id") != source
                        and eligibility[report.id].get(additional.get("document_id"), True)
                    ],
                    "trust": trust,
                    "section": section.get("name", ""),
                    "label": label,
                })

        for trust in trusts:
            data = metrics[trust]
            sources = eligibility[report.id]
            data["material"][day] = _materials(report, trust, sources)
            data["labour"][day] = _labour(report, trust, sources)
            data["equipment"][day] = _equipment(report, trust, sources)
            count, pct = _progress(report, trust, sources)
            if count:
                data["progress"][day] = count
            if pct is not None:
                data["percent"][day] = pct
            temp, rain = _weather(report, trust, sources)
            if temp is not None:
                data["temperature"][day] = temp
            if rain is not None:
                data["rainfall"][day] = rain

    def used(per_date):
        return sorted(day for day, values in per_date.items() if values)

    def tagged(name, values, trust, **extra):
        trust_label = "Report only" if trust == "report_only" else trust.title()
        return {"name": name, "values": values, "trust": trust,
                "label": f"{trust_label} · {name}", **extra}

    all_material = {
        day: any(metrics[trust]["material"].get(day) for trust in trusts)
        for day in {d for trust in trusts for d in metrics[trust]["material"]}
    }
    material_days = used(all_material)
    material_totals = {trust: defaultdict(float) for trust in trusts}
    for trust in trusts:
        for day, values in metrics[trust]["material"].items():
            for key, amount in values.items():
                material_totals[trust][key] += amount
    unit_names = {
        unit for trust in trusts for _name, unit in material_totals[trust]
    }
    material_chart = {"dates": [], "unit": "", "series": []}
    if unit_names:
        def unit_score(candidate):
            return max((
                len({name for name, unit in material_totals[trust] if unit == candidate}),
                sum(amount for (name, unit), amount in material_totals[trust].items()
                    if unit == candidate),
            ) for trust in trusts)

        units = sorted(unit_names, key=lambda unit: (-unit_score(unit)[0], -unit_score(unit)[1], unit))
        groups = []
        for unit in units:
            names = {name for trust in trusts for name, candidate in material_totals[trust] if candidate == unit}
            ordered_names = sorted(
                names,
                key=lambda name: (-max(material_totals[trust].get((name, unit), 0) for trust in trusts), name),
            )
            groups.append({
                "dates": material_days, "unit": unit,
                "series": [
                    tagged(name, [metrics[trust]["material"].get(day, {}).get((name, unit)) for day in material_days], trust)
                    for trust in trusts for name in ordered_names
                    if any((name, unit) in metrics[trust]["material"].get(day, {}) for day in material_days)
                ],
            })
        material_chart = {**groups[0], "groups": groups}

    labour_by_trust = {trust: metrics[trust]["labour"] for trust in trusts}
    labour_days = sorted({
        day for trust in trusts for day, values in labour_by_trust[trust].items() if values
    })
    trades = sorted({trade for trust in trusts for day in labour_days
                     for trade in labour_by_trust[trust].get(day, {})})
    labour_series = [
        tagged(trade, [labour_by_trust[trust].get(day, {}).get(trade) for day in labour_days], trust)
        for trust in trusts for trade in trades
        if any(trade in labour_by_trust[trust].get(day, {}) for day in labour_days)
    ]

    equipment_by_trust = {trust: metrics[trust]["equipment"] for trust in trusts}
    equipment_days = sorted({
        day for trust in trusts for day, values in equipment_by_trust[trust].items() if values
    })
    equipment_series = [
        tagged(name, [
            sum(1 for status in equipment_by_trust[trust].get(day, {}).values() if status == state)
            if equipment_by_trust[trust].get(day) else None
            for day in equipment_days
        ], trust)
        for trust in trusts
        for name, state in (("Operational", "operational"), ("Needs attention", "attention"))
        if any(any(status == state for status in vals.values())
               for vals in equipment_by_trust[trust].values())
    ]

    progress_days = sorted({
        day for trust in trusts for day in (
            set(metrics[trust]["progress"]) | set(metrics[trust]["percent"])
        )
    })
    progress_series = [
        tagged("Activities completed", [metrics[trust]["progress"].get(day) for day in progress_days], trust)
        for trust in trusts if metrics[trust]["progress"]
    ]
    progress_series.extend(
        tagged("Progress %", [metrics[trust]["percent"].get(day) for day in progress_days], trust, axis="right")
        for trust in trusts if metrics[trust]["percent"]
    )
    weather_days = sorted({
        day for trust in trusts for day in (
            set(metrics[trust]["temperature"]) | set(metrics[trust]["rainfall"])
        )
    })
    weather_series = [
        tagged("Temperature (°C)", [metrics[trust]["temperature"].get(day) for day in weather_days], trust)
        for trust in trusts if metrics[trust]["temperature"]
    ]
    weather_series.extend(
        tagged("Rainfall (mm)", [metrics[trust]["rainfall"].get(day) for day in weather_days], trust, axis="right")
        for trust in trusts if metrics[trust]["rainfall"]
    )

    expense = _include_report_expenses(
        _expense_series(project_id, expense_conditions), reports, expense_conditions, eligibility,
    )
    verified_expense = next((series for series in expense["series"] if series["trust"] == "verified"), None)
    verified_days = used(labour_by_trust["verified"])
    latest_labour = labour_by_trust["verified"].get(verified_days[-1], {}) if verified_days else {}
    workforce_by_trust = {}
    for trust in ("verified", "unverified"):
        trust_days = used(labour_by_trust[trust])
        latest = labour_by_trust[trust].get(trust_days[-1], {}) if trust_days else {}
        workforce_by_trust[trust] = sum(latest.values()) if latest else None
    activity_counts = {
        trust: sum(metrics[trust]["progress"].values()) if metrics[trust]["progress"] else None
        for trust in ("verified", "unverified")
    }
    return {
        "range": {"start": reports[0].reporting_date.isoformat() if reports else None,
                  "end": reports[-1].reporting_date.isoformat() if reports else None},
        "excluded_source_count": sum(
            not eligible for report in reports for eligible in eligibility[report.id].values()
        ),
        "kpis": {
            "reports": len(reports),
            "expenses": sum(value for value in verified_expense["values"] if value is not None)
            if verified_expense else None,
            "expense_unit": expense["unit"],
            "workforce": sum(latest_labour.values()) if latest_labour else None,
            "workforce_date": verified_days[-1] if verified_days else None,
            "workforce_by_trust": workforce_by_trust,
            "activities": activity_counts["verified"],
            "activities_by_trust": activity_counts,
        },
        "charts": {
            "expense": expense,
            "material": material_chart,
            "labour": {"dates": labour_days, "unit": "workers", "series": labour_series},
            "progress": {"dates": progress_days, "unit": "", "series": progress_series},
            "equipment": {"dates": equipment_days, "unit": "items", "series": equipment_series},
            "weather": {"dates": weather_days, "unit": "", "series": weather_series},
        },
        "provenance": provenance,
    }
