import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from wisprflow import AsyncWisprClient, GrpcTransport, RuntimeRoute
from wisprflow.protocol import _message, _string


class FakeChannel:
    def __init__(self, target: str):
        self.target = target
        self.closed = False
        self.calls: list[dict] = []

    def stream_stream(self, method, *, request_serializer, response_deserializer):
        self.method = method
        self.request_serializer = request_serializer
        self.response_deserializer = response_deserializer

        def call(requests, *, metadata, timeout):
            self.calls.append(
                {
                    "requests": list(requests),
                    "metadata": metadata,
                    "timeout": timeout,
                }
            )
            yield b"first"
            yield b"second"

        return call

    def close(self):
        self.closed = True


@pytest.fixture
def grpc(monkeypatch):
    channels: list[FakeChannel] = []

    def secure_channel(target, credentials):
        channel = FakeChannel(target)
        channels.append(channel)
        return channel

    monkeypatch.setitem(
        sys.modules,
        "grpc",
        SimpleNamespace(
            secure_channel=secure_channel,
            ssl_channel_credentials=lambda: "ssl-credentials",
        ),
    )
    return channels


def test_the_route_determines_target_method_and_metadata(grpc):
    route = RuntimeRoute(host="proxy.example", port=8443)

    responses = list(
        GrpcTransport().stream(
            [b"request"], route=route, access_token="token", timeout=12.0
        )
    )

    channel = grpc[0]
    assert responses == [b"first", b"second"]
    assert channel.target == "proxy.example:8443"
    assert channel.method == route.method
    assert channel.calls[0]["requests"] == [b"request"]
    assert channel.calls[0]["metadata"] == route.metadata("token")
    assert channel.calls[0]["timeout"] == 12.0


def test_frames_are_sent_and_received_unwrapped(grpc):
    list(
        GrpcTransport().stream(
            [b"request"], route=RuntimeRoute(), access_token="token", timeout=1.0
        )
    )

    channel = grpc[0]
    assert channel.request_serializer(b"raw") == b"raw"
    assert channel.response_deserializer(b"raw") == b"raw"


def test_the_channel_is_closed_after_the_stream_is_drained(grpc):
    list(
        GrpcTransport().stream(
            [b"request"], route=RuntimeRoute(), access_token="token", timeout=1.0
        )
    )

    assert grpc[0].closed is True


def test_the_channel_is_closed_when_the_caller_stops_early(grpc):
    stream = GrpcTransport().stream(
        [b"request"], route=RuntimeRoute(), access_token="token", timeout=1.0
    )
    assert next(stream) == b"first"
    assert grpc[0].closed is False

    stream.close()

    assert grpc[0].closed is True


@pytest.mark.parametrize("cancel", [False, True])
def test_async_transcription_closes_the_grpc_channel(monkeypatch, cancel):
    route = RuntimeRoute(host="proxy.example", port=8443)
    channel = MagicMock()
    channel.__aenter__ = AsyncMock(return_value=channel)
    channel.__aexit__ = AsyncMock(return_value=False)
    secure_channel = MagicMock(return_value=channel)
    monkeypatch.setitem(
        sys.modules,
        "grpc",
        SimpleNamespace(
            aio=SimpleNamespace(secure_channel=secure_channel),
            ssl_channel_credentials=lambda: "ssl-credentials",
        ),
    )

    async def run():
        started = asyncio.Event()

        async def responses():
            started.set()
            if cancel:
                await asyncio.Future()
            yield _message(1, _message(1, _string(2, "Hello")))

        call = channel.stream_stream.return_value
        call.side_effect = lambda *args, **kwargs: responses()
        client = AsyncWisprClient(
            auth=lambda: "token", user_id="user-1", route=route, timeout=12.0
        )
        task = asyncio.create_task(client.transcribe(b"RIFF synthetic wav"))
        await asyncio.wait_for(started.wait(), timeout=5.0)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).final == "Hello"

        assert b"RIFF synthetic wav" in list(call.call_args.args[0])[-1]
        assert call.call_args.kwargs == {
            "metadata": route.metadata("token"),
            "timeout": 12.0,
        }

    asyncio.run(run())

    secure_channel.assert_called_once_with("proxy.example:8443", "ssl-credentials")
    assert channel.stream_stream.call_args.args == (route.method,)
    channel.__aexit__.assert_awaited_once()
