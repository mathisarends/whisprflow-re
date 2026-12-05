import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Self, overload

from wisprflow.audio import normalized_audio
from wisprflow.audio_input import AudioInput
from wisprflow.auth import (
    DefaultPublishableKeyResolver,
    DesktopAuth,
    DesktopSessionStore,
    PublishableKeyResolver,
    SupabaseTokenRefresher,
)
from wisprflow.desktop_preferences import DesktopPreferencesStore
from wisprflow.models import (
    AppType,
    AuthStatus,
    RuntimeRoute,
    TranscriptionContext,
    TranscriptionOptions,
    TranscriptResult,
)
from wisprflow.protocol import decode_async_responses, decode_responses, encode_requests
from wisprflow.transport import (
    AsyncGrpcTransport,
    AsyncTransport,
    GrpcTransport,
    Transport,
)

type AudioSource = str | Path | bytes | AudioInput


def _read_audio(source: AudioSource) -> bytes:
    match source:
        case bytes():
            return source
        case str() | Path():
            with normalized_audio(source) as audio:
                return audio
        case AudioInput():
            return source.capture()
        case _:
            raise TypeError(f"Unsupported audio source: {type(source)!r}")


@dataclass(frozen=True, slots=True)
class _PreparedTranscription:
    requests: tuple[bytes, ...]
    options: TranscriptionOptions
    route: RuntimeRoute
    access_token: str


class _Client[TransportT]:
    _default_transport: Callable[[], TransportT]

    def __init__(
        self,
        *,
        auth: Callable[[], str],
        user_id: str | Callable[[], str],
        route: RuntimeRoute | Callable[[], RuntimeRoute] | None = None,
        options_provider: Callable[[AppType], TranscriptionOptions] | None = None,
        transport: TransportT | None = None,
        timeout: float = 90.0,
    ) -> None:
        self._auth = auth
        self._user_id_provider: Callable[[], str]
        if isinstance(user_id, str):
            self._user_id_provider = lambda: user_id
        else:
            self._user_id_provider = user_id
        resolved_route = route or RuntimeRoute()
        self._route_provider: Callable[[], RuntimeRoute]
        if isinstance(resolved_route, RuntimeRoute):
            self._route_provider = lambda: resolved_route
        else:
            self._route_provider = resolved_route
        self._options_provider = options_provider
        self._transport = transport or self._default_transport()
        self._timeout = timeout

    @classmethod
    def from_desktop(
        cls,
        *,
        session_path: Path | None = None,
        supabase_anon_key: str | None = None,
        publishable_key_resolver: PublishableKeyResolver | None = None,
        config_path: Path | None = None,
        auto_discover: bool = True,
        use_desktop_preferences: bool = False,
        preferences_config_path: Path | None = None,
        preferences_database_path: Path | None = None,
        route: RuntimeRoute | None = None,
        transport: TransportT | None = None,
        timeout: float = 90.0,
    ) -> Self:
        """Reuse the official desktop login without modifying the application.

        The edge proxy is the patch-free default. Supabase refresh configuration
        is resolved lazily from an explicit key, SDK config, environment, or the
        installed desktop application. Pass ``auto_discover=False`` to disable
        inspection of the desktop bundle. Pass ``use_desktop_preferences=True``
        to reload preferences from the official desktop files for requests that
        do not supply explicit options.
        """
        store = DesktopSessionStore(session_path)
        if publishable_key_resolver is not None and (
            supabase_anon_key is not None or config_path is not None
        ):
            raise ValueError(
                "A custom 'publishable_key_resolver' cannot be combined with "
                "'supabase_anon_key' or 'config_path'."
            )
        resolver = publishable_key_resolver or DefaultPublishableKeyResolver(
            explicit_key=supabase_anon_key,
            config_path=config_path,
            auto_discover=auto_discover,
        )
        project_ref = store.project_ref
        refresher = (
            SupabaseTokenRefresher(project_ref=project_ref, key_resolver=resolver)
            if project_ref is not None
            else None
        )
        auth = DesktopAuth(store, refresher)
        options_provider = None
        if use_desktop_preferences:
            preferences = DesktopPreferencesStore(
                config_path=preferences_config_path,
                database_path=preferences_database_path,
            )
            options_provider = preferences.load
        return cls(
            auth=auth,
            user_id=lambda: auth.user_id,
            route=route or RuntimeRoute(),
            options_provider=options_provider,
            transport=transport,
            timeout=timeout,
        )

    def _auth_status(self) -> AuthStatus:
        if not isinstance(self._auth, DesktopAuth):
            raise TypeError("Auth status is only available for desktop authentication.")
        return self._auth.status()

    def _prepare_transcription(
        self,
        source: AudioSource,
        *,
        options: TranscriptionOptions | None,
        context: TranscriptionContext | None,
    ) -> _PreparedTranscription:
        audio = _read_audio(source)
        if not audio:
            raise ValueError("'audio' must not be empty.")
        if options is None:
            app_type = context.app_type if context is not None else AppType.OTHER
            options = (
                self._options_provider(app_type)
                if self._options_provider is not None
                else TranscriptionOptions()
            )
        access_token = self._auth()
        user_id = self._user_id_provider()
        route = self._route_provider()
        requests = tuple(
            encode_requests(
                user_id=user_id,
                audio=audio,
                options=options,
                context=context,
            )
        )
        return _PreparedTranscription(requests, options, route, access_token)


class WisprClient(_Client[Transport]):
    """Synchronous client for Wispr Flow transcription."""

    _default_transport = GrpcTransport

    def auth_status(self) -> AuthStatus:
        return self._auth_status()

    @overload
    def transcribe(
        self,
        source: str | Path,
        *,
        options: TranscriptionOptions | None = None,
        context: TranscriptionContext | None = None,
    ) -> TranscriptResult: ...

    @overload
    def transcribe(
        self,
        source: bytes,
        *,
        options: TranscriptionOptions | None = None,
        context: TranscriptionContext | None = None,
    ) -> TranscriptResult: ...

    @overload
    def transcribe(
        self,
        source: AudioInput,
        *,
        options: TranscriptionOptions | None = None,
        context: TranscriptionContext | None = None,
    ) -> TranscriptResult: ...

    def transcribe(
        self,
        source: AudioSource,
        *,
        options: TranscriptionOptions | None = None,
        context: TranscriptionContext | None = None,
    ) -> TranscriptResult:
        """Transcribe an audio file, normalized WAV payload, or input adapter."""
        prepared = self._prepare_transcription(source, options=options, context=context)
        responses = self._transport.stream(
            prepared.requests,
            route=prepared.route,
            access_token=prepared.access_token,
            timeout=self._timeout,
        )
        return decode_responses(responses, prepared.options)


class AsyncWisprClient(_Client[AsyncTransport]):
    """Asyncio client for Wispr Flow transcription."""

    _default_transport = AsyncGrpcTransport

    async def auth_status(self) -> AuthStatus:
        return await asyncio.to_thread(self._auth_status)

    async def transcribe(
        self,
        source: AudioSource,
        *,
        options: TranscriptionOptions | None = None,
        context: TranscriptionContext | None = None,
    ) -> TranscriptResult:
        """Transcribe using async gRPC and prepare the request off the event loop."""
        prepared = await asyncio.to_thread(
            self._prepare_transcription,
            source,
            options=options,
            context=context,
        )
        async with self._transport.stream(
            prepared.requests,
            route=prepared.route,
            access_token=prepared.access_token,
            timeout=self._timeout,
        ) as responses:
            return await decode_async_responses(responses, prepared.options)
