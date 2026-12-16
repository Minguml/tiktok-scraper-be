def serve() -> None:
    """`uv run backend` starts the API on http://127.0.0.1:8000 (docs at /docs)."""
    import uvicorn

    uvicorn.run("backend.main:app", host="127.0.0.1", port=8000)
