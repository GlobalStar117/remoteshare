"""Test Windows.Graphics.Capture API on protected windows.
This API captures at the DWM composition level and can see DirectComposition
content that PrintWindow/BitBlt/DXGI Desktop Duplication cannot."""
import ctypes
from ctypes import wintypes
import struct, time, sys, os, asyncio

u32 = ctypes.WinDLL("user32", use_last_error=True)
u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumWindows.restype = wintypes.BOOL
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowTextW.restype = ctypes.c_int
u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetClassNameW.restype = ctypes.c_int
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetWindowRect.restype = wintypes.BOOL
u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetWindowLongW.restype = ctypes.c_long
u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowThreadProcessId.restype = wintypes.DWORD
u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
u32.IsWindowVisible.argtypes = [wintypes.HWND]
u32.IsWindowVisible.restype = wintypes.BOOL

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x80000
WS_EX_TRANSPARENT = 0x20
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOREDIRECTIONBITMAP = 0x200000

def save_bmp(path, w, h, data):
    """Save BGRA pixel data as BMP."""
    row = w * 4
    pad = (4 - row % 4) % 4
    stride = row + pad
    img_size = stride * h
    file_size = 54 + img_size
    with open(path, "wb") as f:
        f.write(b"BM")
        f.write(struct.pack("<I", file_size))
        f.write(struct.pack("<HH", 0, 0))
        f.write(struct.pack("<I", 54))
        f.write(struct.pack("<I", 40))
        f.write(struct.pack("<i", w))
        f.write(struct.pack("<i", h))
        f.write(struct.pack("<HH", 1, 32))
        f.write(struct.pack("<I", 0))
        f.write(struct.pack("<I", img_size))
        f.write(struct.pack("<iiii", 0, 0, 0, 0))
        for y in range(h - 1, -1, -1):
            off = y * w * 4
            f.write(bytes(data[off:off + row]))
            if pad:
                f.write(b"\x00" * pad)
    print("  Saved: %s (%dx%d)" % (path, w, h))

# --- Find target windows ---
KEYWORDS = ["nicsial", "parakeet", "pmodule", "interview"]
target_pids = set()
all_wins = []

@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def enum_all(hwnd, _lp):
    cls = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(hwnd, cls, 256)
    title = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(hwnd, title, 256)
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    cn, tn = cls.value.lower(), title.value.lower()
    for kw in KEYWORDS:
        if kw in cn or kw in tn:
            target_pids.add(pid.value)
    all_wins.append((int(hwnd), pid.value, cls.value, title.value))
    return True

u32.EnumWindows(enum_all, 0)
if not target_pids:
    for hw, pid, cls, title in all_wins:
        wda = wintypes.DWORD()
        u32.GetWindowDisplayAffinity(hw, ctypes.byref(wda))
        if wda.value in (0x01, 0x11):
            target_pids.add(pid)

if not target_pids:
    print("No target app found.")
    sys.exit(1)

targets = []
for hw, pid, cls, title in all_wins:
    if pid not in target_pids:
        continue
    r = wintypes.RECT()
    u32.GetWindowRect(hw, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    wda = wintypes.DWORD()
    u32.GetWindowDisplayAffinity(hw, ctypes.byref(wda))
    ex = u32.GetWindowLongW(hw, GWL_EXSTYLE) & 0xFFFFFFFF
    vis = u32.IsWindowVisible(hw)
    flags = []
    if ex & WS_EX_LAYERED: flags.append("LAYERED")
    if ex & WS_EX_TRANSPARENT: flags.append("TRANSPARENT")
    if ex & WS_EX_TOOLWINDOW: flags.append("TOOL")
    if ex & WS_EX_NOREDIRECTIONBITMAP: flags.append("NOREDIR")
    targets.append({
        "hwnd": hw, "cls": cls, "title": title, "x": r.left, "y": r.top,
        "w": w, "h": h, "wda": wda.value, "vis": vis,
        "flags": ",".join(flags) or "none"
    })

print("Target PIDs: %s" % list(target_pids))
for t in targets:
    print("  hwnd=%d  %s  '%s'  %dx%d  WDA=0x%X  Vis=%s  [%s]"
          % (t["hwnd"], t["cls"][:30], t["title"][:30], t["w"], t["h"],
             t["wda"], t["vis"], t["flags"]))

# --- Windows.Graphics.Capture via ctypes (no WinRT Python needed) ---
# Use the lower-level COM interface directly
print("\n=== Method 1: Windows.Graphics.Capture via WinRT ===")
try:
    from winrt.windows.graphics.capture import GraphicsCaptureItem
    print("  WinRT GraphicsCaptureItem imported OK")

    # We need interop to create capture item from HWND
    # IGraphicsCaptureItemInterop is a COM interface
    import comtypes
    import comtypes.client

    class IGraphicsCaptureItemInterop(comtypes.IUnknown):
        _iid_ = comtypes.GUID("{3628E81B-3CAC-4C60-B7F4-23CE0E0C3356}")
        _methods_ = [
            comtypes.COMMETHOD([], comtypes.HRESULT, "CreateForWindow",
                (["in"], wintypes.HWND, "window"),
                (["in"], ctypes.POINTER(comtypes.GUID), "riid"),
                (["out"], ctypes.POINTER(ctypes.c_void_p), "result")),
        ]

    print("  IGraphicsCaptureItemInterop defined")
except ImportError as e:
    print("  WinRT import issue: %s" % e)
    print("  Trying pure ctypes approach...")

# --- Method 2: Pure ctypes with RoGetActivationFactory ---
print("\n=== Method 2: Direct WinRT COM via ctypes ===")
try:
    combase = ctypes.WinDLL("combase")

    # Initialize WinRT
    RO_INIT_MULTITHREADED = 1
    hr = combase.RoInitialize(RO_INIT_MULTITHREADED)
    print("  RoInitialize: 0x%08X" % (hr & 0xFFFFFFFF))

    # Create HSTRING for the class name
    class HSTRING(ctypes.c_void_p):
        pass

    combase.WindowsCreateString.argtypes = [wintypes.LPCWSTR, ctypes.c_uint32, ctypes.POINTER(HSTRING)]
    combase.WindowsCreateString.restype = ctypes.c_long
    combase.WindowsDeleteString.argtypes = [HSTRING]
    combase.WindowsDeleteString.restype = ctypes.c_long

    # Get IGraphicsCaptureItemInterop
    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                     ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

    # IGraphicsCaptureItemInterop IID: {3628E81B-3CAC-4C60-B7F4-23CE0E0C3356}
    IID_IGraphicsCaptureItemInterop = GUID(
        0x3628E81B, 0x3CAC, 0x4C60,
        (ctypes.c_ubyte * 8)(0xB7, 0xF4, 0x23, 0xCE, 0x0E, 0x0C, 0x33, 0x56))

    # IGraphicsCaptureItem IID: {79C3F95B-31F7-4EC2-A464-632EF5D30760}
    IID_IGraphicsCaptureItem = GUID(
        0x79C3F95B, 0x31F7, 0x4EC2,
        (ctypes.c_ubyte * 8)(0xA4, 0x64, 0x63, 0x2E, 0xF5, 0xD3, 0x07, 0x60))

    # Get the activation factory for GraphicsCaptureItem
    class_name = "Windows.Graphics.Capture.GraphicsCaptureItem"
    hstr = HSTRING()
    hr = combase.WindowsCreateString(class_name, len(class_name), ctypes.byref(hstr))
    print("  WindowsCreateString: 0x%08X" % (hr & 0xFFFFFFFF))

    factory = ctypes.c_void_p()
    combase.RoGetActivationFactory.argtypes = [HSTRING, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    combase.RoGetActivationFactory.restype = ctypes.c_long
    hr = combase.RoGetActivationFactory(hstr, ctypes.byref(IID_IGraphicsCaptureItemInterop), ctypes.byref(factory))
    print("  RoGetActivationFactory: 0x%08X  factory=%s" % (hr & 0xFFFFFFFF, factory.value))

    if hr == 0 and factory.value:
        # The factory IS the IGraphicsCaptureItemInterop
        # VTable: IUnknown(3) + IInspectable(3) + CreateForWindow(1)
        # CreateForWindow is at vtable index 6
        vtable = ctypes.cast(factory, ctypes.POINTER(ctypes.c_void_p))
        vtable_ptr = ctypes.cast(vtable[0], ctypes.POINTER(ctypes.c_void_p * 10))

        CreateForWindow = ctypes.WINFUNCTYPE(
            ctypes.c_long,  # HRESULT
            ctypes.c_void_p,  # this
            wintypes.HWND,  # window
            ctypes.POINTER(GUID),  # riid
            ctypes.POINTER(ctypes.c_void_p)  # result
        )(vtable_ptr.contents[6])

        out_dir = os.path.join(os.path.dirname(__file__), "captures")
        os.makedirs(out_dir, exist_ok=True)

        for t in targets:
            hw = t["hwnd"]
            w, h = t["w"], t["h"]
            if w < 50 or h < 50:
                continue

            label = "%s_%d" % (t["cls"][:20].replace(" ", "_"), hw)
            print("\n  Trying GraphicsCapture on hwnd=%d %s '%s' %dx%d [%s]"
                  % (hw, t["cls"][:30], t["title"][:30], w, h, t["flags"]))

            item = ctypes.c_void_p()
            hr = CreateForWindow(factory, hw, ctypes.byref(IID_IGraphicsCaptureItem), ctypes.byref(item))
            print("    CreateForWindow: 0x%08X  item=%s" % (hr & 0xFFFFFFFF, item.value))

            if hr == 0 and item.value:
                print("    ** GraphicsCaptureItem CREATED for this window! **")
                # To actually capture frames we need D3D11 device + Direct3D11CaptureFramePool
                # This is complex via raw COM - let's just confirm which windows can be captured
                # Release
                Release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(
                    ctypes.cast(ctypes.cast(item, ctypes.POINTER(ctypes.c_void_p))[0],
                                ctypes.POINTER(ctypes.c_void_p * 3)).contents[2])
                Release(item)
            else:
                err_names = {
                    0x80070057: "E_INVALIDARG",
                    0x80004002: "E_NOINTERFACE",
                    0x80004005: "E_FAIL",
                    0x80070005: "E_ACCESSDENIED",
                }
                ename = err_names.get(hr & 0xFFFFFFFF, "unknown")
                print("    Failed: %s" % ename)

        # Release factory
        Release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(
            ctypes.cast(ctypes.cast(factory, ctypes.POINTER(ctypes.c_void_p))[0],
                        ctypes.POINTER(ctypes.c_void_p * 3)).contents[2])
        Release(factory)

    combase.WindowsDeleteString(hstr)
    combase.RoUninitialize()

except Exception as e:
    import traceback
    print("  Error: %s" % e)
    traceback.print_exc()

# --- Method 3: Try UIAutomation to read text content ---
print("\n=== Method 3: UIAutomation text extraction ===")
try:
    import comtypes
    import comtypes.client

    uia = comtypes.client.CreateObject("{ff48dba4-60ef-4201-aa87-54103eef594e}",
                                        interface=comtypes.gen.UIAutomationClient.IUIAutomation)
    print("  UIAutomation initialized")

    for t in targets:
        hw = t["hwnd"]
        if t["w"] < 100 or t["h"] < 100:
            continue
        label = "%s_%d" % (t["cls"][:20], hw)
        print("\n  UIAutomation on hwnd=%d %s '%s'" % (hw, t["cls"][:30], t["title"][:30]))
        try:
            elem = uia.ElementFromHandle(hw)
            if elem:
                name = elem.CurrentName
                cid = elem.CurrentControlType
                print("    Name: '%s'  ControlType: %d" % (name, cid))
                # Try to get all text from descendants
                cond = uia.CreateTrueCondition()
                children = elem.FindAll(4, cond)  # TreeScope_Descendants=4
                count = children.Length
                print("    Descendants: %d" % count)
                texts = []
                for i in range(min(count, 50)):
                    child = children.GetElement(i)
                    n = child.CurrentName
                    if n and len(n.strip()) > 2:
                        texts.append(n.strip())
                if texts:
                    print("    Text found (%d items):" % len(texts))
                    for txt in texts[:10]:
                        print("      '%s'" % txt[:80])
                    if len(texts) > 10:
                        print("      ... and %d more" % (len(texts) - 10))
                else:
                    print("    No text found in descendants")
        except Exception as e:
            print("    Error: %s" % e)
except ImportError:
    print("  comtypes not installed — pip install comtypes")
except Exception as e:
    print("  Error: %s" % e)

print("\n=== DONE ===")
print("If GraphicsCaptureItem was CREATED for a window, we can build a full frame capture.")
print("If UIAutomation found text, we can extract content without pixel capture.")
