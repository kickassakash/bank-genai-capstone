import os


def env(name: str, default=None, cast=str, required: bool = False):
    """Read an environment variable with an optional type cast."""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        if required:
            raise RuntimeError(f"Missing required environment variable {name}")
        return default
    if cast is bool:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return cast(raw)
