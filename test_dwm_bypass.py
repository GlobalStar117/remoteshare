"""
test_dwm_bypass.py - Test DwmGetDxSharedSurface WDA bypass

Tests whether the undocumented DwmGetDxSharedSurface API can capture
windows protected by WDA_EXCLUDEFROMCAPTURE.

Usage: python test_dwm_bypass.py
"""
import ctypes
from ctypes import wintypes
import sys
import os

# ==================== Constants ====================
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7
D3D_DRIVER_TYPE_UNKNOWN = 0
D3D_DRIVER_TYPE_HARDWARE = 1
D3D_FEATURE_LEVEL_11_0 = 0xB000
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000
DXGI_FORMAT_B8G8R8A8_UNORM = 87
D3D11_MAP_READ = 1

WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# ==================== Structures ====================
class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]

class LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_ulong), ("HighPart", ctypes.c_long)]

class DXGI_SAMPLE_DESC(ctypes.Structure):
    _fields_ = [("Count", ctypes.c_uint), ("Quality", ctypes.c_uint)]

class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", ctypes.c_uint), ("Height", ctypes.c_uint),
        ("MipLevels", ctypes.c_uint), ("ArraySize", ctypes.c_uint),
        ("Format", ctypes.c_uint), ("SampleDesc", DXGI_SAMPLE_DESC),
        ("Usage", ctypes.c_uint), ("BindFlags", ctypes.c_uint),
        ("CPUAccessFlags", ctypes.c_uint), ("MiscFlags", ctypes.c_uint),
    ]

class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", ctypes.c_uint),
        ("DepthPitch", ctypes.c_uint),
    ]

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]

class RGBQUAD(ctypes.Structure):
    _fields_ = [("rgbBlue", ctypes.c_ubyte), ("rgbGreen", ctypes.c_ubyte),
                ("rgbRed", ctypes.c_ubyte), ("rgbReserved", ctypes.c_ubyte)]

class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", RGBQUAD * 1)]

# ==================== GUIDs ====================
IID_IDXGIFactory = GUID(0x7B7166EC, 0x21C7, 0x44AE,
                        (ctypes.c_ubyte * 8)(0xB2, 0x1A, 0xC9, 0xAE, 0x32, 0x1A, 0xE3, 0x69))
IID_IDXGIFactory1 = GUID(0x770AAE78, 0xF26F, 0x4DBA,
                         (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xAA, 0x39))
IID_ID3D11Texture2D = GUID(0x6F15AAF2, 0xD208, 0x4E89,
                           (ctypes.c_ubyte * 8)(0x9A, 0xB4, 0x48, 0x95, 0x35, 0xD3, 0x4F, 0x9C))

# ==================== DLL Functions ====================
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
d3d11_dll = ctypes.windll.d3d11
dxgi_dll = ctypes.windll.dxgi

_DwmGetDxSharedSurface = user32.DwmGetDxSharedSurface
_DwmGetDxSharedSurface.restype = wintypes.BOOL
_DwmGetDxSharedSurface.argtypes = [
    wintypes.HWND,
    ctypes.POINTER(wintypes.HANDLE),
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
]

_GetWindowDisplayAffinity = user32.GetWindowDisplayAffinity
_GetWindowDisplayAffinity.restype = wintypes.BOOL
_GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]

try:
    _CreateDXGIFactory1 = dxgi_dll.CreateDXGIFactory1
    _CreateDXGIFactory1.restype = ctypes.c_long
    _CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
except (AttributeError, OSError):
    _CreateDXGIFactory1 = None

_CreateDXGIFactory = dxgi_dll.CreateDXGIFactory
_CreateDXGIFactory.restype = ctypes.c_long
_CreateDXGIFactory.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]

_D3D11CreateDevice = d3d11_dll.D3D11CreateDevice
_D3D11CreateDevice.restype = ctypes.c_long
_D3D11CreateDevice.argtypes = [
    ctypes.c_void_p, ctypes.c_uint, wintypes.HMODULE, ctypes.c_uint,
    ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
    ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]

_GetWindowTextW = user32.GetWindowTextW
_GetWindowTextLengthW = user32.GetWindowTextLengthW
_GetClassNameW = user32.GetClassNameW
_IsWindowVisible = user32.IsWindowVisible
_GetWindowRect = user32.GetWindowRect
_GetWindowThreadProcessId = user32.GetWindowThreadProcessId
_IsIconic = user32.IsIconic
_EnumWindows = user32.EnumWindows
_OpenProcess = kernel32.OpenProcess
_CloseHandle = kernel32.CloseHandle
_QueryFullProcessImageNameW = kernel32.QueryFullProcessImageNameW

# ==================== COM Helpers ====================
def _as_int(ptr):
    if ptr is None:
        return 0
    if hasattr(ptr, "value"):
        return ptr.value if ptr.value is not None else 0
    return int(ptr)

def com_release(ptr):
    p = _as_int(ptr)
    if not p:
        return 0
    try:
        vtable_ptr = ctypes.cast(p, ctypes.POINTER(ctypes.c_void_p))[0]
        func_ptr = ctypes.cast(vtable_ptr, ctypes.POINTER(ctypes.c_void_p))[2]
        proto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
        return proto(func_ptr)(p)
    except Exception:
        return 0

def com_call(ptr, index, restype, argtypes, *args):
    p = _as_int(ptr)
    if not p:
        raise ValueError("NULL COM pointer")
    vtable_ptr = ctypes.cast(p, ctypes.POINTER(ctypes.c_void_p))[0]
    func_ptr = ctypes.cast(vtable_ptr, ctypes.POINTER(ctypes.c_void_p))[index]
    if restype is None:
        proto = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, *argtypes)
    else:
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(func_ptr)(p, *args)

# ==================== D3D11 Device ====================
def create_device():
    factory = ctypes.c_void_p()
    hr = -1
    if _CreateDXGIFactory1 is not None:
        hr = _CreateDXGIFactory1(ctypes.byref(IID_IDXGIFactory1), ctypes.byref(factory))
    if hr != 0 or not factory.value:
        factory = ctypes.c_void_p()
        hr = _CreateDXGIFactory(ctypes.byref(IID_IDXGIFactory), ctypes.byref(factory))
        enum_idx = 7
    else:
        enum_idx = 12
    if hr != 0 or not factory.value:
        raise RuntimeError(f"CreateDXGIFactory failed: 0x{hr & 0xFFFFFFFF:08X}")
    try:
        adapter = ctypes.c_void_p()
        hr = com_call(factory, enum_idx, ctypes.c_long,
                      [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                      0, ctypes.byref(adapter))
        if hr != 0 or not adapter.value:
            raise RuntimeError(f"EnumAdapters failed: 0x{hr & 0xFFFFFFFF:08X}")
        try:
            device = ctypes.c_void_p()
            context = ctypes.c_void_p()
            feature_levels = (ctypes.c_uint * 1)(D3D_FEATURE_LEVEL_11_0)
            hr = _D3D11CreateDevice(
                adapter, D3D_DRIVER_TYPE_UNKNOWN, None,
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                feature_levels, 1, D3D11_SDK_VERSION,
                ctypes.byref(device), None, ctypes.byref(context))
            if hr != 0 or not device.value:
                hr = _D3D11CreateDevice(
                    None, D3D_DRIVER_TYPE_HARDWARE, None,
                    D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                    feature_levels, 1, D3D11_SDK_VERSION,
                    ctypes.byref(device), None, ctypes.byref(context))
                if hr != 0 or not device.value:
                    raise RuntimeError(f"D3D11CreateDevice failed: 0x{hr & 0xFFFFFFFF:08X}")
            return device.value, context.value
        finally:
            com_release(adapter)
    finally:
        com_release(factory)

# ==================== DWM Capture ====================
def dwm_capture(hwnd, device_ptr, context_ptr):
    shared_texture = 0
    staging_texture = 0
    try:
        phSurface = wintypes.HANDLE()
        ok = _DwmGetDxSharedSurface(hwnd, ctypes.byref(phSurface), None, None, None, None)
        if not ok or not phSurface.value:
            err = ctypes.get_last_error() or kernel32.GetLastError()
            return None, f"DwmGetDxSharedSurface failed (ok={ok}, handle={phSurface.value}, err={err})"
        shared_handle = phSurface.value

        shared_texture = ctypes.c_void_p()
        hr = com_call(device_ptr, 28, ctypes.c_long,
                      [wintypes.HANDLE, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                      shared_handle, ctypes.byref(IID_ID3D11Texture2D), ctypes.byref(shared_texture))
        if hr != 0 or not shared_texture.value:
            return None, f"OpenSharedResource failed: 0x{hr & 0xFFFFFFFF:08X}"
        shared_ptr = shared_texture.value

        desc = D3D11_TEXTURE2D_DESC()
        com_call(shared_ptr, 10, None,
                 [ctypes.POINTER(D3D11_TEXTURE2D_DESC)], ctypes.byref(desc))
        width, height = desc.Width, desc.Height
        if width == 0 or height == 0:
            return None, f"Surface size is 0x0"

        staging_desc = D3D11_TEXTURE2D_DESC()
        staging_desc.Width = width
        staging_desc.Height = height
        staging_desc.MipLevels = 1
        staging_desc.ArraySize = 1
        staging_desc.Format = desc.Format if desc.Format else DXGI_FORMAT_B8G8R8A8_UNORM
        staging_desc.SampleDesc = DXGI_SAMPLE_DESC(1, 0)
        staging_desc.Usage = D3D11_USAGE_STAGING
        staging_desc.BindFlags = 0
        staging_desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        staging_desc.MiscFlags = 0

        staging_texture = ctypes.c_void_p()
        hr = com_call(device_ptr, 5, ctypes.c_long,
                      [ctypes.POINTER(D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                      ctypes.byref(staging_desc), None, ctypes.byref(staging_texture))
        if hr != 0 or not staging_texture.value:
            return None, f"CreateTexture2D(staging) failed: 0x{hr & 0xFFFFFFFF:08X}"
        staging_ptr = staging_texture.value

        com_call(context_ptr, 47, None,
                 [ctypes.c_void_p, ctypes.c_void_p], staging_ptr, shared_ptr)

        mapped = D3D11_MAPPED_SUBRESOURCE()
        hr = com_call(context_ptr, 14, ctypes.c_long,
                      [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                       ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE)],
                      staging_ptr, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped))
        if hr != 0:
            return None, f"Map failed: 0x{hr & 0xFFFFFFFF:08X}"

        try:
            row_pitch = mapped.RowPitch
            data = ctypes.string_at(mapped.pData, row_pitch * height)

            total_pixels = width * height
            non_black = 0
            non_white = 0
            unique_colors = set()
            samples = []
            for y in range(height):
                row_start = y * row_pitch
                for x in range(width):
                    offset = row_start + x * 4
                    b, g, r, a = data[offset], data[offset+1], data[offset+2], data[offset+3]
                    if b > 0 or g > 0 or r > 0:
                        non_black += 1
                    if b < 255 or g < 255 or r < 255:
                        non_white += 1
                    if len(unique_colors) < 100:
                        unique_colors.add((r, g, b, a))
                    if len(samples) < 10 and (y % (height // 10 + 1) == 0) and x == width // 2:
                        samples.append((x, y, r, g, b, a))

            pct_black = (non_black / total_pixels * 100) if total_pixels > 0 else 0
            pct_white = (non_white / total_pixels * 100) if total_pixels > 0 else 0
            info = {
                "width": width,
                "height": height,
                "format": desc.Format,
                "non_black_pct": round(pct_black, 1),
                "non_white_pct": round(pct_white, 1),
                "total_pixels": total_pixels,
                "non_black_pixels": non_black,
                "non_white_pixels": non_white,
                "unique_colors": len(unique_colors),
                "samples": samples,
            }
            return info, None
        finally:
            com_call(context_ptr, 15, None,
                     [ctypes.c_void_p, ctypes.c_uint], staging_ptr, 0)
    finally:
        if staging_texture:
            com_release(staging_texture)
        if shared_texture:
            com_release(shared_texture)

# ==================== Save capture to PNG ====================
def dwm_capture_save(hwnd, device_ptr, context_ptr, path):
    shared_texture = 0
    staging_texture = 0
    try:
        phSurface = wintypes.HANDLE()
        ok = _DwmGetDxSharedSurface(hwnd, ctypes.byref(phSurface), None, None, None, None)
        if not ok or not phSurface.value:
            return False, "DwmGetDxSharedSurface failed"
        shared_handle = phSurface.value

        shared_texture = ctypes.c_void_p()
        hr = com_call(device_ptr, 28, ctypes.c_long,
                      [wintypes.HANDLE, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                      shared_handle, ctypes.byref(IID_ID3D11Texture2D), ctypes.byref(shared_texture))
        if hr != 0 or not shared_texture.value:
            return False, f"OpenSharedResource failed: 0x{hr & 0xFFFFFFFF:08X}"
        shared_ptr = shared_texture.value

        desc = D3D11_TEXTURE2D_DESC()
        com_call(shared_ptr, 10, None,
                 [ctypes.POINTER(D3D11_TEXTURE2D_DESC)], ctypes.byref(desc))
        width, height = desc.Width, desc.Height
        if width == 0 or height == 0:
            return False, "Surface size is 0x0"

        staging_desc = D3D11_TEXTURE2D_DESC()
        staging_desc.Width = width
        staging_desc.Height = height
        staging_desc.MipLevels = 1
        staging_desc.ArraySize = 1
        staging_desc.Format = desc.Format if desc.Format else DXGI_FORMAT_B8G8R8A8_UNORM
        staging_desc.SampleDesc = DXGI_SAMPLE_DESC(1, 0)
        staging_desc.Usage = D3D11_USAGE_STAGING
        staging_desc.BindFlags = 0
        staging_desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        staging_desc.MiscFlags = 0

        staging_texture = ctypes.c_void_p()
        hr = com_call(device_ptr, 5, ctypes.c_long,
                      [ctypes.POINTER(D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                      ctypes.byref(staging_desc), None, ctypes.byref(staging_texture))
        if hr != 0 or not staging_texture.value:
            return False, f"CreateTexture2D(staging) failed: 0x{hr & 0xFFFFFFFF:08X}"
        staging_ptr = staging_texture.value

        com_call(context_ptr, 47, None,
                 [ctypes.c_void_p, ctypes.c_void_p], staging_ptr, shared_ptr)

        mapped = D3D11_MAPPED_SUBRESOURCE()
        hr = com_call(context_ptr, 14, ctypes.c_long,
                      [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                       ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE)],
                      staging_ptr, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped))
        if hr != 0:
            return False, f"Map failed: 0x{hr & 0xFFFFFFFF:08X}"

        try:
            from PIL import Image
            row_pitch = mapped.RowPitch
            data = ctypes.string_at(mapped.pData, row_pitch * height)
            image = Image.frombuffer("RGBA", (width, height), data,
                                     "raw", "BGRA", row_pitch, 1)
            image = image.copy()
            image.save(path)
            return True, f"Saved {width}x{height} to {path}"
        finally:
            com_call(context_ptr, 15, None,
                     [ctypes.c_void_p, ctypes.c_uint], staging_ptr, 0)
    finally:
        if staging_texture:
            com_release(staging_texture)
        if shared_texture:
            com_release(shared_texture)

# ==================== PrintWindow Capture ====================
def printwindow_capture(hwnd, flags=0x02):
    try:
        rect = wintypes.RECT()
        if flags == 0x01:
            user32.GetClientRect(hwnd, ctypes.byref(rect))
        else:
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            rect.right -= rect.left
            rect.bottom -= rect.top
            rect.left = 0
            rect.top = 0
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w <= 0 or h <= 0:
            return None, f"Window size invalid: {w}x{h}"

        hwnd_dc = user32.GetWindowDC(hwnd)
        if not hwnd_dc:
            hwnd_dc = user32.GetDC(hwnd)
        if not hwnd_dc:
            return None, "GetDC failed"
        try:
            from ctypes import windll
            mem_dc = windll.gdi32.CreateCompatibleDC(hwnd_dc)
            bitmap = windll.gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
            old = windll.gdi32.SelectObject(mem_dc, bitmap)

            result = user32.PrintWindow(hwnd, mem_dc, flags)

            bmi = BITMAPINFO()
            ctypes.memset(ctypes.byref(bmi), 0, ctypes.sizeof(BITMAPINFO))
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0

            buf = ctypes.create_string_buffer(w * h * 4)
            windll.gdi32.GetDIBits(mem_dc, bitmap, 0, h, buf, ctypes.byref(bmi), 0)

            data = buf.raw
            total = w * h
            non_black = 0
            non_white = 0
            unique = set()
            samples = []
            for y in range(h):
                for x in range(w):
                    off = (y * w + x) * 4
                    b, g, r, a = data[off], data[off+1], data[off+2], data[off+3]
                    if b > 0 or g > 0 or r > 0:
                        non_black += 1
                    if b < 255 or g < 255 or r < 255:
                        non_white += 1
                    if len(unique) < 200:
                        unique.add((r, g, b))
                    if len(samples) < 5 and y % (h // 5 + 1) == 0 and x == w // 2:
                        samples.append((x, y, r, g, b, a))

            windll.gdi32.SelectObject(mem_dc, old)
            windll.gdi32.DeleteObject(bitmap)
            windll.gdi32.DeleteDC(mem_dc)

            return {
                "width": w, "height": h,
                "non_black_pct": round(non_black / total * 100, 1) if total else 0,
                "non_white_pct": round(non_white / total * 100, 1) if total else 0,
                "unique_colors": len(unique),
                "printwindow_ok": bool(result),
                "samples": samples,
            }, None
        finally:
            user32.ReleaseDC(hwnd, hwnd_dc)
    except Exception as e:
        return None, str(e)


def printwindow_save(hwnd, flags, path):
    try:
        rect = wintypes.RECT()
        if flags == 0x01:
            user32.GetClientRect(hwnd, ctypes.byref(rect))
        else:
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            rect.right -= rect.left
            rect.bottom -= rect.top
            rect.left = 0
            rect.top = 0
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w <= 0 or h <= 0:
            return False, "bad size"

        hwnd_dc = user32.GetWindowDC(hwnd)
        if not hwnd_dc:
            hwnd_dc = user32.GetDC(hwnd)
        try:
            from ctypes import windll
            mem_dc = windll.gdi32.CreateCompatibleDC(hwnd_dc)
            bitmap = windll.gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
            old = windll.gdi32.SelectObject(mem_dc, bitmap)
            user32.PrintWindow(hwnd, mem_dc, flags)

            bmi = BITMAPINFO()
            ctypes.memset(ctypes.byref(bmi), 0, ctypes.sizeof(BITMAPINFO))
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32

            buf = ctypes.create_string_buffer(w * h * 4)
            windll.gdi32.GetDIBits(mem_dc, bitmap, 0, h, buf, ctypes.byref(bmi), 0)

            from PIL import Image
            img = Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1)
            img.save(path)

            windll.gdi32.SelectObject(mem_dc, old)
            windll.gdi32.DeleteObject(bitmap)
            windll.gdi32.DeleteDC(mem_dc)
            return True, path
        finally:
            user32.ReleaseDC(hwnd, hwnd_dc)
    except Exception as e:
        return False, str(e)


# ==================== Child Window Enumeration ====================
def enum_child_windows(parent_hwnd):
    children = []
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, lparam):
        length = _GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            _GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        class_buf = ctypes.create_unicode_buffer(256)
        _GetClassNameW(hwnd, class_buf, 256)
        pid = wintypes.DWORD(0)
        _GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wintypes.RECT()
        _GetWindowRect(hwnd, ctypes.byref(rect))
        affinity = get_affinity(hwnd)
        ex_style = user32.GetWindowLongW(hwnd, -20)
        children.append({
            "hwnd": hwnd,
            "title": title,
            "class_name": class_buf.value,
            "pid": pid.value,
            "affinity": affinity,
            "visible": bool(_IsWindowVisible(hwnd)),
            "rect": (rect.left, rect.top, rect.right, rect.bottom),
            "size": (rect.right - rect.left, rect.bottom - rect.top),
            "ex_style": ex_style,
            "noredirbitmap": bool(ex_style & 0x00200000),
        })
        return True
    user32.EnumChildWindows(parent_hwnd, _cb, 0)
    return children


# ==================== Window Enumeration ====================
def get_process_name(pid):
    hProcess = _OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hProcess:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if _QueryFullProcessImageNameW(hProcess, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1]
        return ""
    finally:
        _CloseHandle(hProcess)

def get_affinity(hwnd):
    affinity = wintypes.DWORD(0)
    if _GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity)):
        return affinity.value
    return 0

def enum_all_windows():
    results = []
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, lparam):
        length = _GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            _GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        class_buf = ctypes.create_unicode_buffer(256)
        _GetClassNameW(hwnd, class_buf, 256)
        pid = wintypes.DWORD(0)
        _GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wintypes.RECT()
        _GetWindowRect(hwnd, ctypes.byref(rect))
        affinity = get_affinity(hwnd)
        ex_style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
        results.append({
            "hwnd": hwnd,
            "title": title,
            "class_name": class_buf.value,
            "process_name": get_process_name(pid.value),
            "pid": pid.value,
            "affinity": affinity,
            "protected": affinity != WDA_NONE,
            "visible": bool(_IsWindowVisible(hwnd)),
            "minimized": bool(_IsIconic(hwnd)),
            "rect": (rect.left, rect.top, rect.right, rect.bottom),
            "size": (rect.right - rect.left, rect.bottom - rect.top),
            "ex_style": ex_style,
            "noredirbitmap": bool(ex_style & 0x00200000),
        })
        return True
    _EnumWindows(_cb, 0)
    return results

# ==================== Main ====================
def main():
    print("=" * 70)
    print("DwmGetDxSharedSurface WDA Bypass Test")
    print("=" * 70)

    # Step 1: Check if DwmGetDxSharedSurface exists
    print("\n[1] Checking DwmGetDxSharedSurface availability...")
    try:
        addr = ctypes.windll.user32.DwmGetDxSharedSurface
        print(f"    OK - Function found in user32.dll")
    except AttributeError:
        print("    FAIL - DwmGetDxSharedSurface not found in user32.dll")
        sys.exit(1)

    # Step 2: Create D3D11 device
    print("\n[2] Creating D3D11 device...")
    try:
        device_ptr, context_ptr = create_device()
        print(f"    OK - Device: 0x{device_ptr:016X}, Context: 0x{context_ptr:016X}")
    except Exception as e:
        print(f"    FAIL - {e}")
        sys.exit(1)

    try:
        # Step 3: Enumerate windows
        print("\n[3] Scanning for protected windows...")
        windows = enum_all_windows()
        protected = [w for w in windows if w["protected"]]
        noredir = [w for w in windows if w["noredirbitmap"] and not w["protected"]]

        if protected:
            print(f"\n    Found {len(protected)} WDA-protected window(s):")
            for w in protected:
                print(f"      hwnd=0x{w['hwnd']:08X}  pid={w['pid']:<8}  "
                      f"WDA=0x{w['affinity']:02X}  {w['size'][0]}x{w['size'][1]}  "
                      f"vis={'Y' if w['visible'] else 'N'}  "
                      f"{w['process_name']}  |  {w['title'][:50]}")
        else:
            print("    No WDA-protected windows found.")
            print("    (Run Parakeet AI or similar to test)")

        if noredir:
            print(f"\n    Found {len(noredir)} NOREDIRECTIONBITMAP window(s):")
            for w in noredir[:5]:
                print(f"      hwnd=0x{w['hwnd']:08X}  pid={w['pid']:<8}  "
                      f"{w['size'][0]}x{w['size'][1]}  "
                      f"vis={'Y' if w['visible'] else 'N'}  "
                      f"{w['process_name']}  |  {w['title'][:50]}")

        # Step 4: Test DwmGetDxSharedSurface on protected windows
        if protected:
            print("\n[4] Testing DwmGetDxSharedSurface capture...")
            save_dir = os.path.dirname(os.path.abspath(__file__))
            for w in protected:
                hwnd = w["hwnd"]
                print(f"\n    --- hwnd=0x{hwnd:08X} ({w['process_name']}) ---")

                if w["minimized"]:
                    print("    SKIP - Window is minimized")
                    continue

                info, err = dwm_capture(hwnd, device_ptr, context_ptr)
                if err:
                    print(f"    FAIL - {err}")
                else:
                    print(f"    Surface: {info['width']}x{info['height']}  format={info['format']}")
                    print(f"    Non-black pixels: {info['non_black_pixels']}/{info['total_pixels']} ({info['non_black_pct']}%)")
                    print(f"    Non-white pixels: {info['non_white_pixels']}/{info['total_pixels']} ({info['non_white_pct']}%)")
                    print(f"    Unique colors: {info['unique_colors']}")
                    print(f"    Pixel samples (x, y, R, G, B, A):")
                    for s in info['samples']:
                        print(f"      ({s[0]:4d}, {s[1]:4d}) -> R={s[2]:3d} G={s[3]:3d} B={s[4]:3d} A={s[5]:3d}")
                    if info['unique_colors'] > 10 and info['non_white_pct'] > 1 and info['non_black_pct'] > 1:
                        print("    >>> CAPTURE SUCCESSFUL - Got actual content! <<<")
                    elif info['non_black_pct'] > 99 and info['non_white_pct'] < 1:
                        print("    >>> ALL WHITE - Surface exists but no real content <<<")
                    elif info['non_black_pct'] < 1:
                        print("    >>> ALL BLACK - No content captured <<<")
                    else:
                        print(f"    >>> PARTIAL - {info['unique_colors']} unique colors <<<")

                    # Save to PNG
                    png_path = os.path.join(save_dir, f"dwm_capture_0x{hwnd:08X}.png")
                    ok, msg = dwm_capture_save(hwnd, device_ptr, context_ptr, png_path)
                    if ok:
                        print(f"    Saved: {msg}")
                    else:
                        print(f"    Save failed: {msg}")

        # Step 5: Test PrintWindow on protected windows
        if protected:
            print("\n[5] Testing PrintWindow on protected windows...")
            for w in protected:
                hwnd = w["hwnd"]
                print(f"\n    --- hwnd=0x{hwnd:08X} ({w['process_name']}) ---")
                if w["minimized"]:
                    print("    SKIP - minimized")
                    continue
                for flag_name, flag_val in [("PW_RENDERFULLCONTENT", 0x02), ("PW_CLIENTONLY", 0x01), ("PW_DEFAULT", 0x00)]:
                    img, err = printwindow_capture(hwnd, flag_val)
                    if err:
                        print(f"    {flag_name}: FAIL - {err}")
                    else:
                        print(f"    {flag_name}: {img['width']}x{img['height']}  "
                              f"non-black={img['non_black_pct']}%  non-white={img['non_white_pct']}%  "
                              f"unique={img['unique_colors']}")
                        if img['unique_colors'] > 10:
                            save_dir = os.path.dirname(os.path.abspath(__file__))
                            png_path = os.path.join(save_dir, f"pw_{flag_name}_0x{hwnd:08X}.png")
                            ok, msg = printwindow_save(hwnd, flag_val, png_path)
                            if ok:
                                print(f"      Saved: {png_path}")

        # Step 6: Enumerate child windows of protected windows
        if protected:
            print("\n[6] Enumerating child windows of protected windows...")
            for w in protected:
                hwnd = w["hwnd"]
                print(f"\n    --- Parent hwnd=0x{hwnd:08X} ({w['process_name']}) ---")
                children = enum_child_windows(hwnd)
                if not children:
                    print("    No child windows found")
                else:
                    print(f"    Found {len(children)} child window(s):")
                    for c in children:
                        wda_str = f"WDA=0x{c['affinity']:02X}" if c['affinity'] else "WDA=0"
                        flags = []
                        if c['noredirbitmap']:
                            flags.append("NOREDIR")
                        if c['visible']:
                            flags.append("VIS")
                        print(f"      hwnd=0x{c['hwnd']:08X}  {c['size'][0]}x{c['size'][1]}  "
                              f"{wda_str}  {','.join(flags) or '-'}  "
                              f"cls={c['class_name'][:30]}  |  {c['title'][:30]}")
                        # Try PrintWindow on children (WDA=0 means no protection)
                        if c['size'][0] > 50 and c['size'][1] > 50 and not c['affinity']:
                            for fn, fv in [("PW_FULL", 0x02), ("PW_CLIENT", 0x01)]:
                                img, err = printwindow_capture(c['hwnd'], fv)
                                if err:
                                    print(f"        {fn}: FAIL - {err}")
                                else:
                                    print(f"        {fn}: {img['width']}x{img['height']}  "
                                          f"non-black={img['non_black_pct']}%  non-white={img['non_white_pct']}%  "
                                          f"unique={img['unique_colors']}")
                                    if img['unique_colors'] > 10:
                                        save_dir = os.path.dirname(os.path.abspath(__file__))
                                        cls = c['class_name'].replace(' ', '_')[:20]
                                        png_path = os.path.join(save_dir, f"pw_{fn}_{cls}_0x{c['hwnd']:08X}.png")
                                        ok, msg = printwindow_save(c['hwnd'], fv, png_path)
                                        if ok:
                                            print(f"        >>> SAVED: {png_path}")

                        # Try DWM capture on interesting children
                        if c['size'][0] > 50 and c['size'][1] > 50:
                            info, err = dwm_capture(c['hwnd'], device_ptr, context_ptr)
                            if err:
                                print(f"        DWM: FAIL - {err}")
                            else:
                                print(f"        DWM: {info['width']}x{info['height']}  "
                                      f"non-black={info['non_black_pct']}%  non-white={info['non_white_pct']}%  "
                                      f"unique={info['unique_colors']}")
                                if info['unique_colors'] > 5:
                                    save_dir = os.path.dirname(os.path.abspath(__file__))
                                    cls = c['class_name'].replace(' ', '_')[:20]
                                    png_path = os.path.join(save_dir, f"child_{cls}_0x{c['hwnd']:08X}.png")
                                    ok, msg = dwm_capture_save(c['hwnd'], device_ptr, context_ptr, png_path)
                                    if ok:
                                        print(f"        >>> SAVED: {png_path}")

        # Step 7: Test on a normal visible window to verify the API works at all
        print("\n[7] Testing DWM capture on a normal (unprotected) window for comparison...")
        normal = [w for w in windows if not w["protected"] and not w["noredirbitmap"]
                  and w["visible"] and w["size"][0] > 100 and w["size"][1] > 100
                  and not w["minimized"]]
        if normal:
            w = normal[0]
            hwnd = w["hwnd"]
            print(f"    Testing: hwnd=0x{hwnd:08X} ({w['process_name']}) {w['title'][:40]}")
            info, err = dwm_capture(hwnd, device_ptr, context_ptr)
            if err:
                print(f"    FAIL - {err}")
            else:
                print(f"    Surface: {info['width']}x{info['height']}  "
                      f"Non-black: {info['non_black_pct']}%  Non-white: {info['non_white_pct']}%  "
                      f"Unique: {info['unique_colors']}")

    finally:
        com_release(context_ptr)
        com_release(device_ptr)

    print("\n" + "=" * 70)
    print("Test complete.")
    print("=" * 70)

if __name__ == "__main__":
    main()
