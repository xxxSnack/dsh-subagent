# Repository Rules

## Code Comments & Design Decisions
- **Explain "why" for agreed behaviors**: Whenever a specific software behavior, compatibility workaround, or non-obvious trade-off is explicitly discussed and decided with the user, you MUST add a concise `# why:` (or `// why:`) comment directly at the corresponding implementation site explaining **why** it is written that way, so future edits or agents do not accidentally revert or break it.

## Engineering Constraints
- **Zero third-party dependencies**: Keep `mcp_server.py` and `model_config.py` Python 3.11+ standard-library only; keep regex patterns linear-time.
- **Verification**: Before finishing changes, run `python -m py_compile mcp_server.py test_mcp_server.py` and `python -m unittest test_mcp_server`.
