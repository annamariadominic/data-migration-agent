# Spark needs Java 17. Use JAVA_HOME if set, else macOS java_home, else Homebrew's openjdk@17.
JAVA_HOME ?= $(shell /usr/libexec/java_home -v 17 2>/dev/null || brew --prefix openjdk@17 2>/dev/null)
export JAVA_HOME

.PHONY: sync test e2e live check format hooks smoke

sync:
	uv sync

test:
	uv run pytest -m "unit or spark"

e2e:
	uv run pytest -m e2e

live:
	uv run pytest -m live_llm

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright

format:
	uv run ruff format .
	uv run ruff check --fix .

hooks:
	git config core.hooksPath .githooks

smoke:
	uv run dma smoke
