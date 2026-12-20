"""Allowlisted Windows Settings navigation and device controls."""
from dataclasses import dataclass
from itertools import islice
import json
import os
from pathlib import Path
import subprocess
import time

from .system_status import SYSTEM_READS, read_system_status
from .window_handoff import WindowsBackend


@dataclass(frozen=True)
class SettingsPage:
    uri: str
    name: str
    anchors: tuple[str, ...] = ()
    required_label: str = ''


# The model picks a page key. Protocol URIs are application constants.
PAGES = {
    'home': SettingsPage('', 'Windows Settings'),
    'bluetooth': SettingsPage('bluetooth', 'Bluetooth & devices',
                              ('Add device', 'Add Bluetooth or other device'), 'Bluetooth'),
    'display': SettingsPage('display', 'Display', ('Scale & layout', 'Display resolution')),
    'sound': SettingsPage('sound', 'Sound', ('Choose where to play sound', 'Choose your output device')),
    'wifi': SettingsPage('network-wifi', 'Wi-Fi', ('Show available networks', 'Manage known networks')),
    'network': SettingsPage('network-status', 'Network & internet', ('Advanced network settings',)),
    'airplane_mode': SettingsPage('network-airplanemode', 'Airplane mode', ('Wireless devices',)),
    'night_light': SettingsPage('nightlight', 'Night light', ('Schedule night light',)),
    'power': SettingsPage('powersleep', 'Power & battery', ('Power & sleep', 'Screen and sleep', 'Power mode')),
    'notifications': SettingsPage('notifications', 'Notifications', ('Notifications & actions',)),
    'windows_update': SettingsPage('windowsupdate', 'Windows Update', ('Check for updates',)),
    'about': SettingsPage('about', 'About', ('Device specifications', 'Windows specifications')),
}

ACTIONS = {
    'open': frozenset(PAGES),
    'read': frozenset({'brightness', 'bluetooth', 'wifi', *SYSTEM_READS}),
    'check_installed': frozenset({'installed_apps'}),
    'diagnose_drivers': frozenset({'drivers'}),
    'repair_driver': frozenset({'drivers'}),
    'raise': frozenset({'brightness'}),
    'lower': frozenset({'brightness'}),
    'set': frozenset({'brightness'}),
    'enable': frozenset({'bluetooth'}),
    'disable': frozenset({'bluetooth'}),
}
SETTINGS_PROPERTIES = {
    'action': {'type': 'string', 'enum': ['', *ACTIONS]},
    'target': {'type': 'string', 'enum': ['', *PAGES, 'brightness', 'installed_apps', 'drivers', *SYSTEM_READS]},
    'amount': {'type': 'string'},
    'application': {'type': 'string'},
    'device': {'type': 'string'},
}


@dataclass(frozen=True)
class SettingsCommand:
    action: str
    target: str
    amount: int | None = None
    application: str = ''
    device: str = ''


def parse_settings(spec):
    if (not isinstance(spec, dict) or spec.keys() != SETTINGS_PROPERTIES.keys()
            or any(type(value) is not str for value in spec.values())):
        raise ValueError('The model returned invalid Windows Settings arguments.')
    action, target, raw, application, device = (spec[key] for key in SETTINGS_PROPERTIES)
    if target not in ACTIONS.get(action, ()):
        raise ValueError('That Windows Settings action is unavailable.')
    if action in {'diagnose_drivers', 'repair_driver'}:
        device = device.strip()
        if raw or application or len(device) > 160 or (device and not device.isprintable()):
            raise ValueError('Specify the device name, or leave it empty to inspect Windows device problems.')
        return SettingsCommand(action, target, device=device)
    if device:
        raise ValueError('Only driver workflows take a hardware device name.')
    if action == 'check_installed':
        application = application.strip()
        if raw or not 1 <= len(application) <= 120 or not application.isprintable() or not any(
                character.isalnum() for character in application):
            raise ValueError('Specify one application name for the installation check.')
        return SettingsCommand(action, target, application=application)
    if application:
        raise ValueError('Only installation checks take an application name.')
    if action in {'raise', 'lower', 'set'}:
        if not raw and action != 'set':
            return SettingsCommand(action, target, 10)
        minimum = 0 if action == 'set' else 1
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 3 or not minimum <= int(raw) <= 100:
            raise ValueError('Use a whole brightness percentage from 0 to 100, or a change of 1 to 100 points.')
        return SettingsCommand(action, target, int(raw))
    if raw:
        raise ValueError('This Windows Settings action does not take a numeric value.')
    return SettingsCommand(action, target)


_BRIGHTNESS = r'''
function Read-Display {
    @(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness |
      Where-Object Active)
}
try {
    $displays = @(Read-Display)
} catch {
    [pscustomobject]@{unavailable=$_.Exception.Message} | ConvertTo-Json -Compress
    return
}
if ($displays.Count -eq 0) {
    [pscustomobject]@{unavailable='Windows did not expose a brightness-controlled display.'} | ConvertTo-Json -Compress
    return
}
if ($displays.Count -ne 1) { throw 'Windows exposed multiple brightness-controlled displays. No change was attempted.' }
$display = $displays[0]
$before = [int]$display.CurrentBrightness
$requested = $before
switch ($operation) {
    'set' { $requested = $amount }
    'raise' { $requested = [Math]::Min(100, $before + $amount) }
    'lower' { $requested = [Math]::Max(0, $before - $amount) }
}
$after = $before
$driverRejected = $false
if ($requested -ne $before) {
    $methods = @(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods |
        Where-Object { $_.Active -and $_.InstanceName -eq $display.InstanceName })
    if ($methods.Count -ne 1) { throw 'Windows did not expose a brightness control for the active display.' }
    $arguments = @{Timeout = [uint32]0; Brightness = [byte]$requested}
    $reply = Invoke-CimMethod -InputObject $methods[0] -MethodName WmiSetBrightness -Arguments $arguments
    $driverRejected = $reply.ReturnValue -ne 0
    for ($i = 0; $i -lt 8; $i++) {
        $current = @(Read-Display)
        if ($current.Count -ne 1 -or $current[0].InstanceName -ne $display.InstanceName) {
            throw 'The active display changed before brightness could be verified.'
        }
        $after = [int]$current[0].CurrentBrightness
        if ($after -eq $requested) { break }
        Start-Sleep -Milliseconds 200
    }
}
[pscustomobject]@{before=$before; after=$after; requested=$requested; driver_rejected=$driverRejected} | ConvertTo-Json -Compress
'''

_BLUETOOTH = r'''
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$radioType = [Windows.Devices.Radios.Radio, Windows.System.Devices, ContentType=WindowsRuntime]
$stateType = [Windows.Devices.Radios.RadioState, Windows.System.Devices, ContentType=WindowsRuntime]
$accessType = [Windows.Devices.Radios.RadioAccessStatus, Windows.System.Devices, ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and $_.GetParameters().Count -eq 1 -and
    $_.GetGenericArguments().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name.StartsWith('IAsyncOperation')
} | Select-Object -First 1
function Await-RadioOperation($result, [Type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($result))
    if (-not $task.Wait(3500)) { throw 'Windows did not respond to the Bluetooth request in time.' }
    $task.Result
}
$listType = [System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]]
$radios = @(Await-RadioOperation ($radioType::GetRadiosAsync()) $listType | Where-Object { $_.Kind -eq 'Bluetooth' })
if ($radios.Count -ne 1) { throw 'Windows did not expose exactly one controllable Bluetooth radio.' }
$radio = $radios[0]
$before = [string]$radio.State
if ($operation -ne 'read' -and $before -ne $operation) {
    $access = Await-RadioOperation ($radioType::RequestAccessAsync()) $accessType
    if ($access -ne 'Allowed') { throw "Windows denied Bluetooth control ($access)." }
    $target = [Enum]::Parse($stateType, $operation)
    $access = Await-RadioOperation ($radio.SetStateAsync($target)) $accessType
    if ($access -ne 'Allowed') { throw "Windows rejected the Bluetooth change ($access)." }
    for ($i = 0; $i -lt 8 -and [string]$radio.State -ne $operation; $i++) {
        Start-Sleep -Milliseconds 200
    }
}
[pscustomobject]@{before=$before; after=[string]$radio.State} | ConvertTo-Json -Compress
'''


def _powershell(script):
    """Run a fixed implementation script without a shell or model-supplied code."""
    import ctypes

    directory = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
    if not 0 < length < len(directory):
        raise OSError('Windows PowerShell could not be located.')
    executable = Path(directory.value) / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
    try:
        result = subprocess.run(
            [str(executable), '-NoProfile', '-NonInteractive', '-Command',
             "$ErrorActionPreference = 'Stop'\n[Console]::OutputEncoding = [Text.Encoding]::UTF8\ntry {\n"
             + script + "\n} catch { [pscustomobject]@{error=$_.Exception.Message} | ConvertTo-Json -Compress }"],
            capture_output=True, text=True, encoding='utf-8-sig', errors='replace',
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=15,
        )
        data = json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('Windows did not reply in time. The setting could not be verified.') from exc
    except ValueError as exc:
        raise RuntimeError('The Windows device service did not return a usable result.') from exc
    if result.returncode or not isinstance(data, dict):
        raise RuntimeError('The Windows device service did not return a usable result.')
    if data.get('error'):
        raise RuntimeError(str(data['error']).strip()[:240])
    return data


def _brightness_target(command, before):
    if command.action == 'read':
        return before
    if command.action == 'set':
        return command.amount
    delta = command.amount if command.action == 'raise' else -command.amount
    return max(0, min(100, before + delta))


class WindowsSettings:
    def brightness(self, command, stopped=lambda: False):
        if command.action not in {'read', 'raise', 'lower', 'set'}:
            raise ValueError('Invalid brightness action.')
        amount = command.amount if command.amount is not None else 0
        if type(amount) is not int or not 0 <= amount <= 100:
            raise ValueError('Invalid brightness value.')
        result = _powershell(f"$operation = '{command.action}'\n$amount = {amount}\n" + _BRIGHTNESS)
        if result.get('unavailable'):
            try:
                return self._display_brightness(command, stopped)
            except RuntimeError as exc:
                raise RuntimeError(f'{result["unavailable"]} Display Settings fallback: {exc}') from exc
        if result.get('driver_rejected') is True:
            before, after, target = (result.get(key) for key in ('before', 'after', 'requested'))
            if (type(before) is int and 0 <= before <= 100 and type(after) is int
                    and type(target) is int and target == _brightness_target(command, before)
                    and before == after and before != target):
                # Reuse the original absolute target. A late driver update
                # must never cause a relative adjustment to run twice.
                fallback = SettingsCommand('set', 'brightness', target)
                try:
                    result = self._display_brightness(fallback, stopped, expected_before=before)
                except RuntimeError as exc:
                    raise RuntimeError(f'The display driver rejected the request. Display Settings fallback: {exc}') from exc
                return {**result, 'before': before}
        return result

    def _display_brightness(self, command, stopped, *, expected_before=None):
        import uiautomation as auto

        opened, message = self.open_page(PAGES['display'], stopped)
        if not opened:
            raise RuntimeError(message)
        backend = WindowsBackend()
        window = backend.foreground()
        if not window or window.executable.casefold() != 'systemsettings.exe':
            raise RuntimeError('The Display Settings window lost focus.')
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(window.handle)
            sliders = [] if root is None else [
                control for control, _ in islice(auto.WalkControl(root, maxDepth=16), 500)
                if control.ControlTypeName == 'SliderControl' and control.IsEnabled and not control.IsOffscreen
                and control.Name.strip().casefold() in {'brightness', 'change brightness', 'display brightness'}
            ]
            if len(sliders) != 1:
                raise RuntimeError('Could not identify a unique brightness slider.')
            pattern = sliders[0].GetRangeValuePattern()
            if pattern is None or pattern.Minimum != 0 or pattern.Maximum != 100:
                raise RuntimeError('The brightness slider does not expose a readable percentage.')
            before = round(pattern.Value)
            requested = _brightness_target(command, before)
            if requested == before:
                return {'before': before, 'requested': requested, 'after': before}
            if expected_before is not None and before != expected_before:
                raise RuntimeError('The brightness changed while switching controls. Start a new request to adjust the current level.')
            if stopped() or pattern.IsReadOnly or backend.foreground() != window or round(pattern.Value) != before:
                raise RuntimeError('Brightness control became unavailable before the change.')
            if not pattern.SetValue(requested, waitTime=0):
                raise RuntimeError('Windows did not accept the brightness slider change.')
            after = before
            for _ in range(8):
                if stopped() or backend.foreground() != window:
                    raise RuntimeError('The brightness slider change could not be verified.')
                after = round(pattern.Value)
                if after == requested:
                    break
                time.sleep(0.2)
            return {'before': before, 'requested': requested, 'after': after}

    def system_status(self, target):
        return read_system_status(target)

    def wifi_status(self):
        from .wifi_status import read_wifi_status

        return read_wifi_status()

    def installed_app(self, name, stopped):
        from .installed_apps import check_installed

        return check_installed(name, stopped, _powershell)

    def bluetooth(self, state='read'):
        if state not in {'read', 'On', 'Off'}:
            raise ValueError('Invalid Bluetooth state.')
        return _powershell(f"$operation = '{state}'\n" + _BLUETOOTH)

    def open_page(self, page, stopped):
        import uiautomation as auto

        backend = WindowsBackend()
        if stopped():
            return False, 'Stopped before opening Windows Settings.'
        os.startfile('ms-settings:' + page.uri)
        requested_at = time.monotonic()
        deadline = requested_at + 6
        attempted_focus = False
        saw_settings = False
        saw_foreground = False
        with auto.UIAutomationInitializerInThread():
            while not stopped() and time.monotonic() < deadline:
                window = backend.foreground()
                if window and window.executable.casefold() == 'systemsettings.exe':
                    saw_foreground = True
                    if not page.uri or self._page_visible(auto, window.handle, page):
                        current = backend.foreground()
                        if not stopped() and current and current.handle == window.handle and (
                                current.executable.casefold() == 'systemsettings.exe'):
                            name = f'{page.name} settings' if page.uri else page.name
                            return True, f'Opened and verified {name}.'
                elif not attempted_focus and time.monotonic() >= requested_at + 0.4:
                    candidates = [candidate for candidate in backend.windows()
                                  if candidate.executable.casefold() == 'systemsettings.exe']
                    saw_settings |= bool(candidates)
                    if len(candidates) == 1 and not stopped():
                        target = candidates[0]
                        attempted_focus = True
                        backend.activate(target.handle)
                        current = backend.foreground()
                        if not stopped() and (not current or current.handle != target.handle):
                            backend.focus_accessibility(target)
                time.sleep(0.2)
        if stopped():
            return False, 'Stopped while verifying Windows Settings.'
        if saw_foreground:
            return False, f'Windows Settings opened, but the {page.name} page could not be verified.'
        if saw_settings:
            return False, 'Windows Settings opened in the background. Switch to Settings to view the window.'
        return False, 'Windows Settings did not expose a window that PunkOS could verify.'

    @staticmethod
    def _page_visible(auto, handle, page):
        expected = page.name.casefold()
        anchors = {label.casefold() for label in page.anchors}
        required_label = page.required_label.casefold()
        saw_anchor = False
        saw_label = not required_label
        root = auto.ControlFromHandle(handle)
        if root is None:
            return False
        for control, _ in islice(auto.WalkControl(root, maxDepth=16), 500):
            try:
                if control.IsOffscreen or control.ControlTypeName not in {
                        'TextControl', 'ButtonControl', 'CheckBoxControl', 'ComboBoxControl'}:
                    continue
                name = control.Name.strip().casefold()
                saw_anchor |= name in anchors
                saw_label |= name == required_label
                if saw_anchor and saw_label:
                    return True
                if name == expected and control.ControlTypeName == 'TextControl':
                    # UIA HeadingLevel property, or an explicitly identified page title.
                    if control.AutomationId.casefold() in {'pageheader', 'pagetitle', 'pagetitletextblock'}:
                        return True
                    if control.GetPropertyValue(30173) in range(80051, 80060):
                        return True
            except (OSError, AttributeError, ValueError):
                continue
        return False


def execute_settings(command, stopped, confirm_bluetooth_off, backend):
    if stopped():
        return False, 'Stopped before working with Windows Settings.'
    if command.action == 'open':
        return backend.open_page(PAGES[command.target], stopped)
    if command.action == 'check_installed':
        return backend.installed_app(command.application, stopped)
    if command.target == 'wifi':
        return backend.wifi_status()
    if command.action == 'read' and command.target in SYSTEM_READS:
        return backend.system_status(command.target)
    if command.target == 'brightness':
        result = backend.brightness(command, stopped)
        before, after, requested = (result.get(key) for key in ('before', 'after', 'requested'))
        if any(type(value) is not int or not 0 <= value <= 100 for value in (before, after, requested)):
            return False, 'Windows did not report a valid brightness reading.'
        if command.action == 'read':
            return True, f'Display brightness is {after}%.'
        expected = _brightness_target(command, before)
        if after != expected or requested != expected:
            return False, f'Windows reports {after}% brightness. The requested {expected}% could not be verified.'
        if after == before:
            return True, f'Brightness is already {after}%.'
        return True, f'Brightness changed from {before}% to {after}% and was verified.'

    current = backend.bluetooth().get('after')
    if command.action == 'read':
        if current not in {'On', 'Off', 'Disabled'}:
            return False, 'Windows did not report a usable Bluetooth state.'
        return True, f'Bluetooth is {current.lower()}.'
    desired = 'On' if command.action == 'enable' else 'Off'
    if current == desired:
        return True, f'Bluetooth is already {desired.lower()}.'
    if current not in {'On', 'Off'}:
        return False, 'Windows has not exposed an enabled, controllable Bluetooth radio.'
    if desired == 'Off' and not stopped() and not confirm_bluetooth_off():
        return False, 'Bluetooth was left on. The change was cancelled.'
    if stopped():
        return False, 'Stopped before changing Bluetooth.'
    after = backend.bluetooth(desired).get('after')
    if after != desired:
        return False, f'Windows did not verify Bluetooth switching {desired.lower()}.'
    return True, f'Bluetooth turned {desired.lower()} and was verified.'

