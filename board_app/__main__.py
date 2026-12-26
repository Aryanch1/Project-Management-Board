"""Entry point: python -m board_app [--host H] [--port P] [--db PATH]"""

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
