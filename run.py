"""Entry point: run the Factory Floor Traffic & Bay Interlock System.

Usage:
    python run.py            # serves on http://127.0.0.1:5000
    PORT=8080 python run.py  # custom port

Environment:
    FACTORY_DB_PATH                 SQLite file (default ./factory_interlock.db)
    FACTORY_YELLOW_SECONDS etc.     timing overrides (see app/config.py)
"""
import os

from app.api.flask_app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5000")),
        threaded=True,
    )
