# Unified test entry (docs/execution/agent-rules.md, section 3).
#
#   make test                           all Python and frontend tests
#   make test-py [T="tests.test_x ..."] Python tests, optionally only some
#                                       (module, Class or Class.test_method)
#   make test-js [T=tests/test_x.cjs]   frontend tests (tests/*.cjs and tests/*.mjs)
#   make venv                           .venv from requirements-dev.txt, when it exists
#
# Every suite runs through tests/harness/isolate.py: a throw-away HOME, an
# environment rebuilt without host or board variables, stubs in front of real
# host commands and a guard that fails the run when a test reaches the real
# system. Run tests only this way: product modules derive their data paths from
# HOME, so a bare `python3 -m unittest` reads the production board's data.

SHELL = /bin/sh
PYTHON3 = python3
VENV = .venv
T =

# Suites run on the project virtual environment when it exists.
TEST_PYTHON = `if [ -x $(VENV)/bin/python ]; then echo $(VENV)/bin/python; else echo $(PYTHON3); fi`
ISOLATE = $(TEST_PYTHON) tests/harness/isolate.py

.PHONY: test test-py test-js venv

test:
	@$(ISOLATE) all

test-py:
	@$(ISOLATE) py $(T)

test-js:
	@$(ISOLATE) js $(T)

venv:
	@if [ -f requirements-dev.txt ]; then \
		$(PYTHON3) -m venv $(VENV) && $(VENV)/bin/python -m pip install -r requirements-dev.txt; \
	else \
		echo "requirements-dev.txt not found; nothing to install"; \
	fi
