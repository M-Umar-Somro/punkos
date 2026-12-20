"""Review and restore files through the Windows Recycle Bin."""
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import time

from .file_operations import _digest, _path


_BIN_SUFFIX = (
    r'\s+from\s+(?:the\s+)?recycle\s*bin'
    r'(?:\s+to\s+(?:their|its|the)\s+original\s+locations?)?[.!]?\s*'
)
_RESTORE = re.compile(r'\s*(?:please\s+)?restore\s+(?P<selection>[^\r\n]+?)' + _BIN_SUFFIX, re.I)
_RESTORE_LIST = re.compile(r'\s*(?:please\s+)?restore\s+(?P<selection>(?:these\s+)?files?\s+.+)', re.I)
_BIN_ANSWER = re.compile(r'\s*from\s+(?:the\s+)?recycle\s*bin[.!]?\s*', re.I)
_TOPIC = re.compile(r'(?:all\s+)?files\s+about\s+(?:"([^"]+)"|\x27([^\x27]+)\x27|([^"\x27]+))', re.I)
_LIST_SEPARATOR = re.compile(r'\s*,\s*|\.\s+|\s+and\s+', re.I)


@dataclass(frozen=True)
class RestoreRequest:
    sources: tuple[Path, ...] = ()
    topic: str = ''


def _source(value):
    if not re.search(r'[/\\:]', value.replace(r'\.', '.')):
        value = value.replace(r'\.', '.')
    path = Path(value)
    if path.is_absolute():
        if not re.fullmatch(r'[a-zA-Z]:', path.drive) or '..' in path.parts:
            return None
    elif path.name != value:
        return None
    if (not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+', path.name)
            or path.name.endswith((' ', '.')) or '.' not in path.name):
        return None
    return path


def restore_request(goal, *, pending=False):
    pattern = _RESTORE_LIST if pending else _RESTORE
    match = pattern.fullmatch(goal)
    if not match or (pending and _RESTORE.fullmatch(goal)):
        return None
    selection = match['selection'].strip()
    topic = _TOPIC.fullmatch(selection)
    if topic and not pending:
        value = next(part.strip() for part in topic.groups() if part is not None)
        return RestoreRequest(topic=value) if 0 < len(value) <= 200 else None

    text = re.sub(r'^(?:these\s+)?files?\s*:?\s+', '', selection, flags=re.I).rstrip('.')
    names = [text] if re.fullmatch(r'"[^"]+"', text) else _LIST_SEPARATOR.split(text)
    sources = tuple(_source(name.strip().strip('"')) for name in names if name.strip())
    if not (1 <= len(sources) <= 20) or len(sources) != len(names) or any(p is None for p in sources):
        return None
    return RestoreRequest(tuple(dict.fromkeys(sources)))


def restore_source(goal):
    request = restore_request(goal)
    return request.sources[0] if request and len(request.sources) == 1 else None


def bin_answer(text):
    return bool(_BIN_ANSWER.fullmatch(text))


@dataclass(frozen=True)
class RecycleEntry:
    key: str
    original: Path
    size: int
    deleted_at: str


@contextmanager
def _windows_bin():
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    application = folder = None
    try:
        application = Dispatch('Shell.Application')
        folder = application.NameSpace(10)  # CSIDL_BITBUCKET
        if folder is None:
            raise RuntimeError('Windows did not expose the Recycle Bin.')
        yield folder
    finally:
        application = folder = None
        pythoncom.CoUninitialize()


def _entries(folder, sources, stopped):
    items = folder.Items()
    matches = []
    for item in items:
        if stopped():
            raise InterruptedError('Restore stopped.')
        if item.IsFolder:
            continue
        display = str(item.Name or '')
        if sources and not any(display.casefold() in {source.name.casefold(), source.stem.casefold()}
                               for source in sources):
            continue
        key = str(item.Path or '')
        filename = item.ExtendedProperty('System.FileName')
        # Some shell versions expose the internal name or suppress the property.
        if (not isinstance(filename, str) or not filename
                or (key and Path(key).name.startswith('$R') and filename.casefold() == Path(key).name.casefold())):
            filename = display
        if sources and not any(filename.casefold() == source.name.casefold() for source in sources):
            continue
        if not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+', filename):
            raise ValueError('Windows returned an invalid original filename.')
        parent = item.ExtendedProperty('System.Recycle.DeletedFrom')
        if not isinstance(parent, str) or not parent:
            raise ValueError('Windows did not report the original folder for the matching file.')
        original = Path(parent) / filename
        if sources and not any(original == source if source.is_absolute() else original.name.casefold() == source.name.casefold()
                               for source in sources):
            continue
        size = item.ExtendedProperty('System.Size')
        if type(size) is not int:
            size = item.Size
        if not key or type(size) is not int or size < 0:
            raise ValueError('Windows did not report enough information to verify the matching file.')
        deleted_at = str(item.ExtendedProperty('System.Recycle.DateDeleted') or '')
        matches.append((RecycleEntry(key, original, size, deleted_at), item))
    return matches


def _destination(entry, safety):
    if not re.fullmatch(r'[a-zA-Z]:', entry.original.drive):
        raise ValueError('The original location must be on a local Windows drive.')
    destination = _path(str(entry.original), safety)
    if os.path.lexists(destination):
        raise FileExistsError(f'A file already exists at {destination}. Nothing was overwritten.')
    if not destination.parent.is_dir():
        raise ValueError(f'The original folder is missing: {destination.parent}.')
    return destination


def _current_sid():
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        user, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        return win32security.ConvertSidToStringSid(user)
    finally:
        token.Close()


def _topic_signature(entry, sid):
    backing = Path(entry.key)
    expected = Path(entry.original.anchor) / '$Recycle.Bin' / sid
    if (backing.parent != expected or not backing.name.casefold().startswith('$r')
            or backing.suffix.casefold() != entry.original.suffix.casefold()
            or backing.resolve() != backing):
        raise ValueError('Windows did not expose this item as a readable file in your Recycle Bin.')
    info = backing.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size != entry.size
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('The Recycle Bin item changed or is not a regular file.')
    return backing, info


def _find_topic(entries, topic, provider, safety, stopped):
    from .file_matches import _classify, _text
    from .sensitive_content import contains_credentials

    if provider is None or contains_credentials(topic):
        raise ValueError('A model provider and a non-sensitive topic are required.')
    sid = _current_sid()
    matches, skipped, fingerprints = [], [], {}
    authorized = [(entry, item) for entry, item in entries if safety.is_path_allowed(str(entry.original))[0]]
    if len(authorized) > 50:
        raise ValueError('More than 50 Recycle Bin files are in the authorized scope. Specify exact filenames to narrow the request.')
    for entry, item in authorized:
        if stopped():
            raise InterruptedError('Restore stopped during topic search.')
        try:
            backing, before = _topic_signature(entry, sid)
            if before.st_size > 10 * 1024 * 1024:
                raise ValueError('File exceeds the topic scan size limit.')
            digest = _digest(backing)
            text = _text(backing)
            if not text.strip() or contains_credentials(text):
                raise ValueError('The text is empty or may contain credentials.')
            _, current = _topic_signature(entry, sid)
            if (not os.path.samestat(before, current) or before.st_mtime_ns != current.st_mtime_ns
                    or _digest(backing) != digest):
                raise ValueError('The Recycle Bin file changed during scanning.')
        except (OSError, ValueError):
            skipped.append(str(entry.original))
            continue
        classification = _classify(provider, topic, text)
        if classification == 'match':
            matches.append((entry, item))
            fingerprints[entry] = (sid, digest)
        elif classification == 'uncertain':
            skipped.append(str(entry.original))
    return matches, skipped, fingerprints


def _named_items(entries, sources):
    selected = []
    for source in sources:
        matches = [(entry, item) for entry, item in entries
                   if entry.original == source or (not source.is_absolute()
                                                   and entry.original.name.casefold() == source.name.casefold())]
        if not matches:
            raise ValueError(f'No matching file found in the Recycle Bin: {source}.')
        if len(matches) > 1:
            if len({entry.original for entry, _ in matches}) == 1:
                raise ValueError('Several deleted versions share the same original path. '
                                 'Choose the version by Date Deleted in Windows Recycle Bin.')
            raise ValueError(f'Several Recycle Bin items match {source}. Specify the exact original path.')
        if matches[0] not in selected:
            selected.append(matches[0])
    return selected


def _restore_entry(folder, entry, item, destination, safety, stopped):
    verbs = [verb for verb in item.Verbs() if str(verb.Name).replace('&', '').strip().casefold() == 'restore']
    if len(verbs) != 1:
        raise RuntimeError('Windows did not expose an identifiable Restore command for this file.')
    if stopped():
        raise InterruptedError('Restore stopped before the next file.')
    _destination(entry, safety)
    # Use the Shell restore verb so Windows also updates the bin. Never
    # approve a Windows replacement prompt automatically.
    verbs[0].DoIt()
    for _ in range(20):
        if stopped():
            break
        try:
            info = destination.lstat()
        except FileNotFoundError:
            pass
        else:
            if (stat.S_ISREG(info.st_mode) and info.st_size == entry.size
                    and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and not any(other.key == entry.key
                                for other, _ in _entries(folder, (entry.original,), stopped))):
                return
        time.sleep(0.2)
    raise RuntimeError(f'Windows restore could not be verified. Check the Recycle Bin and {destination}.')


def run_restore(goal, safety, stopped, confirm, *, confirm_many=None, provider=None):
    request = restore_request(goal)
    if request is None:
        return False, 'Name the files or give a topic to restore from the Recycle Bin.', []
    if os.name != 'nt':
        return False, 'The Windows Recycle Bin is unavailable on this platform.', []
    if stopped():
        return False, 'Restore stopped before looking in the Recycle Bin.', []

    history, skipped, fingerprints = [], [], {}
    try:
        with _windows_bin() as folder:
            entries = _entries(folder, request.sources, stopped)
            if request.topic:
                selected, skipped, fingerprints = _find_topic(entries, request.topic, provider, safety, stopped)
                if not selected:
                    message = 'No Recycle Bin files could be confirmed to match that topic.'
                    if skipped:
                        message += '\nUnverified files left in the Recycle Bin:\n' + '\n'.join(skipped)
                    return False, message, []
            else:
                selected = _named_items(entries, request.sources)
            approved = [(entry, _destination(entry, safety)) for entry, _ in selected]
            if len({path for _, path in approved}) != len(approved):
                raise ValueError('Several deleted versions share the same original path. '
                                 'Choose the version by Date Deleted in Windows Recycle Bin.')
            if stopped():
                return False, 'Restore stopped before review.', []
            preview = [(path, entry.deleted_at) for entry, path in approved]
            accepted = (confirm_many(preview, skipped) if (len(preview) > 1 or skipped) and confirm_many
                        else confirm(*preview[0]) if len(preview) == 1 and not skipped else False)
            if not accepted or stopped():
                return False, 'Restore cancelled before any changes.', []

            original_paths = tuple(entry.original for entry, _ in approved)
            for entry, path in approved:
                current = _entries(folder, original_paths, stopped)
                matches = [(other, item) for other, item in current if other.original == entry.original]
                if len(matches) != 1 or matches[0][0] != entry or _destination(entry, safety) != path:
                    raise RuntimeError(f'The Recycle Bin entry changed after review: {path}.')
                if entry in fingerprints:
                    sid, digest = fingerprints[entry]
                    backing, _ = _topic_signature(entry, sid)
                    if _digest(backing) != digest:
                        raise RuntimeError(f'The file contents changed after topic review: {path}.')
                _restore_entry(folder, entry, matches[0][1], path, safety, stopped)
                message = f'Restored and verified: {path}'
                history.append({'action': 'restore_file', 'success': True, 'outcome': message})
    except Exception as exc:
        message = 'Restore could not be completed: ' + str(exc)
        if history:
            message += '\n' + '\n'.join(item['outcome'] for item in history)
        return False, message, history

    lines = [item['outcome'] for item in history]
    if skipped:
        lines.extend(['Unverified files left in the Recycle Bin:', *skipped])
    return True, '\n'.join(lines), history
