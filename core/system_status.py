"""Read-only Windows battery, storage, memory, and uptime queries."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import shutil


class _PowerStatus(ctypes.Structure):
    _fields_ = [
        ('ac_line', wintypes.BYTE),
        ('battery_flags', wintypes.BYTE),
        ('battery_percent', wintypes.BYTE),
        ('battery_saver', wintypes.BYTE),
        ('seconds_remaining', wintypes.DWORD),
        ('seconds_at_full_charge', wintypes.DWORD),
    ]


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ('length', wintypes.DWORD),
        ('memory_load', wintypes.DWORD),
        ('total_physical', ctypes.c_uint64),
        ('available_physical', ctypes.c_uint64),
        ('total_page_file', ctypes.c_uint64),
        ('available_page_file', ctypes.c_uint64),
        ('total_virtual', ctypes.c_uint64),
        ('available_virtual', ctypes.c_uint64),
        ('available_extended_virtual', ctypes.c_uint64),
    ]


def _read_battery(kernel):
    status = _PowerStatus()
    read = kernel.GetSystemPowerStatus
    read.argtypes = [ctypes.POINTER(_PowerStatus)]
    read.restype = wintypes.BOOL
    if not read(ctypes.byref(status)):
        return False, 'Windows could not read battery or power status.'
    source = {0: 'Running without AC power', 1: 'Plugged in to AC power'}.get(status.ac_line)
    if status.battery_flags == 128:
        return True, 'Windows reports no system battery.' + (f' {source}.' if source else '')
    parts = []
    if status.battery_percent <= 100:
        parts.append(f'Battery charge is {status.battery_percent}%')
    if source:
        parts.append(source)
    if status.battery_flags != 255 and status.battery_flags & 8:
        parts.append('Charging')
    if status.ac_line == 0 and 0 < status.seconds_remaining < 0xFFFFFFFF:
        hours, minutes = divmod(status.seconds_remaining // 60, 60)
        remaining = f'{hours} h {minutes} min' if hours else f'{minutes} min' if minutes else 'under 1 min'
        parts.append(f'Estimated battery time remaining: {remaining}')
    if not parts:
        return False, 'Windows did not report usable battery or power details.'
    if status.battery_percent > 100:
        parts.insert(0, 'Battery percentage unavailable')
    return True, '. '.join(parts) + '.'


def _read_storage(kernel):
    directory = ctypes.create_unicode_buffer(32768)
    read = kernel.GetSystemWindowsDirectoryW
    read.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    read.restype = wintypes.UINT
    length = read(directory, len(directory))
    if not 0 < length < len(directory):
        return False, 'Windows did not identify its system drive.'
    root = Path(directory.value).anchor
    if not root:
        return False, 'Windows did not identify its system drive.'
    usage = shutil.disk_usage(root)
    if not 0 <= usage.free <= usage.total or not usage.total:
        return False, 'Windows returned an invalid storage reading.'
    return True, f'Windows drive {Path(root).drive} has {_gib(usage.free)} free of {_gib(usage.total)}.'


def _gib(byte_count):
    return f'{byte_count / (1024 ** 3):.1f} GiB'


def _read_memory(kernel):
    status = _MemoryStatus()
    status.length = ctypes.sizeof(status)
    read = kernel.GlobalMemoryStatusEx
    read.argtypes = [ctypes.POINTER(_MemoryStatus)]
    read.restype = wintypes.BOOL
    if not read(ctypes.byref(status)):
        return False, 'Windows could not read system memory.'
    if not 0 <= status.available_physical <= status.total_physical or not status.total_physical:
        return False, 'Windows returned an invalid memory reading.'
    return True, f'Windows has {_gib(status.available_physical)} RAM available out of {_gib(status.total_physical)} usable.'


def _read_uptime(kernel):
    read = kernel.GetTickCount64
    read.argtypes = []
    read.restype = ctypes.c_uint64
    minutes, seconds = divmod(read() // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    return True, f'Windows uptime is {days} d {hours} h {minutes} min {seconds} s.'


SYSTEM_READS = {
    'battery': ('Read battery and charging status from Windows.', _read_battery),
    'storage': ('Read free space on the Windows system drive.', _read_storage),
    'memory': ('Read available and total usable RAM.', _read_memory),
    'uptime': ('Read Windows uptime.', _read_uptime),
}


def read_system_status(target):
    _, reader = SYSTEM_READS[target]
    return reader(ctypes.WinDLL('kernel32.dll', winmode=0x00000800))
