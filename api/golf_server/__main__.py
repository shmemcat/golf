import os
import sys
from .application import create_app
from .schema import upgrade_schema

if sys.argv[1:] == ["migrate"]:
    app = create_app({"START_GOLF_WORKER": False})
    with app.app_context():
        upgrade_schema()
elif not sys.argv[1:] and os.environ.get("GOLF_STANDALONE_DEV") == "1":
    app = create_app()
    app.extensions["socketio"].run(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5103")),
        allow_unsafe_werkzeug=True,
    )
else:
    raise SystemExit("Use python -m golf_server migrate; serve with the documented single-worker command.")
