"""What graphics card this machine has, so the app can suggest the right setup."""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import process

GiB = 1024**3

#: Below this a card is usually part of the processor and no faster than it.
_USEFUL_MEMORY = 3 * GiB


@dataclass(frozen=True)
class Gpu:
    name: str
    #: ``nvidia``, ``amd``, ``intel`` or ``other``.
    vendor: str
    memory: int = 0

    @property
    def useful(self) -> bool:
        """Worth running speech or translation models on."""

        return self.vendor != "other" and self.memory >= _USEFUL_MEMORY


def vendor_of(name: str) -> str:
    lowered = name.lower()
    if "nvidia" in lowered or "geforce" in lowered:
        return "nvidia"
    if "amd" in lowered or "radeon" in lowered:
        return "amd"
    if "intel" in lowered:
        return "intel"
    return "other"


@lru_cache(maxsize=1)
def gpus() -> tuple[Gpu, ...]:
    """Graphics cards in this computer, the one with the most memory first."""

    if not sys.platform.startswith("win"):
        return ()
    try:
        present = _present_adapters()
        found = [gpu for number, gpu in _installed_adapters() if not present or number in present]
    except OSError:
        return ()
    unique = {gpu.name: gpu for gpu in sorted(found, key=lambda gpu: gpu.memory)}
    return tuple(sorted(unique.values(), key=lambda gpu: gpu.memory, reverse=True))


def best_gpu() -> Gpu | None:
    """The card to use, or ``None`` when the processor is the better choice."""

    return next((gpu for gpu in gpus() if gpu.useful), None)


def cpu_threads() -> int:
    """Threads worth using: one per physical core, roughly."""

    return max(4, (os.cpu_count() or 8) // 2)


def summary() -> str:
    gpu = best_gpu()
    if gpu:
        return f"{gpu.name} ({gpu.memory / GiB:.0f} GB)"
    return f"No separate graphics card found; {os.cpu_count() or '?'} CPU threads"


@lru_cache(maxsize=4)
def engine_devices(server: Path) -> tuple[str, ...] | None:
    """Cards the installed engine can use, or ``None`` when it does not start."""

    try:
        result = process.run([server, "--list-devices"], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    devices = []
    for line in (result.stdout + "\n" + result.stderr).splitlines():
        name, _, rest = line.strip().partition(": ")
        if name.startswith("Vulkan") and rest:
            devices.append(rest.split(" (", 1)[0])
    return tuple(devices)


def engine_choice(server: Path) -> tuple[str, dict[str, str]]:
    """The card to use, and the environment that keeps the engine to it.

    A laptop shows the engine two cards, and left alone it would spread a model
    over both, which is slower than the better one by itself.
    """

    devices = engine_devices(server) or ()
    if not devices:
        return "", {}
    best = best_gpu()
    index = next((i for i, name in enumerate(devices) if best and best.name in name), 0)
    environment = {"GGML_VK_VISIBLE_DEVICES": str(index)} if len(devices) > 1 else {}
    return devices[index], environment


_DISPLAY_CLASS = "{4d36e968-e325-11ce-bfc1-08002be10318}"


def _present_adapters() -> set[str]:
    """Numbers, in the display class key, of the adapters that are in the computer now.

    The registry also remembers cards that were taken out. Asking Windows which
    ones show a picture would miss the second card of a laptop, which only
    computes.
    """

    import ctypes
    import winreg

    of_class_and_present = 0x200 | 0x100
    config = ctypes.windll.cfgmgr32
    size = ctypes.c_ulong()
    if config.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), _DISPLAY_CLASS, of_class_and_present):
        return set()
    buffer = ctypes.create_unicode_buffer(size.value)
    if config.CM_Get_Device_ID_ListW(_DISPLAY_CLASS, buffer, size, of_class_and_present):
        return set()
    numbers = set()
    for device in filter(None, buffer[:].split("\0")):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Enum\{device}") as key:
                numbers.add(str(winreg.QueryValueEx(key, "Driver")[0]).rsplit("\\", 1)[-1])
        except OSError:
            continue  # no driver
    return numbers


def _installed_adapters() -> list[tuple[str, Gpu]]:
    """Cards from the display class key, which holds their real memory size.

    ``Win32_VideoController.AdapterRAM`` is a 32-bit number and reports 4 GB for
    every card with more.
    """

    import winreg

    class_key = rf"SYSTEM\CurrentControlSet\Control\Class\{_DISPLAY_CLASS}"
    found: list[tuple[str, Gpu]] = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, class_key) as root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            try:
                number = winreg.EnumKey(root, index)
                with winreg.OpenKey(root, number) as key:
                    name = str(winreg.QueryValueEx(key, "DriverDesc")[0])
                    memory = _memory(key)
            except OSError:
                continue  # "Properties" and other entries that are not cards
            found.append((number, Gpu(name, vendor_of(name), memory)))
    return found


def _memory(key) -> int:
    import winreg

    for value in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
        try:
            data = winreg.QueryValueEx(key, value)[0]
        except OSError:
            continue
        if isinstance(data, bytes):
            data = int.from_bytes(data[:8], "little")
        if isinstance(data, int) and data > 0:
            return data
    return 0
