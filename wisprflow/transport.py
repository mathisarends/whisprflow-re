from collections.abc import AsyncIterable, AsyncIterator, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Protocol

from wisprflow.models import RuntimeRoute


class Transport(Protocol):
    def stream(
        self,
        requests: Iterable[bytes],
        *,
        route: RuntimeRoute,
        access_token: str,
        timeout: float,
    ) -> Iterable[bytes]: ...


class AsyncTransport(Protocol):
    def stream(
        self,
        requests: Iterable[bytes],
        *,
        route: RuntimeRoute,
        access_token: str,
        timeout: float,
    ) -> AbstractAsyncContextManager[AsyncIterable[bytes]]: ...


class GrpcTransport:
    def stream(
        self,
        requests: Iterable[bytes],
        *,
        route: RuntimeRoute,
        access_token: str,
        timeout: float,
    ) -> Iterable[bytes]:
        import grpc

        channel = grpc.secure_channel(
            f"{route.host}:{route.port}", grpc.ssl_channel_credentials()
        )
        method = channel.stream_stream(
            route.method,
            request_serializer=lambda value: value,
            response_deserializer=lambda value: value,
        )
        try:
            yield from method(
                requests,
                metadata=route.metadata(access_token),
                timeout=timeout,
            )
        finally:
            channel.close()


class AsyncGrpcTransport:
    @asynccontextmanager
    async def stream(
        self,
        requests: Iterable[bytes],
        *,
        route: RuntimeRoute,
        access_token: str,
        timeout: float,
    ) -> AsyncIterator[AsyncIterable[bytes]]:
        import grpc

        async with grpc.aio.secure_channel(
            f"{route.host}:{route.port}", grpc.ssl_channel_credentials()
        ) as channel:
            method = channel.stream_stream(
                route.method,
                request_serializer=lambda value: value,
                response_deserializer=lambda value: value,
            )
            yield method(
                requests,
                metadata=route.metadata(access_token),
                timeout=timeout,
            )
