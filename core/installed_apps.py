"""Read-only detection of Windows application installations."""
import os
from pathlib import Path
import re

_UNINSTALL = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall'
_APP_PATHS = r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths'
# These aliases disambiguate individual products from Office bundles and VLC add-ons.
_NAMES = {
    'microsoft excel': ('excel', 'ms excel', 'microsoft office excel', 'microsoft excel', 'Microsoft.Office.EXCEL.EXE'),
    'vlc media player': ('vlc', 'vlc player', 'vlc media player', 'VideoLAN.VLC'),
}
_EXECUTABLES = {'microsoft excel': 'excel.exe', 'vlc media player': 'vlc.exe'}
_LOCATIONS = {
    'microsoft excel': ('Microsoft Office/root/Office16/EXCEL.EXE', 'Microsoft Office/Office16/EXCEL.EXE'),
    'vlc media player': ('VideoLAN/VLC/vlc.exe',),
}
_STORE_SCRIPT = r"""
$packages = @(Get-AppxPackage -PackageTypeFilter Main)
$families = @{}
foreach ($package in $packages) { $families[$package.PackageFamilyName] = $true }
$names = @($packages | ForEach-Object Name)
# Only use Start display names tied to an installed package.
$names += @(Get-StartApps -ErrorAction SilentlyContinue | ForEach-Object {
    $family = ($_.AppID -split '!', 2)[0]
    if ($families.ContainsKey($family)) { $_.Name }
})
[pscustomobject]@{packages=$names} | ConvertTo-Json -Compress
"""


def _name(value):
    return ' '.join(re.findall(r'[\w+#]+', value.casefold().replace('®', '')))


def _product(query):
    normalized = _name(query)
    for product, aliases in _NAMES.items():
        if normalized in {_name(alias) for alias in aliases}:
            return product
    return normalized


def _matches(query, candidate):
    name = _name(candidate)
    aliases = tuple(_name(alias) for alias in _NAMES.get(query, (query,)))
    for alias in aliases:
        if name == alias:
            return True
        if name.startswith(alias + ' '):
            suffix = name[len(alias):].strip()
            if re.fullmatch(r'(?:\d+[a-z]?|x64|x86|32 bit|64 bit)(?: (?:\d+[a-z]?|x64|x86|32 bit|64 bit))*', suffix):
                return True
    return False


def _value(registry, key, name):
    try:
        value, kind = registry.QueryValueEx(key, name)
    except FileNotFoundError:
        return ''
    return value if isinstance(value, str) and kind in {registry.REG_SZ, registry.REG_EXPAND_SZ} else ''


def _registered_apps(registry, product, stopped):
    checked = True
    executable = _EXECUTABLES.get(product)
    scopes = [(hive, view) for hive in (registry.HKEY_CURRENT_USER, registry.HKEY_LOCAL_MACHINE)
              for view in (registry.KEY_WOW64_64KEY, registry.KEY_WOW64_32KEY)]
    known_path = ''
    for hive, view in scopes:
        if stopped():
            break
        access = registry.KEY_READ | view
        try:
            with registry.OpenKey(hive, _UNINSTALL, access=access) as root:
                for index in range(registry.QueryInfoKey(root)[0]):
                    if stopped():
                        break
                    try:
                        child = registry.EnumKey(root, index)
                        with registry.OpenKey(root, child, access=access) as key:
                            name = _value(registry, key, 'DisplayName')
                            if name and _matches(product, name):
                                return name, known_path, checked
                    except FileNotFoundError:
                        continue
                    except OSError:
                        checked = False
        except FileNotFoundError:
            pass
        except OSError:
            checked = False
        if executable and not known_path:
            try:
                with registry.OpenKey(hive, _APP_PATHS + '\\' + executable, access=access) as key:
                    path = os.path.expandvars(_value(registry, key, '')).strip().strip('"')
                    if _installed_file(path, executable):
                        known_path = path
            except FileNotFoundError:
                pass
            except OSError:
                checked = False
    return '', known_path, checked


def _installed_file(path, executable):
    return (bool(re.match(r'^[A-Za-z]:[\\/]', path))
            and Path(path).name.casefold() == executable and Path(path).is_file())


def check_installed(query, stopped, store_query):
    import winreg

    product = _product(query)
    name, executable_path, registry_checked = _registered_apps(winreg, product, stopped)
    if stopped():
        return False, 'Stopped while checking installed apps.'
    if name:
        return True, f'{name} is listed in Windows installed apps.'
    executable = _EXECUTABLES.get(product)
    if executable and not executable_path:
        roots = (os.environ.get(name) for name in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'))
        candidates = (str(Path(root) / prefix / location) for root in roots if root
                      for prefix in ('', 'Programs') for location in _LOCATIONS[product])
        executable_path = next((path for path in candidates if _installed_file(path, executable)), '')
    if executable_path:
        return True, f'{query} is installed. Found {executable_path}.'

    try:
        packages = store_query(_STORE_SCRIPT).get('packages')
    except (OSError, RuntimeError):
        packages = None
    if stopped():
        return False, 'Stopped while checking installed apps.'
    if isinstance(packages, list):
        for package in packages:
            if isinstance(package, str) and _matches(product, package):
                return True, f'{query} is registered for this Windows user ({package}).'
    if not registry_checked or not isinstance(packages, list):
        return False, f'Could not confirm whether {query} is installed. Some Windows installation records were unavailable.'
    return True, f'I found no installation record for {query} in Windows. Portable copies may be outside this inventory.'

