import os
import json
from datetime import datetime, time, timedelta
from flask import Blueprint, request, jsonify, render_template
import requests
from collections import defaultdict

guest_analysis_bp = Blueprint("guest_analysis", __name__)

    
@guest_analysis_bp.route("/covers_data", methods=["GET", "POST"])
def guest_analysis():
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))
    branch_guid = None
    selected_date = datetime.now().strftime("%Y-%m-%d")

    if request.method == "POST":
        branch_guid = request.form.get("branch_name")
        selected_date = request.form.get("selected_date", selected_date)

    return render_template(
        "covers_data.html",
        branches=branches,
        selected_branch=branch_guid,
        current_date=selected_date
    )
    

@guest_analysis_bp.route("/turnover_data", methods=["GET", "POST"])
def turnover_analysis():
    """
    Turnover Data Page Route
    Renders the table turnover analysis page.
    """

    # Load branches from environment
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults
    branch_guid = None
    selected_date = datetime.now().strftime("%Y-%m-%d")

    if request.method == "POST":
        branch_guid = request.form.get("branch_name")
        selected_date = request.form.get("selected_date", selected_date)

    return render_template(
        "cover_turnover_data.html",   # <-- your turnover HTML page
        branches=branches,
        selected_branch=branch_guid,
        current_date=selected_date
    )
    

@guest_analysis_bp.route("/net_revenue", methods=["GET", "POST"])
def net_revenue_page():
    """
    Net Revenue Data Page
    Renders the net revenue table/chart page.
    """

    # Load branches from environment
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults
    branch_guid = None
    selected_date = datetime.now().strftime("%Y-%m-%d")

    # Allow GET params too (useful for links/bookmarks)
    if request.method == "GET":
        branch_guid = request.args.get("branch_guid") or None
        selected_date = request.args.get("selected_date") or selected_date

    # POST from form submit
    if request.method == "POST":
        branch_guid = request.form.get("branch_guid") or request.form.get("branch_name") or None
        selected_date = request.form.get("selected_date") or selected_date

    return render_template(
        "net_revenue_data.html",
        branches=branches,
        selected_branch=branch_guid,
        current_date=selected_date
    )
    
@guest_analysis_bp.route("/spend_per_head", methods=["GET", "POST"])
def spend_per_head_page():
    """
    Spend Per Head Data Page
    Renders the spend per head table/chart page.
    """

    # Load branches from environment
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults
    branch_guid = None
    selected_date = datetime.now().strftime("%Y-%m-%d")

    # Allow GET params (for bookmarks / direct links)
    if request.method == "GET":
        branch_guid = request.args.get("branch_guid") or None
        selected_date = request.args.get("selected_date") or selected_date

    # Handle POST form submission
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or None
        )
        selected_date = request.form.get("selected_date") or selected_date

    return render_template(
        "sph_data.html",      # <-- your spend per head HTML file
        branches=branches,
        selected_branch=branch_guid,
        current_date=selected_date
    )
    
    
    

@guest_analysis_bp.route("/returning_guests", methods=["GET", "POST"])
def returning_guests_page():
    """
    Returning Guests Page
    Renders the returning guests tables (daily revisits + top returning customers).
    """

    # Load branches from environment (same pattern as your SPH page)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults
    branch_guid = "all"
    start_date = (datetime.now()).strftime("%Y-%m-%d")
    end_date = (datetime.now()).strftime("%Y-%m-%d")

    # Allow GET params (bookmarks / direct links)
    if request.method == "GET":
        branch_guid = request.args.get("branch_guid") or branch_guid
        start_date = request.args.get("start_date") or start_date
        end_date = request.args.get("end_date") or end_date

    # Handle POST form submission
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )
        # support both naming styles to avoid mismatch
        start_date = request.form.get("start_date") or request.form.get("startDate") or start_date
        end_date = request.form.get("end_date") or request.form.get("endDate") or end_date

    return render_template(
        "returning_guests.html",   # <-- your returning guests HTML file
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date
    )
    


@guest_analysis_bp.route("/returning_customer_spend_insights", methods=["GET", "POST"])
def returning_customer_spend_insights_page():
    """
    Returning Customer Spend Insights Page
    Renders the returning-customer spend insight tables (Food vs Drinks + SPH).
    """

    # Load branches from environment (same pattern as your SPH page)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # Allow GET params (bookmarks / direct links)
    if request.method == "GET":
        branch_guid = request.args.get("branch_guid") or branch_guid
        start_date = request.args.get("start_date") or request.args.get("startDate") or start_date
        end_date = request.args.get("end_date") or request.args.get("endDate") or end_date

    # Handle POST form submission
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )
        # support both naming styles to avoid mismatch
        start_date = request.form.get("start_date") or request.form.get("startDate") or start_date
        end_date = request.form.get("end_date") or request.form.get("endDate") or end_date

    return render_template(
        "returning_customer_spend_insights.html",  # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    
@guest_analysis_bp.route("/card_insight", methods=["GET", "POST"])
def card_insight_page():
    """
    Card Insight Page

    Renders the Card Insight dashboard:
    - Card-level spend overview
    - Visit frequency
    - Cross-restaurant movement
    - Spend breakdown (Food vs Drinks)
    """

    # ---------------------------------------------------------
    # Load branches (same pattern as other dashboards)
    # ---------------------------------------------------------
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # ---------------------------------------------------------
    # Defaults (today → today)
    # ---------------------------------------------------------
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # ---------------------------------------------------------
    # GET: allow direct links / bookmarks
    # Example:
    # /card_insight?branch_guid=xyz&start_date=2026-03-01&end_date=2026-03-07
    # ---------------------------------------------------------
    if request.method == "GET":
        branch_guid = request.args.get("branch_guid") or branch_guid

        start_date = (
            request.args.get("start_date")
            or request.args.get("startDate")
            or start_date
        )

        end_date = (
            request.args.get("end_date")
            or request.args.get("endDate")
            or end_date
        )

    # ---------------------------------------------------------
    # POST: form submission
    # ---------------------------------------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

        # Support both naming styles (avoid frontend mismatch bugs)
        start_date = (
            request.form.get("start_date")
            or request.form.get("startDate")
            or start_date
        )

        end_date = (
            request.form.get("end_date")
            or request.form.get("endDate")
            or end_date
        )

    # ---------------------------------------------------------
    # Render template
    # ---------------------------------------------------------
    return render_template(
        "card_insights.html",  # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )