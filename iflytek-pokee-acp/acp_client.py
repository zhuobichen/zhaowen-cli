#!/usr/bin/env python3
"""Read-only probe for the iFlytek Pokee USB HID interface (MVsilicon ACP).

Device seen on this machine:
    VID 0x1237, PID 0x17B8, serial 20190808
    MI_04: HID vendor, usage page 0xFF00 / usage 0x55AA, 257-byte input/output
    Feature report: 9 bytes, read as 00 00 01 00 03 04 00 08 00

Protocol is MVsilicon ACP (same family as FIFINE SC3 / AM8):
    report: [report_id=0x00][A5 5A CTRL LEN body... 0x16] padded to 257 bytes
    read:   LEN=0
    reply:  report[1..] starts with A5 5A CTRL LEN ...
    GET_INPUT_REPORT can return the previous cached reply: the CTRL byte and
    frame must match the request or the reply is ignored.

This tool only sends reads of known system blocks. It never sends ACP writes,
never reads/writes effect nodes (0x80..0xFF), and never touches the Feature
report (the AM8-family bootloader is armed by a Feature SET_REPORT; this tool
does not send SET_REPORT at all).

Usage:
    python acp_client.py --list
    python acp_client.py --dump
    python acp_client.py --read 0x00
"""

from __future__ import annotations

import argparse
import ctypes
import sys
import time
import winreg
from ctypes import wintypes

VID = 0x1237
PID = 0x17B8
GUID_HID = "{4d1e55b2-f16f-11cf-88cb-001111000030}"
REPORT_LEN = 257

FRAME_START = 0xA5
FRAME_START2 = 0x5A
FRAME_END = 0x16

# Confirmed on this Pokee: 0x00..0x04 and 0x06..0x09 answered; 0x05 / 0x0A..0x0D
# did not. Only these safe read controls are accepted.
READ_CONTROLS = {
    0x00: "firmware version",
    0x01: "system control",
    0x02: "RAM/MIPS stats",
    0x03: "PGA0",
    0x04: "ADC0",
    0x06: "PGA1",
    0x07: "ADC1",
    0x08: "AGC1",
    0x09: "DAC0",
}

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
hid = ctypes.WinDLL("hid.dll", use_last_error=True)


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wintypes.ULONG),
        ("VendorID", wintypes.USHORT),
        ("ProductID", wintypes.USHORT),
        ("VersionNumber", wintypes.USHORT),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wintypes.USHORT),
        ("UsagePage", wintypes.USHORT),
        ("InputReportByteLength", wintypes.USHORT),
        ("OutputReportByteLength", wintypes.USHORT),
        ("FeatureReportByteLength", wintypes.USHORT),
        ("Reserved", wintypes.USHORT * 17),
        ("NumberLinkCollectionNodes", wintypes.USHORT),
        ("NumberInputButtonCaps", wintypes.USHORT),
        ("NumberInputValueCaps", wintypes.USHORT),
        ("NumberInputDataIndices", wintypes.USHORT),
        ("NumberOutputButtonCaps", wintypes.USHORT),
        ("NumberOutputValueCaps", wintypes.USHORT),
        ("NumberOutputDataIndices", wintypes.USHORT),
        ("NumberFeatureButtonCaps", wintypes.USHORT),
        ("NumberFeatureValueCaps", wintypes.USHORT),
        ("NumberFeatureDataIndices", wintypes.USHORT),
    ]


k32.CreateFileW.restype = ctypes.c_void_p
k32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
]
k32.CloseHandle.argtypes = [ctypes.c_void_p]
hid.HidD_GetAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDD_ATTRIBUTES)]
hid.HidD_GetAttributes.restype = wintypes.BOOL
hid.HidD_GetPreparsedData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
hid.HidD_GetPreparsedData.restype = wintypes.BOOL
hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
hid.HidD_FreePreparsedData.restype = wintypes.BOOL
hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
hid.HidP_GetCaps.restype = wintypes.LONG
hid.HidD_SetOutputReport.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
hid.HidD_SetOutputReport.restype = wintypes.BOOL
hid.HidD_GetInputReport.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
hid.HidD_GetInputReport.restype = wintypes.BOOL


def discover_paths() -> list[str]:
    """Find HID device-interface paths from the Windows device-class registry."""
    out: list[str] = []
    base = rf"SYSTEM\CurrentControlSet\Control\DeviceClasses\{GUID_HID}"
    try:
        class_key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except OSError:
        return out
    with class_key:
        i = 0
        while True:
            try:
                name = winreg.EnumKey(class_key, i)
            except OSError:
                break
            i += 1
            low = name.lower()
            if "vid_1237&pid_17b8" not in low or "mi_04" not in low:
                continue
            if name.startswith("##?#"):
                out.append("\\\\?\\" + name[4:])
            elif name.startswith("\\\\"):
                out.append(name)
    return out


def open_device(path: str):
    h = k32.CreateFileW(
        path,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if h in (None, 0) or h == INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), "CreateFileW failed for " + path)

    attr = HIDD_ATTRIBUTES()
    attr.Size = ctypes.sizeof(HIDD_ATTRIBUTES)
    if not hid.HidD_GetAttributes(h, ctypes.byref(attr)):
        ctypes.windll.kernel32.CloseHandle(h)
        raise OSError(ctypes.get_last_error(), "HidD_GetAttributes failed")
    if attr.VendorID != VID or attr.ProductID != PID:
        ctypes.windll.kernel32.CloseHandle(h)
        raise RuntimeError(
            f"unexpected device VID/PID {attr.VendorID:04x}:{attr.ProductID:04x}"
        )

    pp = ctypes.c_void_p()
    if not hid.HidD_GetPreparsedData(h, ctypes.byref(pp)):
        ctypes.windll.kernel32.CloseHandle(h)
        raise OSError(ctypes.get_last_error(), "HidD_GetPreparsedData failed")
    caps = HIDP_CAPS()
    hid.HidP_GetCaps(pp, ctypes.byref(caps))
    hid.HidD_FreePreparsedData(pp)
    if caps.UsagePage != 0xFF00 or caps.Usage != 0x55AA:
        ctypes.windll.kernel32.CloseHandle(h)
        raise RuntimeError(
            f"unexpected HID usage {caps.UsagePage:04x}:{caps.Usage:04x}"
        )
    if caps.InputReportByteLength != REPORT_LEN or caps.OutputReportByteLength != REPORT_LEN:
        ctypes.windll.kernel32.CloseHandle(h)
        raise RuntimeError(
            f"unexpected report lengths in={caps.InputReportByteLength} out={caps.OutputReportByteLength}"
        )
    return h


def read_control(h, ctrl: int, delay: float = 0.010, retries: int = 4):
    if ctrl not in READ_CONTROLS:
        raise ValueError(
            f"control 0x{ctrl:02x} is not in the read-only allowlist {sorted(READ_CONTROLS)}"
        )

    tx = bytearray(REPORT_LEN)
    tx[1] = FRAME_START
    tx[2] = FRAME_START2
    tx[3] = ctrl
    tx[4] = 0  # LEN=0: read
    tx[5] = FRAME_END
    txbuf = (ctypes.c_ubyte * REPORT_LEN).from_buffer_copy(bytes(tx))

    for _ in range(retries + 1):
        if not hid.HidD_SetOutputReport(h, ctypes.cast(txbuf, ctypes.c_void_p), REPORT_LEN):
            raise OSError(ctypes.get_last_error(), "HidD_SetOutputReport failed")
        time.sleep(delay)
        rx = ctypes.create_string_buffer(REPORT_LEN)
        if not hid.HidD_GetInputReport(h, ctypes.cast(rx, ctypes.c_void_p), REPORT_LEN):
            continue
        raw = rx.raw
        ln = raw[4]
        if (
            raw[1] == FRAME_START
            and raw[2] == FRAME_START2
            and raw[3] == ctrl
            and ln <= 250
            and 5 + ln < REPORT_LEN
            and raw[5 + ln] == FRAME_END
        ):
            return raw[5 : 5 + ln], raw[: 5 + ln + 1]
    return None, None


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass

    ap = argparse.ArgumentParser(description="Read-only iFlytek Pokee ACP HID probe")
    ap.add_argument("--list", action="store_true", help="list matching HID paths")
    ap.add_argument("--read", metavar="CTRL", help="read one control, e.g. 0x00")
    ap.add_argument("--dump", action="store_true", help="read all confirmed system blocks")
    args = ap.parse_args()

    paths = discover_paths()
    if args.list or not paths:
        print("candidate MI_04 HID paths:")
        for p in paths:
            print("  " + p)
        if not paths:
            print("No VID_1237/PID_17B8 MI_04 device found.")
            return 1
        if args.list and not args.read and not args.dump:
            return 0

    h = None
    try:
        h = open_device(paths[0])
    except Exception as exc:
        print(f"open failed: {exc}")
        return 1
    try:
        controls = []
        if args.dump:
            controls = sorted(READ_CONTROLS)
        elif args.read:
            try:
                c = int(args.read, 0)
            except ValueError:
                print("invalid control value:", args.read)
                return 1
            controls = [c]
        else:
            print("nothing to do; use --list, --read CTRL or --dump")
            return 0

        for ctrl in controls:
            try:
                body, frame = read_control(h, ctrl)
            except ValueError as exc:
                print("REFUSED:", exc)
                return 2
            name = READ_CONTROLS.get(ctrl, "unknown")
            if body is None:
                print(f"0x{ctrl:02x} {name}: NO REPLY (stale or unimplemented)")
            else:
                print(f"0x{ctrl:02x} {name}: len={len(body)} body={body.hex(' ')}")
                print(f"  frame={frame.hex(' ')}")
    finally:
        if h is not None:
            k32.CloseHandle(h)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
