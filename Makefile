# Unified test entry (docs/execution/agent-rules.md, section 3).
#
#   make test                           all Python and frontend tests
#   make test-py [T="tests.test_x ..."] Python tests, optionally only some
#                                       (module, Class or Class.test_method)
#   make test-js [T=tests/test_x.cjs]   frontend tests (tests/*.cjs and tests/*.mjs)
#   make test-changed [FILES="a b"]     only Python/frontend tests affected by current changes
#   make test-changed-list [FILES="a"]  list affected tests without running them
#   make venv                           .venv from requirements-dev.txt, when it exists
#
# Multi-Agent defaults:
#   make sync-team-catalog              export local roles and presets to the repository
#   make check-team-catalog             validate the repository catalog without a local database
#
# Frontend (web/README.md): the page assets/dashboard.html is built from web/src and committed.
#
#   make web-deps                       node_modules from package-lock.json (npm ci)
#   make build                          rebuild assets/dashboard.html from web/src
#   make build-check                    fail when assets/dashboard.html differs from a fresh build
#   make verify-split                   check the page against the pre-split page (tatai-v1)
#   make build-shell [SHELL_OUT=dir]    the relay web shell (strict CSP, hashed files) into build/shell,
#                                       with csp.txt, SHA256SUMS and files.json (not committed)
#
# Menu bar app (docs/design/macos-app.md), Swift Package Manager in macos/. Not part of make test.
#
#   make macos-build                    release build and unsigned .app in macos/.build/app
#   make macos-install                  guarded install and restart of dist/Tower.app
#   make macos-test                     swift test (fakes only: no real service, port or login item)
#
# Every suite runs through tests/harness/isolate.py: a throw-away HOME, an
# environment rebuilt without host or board variables, stubs in front of real
# host commands and a guard that fails the run when a test reaches the real
# system. Run tests only this way: product modules derive their data paths from
# HOME, so a bare `python3 -m unittest` reads the production board's data.

SHELL = /bin/sh
PYTHON3 = python3
NODE = node
SWIFT = swift
VENV = .venv
T =
FILES =

# Suites run on the project virtual environment when it exists.
TEST_PYTHON = `if [ -x $(VENV)/bin/python ]; then echo $(VENV)/bin/python; else echo $(PYTHON3); fi`
ISOLATE = $(TEST_PYTHON) tests/harness/isolate.py

SHELL_OUT = build/shell

.PHONY: test test-py test-js test-changed test-changed-list venv sync-team-catalog check-team-catalog web-deps build build-check build-shell verify-split macos-build macos-install macos-test

test:
	@$(ISOLATE) all

test-py:
	@$(ISOLATE) py $(T)

test-js:
	@$(ISOLATE) js $(T)

test-changed:
	@$(TEST_PYTHON) tests/harness/select_tests.py $(FILES)

test-changed-list:
	@$(TEST_PYTHON) tests/harness/select_tests.py --list $(FILES)

venv:
	@if [ -f requirements-dev.txt ]; then \
		$(PYTHON3) -m venv $(VENV) && $(VENV)/bin/python -m pip install -r requirements-dev.txt; \
	else \
		echo "requirements-dev.txt not found; nothing to install"; \
	fi

sync-team-catalog:
	@$(PYTHON3) -B scripts/sync_team_catalog.py

check-team-catalog:
	@$(PYTHON3) -B scripts/sync_team_catalog.py --check-catalog

web-deps:
	npm ci --no-audit --no-fund

SESSIONBOARD_DASHBOARD ?= ../SessionBoard/assets/dashboard.html

build:
	@if [ -f ../SessionBoard/scripts/server.py ] && [ -d "$(dir $(SESSIONBOARD_DASHBOARD))" ]; then \
		$(NODE) web/build.mjs --also "$(SESSIONBOARD_DASHBOARD)"; \
	else \
		$(NODE) web/build.mjs; \
	fi

build-check:
	@tmp=`mktemp -d` || exit 1; \
	$(NODE) web/build.mjs --out "$$tmp/dashboard.html" >/dev/null || { rm -rf "$$tmp"; exit 1; }; \
	if ! cmp -s "$$tmp/dashboard.html" assets/dashboard.html; then \
		rm -rf "$$tmp"; echo "build-check: assets/dashboard.html is out of date; run make build and commit it" >&2; exit 1; \
	fi; \
	if [ -f ../SessionBoard/scripts/server.py ] && [ -f "$(SESSIONBOARD_DASHBOARD)" ]; then \
		if ! cmp -s "$$tmp/dashboard.html" "$(SESSIONBOARD_DASHBOARD)"; then \
			rm -rf "$$tmp"; echo "build-check: $(SESSIONBOARD_DASHBOARD) is out of date; run make build" >&2; exit 1; \
		fi; \
		echo "build-check: assets/dashboard.html and $(SESSIONBOARD_DASHBOARD) match web/src"; \
	else \
		echo "build-check: assets/dashboard.html matches web/src"; \
	fi; \
	rm -rf "$$tmp"

build-shell:
	@$(NODE) web/build.mjs --shell --out "$(SHELL_OUT)"

verify-split:
	@$(NODE) web/tools/verify-split.mjs

macos-build:
	@macos/scripts/build-app.sh

macos-install:
	@macos/scripts/install-app.sh $(INSTALL_ARGS)

macos-test:
	@$(SWIFT) test --package-path macos
