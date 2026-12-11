# Easily overlooked features - check here before writing it yourself

Haiway ships many small pieces agents tend to reimplement with stdlib or third-party code. If you
are about to write the thing in the left column, use the right one instead. Everything here is
importable from the root `haiway` package; verify signatures with `help(...)` or the docs before
use.

## Instead of ... use ...

| About to write | Use |
| --- | --- |
| `os.getenv`, `os.environ[...]`, manual casting | `getenv_str/int/float/bool/base64`, `getenv`, `parse_bool`; `load_env()` reads `.env`; in a `State`, `DefaultEnv("NAME", mapping=int, fallback=..., required=True)` |
| `field(default_factory=...)`, `__post_init__` defaults | `Default(value)`, `Default(factory=fn)`, `DefaultFactory(fn, *args)`, `DefaultEnv(...)` |
| hand-written validation in `__init__` | `Annotated[T, Validator(fn)]` (before the built-in validation, coerces raw input) and `Verifier(fn)` (after it, on the typed value); both return the value (what a `Verifier` returns is what is stored) and raise to reject; several of either compose in declaration order; `Annotated` is the outermost annotation of a `State` attribute, `TypedDict` key, `Function` parameter or return - only `Required`/`NotRequired`/`ReadOnly`/`Final` may wrap it or sit directly inside it (`Final[Annotated[int, X]]`, `Annotated[Final[int], X]`); write `Annotated[int \| None, ...]`, never `Annotated[int, ...] \| None`, `list[Annotated[...]]` or `Box[Annotated[...]]` (nested in a union, container, `Callable` or generic argument it raises `TypeError`; in a `TypeVar` bound, constraints or default it is accepted and ignored); items Haiway does not consume are kept as extras and read back with `State.attribute_annotations("field", Kind)` or `Function(fn).attribute_annotations("param" \| "return", Kind)` (declared names, not aliases; `kind` optional, a marker class is kept as the class so read it without `kind`); reference: `docs/guides/annotations.md` |
| nested `dataclasses.replace(...)` | `state.updating(...)`; for deep paths `AttributePath`: `User._.profile.name(user)` reads, `User._.profile.name(user, updated="new")` returns an updated copy validated as construction is (`ValidationError` with the path from the root), `User._.roles[0]` for items |
| JSON/dict (de)serialization, schema | `to_json`, `to_mapping`, `from_json`, `from_json_array`, `from_mapping`, `State.validate(value)`, `State.json_schema()`; `ignore_extra=True` on the `from_*` helpers skips keys which are not attributes |
| renaming/describing fields for APIs and LLM tools | `Alias`, `Description`, `Specification`, `Meta.of(...)` annotations; describe the type itself with `class X(State, description="...")` |
| masking secrets in repr/logs | `Annotated[str, Sensitive()]`; on a `TypedDict` key it hides that key wherever the `TypedDict` sits in the attribute (union, tuple, sequence, mapping value, nested `TypedDict`); rendering only - `to_json`, `to_mapping` and the schema keep the value |
| `Optional` sentinels, `None` meaning "unset" | `Missing` (`is Missing`), `without_missing(mapping)` to drop unset values |
| `list(x)`, `dict(x)`, `set(x)`, `tuple(x)` of unknown input | `as_tuple`, `as_list`, `as_set`, `as_dict`, `as_map` |
| immutable dict / metadata container | `Map`, `Meta` |
| `asyncio.create_task`, `asyncio.TaskGroup` | `ctx.spawn(...)` (scoped), jobs (`Jobs`) to outlive the scope |
| `asyncio.gather` | `gather(*coros)` (cancels the rest on failure) |
| semaphore + gather for N at a time | `concurrently(coros, concurrent_tasks=...)`, `execute_concurrently(handler, items, concurrent_tasks=...)`, `process_concurrently(source, handler, ...)` |
| merging async generators | `stream_concurrently(*sources)`, `stream2/3/4_concurrently` (keeps types); close early-left generators with `ctx.closing(gen)` |
| `run_in_executor`, `asyncio.to_thread` | `@asynchronous` (context is propagated; accepts `executor=`) |
| `asyncio.wait_for` | `@timeout(seconds)` |
| retry loops with sleep | `@retry(limit=..., delay=..., catching=...)` - `limit` is the number of retries |
| rate limiting, `asyncio.sleep` spacing | `@throttle(limit=..., period=...)` |
| `functools.lru_cache` on async, manual TTL dicts | `@cache(limit=..., expiration=...)`; shared/remote cache: `cache_externally(make_key=, read=, write=, clear=)` |
| `asyncio.Queue` / async iterator plumbing | `AsyncQueue` (`enqueue`, `finish()` keeps buffered items), `AsyncStream` (`send` waits for the consumer) |
| cursor/offset paging loops | `Pagination.of(limit=..., token=...)` as the argument, `Paginated(items, pagination=...)` as the result |
| string-built URLs | `URITemplate.of("https://{tenant}.x.com/f{/name}{?page}")` - `expand`, `match`, `matches` (RFC 6570 subset) |
| `open(...)`, `pathlib` I/O in async code | `Files.access(path, create=...)`, `Files.traverse(path)` (`File`, `Directory`, `FileAccessing`; refuses symlinks, owner-only by default) |
| `tempfile.TemporaryDirectory`, `mkdtemp` (POSIX) | `TemporaryDirectory.prepared(...)` (scoped, removed on exit; default parent is the working directory; relative names only) |
| `open(dir / name)`, path joins inside a directory | `Directory.access(name, ...)`, `TemporaryDirectory.access(name, ...)` (opened relative to the directory, no `..`, no symlinks) |
| reading a slice of a file by seek | `File.read(start=..., length=...)` |
| `asyncio.create_subprocess_exec`, `subprocess.Popen` (POSIX) | `Subprocess.running(exe, *args, environment=..., directory=...)` (scope exit stops the whole tree; read `stdout`/`stderr` concurrently) |
| ad-hoc settings loading | `Configuration` + `ConfigurationRepository` (`.volatile(...)` in tests) |
| raw `httpx`/`aiohttp` client | `HTTPClient` with `haiway.httpx.HTTPXClient` |
| raw `asyncpg`, `pika`, ASGI middleware, OpenTelemetry SDK calls | `haiway.postgres`, `haiway.rabbitmq`, `haiway.starlette`/`haiway.fastapi`, `haiway.opentelemetry` - see `integrations.md` |
| `logging.getLogger`, `print` | `ctx.log_*`, `ctx.record_*`; `setup_logging(...)` once at startup, `JSONLogFormatter`, `LoggerObservability` |
| pub/sub with callbacks or global emitters | `ctx.send(EventState)` / `ctx.subscribe(EventType)` (scope-aware event bus; subscribe before sending) |
| `current_task().cancel()` / manual flags | `ctx.cancel()`, `ctx.check_cancellation()` |
| passing a trace id around | `ctx.trace_id()`, `ctx.trace_context()` |
| module-level singletons / DI container | `ctx.state(Type)`, `ctx.scope(...)`, `ctx.updating(...)`, `ctx.disposables(...)`, `ContextPresets` |
| mock/patch of services in tests | install a fake `State` in `ctx.scope(...)`; explicit state overrides a preset: `ctx.scope(preset, FakeService(...))` |
| `try/finally` around a resource | a disposable (async context manager yielding `State`) |

## Context features people forget

- `ctx.scope(..., kind="server"|"client"|"producer"|"consumer", isolated=True)` - span kind, and
  a task group and event bus of its own.
- `ctx.scope(..., links=(ObservabilityLink.current(),))` starts a new trace of its own, with no
  parent, which refers to the linked scopes (`ObservabilityLink` is from `haiway`; `current()`
  raises `ContextMissing` outside a scope). Jobs use it: each try runs in a new trace linked to the
  scope which spawned the job. A job spawned outside any scope has no origin: no link, and the
  try stays in the trace of the scope the executor runs in, if any.
- `ctx.state(Type, default=...)` and `ctx.contains_state(Type)` for optional dependencies; a
  `State` with no required attribute is built from its defaults when absent.
- `ContextPresets.of(name, *state, disposables=(factories...))` + `with ctx.presets(...)` for
  environments (dev/test/prod) selected by name.
- `ctx.record_*` takes `event=`, or `metric=, value=, kind="counter"|"histogram"|"gauge"`
  (optional `unit=`), each optionally with `attributes=`, or `attributes=` alone. The scope's
  observability level filters what is recorded.
- `ctx.log_debug/warning/error` take `exception=`; `ctx.log_info` does not, and there is no
  `ctx.log_critical`.
- `@statemethod` gives both `Service.method(...)` (context lookup) and `instance.method(...)`.

## Before adding a dependency to the project

Check this list, `haiway.__all__` and the docs first. A new third-party library for retries, caching,
env parsing, async queues, HTTP or Postgres access almost certainly duplicates something here.
