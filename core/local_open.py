"""Open one authorized local file through an appropriate Windows app."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess

from .file_operations import _path
from .natural_files import _CHILD, _LOCATION, _resolve


_ACTION = r'\s*(?:please\s+)?(?:can you\s+|could you\s+)?(?P<verb>open|play)\s+'
_PREFIX = r'(?:(?:(?:this|the)\s+)?(?:file|movie|video|audio|song)\s+)?'
_EXT = r'\.[\w+-]{1,20}'
_ABSOLUTE = re.compile(
    rf'{_ACTION}{_PREFIX}(?:(?:at|from)\s+)?(?:"(?P<quoted>[a-z]:[\\/][^"\r\n]+)"|'
    rf'(?P<plain>[a-z]:[\\/][^"<>\x00-\x1f]+?{_EXT}))\s*[.!]?\s*', re.I,
)
_SCOPED = re.compile(
    rf'{_ACTION}{_PREFIX}(?:"(?P<quoted>[^"\r\n]+)"|(?P<plain>[\w][\w .+-]*?{_EXT}))'
    rf'\s+(?:from|in|on)\s+{_LOCATION}(?:\s+(?:inside|under|in)\s+{_CHILD})?[.!]?\s*', re.I,
)

_MEDIA = frozenset('.avi .m4v .mkv .mov .mp4 .mpeg .mpg .m2ts .ts .webm .wmv .flv .3gp '
                   '.aac .aiff .alac .flac .m4a .mp3 .ogg .opus .wav .wma .mid'.split())
_DATA = _MEDIA | frozenset('.pdf .doc .docx .odt .rtf .txt .csv .xls .xlsx .ods .ppt .pptx .odp '
                            '.png .jpg .jpeg .jfif .bmp .gif .tif .tiff .webp .heic .avif .svg '
                            '.epub .zip .7z .rar .tar .gz'.split())
_EDITOR = frozenset('.py .pyw .pyi .js .mjs .cjs .ts .tsx .jsx .ps1 .psm1 .bat .cmd .vbs .vbe '
                     '.sh .rb .php .pl .lua .sql .c .h .cpp .java .cs .go .rs .html .htm .css '
                     '.md .log .json .yaml .yml .xml .toml .ini .ipynb .reg .hta'.split())
_BLOCKED = frozenset('.exe .com .scr .msi .msp .lnk .url .website .appref-ms .application .cpl '
                      '.pif .scf .dll .sys .jar .class .gadget .wsf .wsh .jse .appx .appxbundle '
                      '.msix .msixbundle .iso .vhd .vhdx'.split())
_NO_ASSOCIATION = {31, 1155}


@dataclass(frozen=True)
class OpenRequest:
    verb: str
    value: str
    root: str = ''
    child: str = ''


def parse_open_request(goal):
    match = _ABSOLUTE.fullmatch(goal) or _SCOPED.fullmatch(goal)
    if not match:
        return None
    fields = match.groupdict()
    value = fields['quoted'] or fields['plain']
    if fields.get('root') and any(char in value for char in '\\/:*?<>|\x00'):
        return None
    # Unquoted filenames may contain spaces, but cannot swallow another action.
    if not fields['quoted'] and re.search(
            r'\b(?:then|and then|and (?:open|play|copy|delete|run|edit|save|move|rename)|do not)\b', value, re.I):
        return None
    return OpenRequest(fields['verb'].casefold(), value, fields.get('root') or '', fields.get('child') or '')


def _open_editor(path):
    import win32api

    editor = Path(win32api.GetSystemDirectory()) / 'notepad.exe'
    subprocess.Popen([str(editor), str(path)], shell=False)


def _choose_application(path):
    import ctypes
    from ctypes import wintypes
    import pythoncom

    class OpenAsInfo(ctypes.Structure):
        _fields_ = [('file', wintypes.LPCWSTR), ('class_name', wintypes.LPCWSTR), ('flags', wintypes.DWORD)]

    api = ctypes.WinDLL('shell32.dll', winmode=0x00000800).SHOpenWithDialog
    api.argtypes = [wintypes.HWND, ctypes.POINTER(OpenAsInfo)]
    api.restype = ctypes.c_long
    info = OpenAsInfo(str(path), None, 0x04)  # OAIF_EXEC
    pythoncom.CoInitialize()
    try:
        status = api(None, ctypes.byref(info)) & 0xffffffff
    finally:
        pythoncom.CoUninitialize()
    if status in (0x80004004, 0x800704c7):
        return False
    if status != 0:
        raise OSError(f'Windows Open With reported error 0x{status:08X}.')
    return True


def _dispatch(path, verb):
    ext = path.suffix.casefold()
    if ext in _BLOCKED:
        return False, 'Opening programs, installers, shortcuts and other executable file types is unsupported.'
    if verb == 'play' and ext not in _MEDIA:
        return False, f'Playback is supported for recognized audio and video formats. Use "open" for {path.name}.'
    if ext in _EDITOR and verb == 'open':
        _open_editor(path)
        return True, f'Requested to open {path.name} in Notepad as text.'
    if ext in _DATA:
        try:
            os.startfile(str(path), verb)
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in _NO_ASSOCIATION:
                raise
            if verb == 'play':
                # Some players register only Open. Let the default app try first.
                try:
                    os.startfile(str(path), 'open')
                except OSError as open_error:
                    if getattr(open_error, 'winerror', None) not in _NO_ASSOCIATION:
                        raise
                else:
                    return True, f'Handed {path.name} to the default player. Playback state was not verified.'
        else:
            outcome = 'Playback state was not verified.' if verb == 'play' else ''
            return True, f'Windows accepted the request to {verb} {path.name}. {outcome}'.strip()
    if _choose_application(path):
        return True, f'Finished Windows Open With for {path.name}.'
    return False, f'Application selection was cancelled for {path.name}.'


def run_open(request, safety, stopped):
    if os.name != 'nt':
        return False, 'Local file opening and playback are supported on Windows.'
    if stopped():
        return False, 'Stopped before opening the file.'
    try:
        raw = (_resolve(request.root, request.child, safety) / request.value
               if request.root else Path(request.value))
        if not re.fullmatch(r'[a-zA-Z]:', raw.drive):
            raise ValueError('Specify an exact file on a local Windows drive.')
        path = _path(str(raw), safety)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False, 'Specify one regular file.'
        if stopped():
            return False, 'Stopped before opening the file.'
        return _dispatch(path, request.verb)
    except FileNotFoundError as exc:
        return False, f'Could not find the requested file or its viewer: {exc.filename or request.value}.'
    except (OSError, ValueError, RuntimeError) as exc:
        return False, f'Could not {request.verb} the file: {exc}'
