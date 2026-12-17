## Summary

<!-- What changed and why. Link related issues (e.g. Closes #123 or Refs #123). -->

## Verification

Paste exact command outputs and counts (never just "tested manually"):

- `.venv/bin/ruff check src tests scripts`: <!-- pass / output -->
- `.venv/bin/mypy src`: <!-- pass / 0 issues -->
- `.venv/bin/pytest --cov=fscout --cov-fail-under=70`: <!-- e.g. 140 passed, 0 failed, 0 skipped; coverage: XX% -->
- `.venv/bin/python scripts/eval_extraction.py --offline`: <!-- pass / N/A if untouched -->

## Checklist

- [ ] Added or updated offline unit, property, or integration tests for changed behavior (using `tmp_path` only)
- [ ] Updated `docs/architecture.md`, `docs/testing.md`, `AGENTS.md`, and/or `README.md` in the same PR if behavior, config, CLI, API, or test floor changed
- [ ] Verified zero stray files (`faculty_data.*`, `universities.xlsx`, `schema.json`, `data/`) written to the repository root
