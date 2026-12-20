"""List or recycle explicitly requested zero-byte files in a folder."""
import os
from pathlib import Path
import re
import stat

from .file_operations import _path

_RECYCLE = r"delete|remove|recycle|move"
_VERB = rf"(?:{_RECYCLE}|find|list|search(?: for)?)"
_REQUEST = re.compile(
    rf'\s*(?:please\s+)?(?P<verb>{_VERB})\s+(?:(?:the|only)\s+)*(?:all\s+|(?P<count>\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+)?'
    r'(?:empty|zero[- ]byte|0[- ]byte)\s+(?:(?P<kind>text|\.[\w-]+)\s+)?files'
    r'(?:\s+present)?(?:\s+to\s+the\s+recycle\s+bin)?\s+(?:in|from|inside)\s+(?:the\s+folder\s+)?'
    r'"(?P<folder>[^"\r\n]+)"(?:\s+to\s+the\s+recycle\s+bin)?[.!]?\s*',
    re.IGNORECASE,
)
_NUMBERS = ("zero", "one", "two", "three", "four", "five",
            "six", "seven", "eight", "nine", "ten")


def matches(goal):
    instructions = re.sub(r'"[^"\r\n]*"', '', goal)
    return bool(re.match(rf'\s*(?:please\s+)?{_VERB}\b', instructions, re.I)
                and re.search(r'\b(?:empty|zero[- ]byte|0[- ]byte)\b', instructions, re.I)
                and re.search(r'\bfiles\b', instructions, re.I))


def _candidate(path):
    info = path.lstat()
    if (stat.S_ISREG(info.st_mode) and info.st_size == 0
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return info


def _recycle(path, original, folder, folder_info, safety, candidate=_candidate):
    import pythoncom
    from win32com.shell import shell, shellcon

    # FOFX_RECYCLEONDELETE forces recycling; do not authorize a fallback
    # permanent delete. EARLYFAILURE stops if the shell cannot recycle.
    recycle_on_delete = 0x00080000
    early_failure = 0x00100000
    pythoncom.CoInitialize()
    operation = item = None
    try:
        operation = pythoncom.CoCreateInstance(
            shell.CLSID_FileOperation, None, pythoncom.CLSCTX_INPROC_SERVER,
            shell.IID_IFileOperation,
        )
        operation.SetOperationFlags(
            recycle_on_delete | early_failure | shellcon.FOF_NOERRORUI
            | shellcon.FOF_SILENT | shellcon.FOF_WANTNUKEWARNING
        )
        _path(str(path), safety)
        if not os.path.samestat(folder_info, folder.stat()):
            raise RuntimeError("The approved folder changed.")
        try:
            current = candidate(path)
        except FileNotFoundError:
            return False
        if current is None or not os.path.samestat(original, current):
            return False
        try:
            item = shell.SHCreateItemFromParsingName(str(path), None, shell.IID_IShellItem)
            operation.DeleteItem(item, None)
            current = candidate(path)
        except FileNotFoundError:
            return False
        if current is None or not os.path.samestat(original, current):
            return False
        operation.PerformOperations()
        if operation.GetAnyOperationsAborted() or os.path.lexists(path):
            raise RuntimeError("Windows did not complete recycling the file.")
        return True
    finally:
        item = operation = None
        pythoncom.CoUninitialize()


def run(goal, safety, stopped, confirm):
    match = _REQUEST.fullmatch(goal)
    if not match:
        return False, 'Use a single request such as Delete all empty text files in "C:\\Folder".', []
    recycle = bool(re.fullmatch(_RECYCLE, match['verb'], re.I))
    if recycle and os.name != "nt":
        return False, "The Windows Recycle Bin is unavailable on this platform.", []

    history = []
    try:
        folder = _path(match["folder"], safety)
        folder_info = folder.stat()
        if not stat.S_ISDIR(folder_info.st_mode):
            raise ValueError("The path must name a folder.")
        suffix = (match["kind"] or "").lower()
        if suffix == "text":
            suffix = ".txt"

        candidates = []
        for path in sorted(folder.iterdir(), key=lambda entry: entry.name.casefold()):
            if stopped():
                return False, "Stopped before reviewing files.", history
            if suffix and path.suffix.lower() != suffix:
                continue
            try:
                info = _candidate(path)
            except FileNotFoundError:
                continue
            if info is not None:
                _path(str(path), safety)
                candidates.append((path, info))

        count = match["count"]
        if count:
            expected = int(count) if count.isdecimal() else _NUMBERS.index(count.lower())
            if len(candidates) != expected:
                return False, f"Expected {expected} empty files and found {len(candidates)}. No files moved.", history
        if not candidates:
            return True, "No matching zero-byte files found.", history
        if not recycle:
            return True, "\n".join([f"Found {len(candidates)} zero-byte file(s).",
                                    *(str(path) for path, _ in candidates)]), history
        if stopped() or not confirm([str(path) for path, _ in candidates]):
            return False, "Recycling cancelled. No files moved.", history
    except Exception as exc:
        return False, f"Could not scan for zero-byte files: {exc}", history

    moved, skipped = [], []
    error = None
    for path, original in candidates:
        if stopped():
            error = "Stopped before processing remaining files."
            break
        try:
            if _recycle(path, original, folder, folder_info, safety):
                moved.append(str(path))
                history.append({"action": "recycle_empty_file", "success": True, "outcome": str(path)})
            else:
                skipped.append(str(path))
        except Exception as exc:
            error = f"Stopped at {path}: {exc}"
            break
    lines = [f"Recycled {len(moved)} file(s).", *moved]
    if skipped:
        lines.extend(["Skipped missing, replaced, or non-empty files:", *skipped])
    if error:
        lines.append(error)
    return error is None and not skipped, "\n".join(lines), history




def run_single(goal, spec, safety, stopped, confirm):
    """Resolve one requested file and recycle it after reviewing its exact path."""
    if os.name != 'nt':
        return False, 'The Windows Recycle Bin is unavailable on this platform.', []
    if stopped():
        return False, 'Stopped before reviewing the file.', []

    source, location = spec['source'], spec['folder']
    quoted = re.findall(r'"([^"\r\n]+)"|(?<!\w)\x27([^\x27\r\n]+)\x27', goal)
    prose = re.sub(r'"[^"\r\n]*"|(?<!\w)\x27[^\x27\r\n]*\x27', ' ', goal)
    if re.search(r"\b(?:preview|dry.run|simulat\w*|permanen\w*|without recycling|"
                 r"(?:do not|don['\x27]t|never|must not)\s+(?:delete|remove|recycle|move))\b", prose, re.I):
        return False, 'This operation only moves one file to the Recycle Bin after confirmation.', []
    quoted_values = {(double or single).casefold() for double, single in quoted}
    literal = source.casefold() in quoted_values
    if not literal and not re.search(r'(?<![\w.\\/:\-])' + re.escape(source) +
                                     r'(?=$|[\s,;!?]|\.(?:\s|$))', prose, re.I):
        return False, 'The planned file name or path did not match the request.', []

    try:
        if location:
            from .natural_files import _root

            named_location = location in quoted_values or re.search(r'\b' + re.escape(location) + r'\b', prose, re.I)
            if (not named_location or not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+', source)
                    or source in {'.', '..'} or source.endswith((' ', '.'))):
                raise ValueError('Specify an exact filename and its folder.')
            raw = _root(location) / source
        else:
            raw = Path(source)
        if not re.fullmatch(r'[a-zA-Z]:', raw.drive):
            raise ValueError('Specify a file on a local Windows drive.')
        path = _path(str(raw), safety)
        folder = path.parent
        folder_info = folder.stat()
        original = path.lstat()
        if (not stat.S_ISREG(original.st_mode)
                or getattr(original, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('The target must be a regular file.')
        if stopped() or not confirm([str(path)]) or stopped():
            return False, 'Recycling cancelled.', []

        def unchanged(target):
            current = target.lstat()
            if (stat.S_ISREG(current.st_mode)
                    and not getattr(current, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and (current.st_size, current.st_mtime_ns) == (original.st_size, original.st_mtime_ns)):
                return current

        if not _recycle(path, original, folder, folder_info, safety, candidate=unchanged):
            return False, f'The file changed or disappeared after review. Recycling stopped for {path}.', []
        return True, f'Moved to the Recycle Bin: {path}', [
            {'action': 'recycle_file', 'success': True, 'outcome': str(path)},
        ]
    except FileNotFoundError:
        return False, f'Could not find the requested file: {source}', []
    except Exception as exc:
        return False, f'Could not verify recycling {source}: {exc}', []

