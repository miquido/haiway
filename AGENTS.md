# AGENTS

Haiway is a Python framework helping to build high-quality codebases. It focuses on strict typing and functional programming principles extended with structured concurrency concepts. It delivers opinionated, strict rules and patterns resulting in modular, safe, and highly maintainable applications.

## Development Toolchain

- Python: 3.15 only (`.python-version`) - ruff and ty target 3.15, CI tests 3.15. The free-threaded build is not supported yet, but the native code has to stay ready for it (see below)
- uv: pinned to 0.14.0 (`[tool.uv] required-version`, `UV_VERSION` in `Makefile`)
- Virtualenv: managed by uv at `./.venv`; `uv sync` installs every dependency group and integration extra it needs. Run tools through make targets or `uv run`, no activation required. Where a free-threaded 3.15t is installed, uv can resolve `.python-version` to it when it creates a fresh environment (a new worktree, `.venv-asan`), even with `UV_PYTHON=3.15`. Check that `uv run python -c "import sysconfig; print(sysconfig.get_config_var('Py_GIL_DISABLED'))"` prints `0`; if it does not, recreate the environment with `UV_PYTHON` set to the absolute path of the GIL interpreter (e.g. `/opt/homebrew/bin/python3.15`)
- Formatting: Ruff formatter (`make format`), no other formatter
- Linters/Type-checkers: Ruff, Bandit, ty (every rule an error, strict analysis, `src`, `tests` and `benchmarks` checked for darwin, linux and win32). Run via `make lint`. ty has no rule for missing or loose annotations - ruff `ANN` requires them and refuses `Any`
- Suppressions: fix the code first. What is left is a line-level `# ty: ignore[rule]` or `# noqa: RULE` with the reason, which only a test passing a wrong value on purpose may leave out - never a blanket one, and never a ty rule disabled in `pyproject.toml` short of a proven false positive with its issue linked. `# noqa: SLF001` marks access between the modules of haiway, and to the internals a test verifies, and needs no reason. An unused one is an error. `typing.cast` is banned, it is evaluated on each call
- Tests: using pytest, run using `make test` or targeted `pytest tests/test_...::test_...`
- Memory safety: `make sanitize` builds the native extension with AddressSanitizer and UBSan, runs the suite against it and rebuilds it the usual way (CI runs it on Linux). Use a separate environment for it (`UV_PROJECT_ENVIRONMENT=.venv-asan`). `HAIWAY_FUZZ_ROUNDS` lengthens the JSON fuzz of `tests/test_native_memory.py`. Any change of the C code has to pass it
- Native coverage: `make coverage-native` builds the extension with `--coverage`, runs the suite (or `ARGS`), prints the line coverage per C file and leaves the annotated sources (`#####` marks a line never run) in `build/coverage`. Paths it finds unreached go to `tests/test_native_paths.py`
- Native extension: `src/haiway/_native/` holds the C implementation of `State` storage, of the validation of every built-in annotation, and of the JSON and mapping conversions - there is no Python implementation of those. `make native` recompiles it (`uv sync` does not). Python keeps annotation resolution, generics, schemas, the hooks of the user and the conversion of values the extension does not know itself (dataclasses, objects with `to_mapping` and other custom types - `_basic_fallback` and `_recursive_mapping` in `attributes/state.py`); the extension calls Python only for those, and for the errors it reports through `ValidationError`. It still requires the GIL (`Py_mod_gil` in `_nstruct.c`), but is written to run without it: no borrowed reference into a container another thread could change, inputs snapshotted before user code runs on them, Python-side caches shared across threads either filled through a single atomic `setdefault` when what they keep is the same whichever thread computes it (no lock user code could re-enter), or guarded by a lock where the computation must happen once. Check readiness by running the suite on 3.15t with the GIL overridden: `UV_PROJECT_ENVIRONMENT=.venv-ft UV_PYTHON=3.15t PYTHON_GIL=0 uv run pytest` after building the extension for that interpreter
- Benchmarks: `make benchmark` measures State operations (`benchmarks/state_benchmark.py`); save a run with `ARGS="--json before.json"` and compare after a change with `ARGS="--compare before.json"`. Compare on the same machine, alternating runs, since single runs are noisy

## Project Layout

- `src/haiway/`: Core framework package.
  - `attributes/`: Attribute annotations, state objects, and validation helpers. `generics.py` binds type arguments and works out variance, `native.py` describes annotations to the native extension.
  - `_native/`: C sources of the native extension, one header per concern, compiled as a single unit by `_nstruct.c`; `_nstruct.pyi` is its stub.
  - `context/`: Structured-concurrency context management, scopes, and lifecycle utilities.
  - `helpers/`: Cross-cutting helpers for configuration, async orchestration, retries, throttling, HTTP adapters, file access, and message queues.
  - `fastapi/`: FastAPI application factory reusing the Starlette integration pieces, built on top of `fastapi`.
  - `httpx/`: Thin wrappers around `httpx2.AsyncClient` aligned with haiway abstractions.
  - `opentelemetry/`: OpenTelemetry integration and observability backend wiring.
  - `postgres/`: Async Postgres client, configuration, and typed row/state helpers built on top of `asyncpg` patterns.
  - `rabbitmq/`: Async RabbitMQ client/state helpers and typed queue/message abstractions built on top of `pika`.
  - `starlette/`: Starlette integration plugging the context into ASGI request handling - application context, middleware, and application factory built on top of `starlette`.
  - `types/`: Fundamental typed primitives (e.g., `Missing`, immutable containers) shared across modules.
  - `utils/`: Generic async utilities (queues, streams, env helpers, logging bootstrap, metadata helpers).
- `tests/`: Pytest suite mirroring package structure; keep new tests alongside the code they cover.
- `benchmarks/`: Dependency-free micro benchmarks, not part of the test run.
- `docs/`: MkDocs content, author guides, and API references; update navigation in `mkdocs.yml` when adding pages.
- `Makefile`: Entry point for common dev tasks (`format`, `lint`, `test`, `docs`, `docs-format`, `docs-lint`, `sync`, `update`).
- `pyproject.toml`: Project metadata, dependencies, and configuration.

Core public exports are centralized in `src/haiway/__init__.py`. Optional integration packages also expose public APIs from their own subpackages such as `haiway.postgres`, `haiway.rabbitmq`, `haiway.starlette`, `haiway.fastapi`, and `haiway.opentelemetry`.

## Style & Patterns

### Golden Rule

Apply to every design decision, new or changed code, and review:

- Use algebraic data types principles to avoid invalid state: make illegal combinations
  unrepresentable with unions, closed literal types and small value types, instead of optional
  fields that are only valid together or flags that are only meaningful in some states.
- Use a single source of truth and derive/compute other state from it: never store what can be
  computed, never repeat a name, value or list that already has a home.
- Use small, focused feature interfaces that are easily composable: one narrow responsibility per
  protocol, type or function, combined by composition rather than by growing one interface.

### Typing & Immutability

- Ensure latest, most strict typing syntax available from python 3.15+
- Strict typing only: no untyped public APIs, no loose `Any` unless required by third-party boundaries
- Prefer explicit attribute access with static types. Avoid dynamic `getattr` except at narrow boundaries.
- Prefer abstract immutable protocols: `Mapping`, `Sequence`, `Iterable` over `dict`/`list`/`set` in public types.
  Sequences, sets and mappings are all coerced to immutable containers (`tuple`, `frozenset` and the immutable `Map`).
- Use `final` where applicable; avoid inheritance, prefer type composition
- Use precise unions (`|`) and narrow with `match`/`isinstance`, avoid `cast` unless provably safe and localized
- Favor structural typing (Protocols) for async clients and adapters; runtime-checkable protocols like `HTTPRequesting` keep boundaries explicit.
- Guard immutability with assertions when crossing context boundaries; failure messages should aid debugging but never leak secrets.

### Concurrency & Async

- All I/O is async, keep boundaries async and use `ctx.spawn` for scoped tasks.
  `ctx.spawn` outside of any scope raises `ContextMissing`. Use jobs (`Jobs`)
  when work must outlive the current scope.
- Ensure structured concurrency concepts and valid coroutine usage
- Rely on haiway and asyncio packages with coroutines, avoid custom threading
- Await long-running operations directly; never block the event loop with sync calls.
- When bridging unavoidable sync APIs, prefer Haiway's `@asynchronous` helper.

### Exceptions & Error Translation

- Translate provider/SDK errors into appropriate typed exceptions
- Don’t raise bare `Exception`, preserve contextual information in exception construction
- Wrap third-party exceptions at the boundary and include actionable context (`provider`, `operation`, identifiers) while redacting sensitive payloads.

### Logging & Observability

- Use observability hooks from `ctx` helper (`ctx.log_debug/info/warning/error` and `ctx.record_debug/info/warning/error`) instead of `print`/`logging`.
- Record metrics, events, and attributes through the level-specific `ctx.record_*` helpers; there is no generic `ctx.record(...)` helper.
- Surface user-facing errors via structured events before raising typed exceptions.
- Jobs: the scope of each try of a job logs its exception like any `ctx.scope`, message and traceback through the backend. The records of the jobs runtime itself carry only the exception type and never job arguments, results or exception messages.

## Testing & CI

- No network in unit tests, mock providers/HTTP
- Keep tests fast and specific to the code you change, start with unit tests around new types/functions and adapters
- Use fixtures from `tests/` or add focused ones; avoid heavy integration scaffolding
- Linting/type gates must be clean: `make format` then `make lint`
- Mirror package layout in `tests/`; colocate new tests alongside features and prefer `pytest` parametrization over loops.
- Test async flows with `pytest.mark.asyncio`; use `ctx.scope` in tests to isolate state and avoid leaking globals.
- `reveal_type` is for local use, delete it before committing. The types users rely on are asserted with `assert_type` in `tests/test_*_typing.py` - extend them with the public surface.
- Tests and benchmarks are checked as strictly as `src`. A value of a wrong type given on purpose takes a `# ty: ignore[rule]` where it is given; `# noqa: ANN401` is for a value which is genuinely dynamic.
- Type a method called on a State through `@statemethod`. One with type parameters of its own or with overloads needs `signedstatemethod[Protocol]` (`helpers/statemethods.py`, internal to haiway and not exported) - a type checker loses those through a decorator - along with a typing test, as the method is not checked against the protocol.
- A State which declares attributes is `@final` - the runtime refuses to inherit from it, the decorator tells the type checker.

### Self-verification

- Ensure type checking soundness as a part of the workflow
- Do not mute or ignore errors, double-check correctness and seek for solutions
- Verify code correctness with unit tests or by running ad-hoc scripts
- Capture tricky edge cases in regression tests before fixing them to prevent silent behaviour changes.

## Documentation

- Public symbols: add NumPy-style docstrings. Include Parameters/Returns/Raises sections and rationale
- Internal and private helpers: avoid docstrings, keep names self-explanatory
- If behavior/API changes, update relevant docs under `docs/` and examples if applicable
- Skip module docstrings
- Add usage snippets that exercise async scopes; readers should see how to wire states through `ctx`.

### Docs (MkDocs)

- Site is built with MkDocs + Material and `mkdocstrings` for API docs.
- Author pages under `docs/` and register navigation in `mkdocs.yml` (`nav:` section), including feature pages for integrations such as HTTP, Postgres, RabbitMQ, OpenTelemetry, file access, and context utilities.
- Lint `make docs-lint` and format `make docs-format` after editing.
- Keep docstrings high‑quality; `mkdocstrings` pulls them into reference pages.
- When adding public APIs, update examples/guides as needed and ensure cross-links render.

## Security & Secrets

- Never log secrets or full request bodies containing keys/tokens
- Use environment variables for credentials, resolve via helpers like `getenv_str`

## Contribution Checklist

- Build: `make format` succeeds
- Quality: `make lint` is clean (Ruff, Bandit, ty)
- Tests: `make test` passes, add/update tests if behavior changes
- Types: strict, no ignores, no loosening of typing
- API surface: update `src/haiway/__init__.py` for core exports or the relevant integration subpackage exports for optional packages, and update docs if needed
