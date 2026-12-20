"""Read the current Wi-Fi association from Windows Native Wi-Fi."""
import ctypes as C
from ctypes import wintypes


_CONNECTED = 1
_CURRENT_CONNECTION = 7  # wlan_intf_opcode_current_connection
_SYSTEM32_ONLY = 0x00000800


class _Guid(C.Structure):
    _fields_ = [('data1', wintypes.DWORD), ('data2', wintypes.WORD),
                ('data3', wintypes.WORD), ('data4', C.c_ubyte * 8)]


class _Interface(C.Structure):
    _fields_ = [('guid', _Guid), ('description', wintypes.WCHAR * 256), ('state', wintypes.DWORD)]


class _InterfaceList(C.Structure):
    _fields_ = [('count', wintypes.DWORD), ('index', wintypes.DWORD), ('entries', _Interface * 1)]


class _ConnectionPrefix(C.Structure):
    # WLAN_CONNECTION_ATTRIBUTES through the first field of its association attributes.
    _fields_ = [('state', wintypes.DWORD), ('mode', wintypes.DWORD),
                ('profile_name', wintypes.WCHAR * 256), ('ssid_length', wintypes.ULONG),
                ('ssid', C.c_ubyte * 32)]


def _load_api():
    api = C.WinDLL('wlanapi.dll', winmode=_SYSTEM32_ONLY)
    handle = wintypes.HANDLE
    dword = wintypes.DWORD
    pointer = C.c_void_p
    for name, result, args in (
        ('WlanOpenHandle', dword, (dword, pointer, C.POINTER(dword), C.POINTER(handle))),
        ('WlanCloseHandle', dword, (handle, pointer)),
        ('WlanEnumInterfaces', dword, (handle, pointer, C.POINTER(pointer))),
        ('WlanQueryInterface', dword, (handle, C.POINTER(_Guid), dword, pointer,
                                      C.POINTER(dword), C.POINTER(pointer), pointer)),
        ('WlanFreeMemory', None, (pointer,)),
    ):
        function = getattr(api, name)
        function.restype = result
        function.argtypes = args
    return api


def _check(status):
    if status == 5:
        raise RuntimeError('Windows denied access to Wi-Fi connection details. '
                           'Check Location permissions under Windows Settings > Privacy & security.')
    if status == 1062:
        raise RuntimeError('The Windows WLAN AutoConfig service is stopped.')
    if status:
        raise RuntimeError(f'Windows could not read the Wi-Fi connection (error {status}).')


def _read_ssid(api, handle, guid):
    size = wintypes.DWORD()
    connection = C.c_void_p()
    _check(api.WlanQueryInterface(handle, C.byref(guid), _CURRENT_CONNECTION, None,
                                  C.byref(size), C.byref(connection), None))
    try:
        if not connection or size.value < C.sizeof(_ConnectionPrefix):
            raise RuntimeError('Windows returned incomplete Wi-Fi connection details.')
        details = _ConnectionPrefix.from_address(connection.value)
        if details.state != _CONNECTED:
            raise RuntimeError('The Wi-Fi connection changed while it was being checked. Try again.')
        if not 0 < details.ssid_length <= len(details.ssid):
            raise RuntimeError('Windows did not report a usable Wi-Fi network name.')
        return bytes(details.ssid[:details.ssid_length])
    finally:
        if connection:
            api.WlanFreeMemory(connection)


def read_wifi_status():
    api = _load_api()
    version = wintypes.DWORD()
    handle = wintypes.HANDLE()
    _check(api.WlanOpenHandle(2, None, C.byref(version), C.byref(handle)))
    try:
        interfaces = C.c_void_p()
        _check(api.WlanEnumInterfaces(handle, None, C.byref(interfaces)))
        try:
            if not interfaces:
                raise RuntimeError('Windows returned no Wi-Fi interface inventory.')
            count = _InterfaceList.from_address(interfaces.value).count
            entries = (_Interface * count).from_address(interfaces.value + _InterfaceList.entries.offset)
            networks = dict.fromkeys(_read_ssid(api, handle, entry.guid)
                                     for entry in entries if entry.state == _CONNECTED)
        finally:
            if interfaces:
                api.WlanFreeMemory(interfaces)
    finally:
        api.WlanCloseHandle(handle, None)

    if not networks:
        return True, 'This device is currently disconnected from Wi-Fi.' if count else 'Windows found no Wi-Fi adapter.'
    names = ', '.join(repr(ssid.decode('utf-8', errors='backslashreplace')) for ssid in networks)
    return True, f'Connected to Wi-Fi (SSID) {names}.'
