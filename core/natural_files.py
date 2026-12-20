"""Resolve common conversational file requests without a model call."""
from difflib import get_close_matches
import os
from pathlib import Path
import re

from .empty_recycle import _NUMBERS
from .file_operations import _path

_ROOTS = ('downloads', 'documents', 'desktop')
_ROOT_NAMES = {root: root for root in _ROOTS}
for root in _ROOTS:
    for index in range(len(root)):
        _ROOT_NAMES.setdefault(root[:index] + root[index + 1:], root)
        if index + 1 < len(root):
            swapped = root[:index] + root[index:index + 2][::-1] + root[index + 2:]
            _ROOT_NAMES.setdefault(swapped, root)
_ROOT_PATTERN = '|'.join(sorted(_ROOT_NAMES, key=len, reverse=True))
_LOCATION = rf'(?:my\s+|the\s+)?(?P<root>{_ROOT_PATTERN})(?:\s+folder)?'
_LEAD = re.compile(
    rf'^(?:in|inside)\s+{_LOCATION}(?:\s*,?\s*'
    r'(?:there(?:[’\x27]s|\s+is)|i have|we have)\s+(?:a\s+)?(?:sub)?folder\s+'
    r'(?:called|named)\s+(?P<child>"[^"\r\n]+"|[^.!?\r\n]+?))?'
    r'\s*[.,:]\s*(?P<action>.*)$', re.I,
)
_TAIL = re.compile(
    rf'^(?P<action>.+?)\s+(?:on|in|inside|from)\s+(?:(?:the\s+)?'
    r'(?:folder\s+(?:called\s+|named\s+)?)?(?P<child>"[^"\r\n]+"|[^"\r\n]+?)\s+'
    rf'(?:in|inside|under)\s+)?{_LOCATION}$', re.I,
)
_CHILD = r'(?:(?:the\s+)?(?:folder\s+(?:(?:called|named)\s+)?)?(?P<child>"[^"\r\n]+"|[^"\r\n]+?))'
_ROOT_THEN_CHILD = rf'{_LOCATION}\s+(?:inside|under|in)\s+{_CHILD}'
_FORWARD_TAIL = re.compile(
    rf'^(?P<action>.+?)\s+(?:in|on|from)\s+{_ROOT_THEN_CHILD}$', re.I,
)
_FORWARD_LEAD = re.compile(
    rf'^(?:in|inside)\s+{_ROOT_THEN_CHILD}\s*[.,:]\s*(?P<action>.+)$', re.I,
)
_DRIVE_LEAD = re.compile(
    rf'^(?:in|on)\s+(?:my\s+|the\s+)?(?P<drive>[a-z])(?::)?\s+(?:drive|folder)\s*,?\s*'
    rf'(?:(?:there(?:[\x27]s|\s+is)|i have|we have)\s+)?(?:a\s+|the\s+)?'
    rf'(?P<root>[a-z]{{5,16}})\s+folder\s+(?:which\s+(?:has|have|contains)|with|containing)\s+'
    rf'(?:a\s+)?{_CHILD}\s*[.,:]\s*(?P<action>.+)$',
    re.I,
)
_NAMED_FILE = re.compile(
    r'^(?:please\s+)?(?P<verb>find|list|delete|remove|recycle)\s+'
    r'(?:(?:a|the)\s+)?(?:file\s+(?:(?:called|named)\s+)?)?'
    r'(?P<name>"[^"\r\n]+"|[\w][\w .-]*\.[\w+-]+)(?:\s+file)?$', re.I,
)
_ACTION = re.compile(
    r'^(?:please\s+)?(?:can you\s+|could you\s+)?'
    r'(?P<verb>find and (?:delete|recycle)|search for and (?:delete|recycle)|'
    r'find|search(?: for)?|look for|show me|list|delete|remove|recycle)\s+'
    rf'(?:(?:the|all|only)\s+)*(?:(?P<count>\d+|{"|".join(_NUMBERS)})\s+)?'
    r'(?P<empty>empty\s+|zero[- ]byte\s+|0[- ]byte\s+)?'
    r'(?:(?P<types>[\w.+-]+(?:\s*(?:,\s*(?:and\s+)?|and\s+)[\w.+-]+)*)\s+)?'
    r'files(?:\s+present)?(?:\s+(?P<relation>about|on|related to|(?:which\s+|that\s+)?contain)\s+(?P<topic>.+?))?'
    r'(?:\s+and\s+(?P<then>delete|recycle|remove)\s+(?:them|it))?$', re.I,
)
_NAMED_IMAGE = re.compile(
    r'^(?:please\s+)?(?P<verb>find|list|delete|remove|recycle)\s+'
    r'(?:(?:a|an|the)\s+)?(?:picture|photo|image)\s+(?:named?|called)\s+'
    r'(?P<name>"[^"\r\n]+"|[^"\r\n]+)$', re.I,
)
_IMAGE_EXTENSIONS = '.avif and .bmp and .gif and .heic and .heif and .ico and .jpeg and .jpg and .png and .svg and .tif and .tiff and .webp'

ALIASES = {
    "text": ".txt", "txt": ".txt", "python": ".py", "py": ".py",
    "zip": ".zip", "jar": ".jar", "pdf": ".pdf", "word": ".docx",
    "csv": ".csv", "json": ".json", "markdown": ".md",
}
EXAMPLE = ('Try: In Downloads, there is a folder called New Folder. '
           'Find the text files about motor vehicles and delete them.')


def _root(name):
    if os.name == "nt":
        from win32com.shell import shell, shellcon

        ids = {"downloads": "Downloads", "documents": "Documents", "desktop": "Desktop"}
        folder_id = getattr(shellcon, "FOLDERID_" + ids[name])
        return Path(shell.SHGetKnownFolderPath(folder_id))
    return Path.home() / name.capitalize()


def _key(name):
    return re.sub(r"[\s_-]+", "", name).casefold()


def _one_edit_apart(left, right):
    if min(len(left), len(right)) < 5 or abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right)) == 1
    shorter, longer = sorted((left, right), key=len)
    index = next((i for i, (a, b) in enumerate(zip(shorter, longer)) if a != b), len(shorter))
    return shorter == longer[:index] + longer[index + 1:]


def _resolve(root_name, child_name, safety, drive=None):
    name = root_name.lower()
    known_root = _ROOT_NAMES.get(name, name)
    if drive and known_root not in _ROOTS:
        similar = get_close_matches(known_root, _ROOTS, n=2, cutoff=0.84)
        if len(similar) != 1:
            raise ValueError(f'Which folder on drive {drive.upper()}: did you mean?')
        known_root = similar[0]
    root = _path(str(_root(known_root)), safety)
    if drive and root.drive.casefold() != drive.casefold() + ':':
        raise ValueError(f'Your {known_root.title()} folder is not on {drive.upper()}: Specify the intended folder.')
    if not child_name:
        return root
    child = child_name.strip().strip('"').strip()
    if not child or not re.fullmatch(r'[^<>:"/\\|?*]+', child) or child in {".", ".."}:
        raise ValueError("Name one folder directly inside " + root_name + ".")
    directories = [
        path for path in root.iterdir() if path.is_dir() and not path.is_symlink()
        and not (hasattr(path, "is_junction") and path.is_junction())
    ]
    key = _key(child)
    choices = [path for path in directories if _key(path.name) == key]
    if not choices and not child_name.strip().startswith('"'):
        choices = [path for path in directories if _one_edit_apart(key, _key(path.name))]
    exact = [path for path in choices if path.name.casefold() == child.casefold()]
    if len(exact) == 1:
        choices = exact
    if len(choices) > 1:
        options = ", ".join(f'"{path.name}"' for path in sorted(choices))
        raise ValueError(f'Which folder in {root_name} did you mean? {options}. '
                         'Repeat the request using the exact folder name.')
    if not choices:
        raise ValueError(f'Which folder did you mean? I could not find "{child}" directly inside {root_name}.')
    return _path(str(choices[0]), safety)


_CREATE_TEXT = re.compile(
    rf'(?:please\s+)?(?:create|make)\s+(?:a\s+)?(?:new\s+)?(?:text|\.?txt)\s+file'
    rf'(?:\s+(?:named|called)\s+(?P<name>"[^"\r\n]+"|[\w.-]+))?'
    rf'\s+(?:on|in|inside)\s+{_LOCATION}\s+and\s+write\s+'
    r'(?:"(?P<literal>[^"]*)"|(?:the\s+numbers?\s+)?(?P<first>-?\d{1,9})\s+'
    r'(?:to|through)\s+(?P<last>-?\d{1,9})(?:\s+numbers?)?)(?:\s+in(?:to)?\s+it)?[.!?]?',
    re.I,
)


def _interpret_text_creation(goal, provider):
    prose = re.sub(r'"[^"]*"', '""', goal)
    if (provider is None
            or not re.match(r'^\s*(?:please\s+)?(?:(?:can|could|would) you\s+)?(?:create|make|save|write|put)\b', prose, re.I)
            or not re.search(r'\b(?:text|txt)\s+file\b|\.txt\b', goal, re.I)
            or re.search(r'\b(?:notepad|wordpad|excel|code|mouse|keyboard|overwrite|delete|move|rename|upload|send)\b|[\\/]', prose, re.I)):
        return None
    roots = {_ROOT_NAMES[match['root'].lower()] for match in re.finditer(
        rf'\b(?:on|in|inside|to)\s+{_LOCATION}\b', prose, re.I)}
    if len(roots) != 1:
        return None
    response = provider.call_with_schema(
        system_prompt='Interpret a request to create exactly one new plain text file directly in the known folder '
        'specified by the user. Return kind=range for an inclusive consecutive integer sequence and extract the '
        'first and last endpoints as strings. Return kind=literal for text explicitly provided by the user '
        'and copy it exactly. Return kind=unsupported for additional actions, subfolders, multiple files, '
        'missing or ambiguous content, or anything outside this scope. Do not generate content or code. '
        'Return name only when the user supplies a filename, otherwise return an empty string. '
        'Use empty strings for unused fields.',
        user_text=goal,
        json_schema={'type': 'object', 'properties': {
            'kind': {'type': 'string', 'enum': ['range', 'literal', 'unsupported']},
            **{field: {'type': 'string'} for field in ('name', 'literal', 'first', 'last')}},
            'required': ['kind', 'name', 'literal', 'first', 'last']},
        schema_name='create_text_request',
        schema_description='Extract the name and contents for one new plain text file.')
    if response.error:
        return False, f'Could not interpret the text file request: {response.error}'
    request = response.parsed_json
    if (not isinstance(request, dict) or request.get('kind') not in ('range', 'literal')
            or any(not isinstance(request.get(field), str) for field in ('name', 'literal', 'first', 'last'))):
        return False, 'Specify one new text file and its text or number range.'
    if request['name'] and not re.search(rf'(?<![\w.-]){re.escape(request["name"])}(?![\w.-])', goal, re.I):
        return False, 'The interpreted filename did not appear in the request.'
    if request['kind'] == 'range':
        if not all(re.fullmatch(r'-?\d{1,9}', request[field]) for field in ('first', 'last')):
            return False, 'Specify both integer endpoints for the range.'
        request['literal'] = None
    elif not request['literal'] or request['literal'] not in goal:
        return False, 'Quote the exact text to save, or provide a number range.'
    request['root'] = roots.pop()
    return request


def create_text_file(goal, safety, stopped, provider=None):
    """Create and verify one text file in a requested known folder."""
    request = _CREATE_TEXT.fullmatch(goal.strip())
    if request:
        request = request.groupdict()
    elif not stopped():
        request = _interpret_text_creation(goal, provider)
    if request is None or isinstance(request, tuple):
        return request
    return _write_text_file(request, safety, stopped)


def write_planned_text_file(spec, goal, safety, stopped):
    """Use validated tool arguments instead of reparsing a natural-language prompt."""
    name, folder, kind = spec['filename'], spec['folder'], spec['kind']
    if name and name.casefold() not in goal.casefold():
        return False, 'The filename in the plan was not supplied in the request.'
    if kind == 'range' and any(not re.fullmatch(r'-?\d{1,9}', spec[key]) for key in ('first', 'last')):
        return False, 'The number range needs two integer endpoints.'
    if len(spec['text']) > 100_000:
        return False, 'The requested text exceeds the size limit.'
    request = {'root': folder, 'name': name, 'literal': spec['text'] if kind == 'literal' else None,
               'first': spec['first'], 'last': spec['last']}
    return _write_text_file(request, safety, stopped)


def _write_text_file(request, safety, stopped):
    name = request['name']
    if name:
        name = name.strip('"')
        if not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,120}\.txt', name, re.I):
            return False, 'Use a single filename ending in .txt.'
    payload = request['literal']
    stem = 'note'
    if payload is None:
        first, last = int(request['first']), int(request['last'])
        if abs(last - first) >= 10_000:
            return False, 'The requested range exceeds 10,000 lines.'
        step = 1 if first <= last else -1
        payload = ''.join(f'{number}\n' for number in range(first, last + step, step))
        stem = 'numbers'
    created = None
    try:
        data = payload.encode('utf-8')
        folder = _resolve(_ROOT_NAMES[request['root'].lower()], None, safety)
        for index in range(1, 101):
            suffix = '' if index == 1 else f'-{index}'
            path = _path(str(folder / (name or f'{stem}{suffix}.txt')), safety)
            if stopped():
                return False, 'Stopped before creating a text file.'
            try:
                with path.open('xb') as handle:
                    created = path
                    handle.write(data)
            except FileExistsError:
                if name:
                    return False, f'A file already exists at {path}.'
                continue
            with path.open('rb') as handle:
                if handle.read(len(data) + 1) != data:
                    raise OSError('Saved content could not be verified.')
            return True, f'Created and verified: {path}'
        return False, 'Choose a filename. All automatic filenames are already in use.'
    except (OSError, ValueError, RuntimeError) as exc:
        detail = f' A file may remain at {created}.' if created else ''
        return False, f'Text file creation failed: {exc}.{detail}'


def _file_scope(text):
    leading = _DRIVE_LEAD.fullmatch(text) or _FORWARD_LEAD.fullmatch(text) or _LEAD.fullmatch(text)
    if leading is not None:
        return leading
    trailing = _FORWARD_TAIL.fullmatch(text) or _TAIL.fullmatch(text)
    if trailing and (_ACTION.fullmatch(trailing["action"]) or _NAMED_IMAGE.fullmatch(trailing["action"])
                     or _NAMED_FILE.fullmatch(trailing["action"])):
        return trailing
    return None


def _wants_recycle(action):
    return bool(action["then"] or re.search(r"\b(?:delete|recycle|remove)\b", action["verb"], re.I))


def is_scoped_file_request(goal):
    """Recognize supported file requests without resolving or reading paths."""
    scope = _file_scope(goal.strip().rstrip(".!?").strip())
    if not scope:
        return False
    text = scope["action"].strip()
    action = _ACTION.fullmatch(text)
    return bool((action and (action["topic"] or action["types"] or action["empty"]))
                or _NAMED_FILE.fullmatch(text) or _NAMED_IMAGE.fullmatch(text))


def normalize(goal, safety):
    """Return a structured file command, or None for an unrelated request."""
    text = goal.strip().rstrip(".!?").strip()
    scope = _file_scope(text)
    if scope is None:
        if re.match(rf'^(?:in|inside)\s+{_LOCATION}\b', text, re.I):
            raise ValueError(EXAMPLE)
        return None

    action_text = scope["action"].strip()
    image = _NAMED_IMAGE.fullmatch(action_text)
    named = image or _NAMED_FILE.fullmatch(action_text)
    drive = scope.groupdict().get("drive")
    if named:
        name = named["name"].strip().strip('"')
        if (not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,200}', name)
                or name in {'.', '..'} or name.endswith((' ', '.'))
                or re.search(r'\b(?:and|then)\s+(?:delete|remove|recycle|move|copy|rename)\b', name, re.I)):
            raise ValueError('Specify one picture filename without a path or wildcards.')
        extensions = _IMAGE_EXTENSIONS if image else Path(name).suffix.casefold()
        if not image and not re.fullmatch(r"\.[a-z0-9][a-z0-9_+-]*", extensions):
            raise ValueError("Specify the exact filename including its extension.")
        folder = _resolve(scope["root"], scope["child"], safety, drive)
        verb = 'Find' if named["verb"].lower() in {'find', 'list'} else 'Delete'
        return f'{verb} 1 {extensions} files named "{name}" in "{folder}"'

    action = _ACTION.fullmatch(action_text)
    if action is None:
        raise ValueError("What should I do with the files? Specify find or recycle and a type or topic. " + EXAMPLE)

    deleting = _wants_recycle(action)
    topic = action["topic"]
    if topic:
        literal = action["relation"].lower().endswith("contain")
        topic = topic.strip()
        if literal and not topic.startswith('"'):
            topic = re.sub(r"\s+name$", "", topic, flags=re.I)
        topic = topic.strip('"').strip()
        if (not topic or len(topic) > 200 or '"' in topic
                or re.search(r'\b(?:except|unless|then|do not|don[’\x27]t|'
                             r'and\s+(?:delete|remove|recycle|move|copy|rename|keep|save|open|run|upload))\b',
                             topic, re.I)):
            raise ValueError("Specify one topic and one file operation. " + EXAMPLE)

    extensions = []
    for kind in re.split(r'\s*(?:,\s*(?:and\s+)?|\band\b)\s*', action["types"] or ""):
        kind = kind.lower()
        if not kind:
            continue
        extension = ALIASES.get(kind, kind)
        if not re.fullmatch(r'\.[a-z0-9][a-z0-9_+-]*', extension):
            raise ValueError(f'Which extension should I use for "{kind}"? Use a type like text or an extension like .txt.')
        extensions.append(extension)

    empty = bool(action["empty"])
    if empty and (topic or len(extensions) > 1):
        raise ValueError("For empty files, specify at most one extension and leave out topic filters.")
    if not (extensions or topic or empty):
        raise ValueError("Which files should I look for? Specify an extension, a topic, or empty files.")
    folder = _resolve(scope["root"], scope["child"], safety, drive)
    verb = "Delete" if deleting else "Find"
    count = action["count"] or "all"
    filters = " and ".join(dict.fromkeys(extensions))
    selection = " ".join(filter(None, ["empty" if empty else "", filters, "files"]))
    relation = "containing" if topic and literal else "about"
    subject = f' {relation} "{topic}"' if topic else ""
    return f'{verb} {count} {selection}{subject} in "{folder}"'

