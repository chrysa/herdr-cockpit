# herdr-cockpit — Makefile minimal (standards chrysa).
# La CI (job « Docker tests » de .github/workflows/ci.yml) appelle `make docker-test`.

.DEFAULT_GOAL := help

# Image uv épinglée par digest (uv 0.13.17, Python 3.14, Debian trixie slim).
UV_IMAGE ?= ghcr.io/astral-sh/uv:0.13.17-python3.14-trixie-slim@sha256:4648f52de7c1fa4f0c72f5db9e57aac7eb079ffa2c0be692b7fe39ac0fd50fd3

.PHONY: help docker-test

help: ## Liste les cibles
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

docker-test: ## Lance pytest et cockpit/validate.py dans un conteneur jetable
	docker run --rm \
	  -e PYTHONDONTWRITEBYTECODE=1 \
	  -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_CACHE_DIR=/tmp/uv-cache \
	  -v "$(CURDIR)":/w:ro -w /w $(UV_IMAGE) sh -euc '\
	    apt-get update -qq >/dev/null && \
	    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends git >/dev/null && \
	    git config --global --add safe.directory "*" && \
	    git config --global user.name ci && git config --global user.email ci@localhost && \
	    uv sync --locked --no-build && \
	    uv run --locked --no-build pytest -p no:cacheprovider && \
	    uv run --locked --no-build python cockpit/validate.py'
