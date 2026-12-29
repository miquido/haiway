from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol, assert_type, final, overload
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
from haiway.helpers.statemethods import signedstatemethod
from haiway.rabbitmq import RabbitMQ


@final
class Settings(Configuration):
    host: str = "localhost"


class _Picking(Protocol):
    @overload
    def __call__[Picked: State](self, kind: type[Picked], /) -> Picked | None: ...
    @overload
    def __call__[Picked: State](self, kind: type[Picked], /, *, default: Picked) -> Picked: ...


@final
class Service(State):
    step: int = 1

    @statemethod
    def advance(self, value: int, /, *, label: str = "") -> int:
        return value + self.step

    @statemethod
    async def described(self, value: int) -> str:
        return str(value + self.step)

    @signedstatemethod[_Picking]
    def pick[Picked: State](
        self,
        kind: type[Picked],
        /,
        *,
        default: Picked | None = None,
    ) -> Picked | None:
        return default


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


def refuses_wrong_arguments() -> None:
    # negative controls: the parameters are checked through the class and the instance
    Service.advance("1")  # ty: ignore[invalid-argument-type]
    Service().advance("1")  # ty: ignore[invalid-argument-type]
    Service.advance(1, other="")  # ty: ignore[unknown-argument]
    Service.pick(int)  # ty: ignore[invalid-argument-type]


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
