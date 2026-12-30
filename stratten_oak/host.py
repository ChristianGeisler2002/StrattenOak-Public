"""Read-only, non-sensitive Windows storage/health metadata for operator preflight.

This is a trusted operator utility, never a worker tool. It does not enumerate
files, change ACLs, start services, or establish an isolation boundary.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil


def inventory(volume: str = "D:\\") -> dict:
    result = {"logical_cpus": os.cpu_count(), "temperature_c": None,
              "temperature_protection_verified": False,
              "isolation_verified": False, "volume": volume}
    if os.name != "nt":
        return result | {"status": "UNSUPPORTED_HOST"}
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    result["drive_type"] = kernel.GetDriveTypeW(volume)
    label = ctypes.create_unicode_buffer(261)
    filesystem = ctypes.create_unicode_buffer(261)
    serial, maximum, flags = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
    ok = kernel.GetVolumeInformationW(volume, label, 261, ctypes.byref(serial),
        ctypes.byref(maximum), ctypes.byref(flags), filesystem, 261)
    if not ok:
        return result | {"status": "VOLUME_UNAVAILABLE", "error": ctypes.get_last_error()}
    guid = ctypes.create_unicode_buffer(261)
    if not kernel.GetVolumeNameForVolumeMountPointW(volume, guid, 261):
        return result | {"status": "STABLE_VOLUME_ID_UNAVAILABLE"}
    result.update(label=label.value, filesystem=filesystem.value,
                  volume_serial=f"{serial.value:08X}", volume_guid=guid.value,
                  persistent_acls=bool(flags.value & 8))
    try:
        usage = shutil.disk_usage(volume)
        result.update(volume_total_bytes=usage.total, volume_free_bytes=usage.free,
                      host_free_bytes=shutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\").free)
    except OSError:
        result["status"] = "SPACE_QUERY_FAILED"
    class Memory(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (name, ctypes.c_ulonglong) for name in ("total_physical", "available_physical",
            "total_page", "available_page", "total_virtual", "available_virtual", "extended")]
    memory = Memory()
    memory.length = ctypes.sizeof(memory)
    if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
        result.update(total_memory_bytes=memory.total_physical,
                      available_memory_bytes=memory.available_physical,
                      memory_load_percent=memory.load)
    class Power(ctypes.Structure):
        _fields_ = [("ac", ctypes.c_ubyte), ("flags", ctypes.c_ubyte),
                    ("percent", ctypes.c_ubyte), ("saver", ctypes.c_ubyte),
                    ("remaining", wintypes.DWORD), ("full", wintypes.DWORD)]
    power = Power()
    if kernel.GetSystemPowerStatus(ctypes.byref(power)):
        result.update(battery_percent=None if power.percent == 255 else power.percent,
                      battery_saver=bool(power.saver), ac_connected=power.ac == 1)
    # StorageDeviceProperty queries bus metadata only; no files or disk sectors read.
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW("\\\\.\\" + volume[:2], 0, 3, None, 3, 0, None)
    bus_type = None
    if handle != ctypes.c_void_p(-1).value:
        try:
            query = ctypes.create_string_buffer(12)
            output = ctypes.create_string_buffer(4096)
            returned = wintypes.DWORD()
            if kernel.DeviceIoControl(handle, 0x2D1400, query, len(query), output,
                                      len(output), ctypes.byref(returned), None) and returned.value >= 32:
                bus_type = int.from_bytes(output.raw[28:32], "little")
        finally:
            kernel.CloseHandle(handle)
    result.update(bus_type=bus_type, external_usb_verified=bus_type == 7)
    result.setdefault("status", "METADATA_ONLY")
    return result


def check_binding(binding: dict, observed: dict) -> list[str]:
    """Fail-closed preflight; metadata is necessary but never sufficient for launch."""
    reasons = []
    if type(binding) is not dict or type(observed) is not dict:
        return ["VOLUME_METADATA_INVALID"]
    for field in ("volume_guid", "volume_serial", "filesystem"):
        if (type(binding.get(field)) is not str or not binding[field]
                or type(observed.get(field)) is not str or not observed[field]
                or binding[field].casefold() != observed[field].casefold()):
            reasons.append("VOLUME_" + field.upper() + "_MISMATCH")
    if observed.get("external_usb_verified") is not True:
        reasons.append("EXTERNAL_VOLUME_UNVERIFIED")
    if observed.get("persistent_acls") is not True:
        reasons.append("FILESYSTEM_ACLS_UNAVAILABLE")
    sizes_valid = all(type(observed.get(key)) is int and 0 <= observed[key] <= (1 << 63)-1
                      for key in ("volume_free_bytes", "volume_total_bytes", "host_free_bytes"))
    if sizes_valid and (observed["volume_total_bytes"] == 0 or observed["volume_free_bytes"] > observed["volume_total_bytes"]):
        sizes_valid = False
    if not sizes_valid:
        reasons.append("SPACE_METADATA_INVALID")
    if not sizes_valid or observed["volume_free_bytes"] < max(20 * 1024**3, observed["volume_total_bytes"] // 10):
        reasons.append("EXTERNAL_SPACE_LOW")
    if not sizes_valid or observed["host_free_bytes"] < 15 * 1024**3:
        reasons.append("HOST_SPACE_LOW")
    if binding.get("owner_acl_verified") is not True:
        reasons.append("OWNER_ACL_UNVERIFIED")
    if binding.get("isolation_verified") is not True:
        reasons.append("ISOLATION_UNVERIFIED")
    return reasons
