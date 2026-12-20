"""Read-only device diagnosis and reviewed installation of one Windows Update driver."""
from dataclasses import dataclass
import re

_SEARCH = "IsInstalled=0 and IsHidden=0 and Type='Driver'"
_LABELS = {0: 'working', 10: 'cannot start', 22: 'disabled', 28: 'driver missing',
           31: 'Windows cannot load the required driver', 43: 'the device reported a problem'}
_SYNONYMS = {
    'wifi': r'\b(?:wi[\s-]?fi|wlan|wireless|802\.11)\b',
    'wi-fi': r'\b(?:wi[\s-]?fi|wlan|wireless|802\.11)\b',
    'graphics': r'\b(?:display|graphics|gpu)\b',
}


@dataclass(frozen=True)
class Device:
    name: str
    category: str
    identity: str
    problem: int
    hardware_ids: tuple[str, ...]


@dataclass(frozen=True)
class Driver:
    title: str
    provider: str
    date: str
    hardware_id: str
    identity: str
    revision: int


def scan_devices():
    """Read present devices from the Windows Plug and Play manager."""
    import ctypes as c
    from ctypes import wintypes as w

    cfg = c.WinDLL('cfgmgr32')
    unsigned_pointer = c.POINTER(w.ULONG)
    signatures = {
        'CM_Get_Device_ID_List_SizeW': (unsigned_pointer, w.LPCWSTR, w.ULONG),
        'CM_Get_Device_ID_ListW': (w.LPCWSTR, w.LPWSTR, w.ULONG, w.ULONG),
        'CM_Locate_DevNodeW': (unsigned_pointer, w.LPCWSTR, w.ULONG),
        'CM_Get_DevNode_Status': (unsigned_pointer, unsigned_pointer, w.ULONG, w.ULONG),
        'CM_Get_DevNode_Registry_PropertyW': (w.ULONG, w.ULONG, unsigned_pointer,
                                              c.c_void_p, unsigned_pointer, w.ULONG),
    }
    for name, signature in signatures.items():
        function = getattr(cfg, name)
        function.argtypes = signature
        function.restype = w.ULONG

    present = 0x100
    for _ in range(3):
        length = w.ULONG()
        if cfg.CM_Get_Device_ID_List_SizeW(c.byref(length), None, present):
            raise RuntimeError('Windows could not enumerate present devices.')
        buffer = c.create_unicode_buffer(length.value)
        code = cfg.CM_Get_Device_ID_ListW(None, buffer, length.value, present)
        if code == 0:
            break
        if code != 0x1A:  # CR_BUFFER_SMALL, a device may have appeared.
            raise RuntimeError(f'Windows device enumeration returned code {code}.')
    else:
        raise RuntimeError('The device inventory kept changing during diagnosis.')

    def properties(node, property_id):
        length = w.ULONG()
        if cfg.CM_Get_DevNode_Registry_PropertyW(node, property_id, None, None, c.byref(length), 0) != 0x1A:
            return ()
        data = c.create_string_buffer(length.value)
        if cfg.CM_Get_DevNode_Registry_PropertyW(node, property_id, None, data, c.byref(length), 0):
            return ()
        return tuple(value for value in data.raw.decode('utf-16-le', errors='replace').split('\x00') if value)

    devices = []
    for identity in filter(None, buffer[:].split('\x00')):
        node, status, problem = w.ULONG(), w.ULONG(), w.ULONG()
        if cfg.CM_Locate_DevNodeW(c.byref(node), identity, 0):
            continue
        if cfg.CM_Get_DevNode_Status(c.byref(status), c.byref(problem), node, 0):
            continue
        # cfgmgr32 CM_DRP_* properties: class, friendly name, description, hardware IDs.
        category = next(iter(properties(node, 8)), '')
        name = next(iter(properties(node, 13) or properties(node, 1)), 'Unknown device')
        hardware_ids = tuple(value.casefold() for value in properties(node, 2))
        devices.append(Device(name, category, identity, problem.value, hardware_ids))
    if not devices:
        raise RuntimeError('Windows did not expose any present devices.')
    return devices, _computer_model()


def _computer_model():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'SYSTEM\CurrentControlSet\Control\SystemInformation') as key:
            return ' '.join(str(winreg.QueryValueEx(key, field)[0]).strip()
                            for field in ('SystemManufacturer', 'SystemProductName'))
    except OSError:
        return ''


def _describe(device):
    detail = _LABELS.get(device.problem)
    return f'{device.name}: Windows device code {device.problem}' + (f' ({detail})' if detail else '')


def _device_candidates(devices, requested):
    if not requested:
        return [device for device in devices if device.problem]
    query = requested.casefold().strip()
    exact = [device for device in devices if query in (device.name.casefold(), device.identity.casefold())]
    if exact:
        return exact
    pattern = _SYNONYMS.get(query, r'(?<!\w)' + re.escape(query) + r'(?!\w)')
    return [device for device in devices if re.search(pattern, f'{device.name} {device.category}', re.I)]


def _driver(update):
    import pywintypes
    from win32com.client import CastTo

    try:
        hardware = update.DriverHardwareID
        details = update
    except (AttributeError, pywintypes.com_error):
        try:
            details = CastTo(update, 'IWindowsDriverUpdate')
            hardware = details.DriverHardwareID
        except (AttributeError, TypeError, ValueError, pywintypes.com_error):
            return None
    if (not isinstance(hardware, str) or not hardware
            or str(details.DriverClass).casefold() == 'firmware'
            or update.BundledUpdates.Count or update.InstallationBehavior.CanRequestUserInput):
        return None
    return Driver(str(update.Title), str(details.DriverProvider), str(details.DriverVerDate),
                  hardware.casefold(), str(update.Identity.UpdateID), int(update.Identity.RevisionNumber))


def _offered(searcher, criteria):
    result = searcher.Search(criteria)
    if result.ResultCode != 2:
        raise RuntimeError(f'Windows Update could not complete the driver search (code {result.ResultCode}).')
    return result.Updates


def _approved_device(devices, original, candidate):
    current = next((device for device in devices if device.identity == original.identity), None)
    matching = [device for device in devices if candidate.hardware_id in device.hardware_ids]
    return (current is not None and current.problem == 28 and current.hardware_ids == original.hardware_ids
            and matching == [current])


def run_driver_support(command, stopped, status, confirm):
    """Return a diagnosis or install exactly the approved update through WUA."""
    import pythoncom
    import pywintypes
    from win32com.client import Dispatch

    if stopped():
        return False, 'User stopped task'
    status('Checking Windows device status')
    devices, machine = scan_devices()
    if stopped():
        return False, 'User stopped task'
    matches = _device_candidates(devices, command.device)
    if not matches:
        if not command.device:
            return True, 'Windows reported no problem codes for present devices.'
        other = [_describe(device) for device in devices if device.problem][:6]
        detail = '\nOther device problems:\n' + '\n'.join(other) if other else ''
        return command.action == 'diagnose_drivers', f'Windows did not identify a present device matching “{command.device}”.{detail}'
    if command.action == 'diagnose_drivers':
        return True, '\n'.join(_describe(device) for device in matches[:12])
    if len(matches) != 1:
        return False, 'Name one device exactly as shown below.\n' + '\n'.join(_describe(device) for device in matches[:12])

    device = matches[0]
    diagnosis = _describe(device)
    if device.problem != 28:
        message = 'Windows has not identified a missing driver for this device.'
        return device.problem == 0, f'{diagnosis}. {message}'
    if not device.hardware_ids:
        return False, f'{diagnosis}. Windows did not expose a hardware ID for a compatible match.'
    if device.category.casefold() == 'firmware' or device.identity.casefold().startswith('uefi\\'):
        return False, f'{diagnosis}. Use the manufacturer’s firmware update procedure.'

    status('Looking for a matching Windows Update driver')
    pythoncom.CoInitialize()
    try:
        session = Dispatch('Microsoft.Update.Session')
        searcher = session.CreateUpdateSearcher()
        searcher.CanAutomaticallyUpgradeService = False
        offers = _offered(searcher, _SEARCH)
        if stopped():
            return False, 'User stopped task'
        candidates = []
        for index in range(offers.Count):
            item = offers.Item(index)
            candidate = _driver(item)
            if (candidate and candidate.hardware_id in device.hardware_ids
                    and _approved_device(devices, device, candidate)):
                candidates.append(candidate)
        if not candidates:
            machine_note = f' for {machine}' if machine else ''
            return False, (f'{diagnosis}. Windows Update offered no unique hardware-ID match. '
                           f'Check the manufacturer’s official support site{machine_note}.')
        best_rank = min(device.hardware_ids.index(item.hardware_id) for item in candidates)
        best = {item for item in candidates if device.hardware_ids.index(item.hardware_id) == best_rank}
        if len(best) != 1:
            return False, f'{diagnosis}. Windows Update offered multiple matching drivers. Review them in Optional updates.'
        candidate = next(iter(best))
        if stopped() or not confirm(device, candidate) or stopped():
            return False, 'User cancelled'
        return _install(session, searcher, device, candidate, stopped, status)
    except pywintypes.com_error as exc:
        return False, f'{diagnosis}. Windows Update could not complete or verify the request (HRESULT 0x{exc.hresult & 0xffffffff:08X}).'
    finally:
        pythoncom.CoUninitialize()


def _install(session, searcher, device, candidate, stopped, status):
    import ctypes
    from uuid import UUID
    from win32com.client import Dispatch

    if not ctypes.windll.shell32.IsUserAnAdmin():
        return False, 'Windows requires administrator approval to install this driver. Use Windows Update Optional updates, or run PunkOS as administrator and review it again.'
    identity = str(UUID(candidate.identity))
    if candidate.revision < 1:
        raise RuntimeError('Windows returned an invalid driver revision.')
    matches = _offered(searcher, f"{_SEARCH} and UpdateID='{identity}' and RevisionNumber={candidate.revision}")
    if matches.Count != 1 or _driver(matches.Item(0)) != candidate:
        return False, 'The approved update changed or is no longer offered.'
    item = matches.Item(0)
    if not item.EulaAccepted:
        return False, 'This driver needs a license review in Windows Update before installation.'
    if stopped() or not _approved_device(scan_devices()[0], device, candidate) or stopped():
        return False, 'The approved device changed or the task stopped before download.'
    collection = Dispatch('Microsoft.Update.UpdateColl')
    collection.Add(item)
    status('Downloading the approved driver')
    downloader = session.CreateUpdateDownloader()
    downloader.Updates = collection
    download = downloader.Download()
    if download.ResultCode != 2 or not item.IsDownloaded:
        return False, f'Windows did not complete the driver download (code {download.ResultCode}).'
    if stopped() or not _approved_device(scan_devices()[0], device, candidate) or stopped():
        return False, 'The driver was downloaded. Installation stopped because the device changed or the task stopped.'
    status('Installing the approved driver')
    installer = session.CreateUpdateInstaller()
    installer.Updates = collection
    installer.AllowSourcePrompts = False
    installer.ForceQuiet = True
    result = installer.Install()
    individual = result.GetUpdateResult(0)
    if result.ResultCode != 2 or individual.ResultCode != 2:
        return False, f'Windows could not verify installation of {candidate.title} (code {individual.ResultCode}).'
    if result.RebootRequired or individual.RebootRequired:
        return False, f'Windows installed {candidate.title} and requires a restart to finish verification.'
    current = next((item for item in scan_devices()[0] if item.identity == device.identity), None)
    if current is None or current.problem:
        return False, f'Windows installed {candidate.title}. The device has not recovered yet.'
    return True, f'Installed {candidate.title} through Windows Update. Verified that {current.name} reports device code 0.'

