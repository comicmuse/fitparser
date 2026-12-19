from __future__ import annotations

import logging

from flask import Flask
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

from runcoach.config import Config
from runcoach.db import RunCoachDB
from runcoach.scheduler import Scheduler
from runcoach.accounts import get_or_create_setup_token
from runcoach.mailer import Mailer

csrf = CSRFProtect()


def _log_setup_token(db: RunCoachDB) -> None:
    """While no users exist, print the one-time code /setup asks for."""
    token = get_or_create_setup_token(db)
    if token is None:
        return
    log = logging.getLogger(__name__)
    border = "=" * 64
    log.warning(border)
    log.warning("RunCoach isn't set up yet. Open /setup in a browser to create")
    log.warning("the first admin account. Setup code: %s", token)
    log.warning(border)


def create_app(config: Config | None = None) -> Flask:
    if config is None:
        config = Config.from_env()

    config.data_dir.mkdir(parents=True, exist_ok=True)
    db = RunCoachDB(config.db_path)

    _log_setup_token(db)

    app = Flask(__name__)
    hops = config.trusted_proxy_hops
    if hops:
        app.wsgi_app = ProxyFix(
            app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops, x_prefix=hops
        )
    app.secret_key = config.secret_key
    app.config["SECRET_KEY"] = config.secret_key  # For JWT
    app.config["RUNCOACH_CONFIG"] = config  # For API blueprint
    app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB
    app.config["config"] = config
    app.config["db"] = db
    app.config["mailer"] = Mailer(config)

    # CSRF protection for HTML forms only (not API)
    csrf.init_app(app)

    scheduler = Scheduler(config, db)
    app.config["scheduler"] = scheduler

    # Register blueprints
    from runcoach.web.routes import bp
    import runcoach.web.account_views  # noqa: F401  (registers account routes on bp)
    app.register_blueprint(bp)

    from runcoach.web.api import api_bp
    csrf.exempt(api_bp)  # Exempt API from CSRF (uses JWT instead)
    app.register_blueprint(api_bp)

    scheduler.start()

    return app


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="RunCoach web server")
    parser.add_argument("--port", type=int, default=None, help="Port to listen on (overrides FLASK_PORT, default: 5000)")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    if args.port is not None:
        config.flask_port = args.port
    app = create_app(config)
    app.run(host="0.0.0.0", port=config.flask_port, debug=config.flask_debug)


if __name__ == "__main__":
    main()
