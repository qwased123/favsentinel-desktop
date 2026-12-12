"""PyInstaller entry point; keep absolute imports for frozen execution."""
from favsentinel.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
