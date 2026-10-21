"""Tiny .env loader so the tool has no dependency beyond requests + PyYAML."""
import os


def load_env(path=None):
    path = path or os.environ.get("DD2DASH0_ENV_FILE") or os.path.join(os.getcwd(), ".env")
    if not os.path.exists(path):
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")
        path = here if os.path.exists(here) else path
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
