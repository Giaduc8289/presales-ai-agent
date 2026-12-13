import os
from typing import Iterable


def get_required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Chưa cấu hình {name} trong file .env")
    return value


def get_optional_env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def missing_required_env(names: Iterable[str]) -> list[str]:
    return [name for name in names if not os.getenv(name, "").strip()]