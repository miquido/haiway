SHELL := sh
.ONESHELL:
.SHELLFLAGS := -eu -c
.DELETE_ON_ERROR:

SOURCES_PATH := src
TESTS_PATH := tests
BENCHMARKS_PATH := benchmarks

# load environment config from .env if able
-include .env

# a UV_PYTHON set in .env (e.g. UV_PYTHON=3.15.2) selects the interpreter for every uv command
ifdef UV_PYTHON
export UV_PYTHON
endif

ifndef UV_VERSION
	UV_VERSION := 0.14.0
endif

.PHONY: native uv_check venv sync update format lint test sanitize benchmark benchmark-server benchmark-otel benchmark-http benchmark-scope benchmark-uri docs docs-server docs-format docs-lint release


# Check installed UV version and install the pinned one if needed
uv_check:
	@echo 'Checking uv version...'

	# Install pinned version if not present
	@if ! command -v uv > /dev/null; then \
		echo '...installing uv $(UV_VERSION)...'; \
		curl -fLsS https://astral.sh/uv/$(UV_VERSION)/install.sh | sh; \
		if [ $$? -ne 0 ]; then \
			echo "...installing uv failed!"; \
			exit 1; \
		fi; \
	fi

	# Switch to the pinned version if a different one is installed
	@CURRENT_VERSION=$$(uv --version | head -n1 | cut -d" " -f2); \
	if [ "$$CURRENT_VERSION" != "$(UV_VERSION)" ]; then \
		echo "...switching uv $$CURRENT_VERSION to $(UV_VERSION)..."; \
		uv self update $(UV_VERSION) || curl -fLsS https://astral.sh/uv/$(UV_VERSION)/install.sh | sh; \
		if [ $$? -ne 0 ]; then \
			echo "...updating uv failed!"; \
			exit 1; \
		fi; \
	else \
		echo '...uv version is up-to-date!'; \
	fi

# Setup virtual environment for local development.
venv: uv_check
	@echo '# Preparing development environment...'
	@echo '...cloning .env...'
	@cp -n ./config/.env.example ./.env || :
	@echo '...preparing git hooks...'
	@cp -n ./config/pre-push ./.git/hooks/pre-push || :
	@echo '...preparing venv...'
	@uv sync --all-groups --all-extras --frozen --reinstall
	@echo '...development environment ready! Make targets and `uv run` use it without activation.'

# Sync environment with uv based on constraints
sync: uv_check
	@echo '# Synchronizing dependencies...'
	@uv sync --all-groups --all-extras --frozen
	@echo '...finished!'

# Rebuild the native extension in place - a changed C source is not picked up by sync
native: uv_check
	@echo '# Building native extension...'
	@uv run --with setuptools python setup.py build_ext --inplace --force
	@echo '...finished!'

# Update and lock dependencies from pyproject.toml
update: uv_check
	@echo '# Updating dependencies...'
	@uv sync --all-groups --all-extras --upgrade
	@echo '...finished!'

# Run formatter.
format:
	@uv run --frozen ruff check --quiet --fix $(SOURCES_PATH) $(TESTS_PATH) $(BENCHMARKS_PATH)
	@uv run --frozen ruff format --quiet $(SOURCES_PATH) $(TESTS_PATH) $(BENCHMARKS_PATH)

# Run linters and code checks.
lint:
	@uv run --frozen bandit -r $(SOURCES_PATH)
	@uv run --frozen ruff check $(SOURCES_PATH) $(TESTS_PATH) $(BENCHMARKS_PATH)
	@for platform in darwin linux win32; do uv run --frozen ty check --python-platform $$platform || exit 1; done

# Format Markdown docs and README
docs-format:
	@echo '# Formatting Markdown...'
	@uv run --frozen mdformat --wrap 100 README.md docs
	@echo '...finished!'

# Lint Markdown docs and README
docs-lint:
	@echo '# Linting Markdown...'
	@uv run --frozen pymarkdown --config .pymarkdown.json scan README.md docs
	@uv run --frozen mdformat --wrap 100 --check README.md docs
	@echo '...finished!'

# Run tests suite.
test:
	@uv run --frozen python -B -m pytest -v --cov=$(SOURCES_PATH)

# Run the tests against the native extension built with AddressSanitizer and UBSan, then
# rebuild it the usual way. Pass ARGS for pytest i.e. make sanitize ARGS="tests/test_state.py".
# Python objects go through `malloc` (PYTHONMALLOC) so the sanitizer sees them - which `-I`
# would ignore. Leaks are left to the refleak tests, CPython leaks at exit on purpose. The
# tests run with the python of the environment itself - `uv run` aborts with the sanitizer
# runtime preloaded into it.
SANITIZE_FLAGS := -fsanitize=address,undefined -fno-sanitize-recover=undefined -fno-omit-frame-pointer -g -O1
sanitize: uv_check
	@echo '# Testing the native extension under AddressSanitizer and UBSan...'
	@if [ "$$(uname)" = "Darwin" ]; then \
		runtime="DYLD_INSERT_LIBRARIES=$$(clang -print-resource-dir)/lib/darwin/libclang_rt.asan_osx_dynamic.dylib"; \
	else \
		export CC=gcc LDSHARED="gcc -shared"; \
		runtime="LD_PRELOAD=$$(gcc -print-file-name=libasan.so)"; \
	fi; \
	CFLAGS="$(SANITIZE_FLAGS)" LDFLAGS="-fsanitize=address,undefined" uv run --frozen --with setuptools python setup.py -q build_ext --inplace --force; \
	unset CC LDSHARED; \
	export "$$runtime"; \
	export ASAN_OPTIONS="detect_leaks=0:halt_on_error=1:abort_on_error=1" UBSAN_OPTIONS="halt_on_error=1:print_stacktrace=1" PYTHONMALLOC=malloc HAIWAY_FUZZ_ROUNDS="$${HAIWAY_FUZZ_ROUNDS:-20000}"; \
	status=0; "$${UV_PROJECT_ENVIRONMENT:-.venv}/bin/python" -B -m pytest -q -p no:cacheprovider $(ARGS) || status=$$?; \
	unset DYLD_INSERT_LIBRARIES LD_PRELOAD; \
	uv run --frozen --with setuptools python setup.py -q build_ext --inplace --force; \
	exit $$status

# Measure the line coverage of the native extension by the tests, then rebuild it the usual way.
# The annotated sources (`#####` marks a line never run) are left in build/coverage. Pass ARGS for
# pytest i.e. make coverage-native ARGS="tests/test_state.py".
coverage-native: uv_check
	@echo '# Measuring the coverage of the native extension...'
	@rm -rf build/coverage && mkdir -p build/coverage; \
	find build -name '_nstruct.gc*' -delete 2>/dev/null; \
	CFLAGS="--coverage -O0" LDFLAGS="--coverage" uv run --frozen --with setuptools python setup.py -q build_ext --inplace --force; \
	status=0; uv run --frozen python -B -m pytest -q -p no:cacheprovider $(ARGS) || status=$$?; \
	objects="$$(dirname "$$(find build -name '_nstruct.gcno' | head -n 1)")"; \
	gcov -o "$$objects" src/haiway/_native/_nstruct.c \
		| grep -A1 "File 'src/haiway/_native/" | grep -v '^--' | paste - - \
		| sed -E "s/File 'src\/haiway\/_native\/([^']+)'.*executed:([0-9.]+%) of ([0-9]+)/\2 of \3 \1/"; \
	mv ./*.gcov build/coverage/; \
	uv run --frozen --with setuptools python setup.py -q build_ext --inplace --force; \
	exit $$status

# Measure the performance of State operations, pass ARGS for the options of the script i.e.
# make benchmark ARGS="--json before.json" or make benchmark ARGS="--compare before.json".
benchmark:
	@uv run --frozen python benchmarks/state_benchmark.py $(ARGS)

# Measure the overhead of the Starlette and FastAPI integrations, same ARGS as benchmark.
# Run with -O, as production does, to leave out the debug bookkeeping of observability.
benchmark-server:
	@uv run --frozen python -O benchmarks/server_benchmark.py $(ARGS)

# Measure the OpenTelemetry bridge against the logger backend, same ARGS as benchmark.
benchmark-otel:
	@uv run --frozen python -O benchmarks/opentelemetry_benchmark.py $(ARGS)

# Measure the context - scopes, state, updates, tasks and events - same ARGS as benchmark.
benchmark-scope:
	@uv run --frozen python -O benchmarks/scope_benchmark.py $(ARGS)

# Measure the HTTP client - facade, HTTPX backend and responses - same ARGS as benchmark.
benchmark-http:
	@uv run --frozen python -O benchmarks/http_benchmark.py $(ARGS)

# Measure URITemplate - creation, expansion and matching - same ARGS as benchmark.
benchmark-uri:
	@uv run --frozen python -O benchmarks/uri_template_benchmark.py $(ARGS)

# Build documentation for production
docs:
	@echo '# Building documentation...'
	@uv run --frozen mkdocs build --clean --strict
	@echo '...documentation built in site/ directory!'

# Build and serve documentation locally
docs-server:
	@echo '# Starting documentation server...'
	@uv run --frozen mkdocs serve --dev-addr 127.0.0.1:8000

release: lint test
	@echo '# Preparing release...'
	@uv build
	@uv publish
	@echo '...finished!'
