"""STM32 system-bootloader device database (product ID -> flash geometry).

Erase unit = what one erase-command entry addresses:
  * sector devices (F2/F4/F7): explicit sector sizes, page number == sector index
  * page devices (F0/F1/F3/L0/L1/L4/G0/G4): uniform pages; `group` pages are merged into one
    programming/erase unit so a unit is >= 1 KB (L0 128 B pages -> group 8, L1 256 B -> group 4)

Values follow AN2606 / stm32flash. Unknown parts: use the "Custom" profile in the UI.
"""

from dataclasses import dataclass
import re

KB = 1024
BASE = 0x08000000


def S(*parts: tuple[int, int]) -> tuple[int, ...]:
    """S((16, 4), (64, 1)) -> (16K, 16K, 16K, 16K, 64K) sizes in bytes."""
    return tuple(kb * KB for kb, n in parts for _ in range(n))


@dataclass(frozen=True)
class Device:
    pid: int | None
    name: str
    base: int = BASE
    sectors: tuple[int, ...] = ()  # explicit sector sizes (bytes); empty -> uniform pages
    page: int = 0  # uniform page size (bytes)
    max_size: int = 0  # uniform flash size upper bound (bytes)
    group: int = 1  # pages per erase unit (uniform only)
    size_reg: int | None = None  # address of 16-bit "flash size in KB" register

    @property
    def total(self) -> int:
        return sum(self.sectors) if self.sectors else self.max_size

    def layout(self, flash_size: int = 0) -> list[tuple[int, int]]:
        """Erase units [(start, size)], truncated to `flash_size` bytes when given."""
        out: list[tuple[int, int]] = []
        addr = self.base
        if self.sectors:
            for sz in self.sectors:
                if flash_size and addr + sz - self.base > flash_size:
                    break
                out.append((addr, sz))
                addr += sz
            return out
        unit = self.page * self.group
        total = flash_size or self.max_size
        return [(self.base + i * unit, unit) for i in range(total // unit)]

    def pages(self, unit_index: int) -> list[int]:
        """Page/sector numbers sent in the erase command for one unit."""
        g = 1 if self.sectors else self.group
        return list(range(unit_index * g, (unit_index + 1) * g))

    def summary(self) -> str:
        if self.sectors:
            runs, prev, n = [], None, 0
            for s in self.sectors:
                if s == prev:
                    n += 1
                else:
                    if prev is not None:
                        runs.append(f"{prev // KB}K*{n}")
                    prev, n = s, 1
            if prev is not None:
                runs.append(f"{prev // KB}K*{n}")
            return " ".join(runs)
        return f"{self.page}B pages, up to {self.max_size // KB}K"


def _page(pid, name, page, max_kb, reg, group=1):
    return Device(pid, name, page=page, max_size=max_kb * KB, group=group, size_reg=reg)


R_F1 = 0x1FFFF7E0
R_F0 = 0x1FFFF7CC
R_L4 = 0x1FFF75E0
R_F4 = 0x1FFF7A22
_F4_1M = S((16, 4), (64, 1), (128, 7))

DEVICES: list[Device] = [
    # --- F1
    _page(0x412, "STM32F10x low-density", 1024, 32, R_F1),
    _page(0x410, "STM32F10x medium-density", 1024, 128, R_F1),
    _page(0x414, "STM32F10x high-density", 2048, 512, R_F1),
    _page(0x430, "STM32F10x XL-density", 2048, 1024, R_F1),
    _page(0x418, "STM32F10x connectivity line", 2048, 256, R_F1),
    _page(0x420, "STM32F100 medium-density value line", 1024, 128, R_F1),
    _page(0x428, "STM32F100 high-density value line", 2048, 512, R_F1),
    # --- F0
    _page(0x444, "STM32F03x / F030x4/6", 1024, 32, R_F0),
    _page(0x445, "STM32F04x / F070x6", 1024, 32, R_F0),
    _page(0x440, "STM32F05x / F030x8", 1024, 64, R_F0),
    _page(0x448, "STM32F07x / F070xB", 2048, 128, R_F0),
    _page(0x442, "STM32F09x / F030xC", 2048, 256, R_F0),
    # --- F3
    _page(0x439, "STM32F301 / F302x4-8 / F318", 2048, 64, R_F0),
    _page(0x438, "STM32F303x6/8 / F328", 2048, 64, R_F0),
    _page(0x422, "STM32F302xB/C / F303xB/C / F358", 2048, 256, R_F0),
    _page(0x446, "STM32F302xD/E / F303xD/E", 2048, 512, R_F0),
    _page(0x432, "STM32F37x", 2048, 256, R_F0),
    # --- L0 / L1
    _page(0x457, "STM32L01x / L02x", 128, 32, 0x1FF8007C, group=8),
    _page(0x425, "STM32L031 / L041", 128, 32, 0x1FF8007C, group=8),
    _page(0x417, "STM32L05x / L06x", 128, 64, 0x1FF8007C, group=8),
    _page(0x447, "STM32L07x / L08x", 128, 192, 0x1FF8007C, group=8),
    _page(0x416, "STM32L1 cat.1", 256, 128, 0x1FF8004C, group=4),
    _page(0x429, "STM32L1 cat.2", 256, 256, 0x1FF800CC, group=4),
    _page(0x427, "STM32L1 cat.3", 256, 256, 0x1FF800CC, group=4),
    _page(0x436, "STM32L1 cat.4/6", 256, 384, 0x1FF800CC, group=4),
    _page(0x437, "STM32L1 cat.5", 256, 512, 0x1FF800CC, group=4),
    # --- G0 / G4
    _page(0x466, "STM32G03x / G04x", 2048, 64, R_L4),
    _page(0x460, "STM32G07x / G08x", 2048, 128, R_L4),
    _page(0x467, "STM32G0B1 / G0C1", 2048, 512, R_L4),
    _page(0x468, "STM32G431 / G441", 2048, 128, R_L4),
    _page(0x469, "STM32G47x / G48x", 2048, 512, R_L4),
    _page(0x479, "STM32G491 / G4A1", 2048, 512, R_L4),
    # --- L4
    _page(0x464, "STM32L412 / L422", 2048, 128, R_L4),
    _page(0x435, "STM32L43x / L44x", 2048, 256, R_L4),
    _page(0x462, "STM32L45x / L46x", 2048, 512, R_L4),
    _page(0x415, "STM32L47x / L48x", 2048, 1024, R_L4),
    _page(0x461, "STM32L496 / L4A6", 2048, 1024, R_L4),
    _page(0x471, "STM32L4P5 / L4Q5", 4096, 1024, R_L4),
    _page(0x470, "STM32L4R / L4S", 4096, 2048, R_L4),
    # --- F2 / F4 (sectors)
    Device(0x411, "STM32F2xx", sectors=_F4_1M),
    Device(0x458, "STM32F410", sectors=S((16, 4), (64, 1)), size_reg=R_F4),
    Device(0x423, "STM32F401xB/C", sectors=S((16, 4), (64, 1), (128, 1)), size_reg=R_F4),
    Device(0x433, "STM32F401xD/E", sectors=S((16, 4), (64, 1), (128, 3)), size_reg=R_F4),
    Device(0x431, "STM32F411xC/E", sectors=S((16, 4), (64, 1), (128, 3)), size_reg=R_F4),
    Device(0x421, "STM32F446", sectors=S((16, 4), (64, 1), (128, 3)), size_reg=R_F4),
    Device(0x441, "STM32F412", sectors=_F4_1M, size_reg=R_F4),
    Device(0x413, "STM32F405/407/415/417", sectors=_F4_1M, size_reg=R_F4),
    Device(0x463, "STM32F413 / F423", sectors=S((16, 4), (64, 1), (128, 11)), size_reg=R_F4),
    Device(0x419, "STM32F42x / F43x", sectors=_F4_1M * 2, size_reg=R_F4),
    Device(0x434, "STM32F469 / F479", sectors=_F4_1M * 2, size_reg=R_F4),
    # --- F7
    Device(0x452, "STM32F72x / F73x", sectors=S((16, 4), (64, 1), (128, 3))),
    Device(0x449, "STM32F74x / F75x", sectors=S((32, 4), (128, 1), (256, 3))),
    Device(0x451, "STM32F76x / F77x", sectors=S((32, 4), (128, 1), (256, 7))),
]
BY_PID = {d.pid: d for d in DEVICES}


def lookup(pid: int) -> Device | None:
    return BY_PID.get(pid)


def parse_layout(text: str) -> tuple[int, ...]:
    """'16K*4 64K 128K*7' / '2048*256' -> sizes in bytes."""
    out: list[int] = []
    for tok in re.split(r"[\s,]+", text.strip()):
        if not tok:
            continue
        m = re.fullmatch(r"(0x[0-9a-f]+|\d+)([kKmM]?)(?:\*(\d+))?", tok)
        if not m:
            raise ValueError(f"layout: bad token '{tok}' (expected e.g. 16K*4 64K 128K*7)")
        size = int(m[1], 0) * {"": 1, "k": KB, "m": KB * KB}[m[2].lower()]
        n = int(m[3] or 1)
        if size <= 0 or n <= 0 or size % 256:
            raise ValueError(f"layout: '{tok}' - unit size must be a positive multiple of 256 bytes")
        out += [size] * n
    if not out:
        raise ValueError("layout: empty")
    return tuple(out)


def custom(base: int, layout: str) -> Device:
    return Device(None, "Custom", base=base, sectors=parse_layout(layout))
