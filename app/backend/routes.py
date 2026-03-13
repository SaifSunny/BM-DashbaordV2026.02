# app/routes/routes.py
from __future__ import annotations

from flask import Blueprint, request, jsonify
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import Config
from app.backend.covers import TotalCoversService
from app.backend.net_revenue import NetRevenueService

# =====================================================
# Blueprint
# =====================================================
brother_marcus_bp = Blueprint("brother_marcus_bp", __name__, url_prefix="/backend")

# =====================================================
# DB Session Factory
# =====================================================
_engine = create_engine(
    Config.SQLALCHEMY_DATABASE_URI,
    pool_pre_ping=True,
    pool_recycle=3600,
)
SessionLocal = sessionmaker(bind=_engine)


def get_db_session():
    return SessionLocal()


# =====================================================
# TOTAL COVERS
# =====================================================
@brother_marcus_bp.route("/total_covers", methods=["GET"])
def api_total_covers():
    """
    URL:
      /backend/total_covers?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12

    Optional:
      &starttime=07:00
      &endtime=23:00
    """
    session = get_db_session()
    try:
        restaurant_guid = (request.args.get("restaurant_guid", "all") or "all").strip()
        startdate = (request.args.get("startdate") or "").strip()
        enddate = (request.args.get("enddate") or "").strip()
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify(
                {
                    "status": "error",
                    "message": (
                        "startdate and enddate required (YYYY-MM-DD). "
                        "Example: /backend/total_covers?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12"
                    ),
                }
            ), 400

        svc = TotalCoversService(session)
        payload = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(payload), 200

    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()


# =====================================================
# NET REVENUE (Orders + Selections)
# =====================================================
@brother_marcus_bp.route("/net_revenue", methods=["GET"])
def api_net_revenue():
    """
    URL:
      /backend/net_revenue?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12

    Optional:
      &starttime=07:00
      &endtime=23:00
    """
    session = get_db_session()
    try:
        restaurant_guid = (request.args.get("restaurant_guid", "all") or "all").strip()
        startdate = (request.args.get("startdate") or "").strip()
        enddate = (request.args.get("enddate") or "").strip()
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify(
                {
                    "status": "error",
                    "message": (
                        "startdate and enddate required (YYYY-MM-DD). "
                        "Example: /backend/net_revenue?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12"
                    ),
                }
            ), 400

        svc = NetRevenueService(session)
        payload = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(payload), 200

    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
        

     
from app.backend.spend_per_head import SpendPerHeadService

@brother_marcus_bp.route("/spend_per_head", methods=["GET"])
def api_spend_per_head():
    """
    Example:
      /backend/spend_per_head?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12

    Optional:
      &starttime=07:00
      &endtime=23:00
    """
    session = get_db_session()
    try:
        restaurant_guid = (request.args.get("restaurant_guid", "all") or "all").strip()
        startdate = (request.args.get("startdate") or "").strip()
        enddate = (request.args.get("enddate") or "").strip()
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify(
                {
                    "status": "error",
                    "message": (
                        "startdate and enddate required (YYYY-MM-DD). "
                        "Example: /backend/spend_per_head?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12"
                    ),
                }
            ), 400

        svc = SpendPerHeadService(session)
        payload = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(payload), 200

    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
        
        
        
from app.backend.cover_turnover import CoverTurnoverService

@brother_marcus_bp.route("/cover_turnover", methods=["GET"])
def api_cover_turnover():
    """
    Example:
      /backend/cover_turnover?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12

    Optional:
      &starttime=07:00
      &endtime=23:00

    Returns:
      - Hourly (60m) turnover
      - Daily turnover
      - Service-wise + Whole Day
      - Covers + turnover_x (covers / capacity)
    """
    session = get_db_session()
    try:
        restaurant_guid = (request.args.get("restaurant_guid", "all") or "all").strip()
        startdate = (request.args.get("startdate") or "").strip()
        enddate = (request.args.get("enddate") or "").strip()
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify(
                {
                    "status": "error",
                    "message": (
                        "startdate and enddate required (YYYY-MM-DD). "
                        "Example: /backend/cover_turnover?"
                        "restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12"
                    ),
                }
            ), 400

        svc = CoverTurnoverService(session)
        payload = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )

        return jsonify(payload), 200

    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
        
        


from app.backend.returning_customer import ReturningCustomersService


@brother_marcus_bp.route("/returning_customers", methods=["GET"])
def api_returning_customers():
    """
    GET /backend/returning_customers

    Query params:
      - restaurant_guid: "all" or a single restaurant guid
      - startdate: YYYY-MM-DD
      - enddate: YYYY-MM-DD

    Example:
      /backend/returning_customers?restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12
    """
    session = get_db_session()
    try:
        restaurant_guid = (request.args.get("restaurant_guid", "all") or "all").strip()
        startdate = (request.args.get("startdate") or "").strip()
        enddate = (request.args.get("enddate") or "").strip()

        if not startdate or not enddate:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": (
                            "startdate and enddate required (YYYY-MM-DD). "
                            "Example: /backend/returning_customers?"
                            "restaurant_guid=all&startdate=2025-08-11&enddate=2025-08-12"
                        ),
                    }
                ),
                400,
            )

        # Service signature is: ReturningCustomersService(session, branch_guid, start, end)
        svc = ReturningCustomersService(
            session=session,
            branch_guid=restaurant_guid,
            start=startdate,
            end=enddate,
        )

        payload = svc.run()
        return jsonify(payload), 200

    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
        
        

from app.backend.returning_customer_spend_insights import ReturningCustomerSpendInsightsService


@brother_marcus_bp.get("/returning_customer_spend_insights")
def returning_customer_spend_insights():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = ReturningCustomerSpendInsightsService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(data)
    finally:
        session.close()
        
        
        
from app.backend.card_insights import CardInsightsService

@brother_marcus_bp.get("/card_insights")
def card_insights():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({
                "status": "error",
                "message": "startdate and enddate are required"
            }), 400

        svc = CardInsightsService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )

        return jsonify(data)

    except Exception as e:
        session.rollback()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

    finally:
        session.close()
        
        

from app.backend.food_wait_and_late_orders import FoodWaitTimeService


@brother_marcus_bp.get("/food_wait_and_late_orders")
def food_waittime():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = FoodWaitTimeService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(data)
    finally:
        session.close()
        
        
        
from app.backend.order_completion_time import OrderCompletionTimeService
        
@brother_marcus_bp.get("/order_completion_time")
def order_completion_time():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = OrderCompletionTimeService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(data)
    finally:
        session.close()       
        
        
        
from app.backend.order_completion_to_pay import OrderCompletionToPayService
        
@brother_marcus_bp.get("/order_completion_to_pay")
def order_completion_to_pay_time():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = OrderCompletionToPayService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(data)
    finally:
        session.close()    
        
        
        
        
           
from app.backend.table_turnover_time import TableTurnoverTimeService
        
@brother_marcus_bp.get("/table_turnover_time")
def table_turnover_time():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = TableTurnoverTimeService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(data)
    finally:
        session.close()       
        
        
        
        
        
        



from app.backend.kitchen_bar_workload import KitchenBarWorkloadService


@brother_marcus_bp.get("/kitchen_bar_workload")
def kitchen_bar_workload():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = KitchenBarWorkloadService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(data)
    finally:
        session.close()
        
        
        
        
from app.backend.drinks_wait_and_late_orders import DrinksWaitTimeService

@brother_marcus_bp.get("/drinks_wait_and_late_orders")
def drinks_waittime():
    session = SessionLocal()
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")
        starttime = request.args.get("starttime")
        endtime = request.args.get("endtime")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = DrinksWaitTimeService(session)
        data = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )
        return jsonify(data)
    finally:
        session.close()
        
        
        

        






















from app.backend.count_late_food_orders import CountLateFoodOrders  # ✅ correct path

@brother_marcus_bp.get("/count_late_food_orders")
def count_late_food_orders():
    """
    Query params:
      - restaurant_guid: 'all' (default) or a specific restaurant guid
      - startdate: YYYY-MM-DD (required)
      - enddate: YYYY-MM-DD (required)
      - late_threshold_minutes: float (optional)
      - category: selection.category value (optional, default 'food')

    Response:
      - Same structure as CountLateOrders but restricted to Selection.category == category
    """
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")

        late_threshold_minutes = request.args.get("late_threshold_minutes")
        category = request.args.get("category", "food")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = CountLateFoodOrders(
            branch_guid=restaurant_guid,
            start_str=startdate,
            end_str=enddate,
            late_threshold_minutes=float(late_threshold_minutes) if late_threshold_minutes else 15.0,
            category_value=category,  # ✅ now supported
        )

        return jsonify(svc.run())

    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        # ✅ include the real exception message so you can see what failed
        return jsonify({"status": "error", "message": f"internal server error: {str(e)}"}), 500
    
    
from app.backend.count_late_drinks_orders import CountLateDrinksOrders  # ✅ correct path


@brother_marcus_bp.get("/count_late_drinks_orders")
def count_late_drinks_orders():
    """
    Query params:
      - restaurant_guid: 'all' (default) or a specific restaurant guid
      - startdate: YYYY-MM-DD (required)
      - enddate: YYYY-MM-DD (required)
      - late_threshold_minutes: float (optional)
      - category: selection.category value (optional, default 'drinks')

    Response:
      - Same structure as CountLateFoodOrders but restricted to Selection.category == category
    """
    try:
        restaurant_guid = request.args.get("restaurant_guid", "all")
        startdate = request.args.get("startdate")
        enddate = request.args.get("enddate")

        late_threshold_minutes = request.args.get("late_threshold_minutes")
        category = request.args.get("category", "drinks")

        if not startdate or not enddate:
            return jsonify({"status": "error", "message": "startdate and enddate are required"}), 400

        svc = CountLateDrinksOrders(
            branch_guid=restaurant_guid,
            start_str=startdate,
            end_str=enddate,
            late_threshold_minutes=float(late_threshold_minutes) if late_threshold_minutes else 15.0,
            category_value=category,  # ✅ now supported
        )

        return jsonify(svc.run())

    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        # ✅ include the real exception message so you can see what failed
        return jsonify({"status": "error", "message": f"internal server error: {str(e)}"}), 500
    
    
    
    


# app/routes/brother_marcus/allergy_mix.py  (or wherever your bp routes live)

from app.backend.allergy_mix import AllergyMixService


@brother_marcus_bp.get("/allergy_mix")
def allergy_mix():
    """
    Query params:
      - restaurant_guid (preferred) OR branch_guid (back-compat): default "all"
      - startdate: YYYY-MM-DD (required)
      - enddate: YYYY-MM-DD (required)
      - starttime: HH:MM or HH:MM:SS (optional)
      - endtime: HH:MM or HH:MM:SS (optional)

    Notes:
      - AllergyMixService is session-based (same style as TotalCoversService).
      - No "service" param in this version because service-wise is returned in the response.
      - top_n_* are supported as query params but only used if your service exposes them.
        (Current service code returns top 25 fixed; you can wire these later.)
    """
    # Back-compat: accept branch_guid, but normalize to restaurant_guid
    restaurant_guid = request.args.get("restaurant_guid") or request.args.get("branch_guid") or "all"

    startdate = request.args.get("startdate")
    enddate = request.args.get("enddate")

    starttime = request.args.get("starttime")  # optional
    endtime = request.args.get("endtime")      # optional

    if not startdate or not enddate:
        return jsonify({"status": "error", "message": "startdate and enddate are required (YYYY-MM-DD)."}), 400

    # Optional knobs (only if/when you add them to the service)
    top_n_modifiers = request.args.get("top_n_modifiers")
    top_n_dishes = request.args.get("top_n_dishes")

    # Build DB session like your other services
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, pool_pre_ping=True, pool_recycle=3600)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    try:
        svc = AllergyMixService(session=session)

        result = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )

        # If you later add support for these in the service,
        # you can pass them into run() or store on the service.
        # For now, we simply accept them without breaking.
        _ = top_n_modifiers, top_n_dishes

        return jsonify(result)

    except ValueError as e:
        # e.g. Unknown restaurant_guid or bad date/time formats
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
    
    
    


from app.backend.modifier_mix import ModifierMixService


@brother_marcus_bp.get("/modifier_mix")
def modifier_mix():

    # Back-compat: accept branch_guid, but normalize to restaurant_guid
    restaurant_guid = request.args.get("restaurant_guid") or request.args.get("branch_guid") or "all"

    startdate = request.args.get("startdate")
    enddate = request.args.get("enddate")

    starttime = request.args.get("starttime")  # optional
    endtime = request.args.get("endtime")      # optional

    if not startdate or not enddate:
        return jsonify({"status": "error", "message": "startdate and enddate are required (YYYY-MM-DD)."}), 400

    # Optional knobs (only if/when you add them to the service)
    top_n_modifiers = request.args.get("top_n_modifiers")
    top_n_dishes = request.args.get("top_n_dishes")

    # Build DB session like your other services
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, pool_pre_ping=True, pool_recycle=3600)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    try:
        svc = ModifierMixService(session=session)

        result = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )

        # If you later add support for these in the service,
        # you can pass them into run() or store on the service.
        # For now, we simply accept them without breaking.
        _ = top_n_modifiers, top_n_dishes

        return jsonify(result)

    except ValueError as e:
        # e.g. Unknown restaurant_guid or bad date/time formats
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
        
        
        
# app/backend/routes/server_sales.py
# app/routes/server_sales.py (or wherever your bp routes live)

from app.backend.foh_sales import ServerSalesService


@brother_marcus_bp.get("/server_sales")
def server_sales():
    """
    Query params:
      - restaurant_guid (or branch_guid for back-compat): default "all"
      - startdate (YYYY-MM-DD) required
      - enddate (YYYY-MM-DD) required
      - starttime (HH:MM[:SS]) optional
      - endtime   (HH:MM[:SS]) optional

    Returns:
      ServerSalesService.run() payload
    """

    # Back-compat: accept branch_guid, but normalize to restaurant_guid
    restaurant_guid = request.args.get("restaurant_guid") or request.args.get("branch_guid") or "all"

    startdate = request.args.get("startdate")
    enddate = request.args.get("enddate")

    starttime = request.args.get("starttime")  # optional
    endtime = request.args.get("endtime")      # optional

    if not startdate or not enddate:
        return jsonify({"status": "error", "message": "startdate and enddate are required (YYYY-MM-DD)."}), 400

    # Build DB session like your other services
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, pool_pre_ping=True, pool_recycle=3600)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    try:
        svc = ServerSalesService(session=session)

        result = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )

        return jsonify(result)

    except ValueError as e:
        # e.g. Unknown restaurant_guid or bad date/time formats
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
        
        
        

from app.backend.foh_dessert_sales import ServerDessertSalesService


@brother_marcus_bp.get("/foh_desserts_sales")
def foh_desserts_sales():


    # Back-compat: accept branch_guid, but normalize to restaurant_guid
    restaurant_guid = request.args.get("restaurant_guid") or request.args.get("branch_guid") or "all"

    startdate = request.args.get("startdate")
    enddate = request.args.get("enddate")

    starttime = request.args.get("starttime")  # optional
    endtime = request.args.get("endtime")      # optional

    if not startdate or not enddate:
        return jsonify({"status": "error", "message": "startdate and enddate are required (YYYY-MM-DD)."}), 400

    # Build DB session like your other services
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, pool_pre_ping=True, pool_recycle=3600)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    try:
        svc = ServerDessertSalesService(session=session)

        result = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )

        return jsonify(result)

    except ValueError as e:
        # e.g. Unknown restaurant_guid or bad date/time formats
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()
        
        
        

from app.backend.foh_mc_sales import ServerSetMenuSalesService


@brother_marcus_bp.get("/foh_mc_sales")
def foh_mc_sales():


    # Back-compat: accept branch_guid, but normalize to restaurant_guid
    restaurant_guid = request.args.get("restaurant_guid") or request.args.get("branch_guid") or "all"

    startdate = request.args.get("startdate")
    enddate = request.args.get("enddate")

    starttime = request.args.get("starttime")  # optional
    endtime = request.args.get("endtime")      # optional

    if not startdate or not enddate:
        return jsonify({"status": "error", "message": "startdate and enddate are required (YYYY-MM-DD)."}), 400

    # Build DB session like your other services
    engine = create_engine(Config.SQLALCHEMY_DATABASE_URI, pool_pre_ping=True, pool_recycle=3600)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    try:
        svc = ServerSetMenuSalesService(session=session)

        result = svc.run(
            restaurant_guid=restaurant_guid,
            startdate=startdate,
            enddate=enddate,
            starttime=starttime,
            endtime=endtime,
        )

        return jsonify(result)

    except ValueError as e:
        # e.g. Unknown restaurant_guid or bad date/time formats
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()