#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kilix

"""Read-aloud and dictation as clickable tab-bar chrome.

Two widgets: a speaking head that reads the active pane, and a microphone that
dictates into it. Everything audio-shaped happens in `kilix-voiced`, a separate
process — synthesising a screenful takes hundreds of milliseconds and
recognition takes seconds, and this code runs on kitty's UI thread. The fork
keeps only the two jobs that are impossible outside the process: reading a
pane's text, and writing to a pane's PTY.

The microphone is click-to-talk. Nothing opens the audio input device until a
click, there is no pre-roll buffer, and the daemon is not even started until a
widget is used. A terminal that listens by default would be indefensible.

Dictated text is never submitted. It is written without a trailing newline and
the sanitiser below removes every control character, so "never submits" is a
property of the code path rather than a policy someone has to remember.
`KILIX_VOICE_STT_SUBMIT=confirm` is strictly more permissive than that and its
dialog belongs to a later phase, so this fork treats it as `never` — the safe
direction to degrade in.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import subprocess
import termios
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .kilix_chrome.settings import chrome_enabled, chrome_value
from .rgb import color_from_int
from .utils import color_as_int, log_error, which

if TYPE_CHECKING:
    from .window import Window


SPEAK_ACTION = 'kilix_speak_active_pane'
DICTATE_ACTION = 'kilix_dictate_active_pane'
# Verified against the pinned Symbols Nerd Font Mono by glyph name, not merely
# by "the codepoint is mapped": an unmapped codepoint renders as tofu in the tab
# bar with no other symptom. Keep these in kitty.conf's symbol_map.
SPEAK_GLYPH = chr(0xf05cb)            # Material Design "account_voice"
MICROPHONE_GLYPH = chr(0xf036c)       # Material Design "microphone"
MICROPHONE_OFF_GLYPH = chr(0xf036d)   # Material Design "microphone_off"

# One vocabulary with the Kilix SDK. These defaults and choice tuples are the
# same ones config/kilix_sdk/settings.py declares; the fork re-reads rather than
# imports them, so a divergence here is a silent bug and not a crash.
TTS_ENGINES = ('espeak', 'mbrola', 'piper', 'off')
TTS_RATES = ('120', '150', '170', '200', '240')
TTS_EXTENTS = ('screen', 'scrollback', 'selection')
STT_ENGINES = ('vosk', 'vibevoice', 'whisper', 'whistle', 'off')
STT_MODELS = ('small-en-us', 'lgraph-en-us', 'vibevoice-asr-bitnet',
              'whisper-small-en', 'whisper-medium-en', 'whistle')
STT_MODEL_ENGINES = {
    'small-en-us': 'vosk',
    'lgraph-en-us': 'vosk',
    'vibevoice-asr-bitnet': 'vibevoice',
    'whisper-small-en': 'whisper',
    'whisper-medium-en': 'whisper',
    'whistle': 'whistle',
}
STT_MODEL_BYTES = {
    'small-en-us': 41205931,
    'lgraph-en-us': 130557655,
    'vibevoice-asr-bitnet': 1705771590,
    'whisper-small-en': 486100128,
    'whisper-medium-en': 1530459085,
    'whistle': 16937647,
}
STT_MODEL_REQUIRED_FILES = {
    'small-en-us': ('conf/model.conf', 'am/final.mdl'),
    'lgraph-en-us': ('conf/model.conf', 'am/final.mdl'),
    'vibevoice-asr-bitnet': (
        'vibeasr-lm-i2_s-embed-q6_k.gguf',
        'vibeasr-vae-encoder-i8_s.gguf',
    ),
    'whistle': ('whistle.cact',),
    'whisper-small-en': ('model.bin', 'config.json', 'tokenizer.json', 'vocabulary.txt'),
    'whisper-medium-en': ('model.bin', 'config.json', 'tokenizer.json', 'vocabulary.txt'),
}
# Where `kilix models install` puts a model kilix-voice uses in place, relative
# to the Kilix data directory; kilix-voice prefers a copy under voice/models.
STT_MODEL_CONTENT_DIRS = {
    'whisper-small-en': ('desktop-apps', 'assets', 'faster-whisper-small-en'),
    'whisper-medium-en': ('desktop-apps', 'assets', 'faster-whisper-medium-en'),
    'whistle': ('desktop-apps', 'assets', 'whistle'),
}
STT_MAX_SECONDS = ('15', '30', '60', '120')
_VOICE_TOKEN = re.compile(r'[A-Za-z0-9_+-]{1,32}')

_ACTIVE_COLOR = (color_as_int(color_from_int(0x8ae234)) << 8) | 2
_UNAVAILABLE_COLOR = (color_as_int(color_from_int(0x888a85)) << 8) | 2
_ERROR_COLOR = (color_as_int(color_from_int(0xef2929)) << 8) | 2
_ERROR_SECONDS = 5.0

_AVAILABILITY_CACHE: dict[str, bool] = {}
_AVAILABILITY_SIGNATURE: tuple[object, ...] | None = None
_AVAILABILITY_UNTIL = 0.0
_AVAILABILITY_SECONDS = 5.0

_CONTROL_TIMEOUT = 0.25
_CONTROL_MAX_BYTES = 1 << 16
_CONTROL_MAX_REQUEST_BYTES = 192 * 1024
_SPAWN_SETTLE_SECONDS = 0.25
_SPAWN_POLL_SECONDS = 0.02
# A SOCK_SEQPACKET send has to fit one datagram, and the pane behind an
# `unlimited` read extent can be megabytes of scrollback. This is a transport
# bound, not the user-facing KILIX_VOICE_TTS_MAX_CHARS cap: that one applies to
# *conditioned* text, and counting escape sequences here would cut in the wrong
# place. Every preset except `unlimited` is far below it.
_MAX_REQUEST_CHARS = 32768
_DICTATION_MAX_BYTES = 1 << 16
_DICTATION_STOP_SECONDS = 5.0

_VOICE_REFRESH_SECONDS = 0.1
_SPEECH_STATUS_SECONDS = 0.25
_SPEECH_RETRY_SECONDS = 5.0
_VOICE_TIMER_ID: int | None = None
_VOICE_LAST_SIGNATURE: tuple[object, ...] | None = None

@dataclass
class VoiceState:
    """What the widgets render and what the click dispatcher toggles."""

    speaking: bool = False
    listening: bool = False
    stopping: bool = False
    # Recorded when the microphone is clicked and never re-read, so a transcript
    # cannot land in a pane the user switched to mid-sentence.
    target_window_id: int = 0
    last_error_until: float = 0.0
    partial: str = ''
    dictation_socket: socket.socket | None = None
    dictation_path: str = ''
    # True while dictation_socket is the listening receiver and kilix-voiced's
    # connection has not been accepted yet; the listener is then kept here.
    dictation_awaiting_peer: bool = False
    dictation_listener: socket.socket | None = None
    # Bytes read from the daemon's connection that do not yet end a message.
    dictation_pending: bytes = b''
    stop_deadline: float = 0.0
    stop_limit: float = 0.0
    stop_confirmed: bool = False
    stop_uncertainty_reported: bool = False
    daemon_pid: int = 0
    speech_error_serial: int = 0
    speech_uncertainty_reported: bool = False
    next_speech_poll: float = 0.0


voice_state = VoiceState()


@dataclass(frozen=True)
class ModelInstallOffer:
    """The explicit transfer a disabled microphone can offer."""

    model: str
    size: int
    argv: tuple[str, ...]
    message: str


def _choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    """Read a preset choice, falling back rather than coercing.

    Matches the SDK's rule: an unrecognised value reads back as the default
    instead of being turned into something no interface ever offered.
    """
    value = chrome_value(name, default).strip().lower()
    return value if value in choices else default


def tts_engine() -> str:
    return _choice('KILIX_VOICE_TTS_ENGINE', 'espeak', TTS_ENGINES)


def tts_voice() -> str:
    # Not a preset list: the voice name is whatever the installed engine offers,
    # so it is shape-validated instead and passed through untouched.
    value = chrome_value('KILIX_VOICE_TTS_VOICE', 'en-us').strip()
    return value if _VOICE_TOKEN.fullmatch(value) else 'en-us'


def tts_rate() -> int:
    return int(_choice('KILIX_VOICE_TTS_RATE', '170', TTS_RATES))


def read_extent() -> str:
    return _choice('KILIX_VOICE_TTS_EXTENT', 'screen', TTS_EXTENTS)


def stt_engine() -> str:
    return _choice('KILIX_VOICE_STT_ENGINE', 'vosk', STT_ENGINES)


def stt_model() -> str:
    # VibeVoice has one model; choosing the engine alone selects it, exactly
    # as kilix-voice resolves it, so the chrome never checks a vosk payload.
    if stt_engine() == 'whistle':
        return 'whistle'
    if stt_engine() == 'vibevoice':
        return 'vibevoice-asr-bitnet'
    return _choice('KILIX_VOICE_STT_MODEL', 'small-en-us', STT_MODELS)


def stt_max_seconds() -> int:
    return int(_choice('KILIX_VOICE_STT_MAX_SECONDS', '30', STT_MAX_SECONDS))


def _storage_home() -> str:
    return os.environ.get('KILIX_STORAGE_HOME') or os.path.join(
        os.path.expanduser('~'), '.local', 'gpu_terminal', 'kilix')


def session_voice_dir() -> str:
    root = os.environ.get('KILIX_SESSION_HOME') or os.path.join(
        _storage_home(), 'session')
    return os.path.abspath(os.path.join(os.path.expanduser(root), 'voice'))


def data_voice_dir() -> str:
    root = os.environ.get('KILIX_DATA_HOME') or os.path.join(
        _storage_home(), 'data')
    return os.path.abspath(os.path.join(os.path.expanduser(root), 'voice'))


def control_socket_path() -> str:
    return os.path.join(session_voice_dir(), 'control.sock')


def _ensure_session_voice_dir() -> str:
    return _validated_session_voice_dir(create=True)


def _validated_session_voice_dir(create: bool = False) -> str:
    """Return the private real session directory, never following its leaf."""
    path = session_voice_dir()
    if create:
        parent = os.path.dirname(path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0)
    flags |= getattr(os, 'O_NOFOLLOW', 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise OSError(f'unsafe voice session directory: {path}') from error
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise OSError(f'voice session directory is not owned by this user: {path}')
        if create:
            os.fchmod(descriptor, 0o700)
        elif stat.S_IMODE(metadata.st_mode) != 0o700:
            raise OSError(f'voice session directory is not private: {path}')
    finally:
        os.close(descriptor)
    return path


def voice_daemon_target() -> tuple[list[str], str | None] | None:
    """Resolve kilix-voiced without relying on the caller's cwd."""
    # An explicitly installed command is the most reliable target. In
    # particular, do not let an incomplete development checkout shadow it.
    if executable := which('kilix-voiced'):
        return [executable], None
    source_home = os.environ.get('GPU_TERMINAL_SOURCE_HOME') or os.path.join(
        os.path.expanduser('~'), 'gpu_terminal')
    project = os.path.join(
        os.path.abspath(os.path.expanduser(source_home)),
        'kilix-apps', 'kilix-voice')
    candidate = os.path.join(project, 'kilix-voiced')
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return [candidate], project
    # Every Kilix launch exports KILIX_HOME. Its `voice` command installs the
    # exact kilix-voice closure pinned by this Kilix checkout before starting
    # the daemon, which also makes a fresh standalone checkout useful.
    if kilix_home := os.environ.get('KILIX_HOME'):
        kilix = os.path.join(kilix_home, 'kilix')
        if os.path.isfile(kilix) and os.access(kilix, os.X_OK):
            return [kilix, 'voice', 'daemon'], None
    return None


def kilix_launcher() -> str | None:
    """Resolve the host launcher that owns verified model installation."""
    if kilix_home := os.environ.get('KILIX_HOME'):
        candidate = os.path.join(kilix_home, 'kilix')
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return which('kilix')


def _piper_present() -> bool:
    """Whether the kilix-piper-tts provider kilix-voice runs is installed."""
    override = os.environ.get('KILIX_PIPER_TTS')
    if override:
        return bool(which(override))
    managed = os.path.join(data_voice_dir(), 'piper', 'current', 'bin', 'kilix-piper-tts')
    if os.path.isfile(managed) and os.access(managed, os.X_OK):
        return True
    return bool(which('kilix-piper-tts'))


_FEMALE02_BYTES = 63522221


def _female02_weights() -> bool:
    """True when the catalog onnx is present. This does not hash it."""
    root = os.environ.get('KILIX_DATA_HOME') or os.path.join(_storage_home(), 'data')
    path = os.path.join(root, 'desktop-apps', 'assets', 'kilix-female-02',
                        'kilix-female-02.onnx')
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            return False
        return os.path.getsize(path) == _FEMALE02_BYTES
    except OSError:
        return False


def _female02_needed() -> bool:
    return (tts_engine() == 'piper' and tts_voice() == 'kilix-female-02'
            and not (_piper_present() and _female02_weights()))


def _tts_available(engine: str) -> bool:
    if engine == 'off':
        return False
    if engine == 'piper':
        # Piper synthesises by itself; something still has to play it.
        return _piper_present() and bool(which('pacat') or which('paplay') or which('aplay'))
    # mbrola is driven through espeak-ng, so one synthesiser answers for both,
    # and something has to be able to play the result.
    if not (which('espeak-ng') or which('espeak')):
        return False
    return bool(which('pacat') or which('paplay') or which('aplay'))


def _model_directory(model: str) -> str:
    """The directory kilix-voice loads ``model`` from, as it resolves it."""
    directory = os.path.join(data_voice_dir(), 'models', model)
    content = STT_MODEL_CONTENT_DIRS.get(model)
    if content is not None and not os.path.isdir(directory):
        return os.path.join(os.path.dirname(data_voice_dir()), *content)
    return directory


def _model_payload_present(model: str) -> bool:
    """Whether the selected catalog model has each required non-empty file."""
    directory = _model_directory(model)
    required = STT_MODEL_REQUIRED_FILES.get(model, ())
    try:
        return bool(required) and os.path.isdir(directory) and all(
            os.path.isfile(os.path.join(directory, relative))
            and os.path.getsize(os.path.join(directory, relative)) > 0
            for relative in required
        )
    except OSError:
        return False


def _vibeasr_binary() -> str:
    """The VibeASR runtime kilix-voice runs for VibeVoice; it may be absent."""
    override = os.environ.get('KILIX_VOICE_VIBEASR')
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(data_voice_dir(), 'vibeasr', 'current', 'bin', 'asr_infer')


def _vibeasr_present() -> bool:
    binary = _vibeasr_binary()
    return os.path.isfile(binary) and os.access(binary, os.X_OK)


def _whisper_binary() -> str:
    """The kilix-whisper-stt runtime kilix-voice runs for Whisper."""
    override = os.environ.get('KILIX_VOICE_WHISPER')
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(data_voice_dir(), 'whisper', 'current', 'bin', 'kilix-whisper-stt')


def _whisper_present() -> bool:
    binary = _whisper_binary()
    return os.path.isfile(binary) and os.access(binary, os.X_OK)


def _whistle_present() -> bool:
    override = os.environ.get('KILIX_VOICE_WHISTLE_LIBRARY')
    library = (os.path.abspath(os.path.expanduser(override)) if override else
               os.path.join(data_voice_dir(), 'whistle', 'current', 'libneedle3.so'))
    return os.path.isfile(library)


def _stt_available(engine: str, model: str) -> bool:
    if engine == 'off':
        return False
    if not (which('parec') or which('arecord')):
        return False
    data = data_voice_dir()
    if not _model_payload_present(model):
        return False
    if engine == 'vosk':
        return os.path.isfile(os.path.join(data, 'lib', 'current', 'libvosk.so'))
    if engine == 'vibevoice':
        return _vibeasr_present()
    if engine == 'whisper':
        return _whisper_present()
    if engine == 'whistle':
        return _whistle_present()
    return False


def _human_bytes(count: int) -> str:
    size = float(count)
    for unit in ('B', 'KiB', 'MiB'):
        if size < 1024.0:
            return f'{size:.0f} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024.0
    return f'{size:.1f} GiB'


def dictation_install_offer() -> ModelInstallOffer | None:
    """Return a confirmed lazy-install action when selected assets are absent."""
    global _AVAILABILITY_UNTIL
    engine, model = stt_engine(), stt_model()
    if engine == 'off' or STT_MODEL_ENGINES.get(model) != engine:
        return None
    data = data_voice_dir()
    model_missing = not _model_payload_present(model)
    if engine == 'vibevoice':
        library_missing = not _vibeasr_present()
        library_name = 'VibeASR runtime'
    elif engine == 'whistle':
        library_missing = not _whistle_present()
        library_name = 'Whistle runtime'
    elif engine == 'whisper':
        library_missing = not _whisper_present()
        library_name = 'Whisper runtime'
    else:
        library_missing = not os.path.isfile(
            os.path.join(data, 'lib', 'current', 'libvosk.so'))
        library_name = 'Vosk library'
    if not model_missing and not library_missing:
        # A model installer may have completed while the five-second chrome
        # cache still says unavailable. The same click proceeds to
        # begin_dictation(), so make that check observe the new payload now.
        _AVAILABILITY_UNTIL = 0.0
        return None
    kilix = kilix_launcher()
    if not kilix:
        return None
    size = STT_MODEL_BYTES[model]
    if model_missing and library_missing:
        missing = f'model and {library_name}'
    elif library_missing:
        missing = library_name
    else:
        missing = 'model'
    if model_missing:
        action = (f'Install the {_human_bytes(size)} model now and keep it as '
                  'the default? Nothing is downloaded unless you choose Yes.')
    elif engine == 'vibevoice':
        action = ('Build the VibeASR runtime now (about a minute; needs a C/C++ '
                  'toolchain and cmake)? Nothing is fetched unless you choose Yes.')
    elif engine == 'whistle':
        action = ('Install the Whistle runtime now? Nothing is fetched unless you choose Yes.')
    elif engine == 'whisper':
        action = ('Install the Whisper runtime now (about 200 MB of Python '
                  'packages)? Nothing is fetched unless you choose Yes.')
    else:
        action = ('Install it now and keep this model as the default? Nothing '
                  'is downloaded unless you choose Yes.')
    return ModelInstallOffer(
        model=model,
        size=size,
        argv=(kilix, 'stt', '--install', model, '--default', model),
        message=f'Dictation is set to {model}, but its {missing} is not installed.\n\n{action}',
    )


def launch_model_install(confirmed: bool, window_id: int,
                         argv: tuple[str, ...], model: str) -> None:
    """Open a visible, held installer after the mic prompt is accepted."""
    if not confirmed:
        return
    from .fast_data_types import get_boss
    boss = get_boss()
    window = boss.window_id_map.get(window_id)
    tab = window.tabref() if window is not None and not window.destroyed else None
    if window is None or tab is None:
        boss.show_error(
            'Could not install speech model',
            'The pane that requested dictation is no longer available.')
        return
    tab.new_window(
        use_shell=False,
        cmd=list(argv),
        override_title=f'Install speech model · {model}',
        overlay_for=window.id,
        copy_colors_from=window,
        hold=True,
    )


def _availability() -> dict[str, bool]:
    """Which widgets have a working engine behind them, cheaply.

    This probes PATH and the data directory, so it is cached: the signature
    catches a settings change immediately and the deadline catches an install
    that happened without one.
    """
    global _AVAILABILITY_CACHE, _AVAILABILITY_SIGNATURE, _AVAILABILITY_UNTIL
    signature = (tts_engine(), stt_engine(), stt_model())
    now = time.monotonic()
    if signature != _AVAILABILITY_SIGNATURE or now >= _AVAILABILITY_UNTIL:
        _AVAILABILITY_CACHE = {
            'speak': _tts_available(signature[0]),
            'dictate': _stt_available(signature[1], signature[2]),
        }
        _AVAILABILITY_SIGNATURE = signature
        _AVAILABILITY_UNTIL = now + _AVAILABILITY_SECONDS
    return _AVAILABILITY_CACHE


def _idle_color() -> int:
    from .fast_data_types import get_options
    # The default inactive-tab foreground is too dim for a persistent control;
    # the volume and network widgets use the terminal foreground for the same
    # reason, and these sit between them.
    return (color_as_int(get_options().foreground) << 8) | 2


def _widget_color(active: bool, available: bool) -> int:
    # The error tint outranks the rest for its five seconds: whatever the user
    # clicked is what they are looking at the widget to explain.
    if time.monotonic() < voice_state.last_error_until:
        return _ERROR_COLOR
    if active:
        return _ACTIVE_COLOR
    return _idle_color() if available else _UNAVAILABLE_COLOR


def speak_segment() -> tuple[str, str, int] | None:
    if not chrome_enabled('KILIX_CHROME_SPEAK'):
        return None
    return (f' {SPEAK_GLYPH} ', SPEAK_ACTION,
            _widget_color(voice_state.speaking, _availability()['speak']))


def dictate_segment() -> tuple[str, str, int] | None:
    if not chrome_enabled('KILIX_CHROME_DICTATE'):
        return None
    available = _availability()['dictate']
    glyph = MICROPHONE_GLYPH if available else MICROPHONE_OFF_GLYPH
    return (f' {glyph} ', DICTATE_ACTION,
            _widget_color(voice_state.listening, available))


def _invalidate() -> None:
    from .kilix_chrome.lifecycle import invalidate_all
    with suppress(Exception):
        invalidate_all()


def flag_error(message: str) -> str:
    """Tint the widgets for five seconds and hand the message back to report."""
    voice_state.last_error_until = time.monotonic() + _ERROR_SECONDS
    ensure_voice_timer()
    _invalidate()
    return message


def report_async_error(title: str, message: str) -> None:
    """Show a worker failure that arrived after the originating click returned."""
    flag_error(message)
    try:
        from .fast_data_types import get_boss
        get_boss().show_error(title, message)
    except Exception as e:
        log_error(f'kilix voice: could not show asynchronous error: {e}')


def _spawn_daemon() -> bool:
    target = voice_daemon_target()
    if target is None:
        return False
    cmd, cwd = target
    try:
        subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except OSError as e:
        log_error(f'kilix voice: failed to start {cmd[0]}: {e}')
        return False
    return True


def _connect_control() -> socket.socket | None:
    try:
        directory = _validated_session_voice_dir()
    except OSError as error:
        log_error(f'kilix voice: {error}')
        return None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    except OSError as e:
        log_error(f'kilix voice: SOCK_SEQPACKET unavailable: {e}')
        return None
    sock.settimeout(_CONTROL_TIMEOUT)
    try:
        sock.connect(os.path.join(directory, 'control.sock'))
    except OSError:
        sock.close()
        return None
    return sock


def control_connection(spawn: bool = True) -> socket.socket | None:
    """Open one connection for one request, lazily starting the daemon.

    kilix-voiced deliberately serves exactly one request per connection and
    closes it after the reply. Keeping that socket would make every later stop,
    status, or dictation request write to a closed peer.
    """
    sock = _connect_control()
    if sock is None and spawn and _spawn_daemon():
        # Bounded, because a daemon that cannot start must degrade the widget,
        # not freeze the tab bar.
        deadline = time.monotonic() + _SPAWN_SETTLE_SECONDS
        while sock is None and time.monotonic() < deadline:
            time.sleep(_SPAWN_POLL_SECONDS)
            sock = _connect_control()
    return sock


def _recv_message(sock: socket.socket) -> dict[str, object] | None:
    """One SEQPACKET message; None when the peer closed or sent nonsense."""
    raw = sock.recv(_CONTROL_MAX_BYTES)
    if not raw:
        return None
    try:
        message = json.loads(raw.decode('utf-8', 'replace'))
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def send_control(request: dict[str, object], spawn: bool = True) -> dict[str, object] | None:
    """Send one request, return its reply, or None when unreachable.

    This runs on kitty's UI thread, so every wait is bounded by
    _CONTROL_TIMEOUT. `spawn=False` is for stop/status requests: a daemon that
    is not running has nothing to stop or report, and starting one to say so
    would be the wrong answer.
    """
    sock = control_connection(spawn)
    if sock is None:
        return None
    try:
        with sock:
            sock.settimeout(_CONTROL_TIMEOUT)
            payload = (json.dumps(
                request, ensure_ascii=False, separators=(',', ':')) + '\n'
            ).encode('utf-8')
            if len(payload) > _CONTROL_MAX_REQUEST_BYTES:
                log_error('kilix voice: control request exceeds transport bound')
                return None
            written = sock.send(payload)
            if written != len(payload):
                raise OSError('voice control request was only partially sent')
            return _recv_message(sock)
    except TimeoutError:
        return None
    except OSError as e:
        log_error(f'kilix voice: control request failed: {e}')
    return None


def poll_speech_status() -> None:
    """Clear speaking state when the one-request daemon reports completion."""
    if not voice_state.speaking:
        return
    now = time.monotonic()
    if now < voice_state.next_speech_poll:
        return
    voice_state.next_speech_poll = now + _SPEECH_STATUS_SECONDS
    reply = send_control({'op': 'status'}, spawn=False)
    if reply is None:
        _handle_unknown_speech_status(
            'The voice daemon could not be reached while read aloud was active.')
        return
    if not reply.get('ok'):
        _handle_unknown_speech_status(
            str(reply.get('error') or 'The voice daemon refused status.'))
        return
    status = reply.get('status')
    if not isinstance(status, dict):
        _handle_unknown_speech_status(
            'The voice daemon returned an unreadable status.')
        return
    voice_state.speech_uncertainty_reported = False
    pid = status.get('pid')
    if isinstance(pid, int) and pid != voice_state.daemon_pid:
        voice_state.daemon_pid = pid
        voice_state.speech_error_serial = 0
    serial = status.get('speech_error_serial')
    if isinstance(serial, int) and serial > voice_state.speech_error_serial:
        voice_state.speech_error_serial = serial
        if message := status.get('speech_error'):
            report_async_error('Read aloud failed', str(message))
    voice_state.speaking = bool(status.get('speaking'))


def _handle_unknown_speech_status(message: str) -> None:
    """Fail safe without claiming silence unless a stop is acknowledged."""
    stop_reply = send_control({'op': 'stop-speech'}, spawn=False)
    if isinstance(stop_reply, dict) and stop_reply.get('ok'):
        voice_state.speaking = False
        voice_state.speech_uncertainty_reported = False
        report_async_error(
            'Read aloud stopped', f'{message} Playback was stopped for safety.')
        return
    voice_state.speaking = True
    # Two failed control requests can consume two timeouts. Back off so an
    # unreachable daemon cannot monopolize kitty's UI thread.
    voice_state.next_speech_poll = time.monotonic() + _SPEECH_RETRY_SECONDS
    ensure_voice_timer()
    if not voice_state.speech_uncertainty_reported:
        voice_state.speech_uncertainty_reported = True
        report_async_error(
            'Could not confirm read aloud stopped',
            f'{message} Kilix will keep the speaking indicator active and retry.')


def speech_install_offer() -> ModelInstallOffer | None:
    """Confirm the saved Piper voice on first read-aloud. Yes opens the licence."""
    if tts_engine() != 'piper':
        return None
    kilix = kilix_launcher()
    if not kilix:
        return None
    if tts_voice() == 'kilix-female-02':
        if _piper_present() and _female02_weights():
            return None
        return ModelInstallOffer(
            model='kilix-female-02',
            size=_FEMALE02_BYTES,
            argv=(kilix, 'tts', '--install=kilix-female-02'),
            message=(
                'Read-aloud is set to Kilix Female-02, which is not installed.\n\n'
                'Install Kilix Female-02 now? Its licence is shown in a terminal. '
                'Nothing is downloaded unless you accept it.'
            ),
        )
    if _piper_present():
        return None
    return ModelInstallOffer(
        model='piper-en-us-kristin-medium',
        size=0,
        argv=(kilix, 'tts', '--enable-kristin'),
        message=(
            'Read-aloud is set to the Piper voice, which is not installed.\n\n'
            'Install Piper Kristin now? Its licence is shown in a terminal. '
            'Nothing is downloaded unless you accept it.'
        ),
    )


def _offer_speech_install(offer: ModelInstallOffer) -> bool:
    try:
        from .fast_data_types import get_boss
        boss = get_boss()
        window = getattr(boss, 'active_window', None)
    except (ImportError, AttributeError, RuntimeError, OSError):
        return False
    if window is None:
        return False
    boss.confirm(
        offer.message,
        launch_model_install,
        window.id,
        offer.argv,
        offer.model,
        window=window,
        title='Install speech model?',
    )
    return True


def speak(text: str) -> str | None:
    """Ask the daemon to read `text`. Returns an error message, or None."""
    text = text.strip()
    if not text:
        return flag_error('This pane has no text to read.')
    if _female02_needed() or not _availability()['speak']:
        if (offer := speech_install_offer()) is not None and _offer_speech_install(offer):
            return None
        if tts_voice() == 'kilix-female-02':
            return flag_error(
                'Read-aloud is set to Kilix Female-02, which is not installed. '
                'Run `kilix tts --install=kilix-female-02`, then `kilix voice doctor`.')
        if tts_engine() == 'piper':
            return flag_error(
                'Read-aloud is set to the Piper voice, which is not installed. '
                'Run `kilix tts --enable-kristin`, then `kilix voice doctor`.')
        return flag_error(
            'No speech engine is available. Install espeak-ng, then run '
            '`kilix voice doctor`.')
    reply = send_control({
        'op': 'speak',
        'text': text[:_MAX_REQUEST_CHARS],
    })
    if reply is None:
        # As with dictation, a timed-out acknowledgement can arrive after the
        # daemon accepted the turn. Silence that ambiguous turn best-effort so
        # the widget cannot look idle while speech continues.
        stop_reply = _request_stop_speech_best_effort()
        if isinstance(stop_reply, dict) and stop_reply.get('ok'):
            voice_state.speaking = False
            return flag_error(
                'The voice daemon did not acknowledge read aloud; playback was '
                'stopped for safety. Run `kilix voice doctor`.')
        voice_state.speaking = True
        voice_state.speech_uncertainty_reported = True
        voice_state.next_speech_poll = time.monotonic() + _SPEECH_STATUS_SECONDS
        ensure_voice_timer()
        return flag_error(
            'The voice daemon did not acknowledge read aloud or confirm that '
            'playback stopped. The speaking indicator will remain active while '
            'Kilix retries; run `kilix voice doctor`.')
    if not reply.get('ok'):
        return flag_error(
            str(reply.get('error') or 'The voice daemon refused the request.'))
    voice_state.speaking = bool(reply.get('chunks', 1))
    voice_state.speech_uncertainty_reported = False
    voice_state.next_speech_poll = 0.0
    ensure_voice_timer()
    _invalidate()
    return None


def _request_stop_speech_best_effort() -> dict[str, object] | None:
    return send_control({'op': 'stop-speech'}, spawn=False)


def stop_speech() -> None:
    reply = send_control({'op': 'stop-speech'}, spawn=False)
    if reply is None:
        # A stop is idempotent. Retry on a fresh one-request connection before
        # deciding whether it is safe to render the widget as idle.
        reply = send_control({'op': 'stop-speech'}, spawn=False)
    if reply is not None and reply.get('ok'):
        voice_state.speaking = False
        voice_state.speech_uncertainty_reported = False
        _invalidate()
        return
    voice_state.speaking = True
    voice_state.speech_uncertainty_reported = True
    voice_state.next_speech_poll = 0.0
    ensure_voice_timer()
    report_async_error(
        'Could not confirm read aloud stopped',
        str((reply or {}).get('error') or
            'The voice daemon did not confirm that playback stopped. Kilix '
            'will keep checking and leave the speaking indicator active.'))


def is_pixel_pane(window: Window) -> bool:
    """True for a pane presenting a framebuffer rather than text.

    `kilix desktop` and `kilix run` paint kitty graphics placements over an
    otherwise empty screen, so as_text() yields blank cells and reading it aloud
    would be forty pauses. Requiring *both* live images and no text keeps an
    ordinary pane readable when it happens to contain an icat image.
    """
    # grman is a C-level member of Screen with no entry in the type stub.
    grman = getattr(window.screen, 'grman', None)
    if not getattr(grman, 'image_count', 0):
        return False
    return not window.as_text().strip()


def pane_at_hidden_prompt(window: Window) -> bool:
    """True when the pane's tty reads a line it will never show: a password.

    Kilix already refuses to record hidden prompts in session transcripts.
    Speaking a password at a recogniser and typing it into the pane would defeat
    that from the other direction.

    "Echo is off" alone is not the test. Every readline-style prompt (bash, zsh,
    a REPL) turns ECHO off while the line editor draws keystrokes itself, so
    that reading would refuse dictation at every ordinary shell prompt. What
    marks a hidden prompt — getpass, `read -s`, sudo, an ssh passphrase — is
    that the tty stays in canonical mode while echo is off: the kernel collects
    a whole line and shows none of it. Raw mode with echo off is an application
    doing its own visible echoing, which is exactly where dictation belongs.
    """
    fd = getattr(getattr(window, 'child', None), 'child_fd', None)
    if fd is None:
        return False
    try:
        lflag = termios.tcgetattr(fd)[3]
    except (OSError, termios.error):
        return False
    return bool(lflag & termios.ICANON) and not lflag & termios.ECHO


def sanitize_for_injection(text: str) -> str:
    """Make recognised text safe to hand to a PTY.

    The single place injected text is filtered, and deliberately so — the rule
    is only reliable if there is one copy of it. A recogniser should never emit
    control characters, but this is where speech becomes bytes on a terminal's
    input, so: nothing below 0x20 except space, no DEL, and nothing in the C1
    range that a pane in a non-UTF-8 mode would read as an eight-bit CSI, OSC or
    DCS introducer. Newlines go with the rest, which is what makes "dictation
    never submits" structural rather than a rule callers have to remember.
    """
    return ''.join(
        ch for ch in text
        if ch == ' ' or 0x20 < ord(ch) < 0x7f or ord(ch) > 0x9f
    ).strip()


def deliver_dictation(text: str) -> None:
    """Inject a finished transcript into the window recorded at click time."""
    text = sanitize_for_injection(text)
    if not text:
        return
    from .fast_data_types import get_boss
    try:
        window = get_boss().window_id_map.get(voice_state.target_window_id)
    except Exception:
        return
    if window is None or window.destroyed:
        # A pane that closed mid-dictation discards its text rather than letting
        # it land in whatever pane inherited the window id.
        return
    if is_pixel_pane(window):
        # Checked again here and not only at click time: the recorded window can
        # switch from a terminal to a framebuffer while recognition is still in
        # progress.  Do not feed invisible keystrokes to that application.
        report_async_error(
            'Dictation unavailable',
            'The pane switched to pixel output while Kilix was listening; the '
            'transcript was discarded. Voice input works in terminal panes.')
        return
    if pane_at_hidden_prompt(window):
        # Checked again here and not only at click time: a password prompt can
        # appear while the user is still speaking.
        report_async_error(
            'Dictation refused',
            'The pane reached a hidden prompt while Kilix was listening; the '
            'transcript was discarded.')
        return
    if window.screen.in_bracketed_paste_mode:
        # One literal insert rather than a stream of keystrokes, so a shell
        # cannot act on anything inside the transcript.
        text = f'\x1b[200~{text}\x1b[201~'
    window.write_to_child(text)


def _close_dictation_socket() -> None:
    sock, path = voice_state.dictation_socket, voice_state.dictation_path
    listener = voice_state.dictation_listener
    voice_state.dictation_socket = None
    voice_state.dictation_listener = None
    voice_state.dictation_awaiting_peer = False
    voice_state.dictation_pending = b''
    voice_state.dictation_path = ''
    for each in (sock, listener):
        if each is not None:
            with suppress(OSError):
                each.close()
    if path:
        with suppress(OSError):
            os.unlink(path)


def _finish_dictation() -> None:
    """Close local dictation state without sending another daemon request."""
    _close_dictation_socket()
    voice_state.listening = False
    voice_state.stopping = False
    voice_state.stop_deadline = 0.0
    voice_state.stop_limit = 0.0
    voice_state.stop_confirmed = False
    voice_state.stop_uncertainty_reported = False
    voice_state.target_window_id = 0
    voice_state.partial = ''
    _invalidate()


def begin_dictation(window_id: int) -> str | None:
    """Open the fork-owned return socket and ask the daemon to listen.

    Returns an error message, or None. The return socket lives in Kilix's own
    0700 session directory and is created here rather than by the daemon, which
    is what keeps the dictation path out of the remote-control allowlist: text
    comes back to a socket only this process owns and is injected in-process
    into the recorded window.
    """
    if voice_state.listening:
        return None
    if not _availability()['dictate']:
        engine, model = stt_engine(), stt_model()
        if engine == 'off':
            detail = 'Dictation is turned off. Choose a speech model in `kilix stt`.'
        elif engine == 'vibevoice' and not _vibeasr_present():
            detail = (
                'VibeVoice needs its VibeASR runtime. Run `kilix stt --install '
                'vibevoice-asr-bitnet`, which also fetches any missing weights.')
        elif engine == 'whistle' and not _whistle_present():
            detail = 'The Whistle runtime is missing. Install it with `kilix stt --install whistle`.'
        elif engine == 'whisper' and not _whisper_present():
            chosen = model if STT_MODEL_ENGINES.get(model) == 'whisper' else 'whisper-small-en'
            detail = (
                'Whisper needs its runtime. Run `kilix stt --install '
                f'{chosen}`, which also fetches any missing weights.')
        elif STT_MODEL_ENGINES.get(model) != engine:
            detail = (
                f'{model} needs the {STT_MODEL_ENGINES.get(model, "matching")} '
                f'engine, but dictation is set to {engine}. Run `kilix stt`.')
        elif not (which('parec') or which('arecord')):
            detail = (
                'No microphone recorder is available. Install PipeWire or '
                'PulseAudio tools (parec), or ALSA utilities (arecord), then '
                'run `kilix voice doctor`.')
        else:
            detail = (
                f'No speech recogniser is available. Run `kilix stt --install '
                f'{model} --default {model}`, or inspect `kilix stt --models`.')
        return flag_error(
            detail)
    try:
        directory = _ensure_session_voice_dir()
    except OSError as e:
        return flag_error(f'Could not prepare the voice session directory: {e}')
    path = os.path.join(directory, f'dictate-{window_id}.sock')
    # kilix-voiced connects to this receiver (every version tries a seqpacket
    # receiver first) and sends each message as one record. A datagram
    # receiver would cap a message at the host's datagram limit, 8 KiB on
    # FreeBSD (net.local.dgram.maxdgram), far below a long transcript; a
    # seqpacket record carries the daemon's whole 64 KiB.
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        # A leftover from a killed Kilix would fail the bind. It can only be
        # ours: the directory it sits in is private and was just re-checked.
        with suppress(FileNotFoundError):
            os.unlink(path)
        sock.bind(path)
        os.chmod(path, 0o600)
        # Listening before the request: the daemon connects while it accepts
        # the turn, and the connection waits here until the poll accepts it.
        sock.listen(1)
        sock.setblocking(False)
    except OSError as e:
        sock.close()
        return flag_error(f'Could not open the dictation socket: {e}')
    voice_state.dictation_socket = sock
    voice_state.dictation_awaiting_peer = True
    voice_state.dictation_path = path
    reply = send_control({
        'op': 'dictate',
        'sock': path,
    })
    if reply is None or not reply.get('ok'):
        if reply is None:
            # A lost/late acknowledgement is ambiguous: the daemon may already
            # have opened the microphone. Stop best-effort before removing the
            # only socket on which that accepted turn could report its result.
            stop_reply = send_control({'op': 'stop-dictation'}, spawn=False)
            if not (isinstance(stop_reply, dict) and stop_reply.get('ok')):
                # Neither the initial turn nor its compensating stop was
                # acknowledged. Retain the return socket and active indicator
                # until status/retries or the daemon's configured limit make a
                # bounded cleanup possible.
                voice_state.listening = True
                voice_state.stopping = True
                voice_state.target_window_id = window_id
                voice_state.partial = ''
                now = time.monotonic()
                voice_state.stop_deadline = now + _DICTATION_STOP_SECONDS
                voice_state.stop_limit = (
                    now + stt_max_seconds() + _DICTATION_STOP_SECONDS)
                voice_state.stop_uncertainty_reported = True
                ensure_voice_timer()
                _invalidate()
                return flag_error(
                    'The voice daemon did not acknowledge dictation or confirm '
                    'that the microphone stopped. The listening indicator will '
                    'remain active while Kilix retries.')
        _close_dictation_socket()
        if reply is None:
            return flag_error(
                'The voice daemon could not be reached. Run `kilix voice doctor`.')
        return flag_error(
            str(reply.get('error') or 'The voice daemon refused to listen.'))
    voice_state.listening = True
    voice_state.stopping = False
    voice_state.stop_deadline = 0.0
    voice_state.stop_limit = 0.0
    voice_state.stop_confirmed = False
    voice_state.stop_uncertainty_reported = False
    voice_state.target_window_id = window_id
    voice_state.partial = ''
    ensure_voice_timer()
    _invalidate()
    return None


def poll_dictation() -> None:
    """Drain the dictation socket without blocking and deliver a final result."""
    sock = voice_state.dictation_socket
    if sock is None:
        return

    def lost(detail: str) -> None:
        # The local return path failed before the daemon reported a final;
        # stop capture best-effort so an idle icon never leaves the mic open.
        send_control({'op': 'stop-dictation'}, spawn=False)
        _finish_dictation()
        report_async_error('Dictation failed', detail)

    def waiting() -> None:
        if (voice_state.stopping
                and time.monotonic() >= voice_state.stop_deadline):
            poll_dictation_stop()

    if voice_state.dictation_awaiting_peer:
        try:
            peer, _address = sock.accept()
        except BlockingIOError:
            waiting()
            return
        except OSError as e:
            lost(str(e))
            return
        peer.setblocking(False)
        voice_state.dictation_listener = sock
        voice_state.dictation_socket = sock = peer
        voice_state.dictation_awaiting_peer = False
    while True:
        try:
            raw = sock.recv(_DICTATION_MAX_BYTES)
        except BlockingIOError:
            waiting()
            return
        except OSError as e:
            lost(str(e))
            return
        if raw:
            messages = _dictation_messages(raw)
            if messages is None:
                lost('The voice daemon sent a dictation message larger than '
                     'any it sends.')
                return
        else:
            messages = [voice_state.dictation_pending]
            voice_state.dictation_pending = b''
        for each in messages:
            if _dictation_message(each):
                return
        if not raw:
            # kilix-voiced ends a turn's connection only after its last
            # message, so an end before a final or an error means the turn is
            # gone: waiting on would only end at the recording limit.
            lost('The voice daemon closed the dictation connection before '
                 'it sent the words.')
            return


def _dictation_messages(raw: bytes) -> list[bytes] | None:
    """The whole messages `raw` completes; None when a message has no end.

    Every message is one line of JSON. Linux reads each as its own record;
    FreeBSD 15 reads queued records as one byte stream, joined or split at any
    byte, so messages are taken by line and the rest is kept for the next read.
    """
    pending = voice_state.dictation_pending + raw
    *messages, pending = pending.split(b'\n')
    if pending.endswith(b'}'):
        # A whole message without its newline: no shorter part of one JSON
        # object is itself valid JSON.
        try:
            json.loads(pending.decode('utf-8', 'replace'))
        except ValueError:
            pass
        else:
            messages.append(pending)
            pending = b''
    voice_state.dictation_pending = pending
    return None if len(pending) > _DICTATION_MAX_BYTES else messages


def _dictation_message(raw: bytes) -> bool:
    """Act on one message from the daemon; True once the turn has ended."""
    try:
        message = json.loads(raw.decode('utf-8', 'replace'))
    except ValueError:
        return False
    if not isinstance(message, dict):
        return False
    if (partial := message.get('partial')) is not None:
        # Kept for a future live hint, but deliberately not rendered in the
        # tab bar: a variable-width segment would shove the clock and battery
        # cluster sideways per syllable. It is never injected as a final.
        voice_state.partial = str(partial)
    elif (error := message.get('error')) is not None:
        _finish_dictation()
        report_async_error('Dictation failed', str(error))
        return True
    elif (final := message.get('final')) is not None:
        final_text = str(final)
        if sanitize_for_injection(final_text):
            deliver_dictation(final_text)
        else:
            report_async_error(
                'Dictation finished',
                'No speech was recognized, so no text was inserted.')
        _finish_dictation()
        return True
    return False


def choose_dictation_model(target: Window, offer: ModelInstallOffer) -> None:
    from .fast_data_types import get_boss
    boss = get_boss()
    choices = {str(i): model for i, model in enumerate(STT_MODELS, 1)}
    default = next(key for key, model in choices.items() if model == offer.model)
    labels = []
    for key, model in choices.items():
        size = _human_bytes(STT_MODEL_BYTES[model])
        mark = ' (default)' if key == default else ''
        labels.append(f'{key}:{key}. {model} · {size}{mark}')

    def selected(key: str) -> None:
        model = choices.get(key)
        if model is None or target.destroyed or target is not boss.active_window:
            return
        tab = target.tabref()
        if tab is None:
            return
        assets = {
            'small-en-us': 'vosk-model-small-en-us-0.15',
            'lgraph-en-us': 'vosk-model-en-us-0.22-lgraph',
        }
        content = STT_MODEL_CONTENT_DIRS.get(model)
        asset = content[-1] if content else assets.get(model, model)
        script = os.path.join(os.path.dirname(__file__), 'kilix_dictation_setup.py')
        overlay = tab.new_window(
            use_shell=False, cmd=['/usr/bin/python3', '-I', script, offer.argv[0], model, asset],
            override_title=f'Set up dictation · {model}', overlay_for=target.id,
            copy_colors_from=target)

        def finished(closed: Window) -> None:
            if (not closed.child_died or closed.child_exit_code != 0 or target.destroyed
                    or target is not boss.active_window or voice_state.listening
                    or pane_at_hidden_prompt(target) or is_pixel_pane(target)
                    or stt_model() != model or stt_engine() != STT_MODEL_ENGINES[model]):
                return
            global _AVAILABILITY_UNTIL
            _AVAILABILITY_UNTIL = 0.0
            if (error := begin_dictation(target.id)) is not None:
                boss.show_error('Dictation unavailable', error)

        overlay.actions_on_removal.append(finished)

    boss.choose('Choose a speech model for dictation.', selected, *labels,
                default=default, window=target, title='Dictation models')


def toggle_dictation(target: Window | None) -> None:
    """Start dictating into ``target``, or stop a turn already listening.

    The one behaviour behind both the microphone button and the
    ``kilix_dictate`` action (Ctrl+Shift+D by default), so the two cannot
    drift: the same refusals, the same install offer, the same toggle.
    """
    from .fast_data_types import get_boss
    if voice_state.listening:
        # Toggle: a second press stops and flushes what was heard.
        end_dictation(flush=True)
        return
    if target is None:
        return
    boss = get_boss()
    if is_pixel_pane(target):
        boss.show_error(
            'Dictation unavailable',
            'This pane is drawing pixels rather than terminal text, so '
            'dictated text has nowhere visible to go. Voice input works '
            'in terminal panes.')
    elif pane_at_hidden_prompt(target):
        boss.show_error(
            'Dictation refused',
            'This pane is at a hidden prompt. Kilix does not dictate '
            'into a password prompt.')
    elif (offer := dictation_install_offer()) is not None:
        choose_dictation_model(target, offer)
    elif (error := begin_dictation(target.id)) is not None:
        boss.show_error('Dictation unavailable', error)


def end_dictation(flush: bool = False) -> None:
    """Request stop and retain the return socket for the authoritative final.

    The daemon acknowledges stop before its recognizer emits the final DGRAM.
    Closing here would lose that result, so a second click enters a bounded
    stopping state and the normal timer keeps polling. Partial recognition is
    never injected as a substitute for a final transcript.
    """
    del flush  # retained for the tab-dispatch API; all stops now flush safely
    if not voice_state.listening:
        return
    if voice_state.stopping:
        send_control({'op': 'stop-dictation'}, spawn=False)
        voice_state.stop_deadline = min(
            time.monotonic() + _DICTATION_STOP_SECONDS,
            voice_state.stop_limit or float('inf'))
        return
    reply = send_control({'op': 'stop-dictation'}, spawn=False)
    if reply is None:
        reply = send_control({'op': 'stop-dictation'}, spawn=False)
    now = time.monotonic()
    voice_state.stopping = True
    voice_state.stop_confirmed = bool(
        isinstance(reply, dict) and reply.get('ok'))
    voice_state.stop_deadline = now + _DICTATION_STOP_SECONDS
    voice_state.stop_limit = now + stt_max_seconds() + _DICTATION_STOP_SECONDS
    ensure_voice_timer()
    _invalidate()
    if reply is None or not reply.get('ok'):
        _report_dictation_stop_uncertainty(
            str((reply or {}).get('error') or
                'The voice daemon did not confirm that the microphone stopped. '
                'Kilix will keep the listening indicator active and retry.'))


def _report_dictation_stop_uncertainty(message: str) -> None:
    if voice_state.stop_uncertainty_reported:
        return
    voice_state.stop_uncertainty_reported = True
    report_async_error('Could not confirm dictation stopped', message)


def poll_dictation_stop() -> None:
    """Confirm an acknowledged/ambiguous stop without hiding an open mic."""
    if voice_state.stop_confirmed:
        _finish_dictation()
        report_async_error(
            'Dictation finished without text',
            'The microphone is closed, but the voice daemon returned no final '
            'transcript; no text was inserted.')
        return
    now = time.monotonic()
    if voice_state.stop_limit and now >= voice_state.stop_limit:
        send_control({'op': 'stop-dictation'}, spawn=False)
        _finish_dictation()
        report_async_error(
            'Dictation stop could not be confirmed',
            'Kilix could not confirm a final transcript or daemon status before '
            'the configured recording limit elapsed. A final stop was sent and '
            'the local result socket was closed; run `kilix voice doctor`.')
        return
    reply = send_control({'op': 'status'}, spawn=False)
    status = reply.get('status') if isinstance(reply, dict) and reply.get('ok') else None
    if isinstance(status, dict) and status.get('listening') is False:
        # The daemon sends its final datagram before clearing `listening`. Give
        # that packet one more timer tick to arrive before reporting it lost.
        voice_state.stop_confirmed = True
        voice_state.stop_deadline = now + _VOICE_REFRESH_SECONDS
        return

    stop_reply = send_control({'op': 'stop-dictation'}, spawn=False)
    if isinstance(stop_reply, dict) and stop_reply.get('ok'):
        voice_state.stop_confirmed = True
    limit = voice_state.stop_limit or (now + _DICTATION_STOP_SECONDS)
    voice_state.stop_deadline = min(now + _DICTATION_STOP_SECONDS, limit)
    if isinstance(status, dict) and status.get('listening') is True:
        message = (
            'The microphone is taking longer than expected to stop. Kilix is '
            'keeping the listening indicator active and retrying.')
    else:
        message = (
            'Kilix could not confirm that the microphone is closed. The '
            'listening indicator remains active while Kilix retries.')
    _report_dictation_stop_uncertainty(message)


def _voice_signature() -> tuple[object, ...]:
    return (
        voice_state.speaking,
        voice_state.listening,
        time.monotonic() < voice_state.last_error_until,
    )


def _voice_timer(timer_id: int | None = None) -> None:
    global _VOICE_LAST_SIGNATURE
    del timer_id
    poll_speech_status()
    if voice_state.listening:
        poll_dictation()
    signature = _voice_signature()
    if signature != _VOICE_LAST_SIGNATURE:
        _VOICE_LAST_SIGNATURE = signature
        _invalidate()
    if not any(signature):
        # Idle: nothing speaking, nothing listening, error tint expired. A
        # dictation poll that outlives dictation is the one thing this widget
        # must never do, so the timer stops instead of idling at 100 ms.
        cancel_voice_timer()


def ensure_voice_timer() -> None:
    global _VOICE_LAST_SIGNATURE, _VOICE_TIMER_ID
    if _VOICE_TIMER_ID is not None:
        return
    _VOICE_LAST_SIGNATURE = _voice_signature()
    try:
        from .fast_data_types import add_timer
        _VOICE_TIMER_ID = add_timer(_voice_timer, _VOICE_REFRESH_SECONDS, True)
    except Exception as e:
        log_error(f'Failed to start kilix voice chrome timer: {e}')


def cancel_voice_timer() -> None:
    global _VOICE_TIMER_ID
    if _VOICE_TIMER_ID is None:
        return
    try:
        from .fast_data_types import remove_timer
        remove_timer(_VOICE_TIMER_ID)
    except Exception as e:
        log_error(f'Failed to stop kilix voice chrome timer: {e}')
    _VOICE_TIMER_ID = None
