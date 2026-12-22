# video-clipper: проверки и тесты.
# Интерпретатор — из .venv проекта (там mediafetch, yt-dlp, pytest, ruff, pytest-cov).

PY ?= .venv/bin/python

.PHONY: check lint test test-fast cov

# Быстрая проверка перед коммитом: линтер + тесты в 4 процесса.
check: lint test-fast

lint:
	$(PY) -m ruff check src tests

# Полный прогон в один процесс (как в README).
test:
	$(PY) -m pytest tests/ -q

# То же самое, но параллельно: на 4 vCPU ~в 2 раза быстрее.
test-fast:
	$(PY) -m pytest tests/ -q -n 4

# Покрытие: порог задан в pyproject.toml ([tool.coverage.report] fail_under).
cov:
	$(PY) -m pytest tests/ -q -n 4 --cov=video_clipper --cov-report=term-missing
