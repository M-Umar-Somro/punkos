"""Local Chrome profile choice and a handle-bound native window launch."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from .window_handoff import HandoffResult, WindowsBackend, chrome_executable


@dataclass(frozen=True)
class ChromeProfile:
    directory: str
    label: str
    root: Path | None = None


def chrome_profiles():
    local = os.environ.get('LOCALAPPDATA')
    user = os.environ.get('USERPROFILE')
    locations = ([Path(local)] if local else []) + ([Path(user) / 'AppData' / 'Local'] if user else [])
    for location in dict.fromkeys(locations):
        root = location / 'Google' / 'Chrome' / 'User Data'
        try:
            with (root / 'Local State').open(encoding='utf-8') as handle:
                cache = json.load(handle).get('profile', {}).get('info_cache', {})
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(cache, dict) and cache:
            break
    else:
        return ()
    profiles = []
    for key, value in cache.items():
        if (not re.fullmatch(r'Default|Profile \d+', key) or not isinstance(value, dict)
                or value.get('is_omitted') or not (root / key).is_dir()):
            continue
        name = value.get('name')
        label = ' '.join(name.split())[:72] if isinstance(name, str) and '@' not in name else ''
        profiles.append(ChromeProfile(key, label or key, root))
    return tuple(sorted(profiles, key=lambda profile: (profile.directory != 'Default', profile.directory)))


def choose_chrome_profile(answer, profiles):
    answer = answer.strip().casefold()
    if re.fullmatch(r'[1-9]\d{0,2}', answer):
        index = int(answer) - 1
        return profiles[index] if index < len(profiles) else None
    matches = [profile for profile in profiles if answer in (profile.label.casefold(), profile.directory.casefold())]
    return matches[0] if len(matches) == 1 else None


def is_youtube_video_page(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value if '://' in value else 'https://' + value)
        return (url.scheme in {'http', 'https'} and url.hostname in {'www.youtube.com', 'youtube.com', 'm.youtube.com'}
                and ((url.path == '/watch' and re.search(r'(?:^|&)v=[A-Za-z0-9_-]{11}(?:&|$)', url.query))
                     or bool(re.fullmatch(r'/(?:shorts|live)/[A-Za-z0-9_-]{11}/?', url.path))))
    except ValueError:
        return False


def youtube_playback_observed(state):
    urls = [element.text.strip() for element in state.elements
            if element.role == 'EditControl' and ('address and search bar' in element.name.casefold()
                                                 or element.automation_id.casefold() == 'omnibox')]
    if not any(is_youtube_video_page(url) for url in urls):
        return False
    controls = [element.name.strip().casefold() for element in state.elements if element.is_enabled]
    return (not any(re.match(r'(?:skip ads?\b|ad \d+ of \d+)', name) for name in controls)
            and any(name in {'pause (k)', 'pause video'} for name in controls))


def chrome_window_matches(window, handoff):
    return bool(window and window.handle == handoff.target_handle
                and window.executable.casefold() == 'chrome.exe'
                and window.process_id == handoff.target_process_id)


def recover_chrome_focus(backend, handoff, stopped, *, allow_activation):
    """Pause for the chosen window. Only reclaim focus from our own dashboard."""
    deadline = time.monotonic() + 4
    while not stopped():
        current = backend.foreground()
        if chrome_window_matches(current, handoff):
            return ''
        if not any(chrome_window_matches(window, handoff) for window in backend.windows()):
            return 'The selected Chrome window is no longer available. No replacement window was opened.'
        if allow_activation and current and current.process_id == os.getpid():
            allow_activation = False
            backend.activate(handoff.target_handle)
        elif time.monotonic() >= deadline:
            break
        else:
            time.sleep(0.15)
    return 'The selected Chrome window could not regain focus. No further browser input was sent.'


def chrome_action_restriction(action, target):
    if action.action_type in {'click', 'double_click', 'right_click', 'drag'} and target and not target.in_document:
        name = target.name.strip().casefold()
        identifier = re.sub(r'[^a-z]', '', target.automation_id.casefold())
        if target.role == 'ButtonControl' and (
                name in {'close', 'close window', 'close tab', 'minimize', 'minimise',
                         'maximize', 'maximise', 'restore down'}
                or identifier in {'close', 'closebutton', 'minimize', 'minimizebutton',
                                  'maximize', 'maximizebutton', 'restorebutton'}):
            return 'That target is a window or tab control. Choose an observed page control instead.'
    if action.action_type == 'key':
        keys = frozenset(part.strip() for part in action.text.casefold().split('+'))
        if keys in ({'alt', 'f4'}, {'ctrl', 'w'}, {'ctrl', 'shift', 'w'}, {'ctrl', 'f4'},
                    {'alt', 'tab'}, {'alt', 'shift', 'tab'}, {'win', 'd'}, {'win', 'm'}):
            return 'That shortcut can close or leave the chosen browser. Continue in the selected window.'
    return ''


def open_profile_window(profile, stopped, *, only_open=False, destination='about:blank'):
    """Ask Chrome itself to open the selected local profile in a new window."""
    if stopped():
        return HandoffResult(False, 'Stopped before opening Chrome.')
    if profile not in chrome_profiles():
        return HandoffResult(False, 'That Chrome profile is no longer available. Start a new request to choose again.')
    executable = chrome_executable()
    if executable is None:
        return HandoffResult(False, 'Google Chrome was not found.')
    backend = WindowsBackend()
    existing = {window.handle for window in backend.windows()}
    if destination != 'about:blank':
        parsed = urlsplit(destination)
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username
                or any(character.isspace() for character in destination)):
            return HandoffResult(False, 'The requested browser address is invalid.')
    arguments = [str(executable), '--profile-directory=' + profile.directory]
    if profile.root is not None:
        arguments.append('--user-data-dir=' + str(profile.root))
    subprocess.Popen([*arguments, '--new-window', destination], shell=False)
    deadline = time.monotonic() + 8
    while not stopped() and time.monotonic() < deadline:
        window = backend.foreground()
        if (window and window.handle not in existing and window.executable.casefold() == 'chrome.exe'
                and window.title and 'profile picker' not in window.title.casefold()):
            return HandoffResult(True, 'Opened a new Chrome window for the selected profile.',
                                 complete=only_open, target_app='chrome', target_verified=True,
                                 target_handle=window.handle, target_process_id=window.process_id)
        time.sleep(0.15)
    return HandoffResult(False, 'The new Chrome window could not be verified. Check Chrome for a profile or sign-in prompt.')

