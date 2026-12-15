#!/usr/bin/env python3
"""PermitsByCounty ingest pipeline.

Flow (PHASE1-PLAN automation shape + SOP sections 4-5):
  pull (Socrata, paged) -> raw vault (exact responses + sha256 manifest)
  -> normalize (SOP standard schema, privacy rules enforced)
  -> QA gates 1-3 per record, gate 4 volume + gate 5 freshness per run
  -> load (SQLite twin of the D1 schema, upsert = re-pulls update, never dup)
  -> monthly aggregates rebuild -> run report (JSON + MD)

Usage:
  python3 pipeline.py --registry chicago-cook-il --since 2025-10-17
"""
import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone, date

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.dirname(HERE)
REPO = os.path.dirname(ENGINE)
sys.path.insert(0, HERE)

import socrata
import carto
import ckan
import arcgis
import normalize as nz
import qa


def utcnow():
    return datetime.now(timezone.utc)


def load_registry(name):
    with open(os.path.join(ENGINE, "registry", f"{name}.json")) as fh:
        return json.load(fh)


def open_db():
    db_path = os.path.join(ENGINE, "data", "permits.db")
    con = sqlite3.connect(db_path)
    with open(os.path.join(REPO, "db", "schema.sql")) as fh:
        con.executescript(fh.read())
    with open(os.path.join(REPO, "db", "schema_v2_permits.sql")) as fh:
        con.executescript(fh.read())
    return con


def ensure_county_source(con, reg):
    con.execute(
        "INSERT INTO counties (state, county_name, slug, wave, status) VALUES (?,?,?,?,?) "
        "ON CONFLICT(slug) DO UPDATE SET status="
        "CASE WHEN counties.status='live' THEN 'live' ELSE 'onboarding' END",
        (reg["state"], reg["county"], reg["county_slug"], reg["wave"], "onboarding"))
    county_id = con.execute("SELECT id FROM counties WHERE slug=?",
                            (reg["county_slug"],)).fetchone()[0]
    con.execute(
        "INSERT INTO data_sources (county_id, source_name, source_url, source_type, license_note) "
        "SELECT ?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM data_sources WHERE county_id=? AND source_name=?)",
        (county_id, reg["source_name"], reg["source_url"], reg["source_type"],
         reg["terms_status"], county_id, reg["source_name"]))
    source_id = con.execute("SELECT id FROM data_sources WHERE county_id=? AND source_name=?",
                            (county_id, reg["source_name"])).fetchone()[0]
    return county_id, source_id


def rebuild_aggregates(con, county_id):
    con.execute("DELETE FROM monthly_aggregates WHERE county_id=?", (county_id,))
    rows = con.execute(
        "SELECT substr(issue_date,1,7) ym, trade, COUNT(*), COALESCE(SUM(valuation),0) "
        "FROM permits WHERE county_id=? AND issue_date IS NOT NULL GROUP BY ym, trade",
        (county_id,)).fetchall()
    totals = {}
    for ym, trade, n, val in rows:
        con.execute("INSERT INTO monthly_aggregates (county_id, year_month, trade, permit_count, total_valuation) "
                    "VALUES (?,?,?,?,?)", (county_id, ym, trade, n, val))
        t = totals.setdefault(ym, [0, 0.0])
        t[0] += n
        t[1] += val
    for ym, (n, val) in totals.items():
        con.execute("INSERT INTO monthly_aggregates (county_id, year_month, trade, permit_count, total_valuation) "
                    "VALUES (?,?,NULL,?,?)", (county_id, ym, n, val))
    return len(totals)


# Fields whose agreement inside a collapsed event the collapse asserts and
# counts (registry dedupe_rule evidence, re-measured on every run).
COLLAPSE_AGREEMENT_FIELDS = ("issued_date", "borough", "estimated_job_costs",
                             "applicant_business_name", "permit_status",
                             "job_description", "work_permit")


def collapse_event_stream(stream, cfg):
    """Merge raw rows into issuance events (registry collapse_events).

    NYC DOB NOW's grain is one row per work type an issuance covers; one
    published permit = one (job_filing_number, tracking_number) event. The
    merge keeps the first row's fields, collects the event's work types in
    `_work_types`, counts any disagreement on the asserted fields, and —
    for the 'latest_event_per_job_filing' valuation rule — marks exactly
    one event per job filing with `_valuation_event` (the filing's latest
    issuance in the window), because the feed restates the filing's
    estimated cost on every one of its issuances.

    Cincinnati's grain is one row per work COMPONENT a permit covers;
    its registry sets `component_field` (plus optional
    `component_type_field` / `component_cost_field`), and each merged
    event then also carries `_components`: one {label, type, cost} dict
    per component row, in pull order. Its 'sum_components' valuation rule
    is applied by the normalizer (each component states its own slice of
    the permit's estimated cost; the permit's value is their sum).
    Agreement fields default to the NYC list; a registry may override
    them with `agreement_fields`. Registries without collapse_events
    never reach this function.
    """
    key_fields = cfg["key"]
    agree_fields = cfg.get("agreement_fields") or COLLAPSE_AGREEMENT_FIELDS
    comp_field = cfg.get("component_field")
    groups, order = {}, []
    disagreements = Counter()
    for raw, ref in stream:
        key = tuple(raw.get(f) for f in key_fields)
        if key not in groups:
            merged = dict(raw)
            merged["_work_types"] = []
            if comp_field:
                merged["_components"] = []
            groups[key] = (merged, ref)
            order.append(key)
        merged, _ = groups[key]
        wt = raw.get("work_type")
        if wt and wt not in merged["_work_types"]:
            merged["_work_types"].append(wt)
        if comp_field:
            merged["_components"].append({
                "label": raw.get(comp_field),
                "type": raw.get(cfg["component_type_field"]) if cfg.get("component_type_field") else None,
                "cost": raw.get(cfg["component_cost_field"]) if cfg.get("component_cost_field") else None,
            })
        for f in agree_fields:
            if raw.get(f) != merged.get(f):
                disagreements[f] += 1
    events = [groups[k] for k in order]
    stats = {"raw_rows": len(stream), "events": len(events),
             "field_disagreements": dict(disagreements)}
    if cfg.get("valuation") == "latest_event_per_job_filing":
        by_job = {}
        for merged, _ref in events:
            by_job.setdefault(merged.get("job_filing_number"), []).append(merged)
        multi = 0
        for evs in by_job.values():
            evs.sort(key=lambda m: (m.get("issued_date") or "",
                                    str(m.get("tracking_number"))))
            for m in evs:
                m["_valuation_event"] = False
            evs[-1]["_valuation_event"] = True
            multi += len(evs) > 1
        stats["job_filings"] = len(by_job)
        stats["multi_event_filings"] = multi
    return events, stats


def _clean_str(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def apply_fingerprint_identity(stream, reg):
    """FINGERPRINT-ONLY substitute identities for NYC DOB NOW collapsed
    events (Amam-approved 2026-11-27; the full rule + audit evidence live
    in the NYC registries' dedupe_rule / fingerprint_identity_rule_
    2026_11_27).

    A collapsed event whose ONLY identity defect is the feed's placeholder
    pair (job_filing_number 'Permit is no' + work_permit 'Permit is not
    yet issued') may be admitted under a substitute identity namespaced to
    that fingerprint, keyed by its tracking_number:
    'PERMITNO-<tracking_number>' — stable across refreshes, so the event
    dedupes/updates nightly like any real identity.

    tracking_number is NOT an identity in general — the 2026-11-27 audit
    measured within-borough collisions (Kings 10 / Queens 3 / Bronx 1
    tracking numbers each serving 2 unrelated events) — so the guard is
    part of the rule, re-run on every pull: the substitute is granted
    only when the event's tracking_number serves exactly ONE event in
    this borough's current pull. If it ever serves 2+, the annotation is
    withheld, the normalizer holds the event (blocking the county exactly
    as before this rule), and the refusal is returned for loud logging.
    There is no silent fallback.

    Annotates admitted events in place with `_fingerprint_identity`.
    Returns (admitted_tracking_numbers, guard_tripped_lines).
    """
    counts = Counter()
    for raw, _ref in stream:
        t = _clean_str(raw.get("tracking_number"))
        if t:
            counts[t] += 1
    admitted, tripped = [], []
    for raw, _ref in stream:
        if (_clean_str(raw.get("job_filing_number")) == nz.NYC_PLACEHOLDER_JOB
                and _clean_str(raw.get("work_permit")) == nz.NYC_PLACEHOLDER_PERMIT):
            t = _clean_str(raw.get("tracking_number"))
            k = counts.get(t, 0) if t else 0
            if t and k == 1:
                raw["_fingerprint_identity"] = f"PERMITNO-{t}"
                admitted.append(t)
            else:
                tripped.append(
                    f"FINGERPRINT-GUARD-TRIPPED: {reg['county']} tracking {t} "
                    f"now serves {k} events — substitute identity refused")
    return admitted, tripped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", required=True)
    ap.add_argument("--since", required=True, help="window field >= this ISO date")
    ap.add_argument("--field", default="application_start_date",
                    choices=["application_start_date", "applieddate", "issue_date", "issued_date",
                             "issueddate", "permitissuedate", "DATE ISSUED", "File_Date", "issued",
                             "issue_permit_date", "ISSUED_DATE", "issuedDateTime", "ISSUED_DT",
                             "ISSUE_DATE", "date_opened"],
                    help="date field the backfill window is keyed on "
                         "(field name is per-source, from the registry field_map)")
    args = ap.parse_args()

    reg = load_registry(args.registry)
    normalizer = nz.NORMALIZERS[args.registry]
    run_stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    pull_date = utcnow().date()
    report = {"registry": args.registry, "run_stamp": run_stamp, "since": args.since}

    # Gate 5 (freshness) input: dataset-level update stamp from the source itself.
    # Carto registries expose no dataset-level stamp through their SQL API;
    # their freshness measure is the freshest watermark value in the table
    # (registry freshness_stamp_field — see carto.py).
    import urllib.parse
    domain = urllib.parse.urlparse(reg["api_base"]).hostname
    if reg["source_type"] == "carto":
        ds_name = reg["dataset_id"]
        stamp_iso = carto.dataset_updated_at(reg["api_base"], reg["carto_table"],
                                             reg["freshness_stamp_field"])
        updated_dt = datetime.fromisoformat(str(stamp_iso).replace("Z", "+00:00"))
    elif reg["source_type"] == "ckan":
        # CKAN registries stamp freshness from the datastore resource's own
        # last_modified (package_show) — see ckan.py.
        ds_name = reg["dataset_id"]
        stamp_iso = ckan.dataset_updated_at(reg["api_base"], reg["dataset_id"],
                                            reg["resource_id"])
        updated_dt = datetime.fromisoformat(str(stamp_iso).replace("Z", "+00:00"))
    elif reg["source_type"] == "arcgis":
        # ArcGIS registries stamp freshness from the layer's own
        # editingInfo.dataLastEditDate — see arcgis.py.
        ds_name = reg["dataset_id"]
        updated_dt, _layer_name = arcgis.dataset_updated_at(
            reg["api_base"], reg["arcgis_layer"],
            freshness_stamp_field=reg.get("freshness_stamp_field"),
            freshness_stamp_where=reg.get("freshness_stamp_where"))
    else:
        updated_epoch, ds_name = socrata.dataset_updated_at(domain, reg["dataset_id"])
        updated_dt = datetime.fromtimestamp(updated_epoch, timezone.utc)
    age_h = (utcnow() - updated_dt).total_seconds() / 3600
    report["source_dataset"] = ds_name
    report["source_updated_at"] = updated_dt.isoformat()
    report["source_age_hours"] = round(age_h, 1)
    report["gate5_freshness"] = "PASS" if age_h <= reg["qa_thresholds"]["freshness_max_age_hours"] else "STALE"

    # Pull -> vault. Pre-pull count is the integrity baseline for gate 4:
    # what we haul must match what the source says exists for this window.
    vault_dir = os.path.join(ENGINE, "data", "vault", args.registry,
                             f"backfill-{args.field}-{args.since}")
    # Registry ckan_window_field_sql: a CKAN registry whose date column is a
    # quoted, space-bearing TEXT field (San Antonio's "DATE ISSUED", plain
    # ISO date strings) supplies its own window predicate fragment; the
    # comparison is then a plain date-string comparison, not a timestamp.
    if reg.get("window_where_sql"):
        # A registry may supply the full window predicate with a {since}
        # placeholder (ArcGIS: TIMESTAMP literals, not Socrata strings).
        where = reg["window_where_sql"].format(since=args.since)
    elif reg.get("ckan_window_field_sql"):
        where = f"{reg['ckan_window_field_sql']} >= '{args.since}'"
    else:
        where = f"{args.field} >= '{args.since}T00:00:00'"
    # Registry pull_where_extra: an additional row restriction that is part
    # of the source's identity rules — e.g. San Francisco's pull is limited
    # to each permit's primary-address record (registry dedupe_rule). The
    # expected-count baseline below is computed on the identical where, so
    # gate 4 still compares like with like.
    if reg.get("pull_where_extra"):
        where += f" AND {reg['pull_where_extra']}"
        report["pull_where_extra"] = reg["pull_where_extra"]
    report["window_field"] = args.field
    if reg["source_type"] == "carto":
        report["expected_pull_count"] = carto.count_where(reg["api_base"],
                                                          reg["carto_table"], where)
    elif reg["source_type"] == "arcgis":
        report["expected_pull_count"] = arcgis.count_where(reg["api_base"],
                                                           reg["arcgis_layer"], where)
    elif reg["source_type"] == "ckan":
        report["expected_pull_count"] = ckan.count_where(reg["api_base"],
                                                         reg["resource_id"], where)
    else:
        report["expected_pull_count"] = socrata.count_where(reg["api_base"], where)
    # Paging order keys on the source's uniqueness field (registry
    # order_tiebreak): Chicago has a numeric id; Austin has no id column —
    # its unique key is permit_number. pull_select (when the registry
    # defines one) restricts requested columns (see socrata.pull_window).
    order = f"{args.field}, {reg.get('order_tiebreak', 'id')}"
    # Registry order_sql: a registry may supply the full ORDER BY fragment
    # (San Antonio: quoted identifiers, and the within-permit tiebreak on
    # DATE SUBMITTED makes the collapse's representative row the permit's
    # earliest submission).
    if reg.get("order_sql"):
        order = reg["order_sql"]
    if reg["source_type"] == "carto":
        manifest = carto.pull_window(reg["api_base"], reg["carto_table"],
                                     reg["pull_select"], where, order,
                                     vault_dir, run_stamp)
    elif reg["source_type"] == "arcgis":
        manifest = arcgis.pull_window(reg["api_base"], reg["arcgis_layer"],
                                      reg["pull_select"], where, order,
                                      vault_dir, run_stamp)
    elif reg["source_type"] == "ckan":
        manifest = ckan.pull_window(reg["api_base"], reg["resource_id"],
                                    reg["pull_select"], where, order,
                                    vault_dir, run_stamp)
    else:
        manifest = socrata.pull_window(reg["api_base"], where,
                                       order, vault_dir, run_stamp,
                                       select=reg.get("pull_select"))
    report["pulled_rows"] = manifest["total_rows"]
    report["vault_pages"] = len(manifest["pages"])

    # Normalize from the vault files (never straight from the wire).
    # Registries with collapse_events (NYC) first merge their pulled rows
    # into issuance events; every other registry passes rows through as-is.
    stream = []
    for page in manifest["pages"]:
        with open(os.path.join(vault_dir, page["file"])) as fh:
            payload = json.load(fh)
        if isinstance(payload, dict) and "rows" in payload:
            rows = payload["rows"]  # Carto envelope
        elif isinstance(payload, dict) and isinstance(payload.get("result"), dict):
            rows = payload["result"]["records"]  # CKAN envelope
        elif isinstance(payload, dict) and "features" in payload:
            rows = [f.get("attributes", {}) for f in payload["features"]]  # ArcGIS envelope
        else:
            rows = payload  # Socrata: the body is the row array itself
        ref = f"{os.path.basename(vault_dir)}/{page['file']}"
        for raw in rows:
            stream.append((raw, ref))
    if reg.get("collapse_events"):
        stream, collapse_stats = collapse_event_stream(stream, reg["collapse_events"])
        report["collapse"] = collapse_stats
        print(f"collapse: {collapse_stats}")
    # FINGERPRINT-ONLY substitute identities (NYC; see
    # apply_fingerprint_identity). Counted separately in every run report
    # as FINGERPRINT-IDENTITY — never merged silently into normal counts.
    report["fingerprint_identity"] = 0
    report["fingerprint_guard_tripped"] = []
    if reg.get("collapse_events"):
        fp_admitted, fp_tripped = apply_fingerprint_identity(stream, reg)
        report["fingerprint_identity"] = len(fp_admitted)
        report["fingerprint_guard_tripped"] = fp_tripped
        for line in fp_tripped:
            print(line)
        if fp_admitted:
            print(f"FINGERPRINT-IDENTITY: {len(fp_admitted)}")
    accepted, held, seen = [], [], set()
    dupes = 0
    raw_total = manifest["total_rows"]  # raw rows; accepted/held count events when collapsed
    for raw, raw_ref in stream:
        rec = normalizer(raw, reg)
        if rec is None:
            held.append({"id": None, "reasons": ["normalize: missing source id"]})
            continue
        if rec["source_record_id"] in seen:  # Gate 2, in-batch
            dupes += 1
            continue
        seen.add(rec["source_record_id"])
        rec["raw_ref"] = raw_ref
        reasons = qa.check_record(rec, pull_date,
                                  reg["qa_thresholds"].get("valuation_max_plausible_usd",
                                                           qa.MAX_VALUATION_DEFAULT))
        if reasons:
            held.append({"id": rec["source_record_id"], "reasons": reasons})
        else:
            accepted.append(rec)
    report["raw_rows_read"] = raw_total
    report["duplicate_rows_in_batch"] = dupes
    report["accepted"] = len(accepted)
    report["held"] = len(held)
    report["hold_reasons"] = dict(Counter(r for h in held for r in h["reasons"]))
    report["held_sample"] = held[:25]

    # Gate 4 (volume anomaly): (a) count-match — pulled rows must equal the
    # source's own count for the identical window (small drift allowed for
    # records arriving mid-pull); (b) registry baseline when one is configured
    # for this window field. Either failure = HELD, aggregates not rebuilt.
    exp = report["expected_pull_count"]
    drift = abs(manifest["total_rows"] - exp)
    count_ok = drift <= max(10, 0.01 * exp)
    report["gate4_volume"] = {"count_match": {"expected": exp, "pulled": manifest["total_rows"],
                                              "drift": drift, "verdict": "PASS" if count_ok else "HELD"}}
    base_ok = True
    if args.field in ("application_start_date", "applieddate", "issue_date", "issued_date", "issueddate", "permitissuedate", "DATE ISSUED", "File_Date", "issued", "issue_permit_date", "ISSUED_DATE", "issuedDateTime", "ISSUED_DT", "ISSUE_DATE", "issued", "date_opened"):
        expected = reg["qa_thresholds"].get("backfill_expected_volume_12mo")
        if expected:
            tol = reg["qa_thresholds"].get("backfill_volume_tolerance", 0.25)
            # The registry baseline is a 12-month volume, but the pull window
            # grows past 12 months as a county ages (the window runs from the
            # onboarding --since date to today). Scale the baseline by the
            # window length so the comparison stays like-with-like; an
            # unscaled baseline false-HELD Cook at +25.2% when its true
            # overage was +7.9% (Amam-approved fix, 2026-12-15).
            try:
                window_days = (pull_date - datetime.strptime(
                    args.since, "%Y-%m-%d").date()).days
            except ValueError:
                window_days = 0
            scaled = expected * (window_days / 365.25) if window_days > 0 else expected
            base_ok = scaled * (1 - tol) <= manifest["total_rows"] <= scaled * (1 + tol)
            report["gate4_volume"]["baseline"] = {"expected": expected,
                                                  "window_days": window_days,
                                                  "scaled_expected": round(scaled),
                                                  "tolerance": tol,
                                                  "verdict": "PASS" if base_ok else "HELD"}
    report["gate4_volume"]["verdict"] = "PASS" if (count_ok and base_ok) else "HELD"

    # Load (upsert: re-pulls update, never duplicate — Gate 2 at the DB).
    con = open_db()
    county_id, source_id = ensure_county_source(con, reg)
    pulled_at = utcnow().isoformat()
    cols = ["county_id", "source_id", "source_record_id", "permit_number", "address",
            "city", "county", "state", "zip", "permit_type", "trade", "category",
            "project_description", "valuation", "status", "status_source",
            "application_date", "issue_date", "source_updated_date", "contractor_name",
            "source_name", "source_url", "pulled_at", "raw_ref"]
    sql = (f"INSERT INTO permits ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
           "ON CONFLICT(county_id, source_record_id) DO UPDATE SET "
           "status=excluded.status, status_source=excluded.status_source, "
           "issue_date=excluded.issue_date, valuation=excluded.valuation, "
           "project_description=excluded.project_description, pulled_at=excluded.pulled_at")
    for rec in accepted:
        vals = [county_id, source_id] + [rec.get(c) for c in cols[2:-2]] + [pulled_at, rec["raw_ref"]]
        con.execute(sql, vals)
    months = 0
    if report["gate4_volume"]["verdict"] == "PASS":
        months = rebuild_aggregates(con, county_id)
    run_status = "ok" if report["gate4_volume"]["verdict"] != "HELD" else "held-volume"
    con.execute(
        "INSERT INTO ingest_runs (source_id, county_id, finished_at, status, record_count, note) "
        "VALUES (?,?,?, ?,?,?)",
        (source_id, county_id, pulled_at, run_status, len(accepted),
         f"backfill since {args.since}; held={len(held)}; gate5={report['gate5_freshness']}"))
    con.commit()
    report["db_counts"] = {
        "permits_total": con.execute("SELECT COUNT(*) FROM permits WHERE county_id=?",
                                     (county_id,)).fetchone()[0],
        "with_issue_date": con.execute("SELECT COUNT(*) FROM permits WHERE county_id=? AND issue_date IS NOT NULL",
                                       (county_id,)).fetchone()[0],
        "with_contractor": con.execute("SELECT COUNT(*) FROM permits WHERE county_id=? AND contractor_name IS NOT NULL",
                                       (county_id,)).fetchone()[0],
        "aggregate_months": months,
        "trade_breakdown": con.execute("SELECT trade, COUNT(*) FROM permits WHERE county_id=? "
                                       "GROUP BY trade ORDER BY 2 DESC", (county_id,)).fetchall(),
        "top_valuations": con.execute("SELECT permit_number, valuation, trade, substr(project_description,1,80) "
                                       "FROM permits WHERE county_id=? AND valuation IS NOT NULL "
                                       "ORDER BY valuation DESC LIMIT 5", (county_id,)).fetchall(),
    }
    con.close()

    out_dir = os.path.join(ENGINE, "data", "reports")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"{args.registry}-backfill-{args.since}-{run_stamp}.json")
    with open(out_path, "w") as fh:
        json.dump(report, fh, indent=1, default=str)
    print(json.dumps({k: report[k] for k in ("pulled_rows", "accepted", "held", "hold_reasons",
                                             "gate5_freshness", "fingerprint_identity",
                                             "fingerprint_guard_tripped")}, indent=1, default=str))
    print("gate4:", report["gate4_volume"])
    print("db:", json.dumps(report["db_counts"], default=str)[:800])
    print("report:", out_path)


if __name__ == "__main__":
    main()
