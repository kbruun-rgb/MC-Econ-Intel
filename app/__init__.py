import os
from datetime import timezone
from zoneinfo import ZoneInfo

from flask import Flask, redirect, url_for, request
from flask_login import LoginManager, current_user, login_user
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "auth.login"


def create_app():
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object("config.Config")

    # Must happen before any blueprint is imported: those blueprints (via
    # app.library_scan / app.files) do `from config import ECON_LIBRARY_ROOT,
    # ANALYSES_ROOT` at import time, so config's module attributes have to
    # already point at the hydrated cache by then.
    import config

    if config.CONTENT_SOURCE == "cloud":
        from app.cloud_storage import hydrate_from_cloud

        (
            config.ECON_LIBRARY_ROOT,
            config.ANALYSES_ROOT,
            config.BIBLE_ROOT,
            config.INDUSTRY_REPORTS_ROOT,
        ) = hydrate_from_cloud()

    db.init_app(app)
    login_manager.init_app(app)

    from app.models import ActivityEvent, User, is_deactivated

    @login_manager.user_loader
    def load_user(user_id):
        # A deactivated account has no valid session, even one already open.
        user = db.session.get(User, int(user_id))
        if user is None or is_deactivated(user.id):
            return None
        return user

    from app.auth import auth_bp
    from app.main import main_bp
    from app.dashboards import dashboards_bp
    from app.reports import reports_bp
    from app.industry_reports import industry_reports_bp
    from app.topics_routes import topics_bp
    from app.files import files_bp
    from app.narrative_routes import narrative_bp
    from app.oauth_server import oauth_bp

    @app.template_filter("eastern")
    def format_eastern(dt, fmt="%b %d, %Y %I:%M %p"):
        # Timestamps are stored naive via db.func.now() -- Neon Postgres's
        # server clock is UTC, so naive here means UTC, not local. Kayla's
        # in DC; the /activity page showed raw UTC until she asked for this.
        if dt is None:
            return "—"
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        eastern = dt.astimezone(ZoneInfo("America/New_York"))
        return eastern.strftime(fmt) + " ET"

    @app.context_processor
    def inject_is_admin():
        return {"is_admin": current_user.is_authenticated and current_user.email in config.ADMIN_EMAILS}

    @app.context_processor
    def inject_topic_hubs():
        # Every page's nav needs the topic list for the "Topics" dropdown --
        # injected here rather than passed by each view so it can't drift
        # out of sync on a view that forgets to pass it.
        return {"topic_hubs": config.TOPIC_HUBS}

    @app.context_processor
    def inject_asset_version():
        # A style.css edit changed layout multiple times in one afternoon
        # this session, and a stale browser-cached copy of the file (same
        # filename every deploy) made an already-fixed layout look broken.
        # Query-string cache-busting off the file's own mtime means every
        # CSS change is visible immediately without anyone needing a hard
        # refresh, while unrelated deploys still get the cached copy.
        css_path = os.path.join(app.static_folder, "css", "style.css")
        try:
            asset_version = int(os.path.getmtime(css_path))
        except OSError:
            asset_version = 0
        return {"asset_version": asset_version}

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(dashboards_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(industry_reports_bp)
    app.register_blueprint(topics_bp)
    app.register_blueprint(files_bp)
    app.register_blueprint(narrative_bp)
    app.register_blueprint(oauth_bp)

    # Route-level @login_required decorators guard every page and file
    # response individually (see each blueprint) -- this hook is a second,
    # coarse-grained backstop so a newly added route can never accidentally
    # ship unauthenticated by omission.
    #
    # The oauth.* routes are the OAuth authorization server's wire protocol
    # (see app/oauth_server.py): metadata/register/token are called directly
    # by an MCP client, never a logged-in browser, so they must stay
    # reachable unauthenticated. oauth.authorize *does* require a login, but
    # handles that redirect itself (preserving the full query string via
    # request.full_path) -- this hook's own redirect only forwards
    # request.path, which would drop client_id/redirect_uri/code_challenge.
    EXEMPT_ENDPOINTS = {
        "auth.login",
        "static",
        "main.llms_txt",
        "oauth.metadata",
        "oauth.register",
        "oauth.token",
        "oauth.authorize",
        "narrative.email_unsubscribe",
    }

    # Lets a plain URL-fetch AI tool (no session, no cookies) read gated
    # content via ?token=... instead of a real login -- see
    # User.api_token in app/models.py. Deliberately excludes main.* (the
    # /connect pages and any future account-management routes), so a leaked
    # token can only ever read content, never view or regenerate itself.
    TOKEN_ELIGIBLE_BLUEPRINTS = {"dashboards", "reports", "industry_reports", "topics", "files"}

    @app.before_request
    def enforce_login():
        if request.endpoint in EXEMPT_ENDPOINTS:
            return None
        if not current_user.is_authenticated:
            token = request.args.get("token")
            if token and request.blueprint in TOKEN_ELIGIBLE_BLUEPRINTS:
                token_user = User.query.filter_by(api_token=token).first()
                if token_user and not is_deactivated(token_user.id) and token_user.api_token_is_valid():
                    login_user(token_user)
                    token_user.record_api_token_use(request.remote_addr)
                    db.session.commit()
                    return None
            return redirect(url_for("auth.login", next=request.path))
        return None

    # Which blueprints represent an actual "page" a user looked at, for the
    # /activity engagement log -- excludes files (raw dashboard/report bytes,
    # far too high-volume and not itself a page) and auth (the login event is
    # logged explicitly in auth.py instead, since a GET on /login happens
    # before anyone's authenticated).
    TRACKED_BLUEPRINTS = {"main", "dashboards", "reports", "industry_reports", "topics"}
    # The admin pages' own view counts would just be Kayla checking them,
    # not client engagement -- excluded so they don't pollute the log.
    UNTRACKED_ENDPOINTS = {"main.health", "main.activity", "main.admin_revoke_key", "main.admin_revoke_oauth"}

    @app.after_request
    def record_page_view(response):
        if (
            request.method == "GET"
            and response.status_code == 200
            and current_user.is_authenticated
            and request.blueprint in TRACKED_BLUEPRINTS
            and request.endpoint not in UNTRACKED_ENDPOINTS
        ):
            db.session.add(
                ActivityEvent(user_id=current_user.id, event_type="view", endpoint=request.endpoint, path=request.path)
            )
            db.session.commit()
        return response

    @app.after_request
    def set_referrer_policy(response):
        # Query-string tokens can leak via the Referer header if a page ever
        # links out to a third-party URL -- this app never does, but it's a
        # one-line safeguard now that URLs can carry an auth token at all.
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    with app.app_context():
        db.create_all()

    return app
