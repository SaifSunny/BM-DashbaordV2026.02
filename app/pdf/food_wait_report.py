import io
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
from flask import Blueprint, request, send_file, jsonify
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (
    SimpleDocTemplate,
    Table,
    TableStyle,
    Paragraph,
    Spacer,
    PageBreak,
)

pdf_bp = Blueprint("pdf_reports", __name__)


# ---------------------------------------------------------
# CONSTANTS
# ---------------------------------------------------------

DEFAULT_CONNECT_TIMEOUT = 10
DEFAULT_READ_TIMEOUT = 300
DEFAULT_MAX_WORKERS = 8
SERVICE_SORT_ORDER = ["Breakfast", "Brunch", "Lunch", "Dinner"]

REPORT_CONFIGS = {
    "food": {
        "title": "Food Wait & Late Orders Report",
        "filename_prefix": "food_wait_late_orders",
        "base_api_url": "http://127.0.0.1:5000/backend/food_wait_and_late_orders",
        "category_default": "food",
        "late_root_key": "count_late_food_orders",
        "wait_key": "food_wait",
        "require_category": True,
        "overall_summary_headers": ["Total Orders", "Late Orders", "Late %"],
        "combined_service_title": "Combined Service Summary",
        "combined_daily_title": "Combined Daily Wait Data",
        "restaurant_daily_title": "Daily Wait Data",
        "details_title": "Late Order Details",
        "details_headers": ["Date", "Day", "Service", "Table", "Item", "Item Group", "Wait (min)"],
    },
    "drinks": {
        "title": "Drinks Wait & Late Orders Report",
        "filename_prefix": "drinks_wait_late_orders",
        "base_api_url": "http://127.0.0.1:5000/backend/drinks_wait_and_late_orders",
        "category_default": "drinks",
        "late_root_key": "count_late_drinks_orders",
        "wait_key": "drinks_wait",
        "require_category": True,
        "overall_summary_headers": ["Total Orders", "Late Orders", "Late %"],
        "combined_service_title": "Combined Service Summary",
        "combined_daily_title": "Combined Daily Wait Data",
        "restaurant_daily_title": "Daily Wait Data",
        "details_title": "Late Order Details",
        "details_headers": ["Date", "Day", "Service", "Table", "Item", "Item Group", "Wait (min)"],
    },
    "allergy": {
        "title": "Allergy Report",
        "filename_prefix": "allergy_report",
        "base_api_url": "http://127.0.0.1:5000/backend/allergy_mix",
        "category_default": None,
        "late_root_key": None,
        "wait_key": None,
        "require_category": False,
        "overall_summary_headers": ["Total Allergy Count", "Total Restaurants", "Total Days"],
        "combined_service_title": "Combined Service Summary",
        "combined_daily_title": "Combined Daily Allergy Data",
        "restaurant_daily_title": "Daily Allergy Data",
    },
}


# ---------------------------------------------------------
# BASIC HELPERS
# ---------------------------------------------------------

def safe_str(value):
    if value is None or value == "":
        return "-"
    return str(value)


def safe_num(value, decimals=2):
    if value is None or value == "":
        return "-"
    try:
        return f"{float(value):,.{decimals}f}"
    except Exception:
        return safe_str(value)


def safe_int(value):
    try:
        return int(value or 0)
    except Exception:
        return 0


def safe_float(value):
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def format_business_date(value):
    if not value:
        return "-"
    s = str(value)
    if len(s) == 8 and s.isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    return s


def chunk_rows(rows, chunk_size):
    for i in range(0, len(rows), chunk_size):
        yield rows[i:i + chunk_size]


def service_sort_key(service_name):
    name = safe_str(service_name)
    try:
        return (SERVICE_SORT_ORDER.index(name), name.lower())
    except ValueError:
        return (999, name.lower())


def normalize_restaurants_mapping(raw_mapping):
    """
    Returns normalized mapping of restaurant_name -> restaurant_guid.
    Supports either:
      - {"Restaurant Name": "guid"}
      - {"guid": "Restaurant Name"}
    """
    if not isinstance(raw_mapping, dict):
        return {}

    def guid_like(x):
        return isinstance(x, str) and len(x) >= 30 and x.count("-") >= 4

    keys = list(raw_mapping.keys())
    vals = list(raw_mapping.values())

    keys_are_guids = sum(1 for x in keys if guid_like(x)) >= max(1, len(keys) // 2) if keys else False
    vals_are_guids = sum(1 for x in vals if guid_like(x)) >= max(1, len(vals) // 2) if vals else False

    if keys_are_guids and not vals_are_guids:
        return {str(v): str(k) for k, v in raw_mapping.items()}

    return {str(k): str(v) for k, v in raw_mapping.items()}


def load_restaurants_from_env():
    raw = os.getenv("RESTAURANTS", "{}")
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = {}
    return normalize_restaurants_mapping(parsed)


def calculate_total_days(startdate, enddate, fallback_value=0):
    try:
        d1 = datetime.strptime(startdate, "%Y-%m-%d")
        d2 = datetime.strptime(enddate, "%Y-%m-%d")
        return max((d2 - d1).days + 1, 0)
    except Exception:
        return safe_int(fallback_value)


# ---------------------------------------------------------
# TABLE HELPERS
# ---------------------------------------------------------

def build_table(
    table_data,
    col_widths=None,
    font_size=8,
    header_bg=colors.HexColor("#374151"),
    extra_styles=None,
):
    table = Table(table_data, colWidths=col_widths, repeatRows=1)

    styles = [
        ("BACKGROUND", (0, 0), (-1, 0), header_bg),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), font_size),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#F9FAFB")]),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]

    if extra_styles:
        styles.extend(extra_styles)

    table.setStyle(TableStyle(styles))
    return table


def build_grouped_date_table(
    headers,
    rows,
    col_widths=None,
    font_size=8,
    date_col_idx=0,
    header_bg=colors.HexColor("#374151"),
):
    """
    Builds a table where consecutive identical date cells are merged vertically.
    Assumes rows are already sorted by date.
    """
    table_data = [headers] + rows
    extra_styles = []

    if rows:
        start_row = 1
        current_value = rows[0][date_col_idx]

        for i in range(1, len(rows) + 1):
            is_break = i == len(rows) or rows[i][date_col_idx] != current_value
            if is_break:
                end_row = i
                if end_row - 1 > start_row:
                    extra_styles.append(("SPAN", (date_col_idx, start_row), (date_col_idx, end_row - 1)))
                if i < len(rows):
                    start_row = i + 1
                    current_value = rows[i][date_col_idx]

    return build_table(
        table_data=table_data,
        col_widths=col_widths,
        font_size=font_size,
        header_bg=header_bg,
        extra_styles=extra_styles,
    )


def add_table_with_chunks(
    elements,
    title,
    headers,
    rows,
    col_widths=None,
    chunk_size=30,
    styles=None,
    page_break_between_chunks=False,
    merge_date_cells=False,
    date_col_idx=0,
):
    if styles is None:
        styles = getSampleStyleSheet()

    elements.append(Paragraph(title, styles["Heading2"]))
    elements.append(Spacer(1, 0.2 * cm))

    if not rows:
        elements.append(Paragraph("No data available.", styles["BodyText"]))
        elements.append(Spacer(1, 0.4 * cm))
        return

    row_chunks = list(chunk_rows(rows, chunk_size))

    for idx, chunk in enumerate(row_chunks):
        if merge_date_cells:
            table = build_grouped_date_table(
                headers=headers,
                rows=chunk,
                col_widths=col_widths,
                font_size=8,
                date_col_idx=date_col_idx,
            )
        else:
            table = build_table(
                table_data=[headers] + chunk,
                col_widths=col_widths,
                font_size=8,
            )

        elements.append(table)
        elements.append(Spacer(1, 0.35 * cm))

        if page_break_between_chunks and idx < len(row_chunks) - 1:
            elements.append(PageBreak())


# ---------------------------------------------------------
# API HELPERS
# ---------------------------------------------------------

def build_api_url(base_url, restaurant_guid, startdate, enddate, category=None):
    url = (
        f"{base_url}"
        f"?restaurant_guid={restaurant_guid}"
        f"&startdate={startdate}"
        f"&enddate={enddate}"
    )
    if category:
        url += f"&category={category}"
    return url


def validate_payload(payload, report_type):
    config = REPORT_CONFIGS[report_type]

    if not isinstance(payload, dict):
        raise ValueError("API response is not a JSON object.")

    if payload.get("status") != "success":
        raise ValueError(f"API returned non-success status: {payload.get('status')}")

    if report_type in ("food", "drinks"):
        if config["late_root_key"] not in payload:
            raise KeyError(f"Missing '{config['late_root_key']}' in API response.")

    if "intervals" not in payload:
        raise KeyError("Missing 'intervals' in API response.")

    return payload


def fetch_single_restaurant_payload(report_type, base_url, restaurant_name, restaurant_guid, startdate, enddate, category=None):
    api_url = build_api_url(
        base_url=base_url,
        restaurant_guid=restaurant_guid,
        startdate=startdate,
        enddate=enddate,
        category=category,
    )
    response = requests.get(
        api_url,
        timeout=(DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT),
    )
    response.raise_for_status()
    payload = validate_payload(response.json(), report_type=report_type)

    return {
        "restaurant_name": restaurant_name,
        "restaurant_guid": restaurant_guid,
        "api_url": api_url,
        "payload": payload,
    }


def fetch_all_restaurants_parallel(report_type, base_url, restaurants_map, startdate, enddate, category=None):
    results = {}
    failures = {}

    if not restaurants_map:
        raise ValueError("No restaurants found in RESTAURANTS environment variable.")

    max_workers = min(DEFAULT_MAX_WORKERS, max(1, len(restaurants_map)))

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {
            executor.submit(
                fetch_single_restaurant_payload,
                report_type,
                base_url,
                restaurant_name,
                restaurant_guid,
                startdate,
                enddate,
                category,
            ): (restaurant_name, restaurant_guid)
            for restaurant_name, restaurant_guid in restaurants_map.items()
        }

        for future in as_completed(future_map):
            restaurant_name, restaurant_guid = future_map[future]
            try:
                results[restaurant_name] = future.result()
            except Exception as e:
                failures[restaurant_name] = {
                    "restaurant_guid": restaurant_guid,
                    "error": str(e),
                    "api_url": build_api_url(base_url, restaurant_guid, startdate, enddate, category),
                }

    return results, failures


# ---------------------------------------------------------
# FOOD / DRINKS HELPERS
# ---------------------------------------------------------

def extract_single_restaurant_late_block(payload, report_type, fallback_name, fallback_guid):
    config = REPORT_CONFIGS[report_type]
    report_data = payload.get(config["late_root_key"], {}) or {}
    restaurants = report_data.get("restaurants", {}) or {}

    if restaurants:
        restaurant_name = sorted(restaurants.keys())[0]
        restaurant_block = restaurants[restaurant_name] or {}
        if not restaurant_block.get("restaurant_guid"):
            restaurant_block["restaurant_guid"] = fallback_guid
        return restaurant_name, restaurant_block

    combined = report_data.get("combined", {}) or {}
    restaurant_block = {
        "restaurant_guid": fallback_guid,
        "summary": combined.get("summary", {}) or {},
        "by_service": combined.get("by_service", {}) or {},
        "late_details_all": combined.get("late_details_all", []) or [],
    }
    return fallback_name, restaurant_block


def extract_single_restaurant_day_services_wait(payload, fallback_name):
    day_block = ((payload.get("intervals", {}) or {}).get("day", {}) or {})
    restaurants = day_block.get("restaurants", {}) or {}

    if restaurants:
        restaurant_name = sorted(restaurants.keys())[0]
        services = ((restaurants.get(restaurant_name) or {}).get("services", {}) or {})
        return restaurant_name, services

    combined_services = ((day_block.get("combined", {}) or {}).get("services", {}) or {})
    return fallback_name, combined_services


def aggregate_combined_late(restaurants_late_map, wait_key):
    combined_by_service = {}
    combined_late_details = []
    combined_total_orders = 0
    combined_late_orders = 0

    for _restaurant_name, rdata in (restaurants_late_map or {}).items():
        summary = rdata.get("summary", {}) or {}
        combined_total_orders += safe_int(summary.get("total_orders"))
        combined_late_orders += safe_int(summary.get("late_orders"))
        combined_late_details.extend(rdata.get("late_details_all", []) or [])

        for service_name, sdata in (rdata.get("by_service", {}) or {}).items():
            counts = sdata.get("counts", {}) or {}
            wait_data = sdata.get(wait_key, {}) or {}

            if service_name not in combined_by_service:
                combined_by_service[service_name] = {
                    "serviceOpenTime": sdata.get("serviceOpenTime"),
                    "serviceCloseTime": sdata.get("serviceCloseTime"),
                    "late_threshold_minutes": sdata.get("late_threshold_minutes"),
                    "counts": {
                        "total_orders": 0,
                        "late_orders": 0,
                        "late_pct": 0.0,
                    },
                    wait_key: {
                        "late_avg_minutes": None,
                    },
                    "_late_wait_sum": 0.0,
                    "_late_wait_count": 0,
                }

            total_orders = safe_int(counts.get("total_orders"))
            late_orders = safe_int(counts.get("late_orders"))
            late_avg = wait_data.get("late_avg_minutes")

            combined_by_service[service_name]["counts"]["total_orders"] += total_orders
            combined_by_service[service_name]["counts"]["late_orders"] += late_orders

            if late_avg is not None and late_orders > 0:
                combined_by_service[service_name]["_late_wait_sum"] += safe_float(late_avg) * late_orders
                combined_by_service[service_name]["_late_wait_count"] += late_orders

        # keep first non-empty open/close/threshold if earlier one missing
        for service_name, sdata in (rdata.get("by_service", {}) or {}).items():
            existing = combined_by_service.get(service_name, {})
            if existing and not existing.get("serviceOpenTime") and sdata.get("serviceOpenTime"):
                existing["serviceOpenTime"] = sdata.get("serviceOpenTime")
            if existing and not existing.get("serviceCloseTime") and sdata.get("serviceCloseTime"):
                existing["serviceCloseTime"] = sdata.get("serviceCloseTime")
            if existing and not existing.get("late_threshold_minutes") and sdata.get("late_threshold_minutes"):
                existing["late_threshold_minutes"] = sdata.get("late_threshold_minutes")

    for service_name, sdata in combined_by_service.items():
        total_orders = safe_int(sdata["counts"]["total_orders"])
        late_orders = safe_int(sdata["counts"]["late_orders"])

        sdata["counts"]["late_pct"] = round((late_orders / total_orders) * 100.0, 2) if total_orders else 0.0

        if sdata["_late_wait_count"] > 0:
            sdata[wait_key]["late_avg_minutes"] = round(
                sdata["_late_wait_sum"] / sdata["_late_wait_count"], 4
            )
        else:
            sdata[wait_key]["late_avg_minutes"] = None

        sdata.pop("_late_wait_sum", None)
        sdata.pop("_late_wait_count", None)

    combined_by_service = dict(sorted(combined_by_service.items(), key=lambda kv: service_sort_key(kv[0])))

    combined_summary = {
        "total_orders": combined_total_orders,
        "late_orders": combined_late_orders,
        "late_pct": round((combined_late_orders / combined_total_orders) * 100.0, 2) if combined_total_orders else 0.0,
    }

    return {
        "summary": combined_summary,
        "by_service": combined_by_service,
        "late_details_all": combined_late_details,
    }


def aggregate_combined_day_services_wait(restaurant_day_services_map, wait_key):
    aggregated = {}

    for _restaurant_name, services_map in (restaurant_day_services_map or {}).items():
        for service_name, sdata in (services_map or {}).items():
            if str(service_name).strip().lower() == "whole day":
                continue

            wait_data = (sdata.get(wait_key) or {})
            series_by_date = wait_data.get("series_by_date", {}) or {}

            for date_key, date_payload in series_by_date.items():
                total_stats = (date_payload or {}).get("TOTAL") or {}
                if not total_stats:
                    continue

                key = (service_name, date_key)
                if key not in aggregated:
                    aggregated[key] = {
                        "count": 0,
                        "total": 0.0,
                        "min": None,
                        "max": None,
                    }

                cnt = safe_int(total_stats.get("count"))
                tot = safe_float(total_stats.get("total"))
                mn = total_stats.get("min")
                mx = total_stats.get("max")

                aggregated[key]["count"] += cnt
                aggregated[key]["total"] += tot

                if mn is not None:
                    mnf = safe_float(mn)
                    if aggregated[key]["min"] is None or mnf < aggregated[key]["min"]:
                        aggregated[key]["min"] = mnf

                if mx is not None:
                    mxf = safe_float(mx)
                    if aggregated[key]["max"] is None or mxf > aggregated[key]["max"]:
                        aggregated[key]["max"] = mxf

    services_out = {}
    for (service_name, date_key), stats in aggregated.items():
        if service_name not in services_out:
            services_out[service_name] = {
                "bucket_minutes": None,
                wait_key: {
                    "total_count": 0,
                    "series_by_date": {},
                },
            }

        count_val = stats["count"]
        total_val = stats["total"]
        avg_val = (total_val / count_val) if count_val > 0 else None

        services_out[service_name][wait_key]["total_count"] += count_val
        services_out[service_name][wait_key]["series_by_date"].setdefault(date_key, {})
        services_out[service_name][wait_key]["series_by_date"][date_key]["TOTAL"] = {
            "count": count_val,
            "avg": round(avg_val, 2) if avg_val is not None else None,
            "min": round(stats["min"], 2) if stats["min"] is not None else None,
            "max": round(stats["max"], 2) if stats["max"] is not None else None,
        }

    return dict(sorted(services_out.items(), key=lambda kv: service_sort_key(kv[0])))


def build_restaurant_detail_rows(restaurant_data):
    detail_rows = []

    for row in (restaurant_data.get("late_details_all", []) or []):
        first_item = row.get("first_item", {}) or {}

        detail_rows.append([
            format_business_date(row.get("businessDate")),
            safe_str(row.get("businessDay")),
            safe_str(row.get("restaurantService")),
            safe_str(row.get("table")),
            safe_str(first_item.get("displayName")),
            safe_str(first_item.get("itemGroup")),
            safe_num(row.get("wait_minutes"), 2),
        ])

    detail_rows.sort(key=lambda x: (x[0], x[2], x[3], x[4]))
    return detail_rows


def build_day_rows_from_services_wait(services_map, wait_key):
    rows = []

    for service_name, sdata in (services_map or {}).items():
        if str(service_name).strip().lower() == "whole day":
            continue

        wait_data = (sdata.get(wait_key) or {})
        series_by_date = wait_data.get("series_by_date", {}) or {}

        for date_key in sorted(series_by_date.keys()):
            totals = (series_by_date.get(date_key) or {}).get("TOTAL") or {}
            if not totals:
                continue

            rows.append([
                safe_str(date_key),
                safe_str(service_name),
                safe_str(totals.get("count")),
                safe_num(totals.get("avg"), 2),
                safe_num(totals.get("min"), 2),
                safe_num(totals.get("max"), 2),
            ])

    rows.sort(key=lambda x: (x[0], service_sort_key(x[1])))
    return rows


# ---------------------------------------------------------
# ALLERGY HELPERS
# ---------------------------------------------------------

def extract_single_restaurant_day_services_allergy(payload, fallback_name):
    day_block = ((payload.get("intervals", {}) or {}).get("day", {}) or {})
    restaurants = day_block.get("restaurants", {}) or {}

    if restaurants:
        restaurant_name = sorted(restaurants.keys())[0]
        restaurant_block = restaurants.get(restaurant_name) or {}
        services = restaurant_block.get("services", {}) or {}
        total_allergy_count = safe_int(restaurant_block.get("total_allergy_count"))
        return restaurant_name, {
            "services": services,
            "total_allergy_count": total_allergy_count,
        }

    combined = day_block.get("combined", {}) or {}
    return fallback_name, {
        "services": combined.get("services", {}) or {},
        "total_allergy_count": safe_int(combined.get("total_allergy_count")),
    }


def aggregate_combined_day_services_allergy(restaurant_day_map):
    aggregated_services = {}
    combined_total_allergy_count = 0

    for _restaurant_name, restaurant_data in (restaurant_day_map or {}).items():
        combined_total_allergy_count += safe_int(restaurant_data.get("total_allergy_count"))

        services_map = restaurant_data.get("services", {}) or {}
        for service_name, sdata in services_map.items():
            if str(service_name).strip().lower() == "whole day":
                continue

            if service_name not in aggregated_services:
                aggregated_services[service_name] = {
                    "bucket_minutes": None,
                    "series_by_date": {},
                    "total_allergy_count": 0,
                }

            aggregated_services[service_name]["total_allergy_count"] += safe_int(sdata.get("total_allergy_count"))

            series_by_date = sdata.get("series_by_date", {}) or {}
            for date_key, date_payload in series_by_date.items():
                total_val = safe_int((date_payload or {}).get("TOTAL"))
                if date_key not in aggregated_services[service_name]["series_by_date"]:
                    aggregated_services[service_name]["series_by_date"][date_key] = {"TOTAL": 0}
                aggregated_services[service_name]["series_by_date"][date_key]["TOTAL"] += total_val

    ordered_services = dict(sorted(aggregated_services.items(), key=lambda kv: service_sort_key(kv[0])))

    return {
        "services": ordered_services,
        "total_allergy_count": combined_total_allergy_count,
    }


def build_day_rows_from_services_allergy(services_map):
    rows = []

    for service_name, sdata in (services_map or {}).items():
        if str(service_name).strip().lower() == "whole day":
            continue

        series_by_date = sdata.get("series_by_date", {}) or {}
        for date_key in sorted(series_by_date.keys()):
            total_val = safe_int((series_by_date.get(date_key) or {}).get("TOTAL"))
            rows.append([
                safe_str(date_key),
                safe_str(service_name),
                safe_str(total_val),
            ])

    rows.sort(key=lambda x: (x[0], service_sort_key(x[1])))
    return rows


def build_service_summary_rows_allergy(services_map):
    rows = []

    for service_name, sdata in sorted((services_map or {}).items(), key=lambda kv: service_sort_key(kv[0])):
        if str(service_name).strip().lower() == "whole day":
            continue

        rows.append([
            safe_str(service_name),
            safe_str(sdata.get("total_allergy_count")),
        ])

    return rows


def aggregate_top_counts_from_payloads(fetched_results, key_name, label_key):
    counts = {}

    for _restaurant_name, item in (fetched_results or {}).items():
        payload = item.get("payload", {}) or {}
        for row in payload.get(key_name, []) or []:
            label = safe_str(row.get(label_key))
            if label == "-":
                continue
            counts[label] = counts.get(label, 0) + safe_int(row.get("count"))

    sorted_rows = sorted(
        [{"label": k, "count": v} for k, v in counts.items()],
        key=lambda x: (-x["count"], x["label"].lower()),
    )
    return sorted_rows


# ---------------------------------------------------------
# GENERIC PDF SECTION HELPERS
# ---------------------------------------------------------

def add_failures_section(elements, failures, styles):
    if not failures:
        return

    failure_rows = []
    for restaurant_name, finfo in sorted(failures.items()):
        failure_rows.append([
            restaurant_name,
            safe_str(finfo.get("restaurant_guid")),
            safe_str(finfo.get("error")),
        ])

    add_table_with_chunks(
        elements=elements,
        title="Failed Restaurant Fetches",
        headers=["Restaurant", "Restaurant GUID", "Error"],
        rows=failure_rows,
        col_widths=[6 * cm, 7 * cm, 13 * cm],
        chunk_size=20,
        styles=styles,
        page_break_between_chunks=False,
        merge_date_cells=False,
    )


# ---------------------------------------------------------
# FOOD / DRINKS REPORT BUILDER
# ---------------------------------------------------------

def generate_wait_report(report_type):
    config = REPORT_CONFIGS[report_type]

    restaurant_guid = request.args.get("restaurant_guid", "all")
    startdate = request.args.get("startdate")
    enddate = request.args.get("enddate")
    category = request.args.get("category", config["category_default"])

    if not startdate or not enddate:
        return jsonify({
            "status": "error",
            "message": "startdate and enddate are required.",
        }), 400

    if str(restaurant_guid).strip().lower() != "all":
        return jsonify({
            "status": "error",
            "message": "This PDF endpoint currently expects restaurant_guid=all so it can fetch and aggregate all restaurants in parallel.",
        }), 400

    base_api_url = config["base_api_url"]
    restaurants_map = load_restaurants_from_env()

    try:
        fetched_results, failures = fetch_all_restaurants_parallel(
            report_type=report_type,
            base_url=base_api_url,
            restaurants_map=restaurants_map,
            startdate=startdate,
            enddate=enddate,
            category=category,
        )
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": f"Failed to start parallel restaurant fetch: {str(e)}",
            "base_api_url": base_api_url,
        }), 500

    if not fetched_results:
        return jsonify({
            "status": "error",
            "message": "All restaurant API calls failed.",
            "base_api_url": base_api_url,
            "failures": failures,
        }), 500

    restaurants_late_map = {}
    restaurants_day_services_map = {}
    sample_payload = None

    for requested_restaurant_name, item in fetched_results.items():
        payload = item["payload"]
        sample_payload = sample_payload or payload

        extracted_restaurant_name, late_block = extract_single_restaurant_late_block(
            payload=payload,
            report_type=report_type,
            fallback_name=requested_restaurant_name,
            fallback_guid=item["restaurant_guid"],
        )
        restaurants_late_map[extracted_restaurant_name] = late_block

        extracted_day_name, day_services = extract_single_restaurant_day_services_wait(
            payload=payload,
            fallback_name=extracted_restaurant_name,
        )
        restaurants_day_services_map[extracted_day_name] = day_services

    combined_late = aggregate_combined_late(
        restaurants_late_map=restaurants_late_map,
        wait_key=config["wait_key"],
    )
    combined_day_services = aggregate_combined_day_services_wait(
        restaurant_day_services_map=restaurants_day_services_map,
        wait_key=config["wait_key"],
    )

    overall_summary = combined_late.get("summary", {}) or {}
    combined_by_service = combined_late.get("by_service", {}) or {}
    top_summary = (sample_payload.get("summary", {}) if sample_payload else {}) or {}
    total_days = calculate_total_days(startdate, enddate, top_summary.get("total_days"))

    buffer = io.BytesIO()

    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=22,
        leftMargin=22,
        topMargin=22,
        bottomMargin=22,
    )

    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph(config["title"], styles["Title"]))
    elements.append(Spacer(1, 0.25 * cm))

    meta_rows = [
        ["Restaurant", "all"],
        ["Start Date", safe_str(startdate)],
        ["End Date", safe_str(enddate)],
        ["Category", safe_str(category)],
        ["Late Threshold (mins)", safe_str(top_summary.get("late_threshold_minutes"))],
        ["Total Restaurants Requested", safe_str(len(restaurants_map))],
        ["Total Restaurants Succeeded", safe_str(len(fetched_results))],
        ["Total Restaurants Failed", safe_str(len(failures))],
        ["Total Days", safe_str(total_days)],
    ]

    meta_table = build_table(
        [["Field", "Value"]] + meta_rows,
        col_widths=[6 * cm, 8 * cm],
        font_size=9,
    )
    elements.append(meta_table)
    elements.append(Spacer(1, 0.4 * cm))

    add_failures_section(elements, failures, styles)

    overall_rows = [[
        safe_str(overall_summary.get("total_orders")),
        safe_str(overall_summary.get("late_orders")),
        f"{safe_num(overall_summary.get('late_pct'), 2)}%",
    ]]

    add_table_with_chunks(
        elements=elements,
        title="Overall Summary",
        headers=config["overall_summary_headers"],
        rows=overall_rows,
        col_widths=[5 * cm, 5 * cm, 5 * cm],
        chunk_size=50,
        styles=styles,
        page_break_between_chunks=False,
        merge_date_cells=False,
    )

    combined_service_rows = []
    for service_name, sdata in combined_by_service.items():
        counts = sdata.get("counts", {}) or {}
        wait_data = sdata.get(config["wait_key"], {}) or {}

        combined_service_rows.append([
            service_name,
            safe_str(counts.get("total_orders")),
            safe_str(counts.get("late_orders")),
            f"{safe_num(counts.get('late_pct'), 2)}%",
            safe_num(wait_data.get("late_avg_minutes"), 2),
            safe_str(sdata.get("late_threshold_minutes")),
            safe_str(sdata.get("serviceOpenTime")),
            safe_str(sdata.get("serviceCloseTime")),
        ])

    add_table_with_chunks(
        elements=elements,
        title=config["combined_service_title"],
        headers=[
            "Service",
            "Total Orders",
            "Late Orders",
            "Late %",
            "Avg Late Wait (min)",
            "Threshold",
            "Open",
            "Close",
        ],
        rows=combined_service_rows,
        col_widths=[4 * cm, 3 * cm, 3 * cm, 3 * cm, 4 * cm, 3 * cm, 3 * cm, 3 * cm],
        chunk_size=40,
        styles=styles,
        page_break_between_chunks=False,
        merge_date_cells=False,
    )

    combined_daily_rows = build_day_rows_from_services_wait(combined_day_services, config["wait_key"])

    add_table_with_chunks(
        elements=elements,
        title=config["combined_daily_title"],
        headers=["Date", "Service", "Orders", "Avg Wait", "Min Wait", "Max Wait"],
        rows=combined_daily_rows,
        col_widths=[3.8 * cm, 4.6 * cm, 2.8 * cm, 3.4 * cm, 3.4 * cm, 3.4 * cm],
        chunk_size=28,
        styles=styles,
        page_break_between_chunks=True,
        merge_date_cells=True,
        date_col_idx=0,
    )

    restaurant_summary_rows = []
    for restaurant_name in sorted(restaurants_late_map.keys()):
        rdata = restaurants_late_map[restaurant_name]
        summary = rdata.get("summary", {}) or {}

        restaurant_summary_rows.append([
            restaurant_name,
            safe_str(summary.get("total_orders")),
            safe_str(summary.get("late_orders")),
            f"{safe_num(summary.get('late_pct'), 2)}%",
        ])

    add_table_with_chunks(
        elements=elements,
        title="Restaurant Summary",
        headers=["Restaurant", "Total Orders", "Late Orders", "Late %"],
        rows=restaurant_summary_rows,
        col_widths=[8 * cm, 3.5 * cm, 3.5 * cm, 3.5 * cm],
        chunk_size=40,
        styles=styles,
        page_break_between_chunks=False,
        merge_date_cells=False,
    )

    for restaurant_name in sorted(restaurants_late_map.keys()):
        rdata = restaurants_late_map[restaurant_name]
        day_services = restaurants_day_services_map.get(restaurant_name, {}) or {}

        elements.append(PageBreak())
        elements.append(Paragraph(restaurant_name, styles["Title"]))
        elements.append(Spacer(1, 0.3 * cm))

        summary = rdata.get("summary", {}) or {}
        restaurant_overall_rows = [[
            safe_str(summary.get("total_orders")),
            safe_str(summary.get("late_orders")),
            f"{safe_num(summary.get('late_pct'), 2)}%",
        ]]

        add_table_with_chunks(
            elements=elements,
            title="Restaurant Summary",
            headers=["Total Orders", "Late Orders", "Late %"],
            rows=restaurant_overall_rows,
            col_widths=[5 * cm, 5 * cm, 5 * cm],
            chunk_size=20,
            styles=styles,
            page_break_between_chunks=False,
            merge_date_cells=False,
        )

        service_rows = []
        for service_name, sdata in (rdata.get("by_service", {}) or {}).items():
            counts = sdata.get("counts", {}) or {}
            wait_data = sdata.get(config["wait_key"], {}) or {}

            service_rows.append([
                service_name,
                safe_str(counts.get("total_orders")),
                safe_str(counts.get("late_orders")),
                f"{safe_num(counts.get('late_pct'), 2)}%",
                safe_num(wait_data.get("late_avg_minutes"), 2),
                safe_str(sdata.get("late_threshold_minutes")),
                safe_str(sdata.get("serviceOpenTime")),
                safe_str(sdata.get("serviceCloseTime")),
            ])

        service_rows.sort(key=lambda x: service_sort_key(x[0]))

        add_table_with_chunks(
            elements=elements,
            title="Service Breakdown",
            headers=[
                "Service",
                "Total Orders",
                "Late Orders",
                "Late %",
                "Avg Late Wait (min)",
                "Threshold",
                "Open",
                "Close",
            ],
            rows=service_rows,
            col_widths=[4 * cm, 3 * cm, 3 * cm, 3 * cm, 4 * cm, 3 * cm, 3 * cm, 3 * cm],
            chunk_size=30,
            styles=styles,
            page_break_between_chunks=False,
            merge_date_cells=False,
        )

        restaurant_daily_rows = build_day_rows_from_services_wait(day_services, config["wait_key"])

        add_table_with_chunks(
            elements=elements,
            title=config["restaurant_daily_title"],
            headers=["Date", "Service", "Orders", "Avg Wait", "Min Wait", "Max Wait"],
            rows=restaurant_daily_rows,
            col_widths=[3.8 * cm, 4.6 * cm, 2.8 * cm, 3.4 * cm, 3.4 * cm, 3.4 * cm],
            chunk_size=28,
            styles=styles,
            page_break_between_chunks=True,
            merge_date_cells=True,
            date_col_idx=0,
        )

        detail_rows = build_restaurant_detail_rows(rdata)

        add_table_with_chunks(
            elements=elements,
            title=config["details_title"],
            headers=config["details_headers"],
            rows=detail_rows,
            col_widths=[3 * cm, 3 * cm, 3 * cm, 2.2 * cm, 6 * cm, 5 * cm, 2.8 * cm],
            chunk_size=22,
            styles=styles,
            page_break_between_chunks=True,
            merge_date_cells=False,
        )

    doc.build(elements)
    buffer.seek(0)

    filename = f"{config['filename_prefix']}_{startdate}_to_{enddate}.pdf"

    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/pdf",
    )


# ---------------------------------------------------------
# ALLERGY REPORT BUILDER
# ---------------------------------------------------------

def generate_allergy_report():
    config = REPORT_CONFIGS["allergy"]

    restaurant_guid = request.args.get("restaurant_guid", "all")
    startdate = request.args.get("startdate")
    enddate = request.args.get("enddate")

    if not startdate or not enddate:
        return jsonify({
            "status": "error",
            "message": "startdate and enddate are required.",
        }), 400

    if str(restaurant_guid).strip().lower() != "all":
        return jsonify({
            "status": "error",
            "message": "This PDF endpoint currently expects restaurant_guid=all so it can fetch and aggregate all restaurants in parallel.",
        }), 400

    base_api_url = config["base_api_url"]
    restaurants_map = load_restaurants_from_env()

    try:
        fetched_results, failures = fetch_all_restaurants_parallel(
            report_type="allergy",
            base_url=base_api_url,
            restaurants_map=restaurants_map,
            startdate=startdate,
            enddate=enddate,
            category=None,
        )
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": f"Failed to start parallel restaurant fetch: {str(e)}",
            "base_api_url": base_api_url,
        }), 500

    if not fetched_results:
        return jsonify({
            "status": "error",
            "message": "All restaurant API calls failed.",
            "base_api_url": base_api_url,
            "failures": failures,
        }), 500

    restaurants_day_map = {}
    sample_payload = None

    for requested_restaurant_name, item in fetched_results.items():
        payload = item["payload"]
        sample_payload = sample_payload or payload

        extracted_restaurant_name, restaurant_day_data = extract_single_restaurant_day_services_allergy(
            payload=payload,
            fallback_name=requested_restaurant_name,
        )
        restaurants_day_map[extracted_restaurant_name] = restaurant_day_data

    combined_day_data = aggregate_combined_day_services_allergy(restaurants_day_map)
    combined_services = combined_day_data.get("services", {}) or {}

    combined_dish_rows = aggregate_top_counts_from_payloads(
        fetched_results=fetched_results,
        key_name="allergy_dish_wise",
        label_key="dish",
    )
    combined_modifier_rows = aggregate_top_counts_from_payloads(
        fetched_results=fetched_results,
        key_name="allergy_modifier_wise",
        label_key="name",
    )

    top_summary = (sample_payload.get("summary", {}) if sample_payload else {}) or {}
    total_days = calculate_total_days(startdate, enddate, top_summary.get("total_days"))
    total_allergy_count = safe_int(combined_day_data.get("total_allergy_count")) or safe_int(top_summary.get("allergy_count"))

    buffer = io.BytesIO()

    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=22,
        leftMargin=22,
        topMargin=22,
        bottomMargin=22,
    )

    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph(config["title"], styles["Title"]))
    elements.append(Spacer(1, 0.25 * cm))

    meta_rows = [
        ["Restaurant", "all"],
        ["Start Date", safe_str(startdate)],
        ["End Date", safe_str(enddate)],
        ["Total Restaurants Requested", safe_str(len(restaurants_map))],
        ["Total Restaurants Succeeded", safe_str(len(fetched_results))],
        ["Total Restaurants Failed", safe_str(len(failures))],
        ["Total Days", safe_str(total_days)],
        ["Total Allergy Count", safe_str(total_allergy_count)],
    ]

    meta_table = build_table(
        [["Field", "Value"]] + meta_rows,
        col_widths=[6 * cm, 8 * cm],
        font_size=9,
    )
    elements.append(meta_table)
    elements.append(Spacer(1, 0.4 * cm))

    add_failures_section(elements, failures, styles)

    overall_rows = [[
        safe_str(total_allergy_count),
        safe_str(len(fetched_results)),
        safe_str(total_days),
    ]]

    add_table_with_chunks(
        elements=elements,
        title="Overall Summary",
        headers=config["overall_summary_headers"],
        rows=overall_rows,
        col_widths=[6 * cm, 6 * cm, 6 * cm],
        chunk_size=20,
        styles=styles,
        page_break_between_chunks=False,
        merge_date_cells=False,
    )

    combined_service_rows = build_service_summary_rows_allergy(combined_services)

    add_table_with_chunks(
        elements=elements,
        title=config["combined_service_title"],
        headers=["Service", "Allergy Count"],
        rows=combined_service_rows,
        col_widths=[7 * cm, 5 * cm],
        chunk_size=30,
        styles=styles,
        page_break_between_chunks=False,
        merge_date_cells=False,
    )

    combined_daily_rows = build_day_rows_from_services_allergy(combined_services)

    add_table_with_chunks(
        elements=elements,
        title=config["combined_daily_title"],
        headers=["Date", "Service", "Allergy Count"],
        rows=combined_daily_rows,
        col_widths=[4.5 * cm, 5.5 * cm, 4.5 * cm],
        chunk_size=28,
        styles=styles,
        page_break_between_chunks=True,
        merge_date_cells=True,
        date_col_idx=0,
    )

    dish_rows = [
        [safe_str(row.get("label")), safe_str(row.get("count"))]
        for row in combined_dish_rows
    ]

    add_table_with_chunks(
        elements=elements,
        title="Allergy Dish Wise",
        headers=["Dish", "Count"],
        rows=dish_rows,
        col_widths=[12 * cm, 4 * cm],
        chunk_size=35,
        styles=styles,
        page_break_between_chunks=True,
        merge_date_cells=False,
    )

    modifier_rows = [
        [safe_str(row.get("label")), safe_str(row.get("count"))]
        for row in combined_modifier_rows
    ]

    add_table_with_chunks(
        elements=elements,
        title="Allergy Modifier Wise",
        headers=["Modifier", "Count"],
        rows=modifier_rows,
        col_widths=[12 * cm, 4 * cm],
        chunk_size=35,
        styles=styles,
        page_break_between_chunks=True,
        merge_date_cells=False,
    )

    restaurant_summary_rows = []
    for restaurant_name in sorted(restaurants_day_map.keys()):
        rdata = restaurants_day_map[restaurant_name]
        restaurant_summary_rows.append([
            restaurant_name,
            safe_str(rdata.get("total_allergy_count")),
        ])

    add_table_with_chunks(
        elements=elements,
        title="Restaurant Summary",
        headers=["Restaurant", "Allergy Count"],
        rows=restaurant_summary_rows,
        col_widths=[10 * cm, 5 * cm],
        chunk_size=30,
        styles=styles,
        page_break_between_chunks=False,
        merge_date_cells=False,
    )

    for restaurant_name in sorted(restaurants_day_map.keys()):
        rdata = restaurants_day_map[restaurant_name]
        services = rdata.get("services", {}) or {}

        elements.append(PageBreak())
        elements.append(Paragraph(restaurant_name, styles["Title"]))
        elements.append(Spacer(1, 0.3 * cm))

        restaurant_overall_rows = [[safe_str(rdata.get("total_allergy_count"))]]
        add_table_with_chunks(
            elements=elements,
            title="Restaurant Summary",
            headers=["Total Allergy Count"],
            rows=restaurant_overall_rows,
            col_widths=[6 * cm],
            chunk_size=20,
            styles=styles,
            page_break_between_chunks=False,
            merge_date_cells=False,
        )

        service_rows = build_service_summary_rows_allergy(services)
        add_table_with_chunks(
            elements=elements,
            title="Service Breakdown",
            headers=["Service", "Allergy Count"],
            rows=service_rows,
            col_widths=[7 * cm, 5 * cm],
            chunk_size=30,
            styles=styles,
            page_break_between_chunks=False,
            merge_date_cells=False,
        )

        restaurant_daily_rows = build_day_rows_from_services_allergy(services)
        add_table_with_chunks(
            elements=elements,
            title=config["restaurant_daily_title"],
            headers=["Date", "Service", "Allergy Count"],
            rows=restaurant_daily_rows,
            col_widths=[4.5 * cm, 5.5 * cm, 4.5 * cm],
            chunk_size=28,
            styles=styles,
            page_break_between_chunks=True,
            merge_date_cells=True,
            date_col_idx=0,
        )

    doc.build(elements)
    buffer.seek(0)

    filename = f"{config['filename_prefix']}_{startdate}_to_{enddate}.pdf"

    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/pdf",
    )


# ---------------------------------------------------------
# ROUTES
# ---------------------------------------------------------

@pdf_bp.route("/backend/download_food_wait_report")
def download_food_wait_report():
    return generate_wait_report("food")


@pdf_bp.route("/backend/download_drinks_wait_report")
def download_drinks_wait_report():
    return generate_wait_report("drinks")


@pdf_bp.route("/backend/download_allergy_report")
def download_allergy_report():
    return generate_allergy_report()