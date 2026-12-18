"""Package entrypoint: `python3 -m farmer`."""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
