from flask import Blueprint, request, jsonify, render_template
import os
import json
from datetime import datetime

service_metric_bp = Blueprint("service_metrics", __name__)



@service_metric_bp.route("/food_waittime", methods=["GET", "POST"])
def food_waittime_page():
    """
    Food Wait Time Page
    Renders Food vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "food_waittime.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    

@service_metric_bp.route("/drinks_waittime", methods=["GET", "POST"])
def drinks_waittime_page():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "drinks_waittime.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    
    

@service_metric_bp.route("/order_completion_time", methods=["GET", "POST"])
def order_completion_time():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "order_completion_time.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    



@service_metric_bp.route("/order_completion_to_pay", methods=["GET", "POST"])
def order_completion_to_pay():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "order_completion_to_pay.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    
    
    
@service_metric_bp.route("/table_turnover_time", methods=["GET", "POST"])
def table_turnover_time():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "table_turnover_time.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    

    
@service_metric_bp.route("/allergy_mix", methods=["GET", "POST"])
def allergy_mix():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "allergy_mix.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    

    
@service_metric_bp.route("/modifier_mix", methods=["GET", "POST"])
def modifier_mix():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "modifier_mix.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    
  
@service_metric_bp.route("/kitchen_bar_workload", methods=["GET", "POST"])
def kitchen_bar_workload():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "kitchen_bar_workload.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    
    

@service_metric_bp.route("/foh_sales", methods=["GET", "POST"])
def foh_sales():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "foh_sales.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    

@service_metric_bp.route("/foh_desserts_sales", methods=["GET", "POST"])
def foh_desserts_sales():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "foh_desserts_sales.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )
    
    
    

@service_metric_bp.route("/foh_mc_sales", methods=["GET", "POST"])
def foh_mc_sales():
    """
    drinks Wait Time Page
    Renders drinks vs Drinks wait time dashboard (bucketed by service).
    """

    # Load branches from environment (same pattern as other dashboards)
    branches = json.loads(os.getenv("RESTAURANTS", "{}"))

    # Defaults → today
    branch_guid = "all"
    start_date = datetime.now().strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")

    # -----------------------------
    # Handle GET (direct link / bookmarks)
    # -----------------------------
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

    # -----------------------------
    # Handle POST (form submission)
    # -----------------------------
    if request.method == "POST":
        branch_guid = (
            request.form.get("branch_guid")
            or request.form.get("branch_name")
            or branch_guid
        )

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

    return render_template(
        "foh_mc_sales.html",   # <-- create this template
        branches=branches,
        selected_branch=branch_guid,
        start_date=start_date,
        end_date=end_date,
    )