"""Entrypoint for the Python engine starter."""

from __future__ import annotations

import os


def health_check() -> dict[str, str | bool]:
    return {
        "ok": True,
        "env": os.environ.get("APP_ENV", "development"),
    }


def main() -> int:
    print(health_check())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
