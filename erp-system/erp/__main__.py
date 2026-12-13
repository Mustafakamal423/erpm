import os, sys
from .app import create_app

def main():
    app = create_app()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "init-db":
        app.init_db(os.environ.get("ERP_ADMIN_PASSWORD")); print("Database ready.")
    else:
        app.init_db(os.environ.get("ERP_ADMIN_PASSWORD"))
        app.run(host=os.environ.get("ERP_HOST", "127.0.0.1"), port=int(os.environ.get("ERP_PORT", "8000")))

main()
