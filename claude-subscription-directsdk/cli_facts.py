"""What the installed Claude Code says about its own models, kept per binary.

Claude Code's zero-inference ``initialize`` handshake lists each model it runs with the facts the plugin otherwise
pins by hand: whether thinking can be turned off (``supportsThinkingOff``), whether adaptive thinking is accepted
(``supportsAdaptiveThinking``) and which effort levels apply. These depend on the CLI version, not the account, so
reading the model list (discovery) records them here keyed by the binary only (real path, mtime, size, as
``_cli_versions`` is); a process reads them once (``installed_facts``), so after a Claude Code update, a model-list read
and a restart a new model's policy is right. The request path only reads this file; the pinned table in
``model_catalog`` decides every short name (`opus`, ...) and every model it pins.
"""
import json
import os
import tempfile
import threading
from contextlib import suppress
from pathlib import Path

try:
    from .model_catalog import CLAUDE_MODEL_ID
except ImportError:
    from model_catalog import CLAUDE_MODEL_ID

FILE_NAME = 'claude-code-models.json'
# Rows the CLI answers for a picker entry rather than a model (`default`, `best`): they reach the facts only through
# the model they resolve to.
_PICKER_ONLY = frozenset({'default', 'best'})
_KEEP = 8  # binaries remembered per Hermes home: an update leaves the old identity behind
_cache = {}  # file path -> ((mtime_ns, size), entries)
_cache_lock = threading.Lock()


def state_dir(create=False):
    """This profile's plugin state dir (``<HERMES_HOME>/plugin-data/claude-subscription-directsdk``), or None.
    Created one level at a time, so a deleted profile's home is never brought back."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return None
    path = get_hermes_home() / 'plugin-data' / 'claude-subscription-directsdk'
    if create:
        try:
            for level in (path.parent, path):
                with suppress(FileExistsError):
                    os.mkdir(level)
        except OSError:
            return None
    return path


PACKAGE_PARTS = ('@anthropic-ai', 'claude-code')


def npm_modules(exe):
    """The ``node_modules`` folder of the npm package Claude Code's binary ``exe`` resolves into (a POSIX npm link
    is a symlink into the package), or None. Shims (Windows ``claude.cmd``) are never guessed at."""
    real = Path(os.path.realpath(exe))
    for package in real.parents:
        if (package.name, package.parent.name, package.parent.parent.name) == (PACKAGE_PARTS[1], PACKAGE_PARTS[0], 'node_modules'):
            return package.parent.parent
    return None


def shim_modules(exe):
    """The ``node_modules`` folder of the Claude Code that npm's Windows shim ``exe`` (``claude.cmd``) starts, or None:
    the package beside the shim (a global install) or above its ``.bin`` (a project's)."""
    shim = Path(os.path.abspath(exe))
    if shim.suffix.lower() not in ('.cmd', '.ps1'):
        return None
    modules = shim.parent.parent if shim.parent.name == '.bin' else shim.parent / 'node_modules'
    return modules if modules.joinpath(*PACKAGE_PARTS).is_dir() else None


def update_hint(exe):
    """The update to run by hand. On a Windows npm copy `claude update` leaves npm without permission for the install
    script, and npm 12 then takes the binary away without fetching the new one."""
    modules = (npm_modules(exe) or shim_modules(exe)) if os.name == 'nt' and exe else None
    if modules is None or not (modules.parent / 'claude.cmd').is_file():
        return 'claude update'
    package, prefix = '/'.join(PACKAGE_PARTS), str(modules.parent)
    if set(' \t&|^<>()%!"') & set(prefix):
        prefix = f'"{prefix}"'
    return f'npm install --global --allow-scripts={package} --prefix {prefix} {package}@latest'


def identity(resolved):
    """The installed binary a resolved command runs: its real path, mtime and size, plus any fixed arguments, and
    the npm package's manifest when it lives in one. Stat-only. None when the binary cannot be read."""
    try:
        exe = os.path.realpath(resolved[0])
        stat = os.stat(exe)
    except (OSError, IndexError, TypeError):
        return None
    key = [os.path.normcase(exe), stat.st_mtime_ns, stat.st_size, *map(str, resolved[1:])]
    modules = npm_modules(exe)
    if modules is not None:
        with suppress(OSError):
            manifest = os.stat(modules.joinpath(*PACKAGE_PARTS, 'package.json'))
            key += ['package.json', manifest.st_mtime_ns, manifest.st_size]
    return json.dumps(key)


def from_picker(rows, version=None):
    """The facts in one ``initialize`` answer's ``models`` rows.

    ``models`` holds each model's thinking facts and ``listed`` every model id. Which model an alias row (``opus``)
    resolves to is not kept: short names are pinned. A row without ``supportsThinkingOff`` says nothing about
    thinking, so its model keeps the default policy; on a row that has it, an absent ``supportsAdaptiveThinking``
    means no adaptive thinking (Haiku 4.5)."""
    models, listed = {}, []
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    # A model's own row (`opus`, `claude-opus-4-6`) before a picker-only row naming it (`default`).
    rows.sort(key=lambda row: str(row.get('value') or '').removesuffix('[1m]') in _PICKER_ONLY)
    for row in rows:
        resolved = str(row.get('resolvedModel') or '').removesuffix('[1m]')
        if not resolved:
            continue
        if CLAUDE_MODEL_ID.fullmatch(resolved) and resolved not in listed:
            listed.append(resolved)  # every model the CLI announces, thinking flags or not
        levels = row.get('supportedEffortLevels')
        if resolved in models and models[resolved]['efforts'] is None and isinstance(levels, list) and levels:
            models[resolved]['efforts'] = [str(level) for level in levels]  # a later row naming the model fills it in
        if 'supportsThinkingOff' in row and resolved not in models:
            models[resolved] = {
                'thinking_off': row.get('supportsThinkingOff') is True,
                'adaptive': row.get('supportsAdaptiveThinking') is True,
                'efforts': [str(level) for level in levels] if isinstance(levels, list) and levels else None,
            }
    return {'claude_code_version': version, 'models': models, 'listed': listed}


def _read(path):
    try:
        stat = path.stat()
    except OSError:
        return {}
    signature = (stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        cached = _cache.get(str(path))
        if cached and cached[0] == signature:
            return cached[1]
    try:
        entries = json.loads(path.read_text(encoding='utf-8')).get('binaries')
    except (OSError, ValueError, AttributeError):
        entries = None
    entries = entries if isinstance(entries, dict) else {}
    with _cache_lock:
        _cache[str(path)] = (signature, entries)
    return entries


def load(resolved):
    """The facts recorded for the binary ``resolved`` runs, or None (never recorded, unreadable, or no Hermes home)."""
    key = identity(resolved) if resolved else None
    folder = state_dir() if key else None
    facts = _read(folder / FILE_NAME).get(key) if folder else None
    if not _well_formed(facts):
        return None
    listed = facts.get('listed') if isinstance(facts.get('listed'), list) else []
    return {**facts, 'listed': [model for model in listed if isinstance(model, str) and CLAUDE_MODEL_ID.fullmatch(model)]}


def _well_formed(facts):
    """A recorded entry whose model rows this code can read; anything else is a miss (the pinned table)."""
    if not isinstance(facts, dict):
        return False
    models = facts.get('models')
    return (isinstance(models, dict) and all(
                isinstance(row, dict) and isinstance(row.get('thinking_off'), bool) and isinstance(row.get('adaptive'), bool)
                and (row.get('efforts') is None or (isinstance(row['efforts'], list)
                                                    and all(isinstance(level, str) for level in row['efforts'])))
                for row in models.values()))


_write_lock = threading.Lock()


def save(resolved, facts, asked=None):
    """Record ``facts`` for the binary ``resolved`` runs (atomic replace; the newest few binaries are kept).
    ``asked``: the binary's identity when it was asked; a binary replaced meanwhile drops the answer."""
    key = identity(resolved)
    if asked is not None and key != asked:
        return False
    folder = state_dir(create=True) if key else None
    if folder is None:
        return False
    path = folder / FILE_NAME
    with _write_lock:
        # No cross-process lock: two processes saving at once can drop one binary's entry, which only means that
        # binary uses the pinned table until its next refresh.
        entries = dict(_read(path))
        entries.pop(key, None)
        entries[key] = facts
        entries = dict(list(entries.items())[-_KEEP:])
        try:
            handle, tmp = tempfile.mkstemp(prefix='.claude-code-models-', dir=folder)
            with os.fdopen(handle, 'w', encoding='utf-8') as out:
                json.dump({'binaries': entries}, out, indent=1)  # insertion order: the newest binary last
            os.replace(tmp, path)
        except OSError:
            with suppress(OSError, UnboundLocalError):
                os.unlink(tmp)
            return False
    return True
