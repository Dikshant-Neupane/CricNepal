"""Vercel entrypoint: exposes the FastAPI app as a Python function."""
try:
    from api.main import app
except ImportError:  # Vercel may import with api/ as the working dir
    from main import app

__all__ = ["app"]
