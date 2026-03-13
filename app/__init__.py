from flask import Flask, render_template, jsonify

def create_app():
    app = Flask(__name__)
    app.config.from_object("config.Config")

    @app.route("/")
    def index():
        return render_template("index.html")

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        return render_template("signup.html", restaurants=app.config["RESTAURANTS"])


    # Register routes
    from app.toast.routes import toast_bp
    app.register_blueprint(toast_bp)
    
    from app.backend.routes import brother_marcus_bp
    app.register_blueprint(brother_marcus_bp)
    
    from app.pages.guest_analysis import guest_analysis_bp
    app.register_blueprint(guest_analysis_bp)
    
    from app.pages.service_metrics import service_metric_bp
    app.register_blueprint(service_metric_bp)
    
    from app.pdf.food_wait_report import pdf_bp
    app.register_blueprint(pdf_bp)
    
    
    return app
