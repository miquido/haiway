from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol, Self, assert_type, final, overload
from uuid import UUID

from pytest import mark

from haiway import State, ctx, statemethod
from haiway.helpers import (
    Configuration,
    ConfigurationRepository,
    Directory,
    File,
    FileAccess,
    Files,
    HTTPClient,
    HTTPResponse,
    MQQueue,
)
from haiway.rabbitmq import RabbitMQ


@final
class Settings(Configuration):
    host: str = "localhost"


class _Picking(Protocol):
    @overload
    def __call__[Picked: State](self, kind: type[Picked], /) -> Picked | None: ...
    @overload
    def __call__[Picked: State](self, kind: type[Picked], /, *, default: Picked) -> Picked: ...


class _Making(Protocol):
    async def __call__[Made: State](self, kind: type[Made], /, *, copies: int = 1) -> Made: ...


@overload
def _doubled(self: Service, value: int, /) -> int: ...
@overload
def _doubled(self: Service, value: str, /) -> str: ...
def _doubled(self: Service, value: int | str, /) -> int | str:
    return value * 2


@final
class Service(State):
    step: int = 1

    @statemethod
    def advance(self, value: int, /, *, label: str = "") -> int:
        return value + self.step

    @statemethod
    async def described(self, value: int) -> str:
        return str(value + self.step)

    @statemethod[_Picking]
    def pick[Picked: State](
        self,
        kind: type[Picked],
        /,
        *,
        default: Picked | None = None,
    ) -> Picked | None:
        return default

    @statemethod[_Making]
    async def make[Made: State](
        self,
        kind: type[Made],
        /,
        *,
        copies: int = 1,
    ) -> Made:
        return kind()

    # negative control: the overloads need a protocol to be called
    doubled = statemethod(_doubled)


@final
class Chained(State):
    step: int = 1

    @statemethod
    def named(self) -> Chained:
        return self.updating(step=self.step + 1)

    @statemethod
    def itself(self) -> Self:
        return self


def test_method_giving_its_state_names_the_class() -> None:
    chained: Chained = Chained()
    assert assert_type(chained.named(), Chained).step == 2
    # the documented limit: ty can't carry `Self` through the decorator, the runtime can
    assert chained.itself() is chained  # ty: ignore[not-callable]


@mark.asyncio
async def test_calls_keep_their_types() -> None:
    settings: Settings = Settings()
    async with ctx.scope("typing", Service(step=2)):
        assert assert_type(Service.advance(1), int) == 3
        assert assert_type(Service(step=3).advance(1, label="a"), int) == 4
        assert assert_type(await Service.described(1), str) == "3"
        assert assert_type(await Service(step=3).described(1), str) == "4"
        assert assert_type(Service.pick(Settings), Settings | None) is None
        assert assert_type(Service.pick(Settings, default=settings), Settings) is settings
        assert assert_type(Service().pick(Settings), Settings | None) is None
        assert assert_type(Service().pick(Settings, default=settings), Settings) is settings
        assert assert_type(await Service.make(Settings), Settings) == settings
        assert assert_type(await Service().make(Settings, copies=2), Settings) == settings


def refuses_wrong_arguments() -> None:
    # negative controls: the parameters are checked through the class and the instance
    Service.advance("1")  # ty: ignore[invalid-argument-type]
    Service().advance("1")  # ty: ignore[invalid-argument-type]
    Service.advance(1, other="")  # ty: ignore[unknown-argument]
    Service.advance(1, label=2)  # ty: ignore[invalid-argument-type]
    Service.described("1")  # ty: ignore[invalid-argument-type, unused-coroutine]
    Service.pick(int)  # ty: ignore[invalid-argument-type]
    Service().pick(int)  # ty: ignore[invalid-argument-type]
    Service.make(int)  # ty: ignore[invalid-argument-type, unused-coroutine]
    Service().make(Settings, copies="2")  # ty: ignore[invalid-argument-type, unused-coroutine]
    Service.doubled(1)  # ty: ignore[not-callable]
    Service().doubled(1)  # ty: ignore[not-callable]


async def configurations_keep_the_requested_class(
    repository: ConfigurationRepository,
) -> None:
    default: Settings = Settings()
    assert_type(await ConfigurationRepository.load(Settings), Settings | None)
    assert_type(await repository.load(Settings), Settings | None)
    assert_type(await ConfigurationRepository.load(Settings, default=default), Settings)
    assert_type(await repository.load(Settings, default=default), Settings)
    assert_type(await ConfigurationRepository.load(Settings, required=True), Settings)
    assert_type(await repository.load(Settings, identifier="a", required=True), Settings)
    assert_type(await Settings.load(), Settings | None)
    assert_type(await Settings.load(default=default), Settings)
    assert_type(await Settings.load(required=True), Settings)
    assert_type(await ConfigurationRepository.configurations(), Sequence[str])
    assert_type(await ConfigurationRepository.define(default), None)
    assert_type(await repository.define("a", default), None)
    assert_type(await ConfigurationRepository.remove(Settings), None)
    # negative control: an identifier is defined along with a value
    await repository.define("a")  # ty: ignore[invalid-argument-type]


async def queues_keep_their_content(
    rabbitmq: RabbitMQ,
) -> None:
    accessing: AbstractAsyncContextManager[MQQueue[UUID]] = assert_type(
        await RabbitMQ.queue(
            "queue",
            content_encoder=_encoded,
            content_decoder=_decoded,
        ),
        AbstractAsyncContextManager[MQQueue[UUID]],
    )
    assert_type(
        await rabbitmq.queue(
            "queue",
            content_encoder=_encoded,
            content_decoder=_decoded,
        ),
        AbstractAsyncContextManager[MQQueue[UUID]],
    )
    async with accessing as queue:
        assert_type(await queue.publish(UUID(int=1)), None)


def _encoded(content: UUID) -> bytes:
    return content.bytes


def _decoded(content: bytes) -> UUID:
    return UUID(bytes=content)


async def files_and_requests_keep_their_results(
    client: HTTPClient,
    directory: Directory,
) -> None:
    assert_type(await File.read(), bytes)
    assert_type(Files.access(Path("file")), FileAccess)
    assert_type(await directory.traverse(), Sequence[FileAccess | Directory])
    assert_type(await HTTPClient.get(url="/"), HTTPResponse)
    assert_type(await client.get(url="/"), HTTPResponse)
