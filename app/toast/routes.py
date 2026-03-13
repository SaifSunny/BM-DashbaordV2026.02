# app/toast/router.py
from __future__ import annotations

import os
import time
import threading
from datetime import datetime, timedelta, time as dtime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Tuple, Optional

from flask import Blueprint, jsonify, request

from config import Config

# Toast modules
from .auth import ToastAuth
from .menu import ToastMenu
from .restaurant import ToastRestaurant
from .orders import ToastOrders
from .employees import ToastEmployees
from .revenueCenters import ToastRevenueCenters
from .serviceAreas import ToastServiceAreas
from .tables import ToastTables
from .serviceCharges import ToastServiceCharges
from .diningOptions import ToastDiningOptions

# Saver
from .get_orders import ToastOrdersSaver


# --------------------------------------------------------
# CONFIG / CONSTANTS
# --------------------------------------------------------
RESTAURANTS: Dict[str, str] = Config.RESTAURANTS or {}

# Rate-limit / batching
MAX_CONCURRENT = 2         # parallel threads per batch
BATCH_SIZE = 5             # restaurants per batch
BATCH_DELAY = 15           # seconds between batches
RETRY_DELAY = 10           # seconds between retries
RATE_LIMIT_BACKOFF = 60    # seconds to sleep after 429
MAX_RETRIES = 3            # max retry rounds per restaurant

# 15-min polling
POLL_INTERVAL_SECONDS = 15 * 60
DAY_START_HOUR_UTC = 7
DAY_END_TIME_UTC = dtime(23, 59, 59)

# Rolling poll window config
RECENT_LOOKBACK_MINUTES = 20
RECENT_OVERLAP_MINUTES = 5

toast_bp = Blueprint("toast_bp", __name__, url_prefix="/toast")


# --------------------------------------------------------
# HELPERS
# --------------------------------------------------------
def _parse_toast_iso(dt_str: str) -> datetime:
    """
    Accepts examples like:
      YYYY-MM-DDTHH:MM:SS.000-0000
      YYYY-MM-DDTHH:MM:SS.610+0000
      YYYY-MM-DDTHH:MM:SS+00:00
      YYYY-MM-DDTHH:MM:SSZ

    Returns naive datetime.
    """
    s = (dt_str or "").strip()
    if not s:
        raise ValueError("Empty datetime string.")

    s = s.replace("Z", "+00:00")

    # normalize +0000 / -0000 to +00:00 / -00:00
    if len(s) >= 5 and (s[-5] in ["+", "-"]) and s[-3] != ":":
        s = s[:-5] + s[-5:-2] + ":" + s[-2:]

    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        pass

    # fallback stripping timezone manually
    base = s
    if "+" in s[10:]:
        base = s.split("+", 1)[0]
    else:
        tz_minus_pos = s.rfind("-")
        if tz_minus_pos > 10:
            base = s[:tz_minus_pos]

    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(base, fmt)
        except ValueError:
            continue

    raise ValueError(f"Invalid Toast datetime format: {dt_str}")


def _to_toast_iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000-0000")


def _floor_to_minutes(dt: datetime, minutes: int) -> datetime:
    discard_seconds = (dt.minute % minutes) * 60 + dt.second
    return dt - timedelta(seconds=discard_seconds, microseconds=dt.microsecond)


def _today_start_utc(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.utcnow()
    return datetime.combine(now.date(), dtime(DAY_START_HOUR_UTC, 0, 0))


def _today_end_cap_utc(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.utcnow()
    return datetime.combine(now.date(), DAY_END_TIME_UTC)


def _today_range_7am_to_now_utc(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    """
    Returns today's 07:00 UTC -> now UTC, capped at 23:59:59.
    If now is before 07:00 UTC, returns (07:00, 07:00).
    """
    now = now or datetime.utcnow()
    start_dt = _today_start_utc(now)
    end_dt = min(now, _today_end_cap_utc(now))

    if end_dt <= start_dt:
        return start_dt, start_dt

    return start_dt, end_dt


def _recent_poll_window_utc(
    now: Optional[datetime] = None,
    lookback_minutes: int = RECENT_LOOKBACK_MINUTES,
    overlap_minutes: int = RECENT_OVERLAP_MINUTES,
) -> Tuple[datetime, datetime]:
    """
    Rolling window for the 15-minute poll.
    Example default: now - 25 minutes -> now, clamped to today's 07:00 UTC.
    """
    now = now or datetime.utcnow()

    start_of_day = _today_start_utc(now)
    end_cap = _today_end_cap_utc(now)
    end_dt = min(now, end_cap)

    if end_dt <= start_of_day:
        return start_of_day, start_of_day

    start_dt = end_dt - timedelta(minutes=(lookback_minutes + overlap_minutes))
    if start_dt < start_of_day:
        start_dt = start_of_day

    return start_dt, end_dt


def _detect_reauth_or_rate_limit(msg: str) -> Tuple[bool, bool]:
    low = (msg or "").lower()
    reauth_needed = ("401" in low) or ("authentication" in low) or ("unauthorized" in low)
    too_many_req = ("429" in low) or ("too many requests" in low) or ("rate limit" in low)
    return reauth_needed, too_many_req


def _extract_restaurant_result(result: Dict[str, Any], restaurant_name: str) -> Dict[str, Any]:
    """
    Normalizes either:
      { "<restaurant>": {...} }
    or a direct result dict.
    """
    if not isinstance(result, dict):
        return {
            "restaurant": restaurant_name,
            "status": "error",
            "message": "Unexpected non-dict result.",
        }

    if restaurant_name in result and isinstance(result.get(restaurant_name), dict):
        return result[restaurant_name]

    return result


# --------------------------------------------------------
# AUTH
# --------------------------------------------------------
@toast_bp.route("/auth", methods=["GET"])
def auth_test():
    try:
        token = ToastAuth().authenticate()
        return jsonify({"status": "success", "access_token": token})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# RESTAURANTS
# --------------------------------------------------------
@toast_bp.route("/restaurants", methods=["GET"])
def get_restaurants():
    try:
        fetcher = ToastRestaurant()
        data = fetcher.get_all_restaurants()
        return jsonify({"status": "success", "count": len(data), "data": data})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# EMPLOYEES
# --------------------------------------------------------
@toast_bp.route("/employees", methods=["GET"])
def get_employees():
    try:
        toast_emp = ToastEmployees()
        employees = toast_emp.get_all_employees()
        return jsonify({"status": "success", "employees": employees})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# MENUS
# --------------------------------------------------------
@toast_bp.route("/menus", methods=["GET"])
def get_menus():
    try:
        menus = ToastMenu().get_all_menus()
        return jsonify({"status": "success", "menus": menus})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# ORDERS (RAW API FETCH PER BRANCH)
# --------------------------------------------------------
@toast_bp.route("/orders", methods=["GET"])
def get_orders():
    branch_guid = request.args.get("branch_guid")
    start_date = request.args.get("startDate")
    end_date = request.args.get("endDate")

    if not branch_guid or not start_date or not end_date:
        return jsonify(
            {"status": "error", "message": "branch_guid, startDate, and endDate are required"}
        ), 400

    try:
        toast_orders = ToastOrders(restaurant_guid=branch_guid)
        orders_data = toast_orders.get_orders(start_date=start_date, end_date=end_date)

        if isinstance(orders_data, dict):
            return jsonify(orders_data), 200

        return jsonify({"status": "success", "orders": orders_data}), 200

    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


# --------------------------------------------------------
# REVENUE CENTERS
# --------------------------------------------------------
@toast_bp.route("/revenueCenter", methods=["GET"])
def get_revenue_centers():
    try:
        toast_rc = ToastRevenueCenters()
        centers = toast_rc.get_all_revenue_centers()
        return jsonify({"status": "success", "count": len(centers), "revenueCenters": centers})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# SERVICE AREAS
# --------------------------------------------------------
@toast_bp.route("/serviceArea", methods=["GET"])
def get_service_areas():
    try:
        service_areas = ToastServiceAreas().get_all_service_areas()
        return jsonify({"status": "success", "count": len(service_areas), "serviceAreas": service_areas})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# TABLES
# --------------------------------------------------------
@toast_bp.route("/tables", methods=["GET"])
def get_tables():
    try:
        toast_tables = ToastTables()
        tables = toast_tables.get_all_tables()
        return jsonify({"status": "success", "count": len(tables), "tables": tables})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# DINING OPTIONS
# --------------------------------------------------------
@toast_bp.route("/diningOptions", methods=["GET"])
def get_dining_options():
    try:
        toast_options = ToastDiningOptions()
        options = toast_options.get_all_dining_options()
        return jsonify({"status": "success", "count": len(options), "diningOptions": options})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# SERVICE CHARGES
# --------------------------------------------------------
@toast_bp.route("/serviceCharges", methods=["GET"])
def get_service_charges():
    try:
        sc = ToastServiceCharges()
        service_charges = sc.fetch_and_save()
        return jsonify({"status": "success", "count": len(service_charges), "serviceCharges": service_charges})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# --------------------------------------------------------
# BATCH FETCH (ORDERS SAVER) - CORE LOGIC
# --------------------------------------------------------
def fetch_all_orders(
    start_str: str,
    end_str: str,
    restaurants: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    Manual/custom-range fetch using exact start/end strings.
    """
    auth = ToastAuth()
    saver = ToastOrdersSaver()
    all_results: List[Dict[str, Any]] = []
    failed_overall: List[str] = []

    restaurants = restaurants or RESTAURANTS
    restaurant_items = list(restaurants.items())

    print(f"🕐 Manual fetch for {len(restaurant_items)} restaurants from {start_str} to {end_str}")

    for i in range(0, len(restaurant_items), BATCH_SIZE):
        batch = restaurant_items[i:i + BATCH_SIZE]
        batch_no = i // BATCH_SIZE + 1
        print(f"\n🚀 Starting batch {batch_no}: {[name for name, _ in batch]}")

        batch_result: Dict[str, Any] = {}
        failed_batch: List[str] = []

        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as executor:
            futures = {
                executor.submit(
                    saver.fetch_and_save_for_restaurant,
                    name,
                    guid,
                    start_str,
                    end_str,
                ): name
                for name, guid in batch
            }

            for future in as_completed(futures):
                name = futures[future]
                try:
                    result = future.result()
                    batch_result[name] = _extract_restaurant_result(result, name)

                    if batch_result[name].get("status") != "success":
                        failed_batch.append(name)
                    else:
                        saved_orders = batch_result[name].get("saved_orders", 0)
                        saved_mods = batch_result[name].get("saved_modifiers", 0)
                        print(f"✅ {name}: saved {saved_orders} orders, {saved_mods} modifiers")
                except Exception as e:
                    print(f"❌ {name}: {e}")
                    batch_result[name] = {
                        "restaurant": name,
                        "status": "error",
                        "message": str(e),
                        "start": start_str,
                        "end": end_str,
                    }
                    failed_batch.append(name)

        retry_round = 0
        while failed_batch and retry_round < MAX_RETRIES:
            retry_round += 1
            print(f"⚠️ Retry round {retry_round} for: {failed_batch}")
            time.sleep(RETRY_DELAY)

            reauth_needed = False
            too_many_req = False

            for fb in failed_batch:
                msg = str(batch_result.get(fb, ""))
                r, t = _detect_reauth_or_rate_limit(msg)
                reauth_needed = reauth_needed or r
                too_many_req = too_many_req or t

            if reauth_needed:
                print("🔑 Reauthenticating Toast API...")
                try:
                    auth.authenticate(force=True)
                except Exception as e:
                    print(f"❌ Reauth failed: {e}")

            if too_many_req:
                print(f"🚦 Rate-limit detected, pausing {RATE_LIMIT_BACKOFF}s...")
                time.sleep(RATE_LIMIT_BACKOFF)

            with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as executor:
                futures = {
                    executor.submit(
                        saver.fetch_and_save_for_restaurant,
                        fb,
                        restaurants[fb],
                        start_str,
                        end_str,
                    ): fb
                    for fb in failed_batch
                    if fb in restaurants
                }

                new_failed: List[str] = []

                for future in as_completed(futures):
                    fb = futures[future]
                    try:
                        result = future.result()
                        r = _extract_restaurant_result(result, fb)
                        batch_result[fb] = r

                        if r.get("status") != "success":
                            new_failed.append(fb)
                        else:
                            saved_orders = r.get("saved_orders", 0)
                            saved_mods = r.get("saved_modifiers", 0)
                            print(f"✅ Retry success for {fb}: saved {saved_orders} orders, {saved_mods} modifiers")
                    except Exception as e:
                        print(f"❌ Retry failed for {fb}: {e}")
                        batch_result[fb] = {
                            "restaurant": fb,
                            "status": "error",
                            "message": str(e),
                            "start": start_str,
                            "end": end_str,
                        }
                        new_failed.append(fb)

                failed_batch = new_failed

        if failed_batch:
            print(f"❌ Batch {batch_no} final failed: {failed_batch}")
            failed_overall.extend(failed_batch)

        all_results.append(
            {
                "batch": batch_no,
                "restaurants": [name for name, _ in batch],
                "status": "partial_success" if failed_batch else "success",
                "failed": failed_batch,
                "data": batch_result,
            }
        )

        if i + BATCH_SIZE < len(restaurant_items):
            print(f"⏳ Waiting {BATCH_DELAY}s before next batch to respect rate limits...")
            time.sleep(BATCH_DELAY)

    print(f"✅ All batches complete. Total failed: {failed_overall}")
    return all_results


def fetch_recent_orders_batched(
    restaurants: Optional[Dict[str, str]] = None,
    lookback_minutes: int = RECENT_LOOKBACK_MINUTES,
    overlap_minutes: int = RECENT_OVERLAP_MINUTES,
) -> Dict[str, Any]:
    """
    Recommended for the 15-minute scheduler.
    Uses rolling recent window with overlap.
    """
    auth = ToastAuth()
    saver = ToastOrdersSaver()

    restaurants = restaurants or RESTAURANTS
    restaurant_items = list(restaurants.items())

    all_results: List[Dict[str, Any]] = []
    failed_overall: List[str] = []
    overall_start: Optional[str] = None
    overall_end: Optional[str] = None

    print(
        f"🕐 Recent-window fetch for {len(restaurant_items)} restaurants "
        f"(lookback={lookback_minutes}, overlap={overlap_minutes})"
    )

    for i in range(0, len(restaurant_items), BATCH_SIZE):
        batch = restaurant_items[i:i + BATCH_SIZE]
        batch_no = i // BATCH_SIZE + 1
        print(f"\n🚀 Starting recent batch {batch_no}: {[name for name, _ in batch]}")

        batch_result: Dict[str, Any] = {}
        failed_batch: List[str] = []

        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as executor:
            futures = {
                executor.submit(
                    saver.fetch_recent_closed_orders_parallel,
                    restaurants={name: guid},
                    max_workers=1,
                    lookback_minutes=lookback_minutes,
                    overlap_minutes=overlap_minutes,
                ): name
                for name, guid in batch
            }

            for future in as_completed(futures):
                name = futures[future]
                try:
                    result = future.result()

                    if overall_start is None:
                        overall_start = result.get("start")
                    if overall_end is None:
                        overall_end = result.get("end")

                    restaurant_result = _extract_restaurant_result(result.get("results", {}), name)
                    batch_result[name] = restaurant_result

                    if restaurant_result.get("status") != "success":
                        failed_batch.append(name)
                    else:
                        saved_orders = restaurant_result.get("saved_orders", 0)
                        saved_mods = restaurant_result.get("saved_modifiers", 0)
                        print(f"✅ {name}: saved {saved_orders} orders, {saved_mods} modifiers")

                except Exception as e:
                    print(f"❌ {name}: {e}")
                    batch_result[name] = {
                        "restaurant": name,
                        "status": "error",
                        "message": str(e),
                    }
                    failed_batch.append(name)

        retry_round = 0
        while failed_batch and retry_round < MAX_RETRIES:
            retry_round += 1
            print(f"⚠️ Retry round {retry_round} for: {failed_batch}")
            time.sleep(RETRY_DELAY)

            reauth_needed = False
            too_many_req = False

            for fb in failed_batch:
                msg = str(batch_result.get(fb, ""))
                r, t = _detect_reauth_or_rate_limit(msg)
                reauth_needed = reauth_needed or r
                too_many_req = too_many_req or t

            if reauth_needed:
                print("🔑 Reauthenticating Toast API...")
                try:
                    auth.authenticate(force=True)
                except Exception as e:
                    print(f"❌ Reauth failed: {e}")

            if too_many_req:
                print(f"🚦 Rate-limit detected, pausing {RATE_LIMIT_BACKOFF}s...")
                time.sleep(RATE_LIMIT_BACKOFF)

            with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as executor:
                futures = {
                    executor.submit(
                        saver.fetch_recent_closed_orders_parallel,
                        restaurants={fb: restaurants[fb]},
                        max_workers=1,
                        lookback_minutes=lookback_minutes,
                        overlap_minutes=overlap_minutes,
                    ): fb
                    for fb in failed_batch
                    if fb in restaurants
                }

                new_failed: List[str] = []

                for future in as_completed(futures):
                    fb = futures[future]
                    try:
                        result = future.result()

                        if overall_start is None:
                            overall_start = result.get("start")
                        if overall_end is None:
                            overall_end = result.get("end")

                        r = _extract_restaurant_result(result.get("results", {}), fb)
                        batch_result[fb] = r

                        if r.get("status") != "success":
                            new_failed.append(fb)
                        else:
                            saved_orders = r.get("saved_orders", 0)
                            saved_mods = r.get("saved_modifiers", 0)
                            print(f"✅ Retry success for {fb}: saved {saved_orders} orders, {saved_mods} modifiers")

                    except Exception as e:
                        print(f"❌ Retry failed for {fb}: {e}")
                        batch_result[fb] = {
                            "restaurant": fb,
                            "status": "error",
                            "message": str(e),
                        }
                        new_failed.append(fb)

                failed_batch = new_failed

        if failed_batch:
            print(f"❌ Batch {batch_no} final failed: {failed_batch}")
            failed_overall.extend(failed_batch)

        all_results.append(
            {
                "batch": batch_no,
                "restaurants": [name for name, _ in batch],
                "status": "partial_success" if failed_batch else "success",
                "failed": failed_batch,
                "data": batch_result,
            }
        )

        if i + BATCH_SIZE < len(restaurant_items):
            print(f"⏳ Waiting {BATCH_DELAY}s before next batch to respect rate limits...")
            time.sleep(BATCH_DELAY)

    return {
        "status": "success",
        "mode": "recent_window",
        "start": overall_start,
        "end": overall_end,
        "lookback_minutes": lookback_minutes,
        "overlap_minutes": overlap_minutes,
        "total_restaurants": len(restaurants),
        "failed_restaurants": failed_overall,
        "results": all_results,
    }


def fetch_today_until_now_batched(
    restaurants: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Whole-day catch-up fetch:
    today 07:00 UTC -> now UTC.
    """
    auth = ToastAuth()
    saver = ToastOrdersSaver()

    restaurants = restaurants or RESTAURANTS
    restaurant_items = list(restaurants.items())

    all_results: List[Dict[str, Any]] = []
    failed_overall: List[str] = []
    overall_start: Optional[str] = None
    overall_end: Optional[str] = None

    print(f"🕐 Today-until-now fetch for {len(restaurant_items)} restaurants")

    for i in range(0, len(restaurant_items), BATCH_SIZE):
        batch = restaurant_items[i:i + BATCH_SIZE]
        batch_no = i // BATCH_SIZE + 1
        print(f"\n🚀 Starting today batch {batch_no}: {[name for name, _ in batch]}")

        batch_result: Dict[str, Any] = {}
        failed_batch: List[str] = []

        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as executor:
            futures = {
                executor.submit(
                    saver.fetch_today_until_now_parallel,
                    restaurants={name: guid},
                    max_workers=1,
                ): name
                for name, guid in batch
            }

            for future in as_completed(futures):
                name = futures[future]
                try:
                    result = future.result()

                    if overall_start is None:
                        overall_start = result.get("start")
                    if overall_end is None:
                        overall_end = result.get("end")

                    restaurant_result = _extract_restaurant_result(result.get("results", {}), name)
                    batch_result[name] = restaurant_result

                    if restaurant_result.get("status") != "success":
                        failed_batch.append(name)
                    else:
                        saved_orders = restaurant_result.get("saved_orders", 0)
                        saved_mods = restaurant_result.get("saved_modifiers", 0)
                        print(f"✅ {name}: saved {saved_orders} orders, {saved_mods} modifiers")

                except Exception as e:
                    print(f"❌ {name}: {e}")
                    batch_result[name] = {
                        "restaurant": name,
                        "status": "error",
                        "message": str(e),
                    }
                    failed_batch.append(name)

        retry_round = 0
        while failed_batch and retry_round < MAX_RETRIES:
            retry_round += 1
            print(f"⚠️ Retry round {retry_round} for: {failed_batch}")
            time.sleep(RETRY_DELAY)

            reauth_needed = False
            too_many_req = False

            for fb in failed_batch:
                msg = str(batch_result.get(fb, ""))
                r, t = _detect_reauth_or_rate_limit(msg)
                reauth_needed = reauth_needed or r
                too_many_req = too_many_req or t

            if reauth_needed:
                print("🔑 Reauthenticating Toast API...")
                try:
                    auth.authenticate(force=True)
                except Exception as e:
                    print(f"❌ Reauth failed: {e}")

            if too_many_req:
                print(f"🚦 Rate-limit detected, pausing {RATE_LIMIT_BACKOFF}s...")
                time.sleep(RATE_LIMIT_BACKOFF)

            with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as executor:
                futures = {
                    executor.submit(
                        saver.fetch_today_until_now_parallel,
                        restaurants={fb: restaurants[fb]},
                        max_workers=1,
                    ): fb
                    for fb in failed_batch
                    if fb in restaurants
                }

                new_failed: List[str] = []

                for future in as_completed(futures):
                    fb = futures[future]
                    try:
                        result = future.result()

                        if overall_start is None:
                            overall_start = result.get("start")
                        if overall_end is None:
                            overall_end = result.get("end")

                        r = _extract_restaurant_result(result.get("results", {}), fb)
                        batch_result[fb] = r

                        if r.get("status") != "success":
                            new_failed.append(fb)
                        else:
                            saved_orders = r.get("saved_orders", 0)
                            saved_mods = r.get("saved_modifiers", 0)
                            print(f"✅ Retry success for {fb}: saved {saved_orders} orders, {saved_mods} modifiers")

                    except Exception as e:
                        print(f"❌ Retry failed for {fb}: {e}")
                        batch_result[fb] = {
                            "restaurant": fb,
                            "status": "error",
                            "message": str(e),
                        }
                        new_failed.append(fb)

                failed_batch = new_failed

        if failed_batch:
            print(f"❌ Batch {batch_no} final failed: {failed_batch}")
            failed_overall.extend(failed_batch)

        all_results.append(
            {
                "batch": batch_no,
                "restaurants": [name for name, _ in batch],
                "status": "partial_success" if failed_batch else "success",
                "failed": failed_batch,
                "data": batch_result,
            }
        )

        if i + BATCH_SIZE < len(restaurant_items):
            print(f"⏳ Waiting {BATCH_DELAY}s before next batch to respect rate limits...")
            time.sleep(BATCH_DELAY)

    return {
        "status": "success",
        "mode": "today_until_now",
        "start": overall_start,
        "end": overall_end,
        "total_restaurants": len(restaurants),
        "failed_restaurants": failed_overall,
        "results": all_results,
    }


# --------------------------------------------------------
# MANUAL FETCH ENDPOINT (ORDERS SAVER)
# --------------------------------------------------------
@toast_bp.route("/getorders", methods=["GET"])
def manual_fetch_orders():
    """
    Fetch + save Toast orders into DB.

    Supported modes:
      1) manual range:
         /toast/getorders?startDate=...&endDate=...

      2) today_until_now:
         /toast/getorders
         /toast/getorders?mode=today

      3) recent rolling window:
         /toast/getorders?mode=recent
         /toast/getorders?mode=recent&lookback_minutes=20&overlap_minutes=5
    """
    start_date_str = request.args.get("startDate")
    end_date_str = request.args.get("endDate")
    mode = (request.args.get("mode") or "").strip().lower()

    lookback_minutes = request.args.get("lookback_minutes", type=int)
    overlap_minutes = request.args.get("overlap_minutes", type=int)

    try:
        if start_date_str or end_date_str:
            if not start_date_str or not end_date_str:
                return jsonify(
                    {"status": "error", "message": "Both startDate and endDate are required when using manual range."}
                ), 400

            start_dt = _parse_toast_iso(start_date_str)
            end_dt = _parse_toast_iso(end_date_str)

            if end_dt <= start_dt:
                return jsonify(
                    {
                        "status": "error",
                        "message": "endDate must be greater than startDate.",
                        "start": _to_toast_iso(start_dt),
                        "end": _to_toast_iso(end_dt),
                    }
                ), 400

            start_str = _to_toast_iso(start_dt)
            end_str = _to_toast_iso(end_dt)

            results = fetch_all_orders(start_str, end_str)

            return jsonify(
                {
                    "status": "success",
                    "mode": "manual",
                    "start": start_str,
                    "end": end_str,
                    "total_restaurants": len(RESTAURANTS),
                    "results": results,
                }
            ), 200

        if mode == "recent":
            result = fetch_recent_orders_batched(
                lookback_minutes=lookback_minutes or RECENT_LOOKBACK_MINUTES,
                overlap_minutes=overlap_minutes or RECENT_OVERLAP_MINUTES,
            )
            return jsonify(result), 200

        # default = today_until_now
        result = fetch_today_until_now_batched()
        return jsonify(result), 200

    except Exception as e:
        print(f"❌ Unexpected Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


# --------------------------------------------------------
# FORCE RUN: 15-MIN POLL WINDOW NOW
# --------------------------------------------------------
@toast_bp.route("/getorders_15m", methods=["GET"])
def fetch_orders_15m_now():
    """
    Force a rolling 15-minute style poll now.

    Example:
      /toast/getorders_15m
      /toast/getorders_15m?lookback_minutes=20&overlap_minutes=5
    """
    try:
        lookback_minutes = request.args.get("lookback_minutes", type=int) or RECENT_LOOKBACK_MINUTES
        overlap_minutes = request.args.get("overlap_minutes", type=int) or RECENT_OVERLAP_MINUTES

        result = fetch_recent_orders_batched(
            lookback_minutes=lookback_minutes,
            overlap_minutes=overlap_minutes,
        )
        return jsonify(result), 200

    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


# --------------------------------------------------------
# FORCE RUN: TODAY 07:00 -> NOW
# --------------------------------------------------------
@toast_bp.route("/getorders_today", methods=["GET"])
def fetch_orders_today_now():
    """
    Force a whole-day catch-up run now:
      today 07:00 UTC -> now UTC
    """
    try:
        result = fetch_today_until_now_batched()
        return jsonify(result), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


# --------------------------------------------------------
# 15-MIN SCHEDULER
# --------------------------------------------------------
def run_15m_poll_once():
    """
    Runs one rolling recent-window poll.
    This is the correct behavior for a scheduler that runs every 15 minutes.
    """
    now = datetime.utcnow()
    start_dt, end_dt = _recent_poll_window_utc(
        now=now,
        lookback_minutes=RECENT_LOOKBACK_MINUTES,
        overlap_minutes=RECENT_OVERLAP_MINUTES,
    )

    start_str = _to_toast_iso(start_dt)
    end_str = _to_toast_iso(end_dt)

    if end_dt <= start_dt:
        print(f"🟡 [15M POLL] No-op. start={start_str} end={end_str}")
        return

    print(
        f"🟢 [15M POLL] Running recent-window poll "
        f"({start_str} → {end_str})"
    )
    fetch_recent_orders_batched(
        lookback_minutes=RECENT_LOOKBACK_MINUTES,
        overlap_minutes=RECENT_OVERLAP_MINUTES,
    )
    print("✅ [15M POLL] Done.")


def schedule_15m_poll():
    """
    Background loop:
      - aligns to 15-minute boundaries (00, 15, 30, 45)
      - each run fetches a recent rolling window with overlap
      - before 07:00 UTC, fetch becomes a no-op naturally
    """
    while True:
        try:
            now = datetime.utcnow()
            floored = _floor_to_minutes(now, 15)
            next_tick = floored + timedelta(minutes=15)

            sleep_seconds = max(1.0, (next_tick - now).total_seconds())
            print(f"⏰ [15M POLL] Next tick at {next_tick} UTC (sleep {sleep_seconds:.0f}s)")
            time.sleep(sleep_seconds)

            run_15m_poll_once()

        except Exception as e:
            print(f"❌ [15M POLL] Error: {e}")
            time.sleep(30)


# --------------------------------------------------------
# START BACKGROUND POLL ONLY IF EXPLICITLY ENABLED
# --------------------------------------------------------
if os.environ.get("ENABLE_TOAST_15M_POLL", "0") == "1":
    threading.Thread(target=schedule_15m_poll, daemon=True).start()