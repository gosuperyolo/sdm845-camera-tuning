#!/usr/bin/python3 -IS
"""Tuning of the OnePlus 6 cameras for libcamera (IPA vfe170).

The output is made from files of the manufacturer on the phone it is for, and stays there.

The manufacturer keeps a tuning file for each camera. This script reads them and writes <sensor>-model.yaml, what is
the same for all phones of the kind. What belongs to the single camera module (in its EEPROM) is not part of it.

    camera-tuning.py <folder with the original files> <output folder> [<firmware folder>]

The files are searched below the first folder and only read. An output file is replaced as a whole and only with complete
data, after an error the old one stays.

With a firmware folder it also gets bu24218.bin, the program of the image stabiliser of the main camera.

Only files with a known checksum are taken (SOURCES, STABILISER_SOURCES). The place of every value has been checked with them;
for another version that has to be done again.

The layout of the container follows go-chromatix2libcamera (MIT license, see LICENSE), adapted to the older format of
this phone.
"""

import hashlib
import os
import struct
import sys

# Goes up when the files get other content.
EXPORT = 2

# The version of the format, "version" in the tuning files libcamera brings
FORMAT = 1

MARK = "# camera-tuning: export %s, file %s"

# Tuning file and its checksum. All of OxygenOS 11, vendor build 2111252325 (lib/camera on the vendor partition).
SOURCES = {
    "imx519": ("com.qti.tuned.semco_imx519.bin", "9804ff9eb17c858112d2824888506f694fb6fcd67eb36bac8f3ba13884f84e23"),
    "imx376": ("com.qti.tuned.semco_imx376k.bin", "b2c7721c549fc279a39e728104753581d1d4500fc740089ce5dc9332a07149fa"),
    "imx371": ("com.qti.tuned.oflim_imx371.bin", "2b2dc4cf7c8160fe6ff8fda8754ec69c5718d676d6f88617ec9128defaa78f1f"),
}

# The program of the image stabiliser, a BU24218. It is in the files of both kinds of camera modules, one is enough: name,
# checksum and place. Each of its bytes takes four there.
STABILISER = "bu24218.bin"
STABILISER_SOURCES = (
    ("com.qti.sensormodule.liteon_imx519_lc898217xc_actuator.bin",
     "615e3463f3e4abc1a8500062481123c8e5a7637c8f064d14e7c3ea616810fbde", 0xEBB05),
    ("com.qti.sensormodule.liteon_imx519_sa3103_actuator.bin",
     "5f793fe127b08a4d09abc8c716d13c9a2aca278d4af0bfed3adc080abac21617", 0xEBB21),
)
# Its parts: address in the memory of the stabiliser and size
STABILISER_PARTS = ((0x0000, 0x854), (0x1C00, 0x1C0))


class Unusable(Exception):
    pass


def expect(condition, what):
    """The file has to look like the ones this was written for"""
    if not condition:
        raise Unusable("unexpected content: " + what)


# ----------------------------------------------------------------------------------------------------------------------
# Container: a table of symbols (id, name, mode, size, place), their data, and the tree of modes
#
# All values take four bytes. A reference is a count and the id of another symbol, which holds that many elements.
# ----------------------------------------------------------------------------------------------------------------------


class Symbol:
    __slots__ = ("id", "name", "node", "offset", "size")

    def __init__(self, *values):
        self.id, self.name, self.node, self.offset, self.size = values


class Node:
    """A mode, with one entry for each group of modules"""

    def __init__(self, kind, value):
        self.kind, self.value = kind, value
        self.modules, self.children = {}, []

    def module(self, name):
        found = self.modules.get(name)
        for child in self.children:
            if found:
                break
            if (child.kind, child.value) == (self.kind, self.value):
                found = child.module(name)
        return found

    def find(self, kind, value):
        """This mode or the first one below it that fits"""
        if (self.kind, self.value) == (kind, value):
            return self
        for child in self.children:
            found = child.find(kind, value)
            if found:
                return found
        return None


class Container:
    NOT_A_MODULE = 0xFFFFFFFF

    def __init__(self, data):
        self.data = data
        expect(data[:20] == b"QTI Chromatix Header" and self.u32(0x1C) == len(data), "header")
        table, count = struct.unpack_from("<2I", data, 0x98)
        expect(count == 3, "sections")
        sections = {}
        for i in range(count):
            kind, start, size = struct.unpack_from("<3I", data, table + 12 * i)
            expect(start + size <= len(data), "section")
            sections[kind] = (start, size)
        symbols, self.base, modes = sections[0], sections[1][0], sections[2]
        expect(symbols[1] % 64 == 0 and modes[1] % 16 == 0, "size of a section")

        nodes = {}
        for i in range(modes[1] // 16):
            number, mode, _, parent = struct.unpack_from("<4I", data, modes[0] + 16 * i)
            nodes[number] = Node(mode & 0xFFFF, mode >> 16)
            if number != parent:
                nodes[parent].children.append(nodes[number])
            elif not i:
                self.root = nodes[number]
        # The groups of the root are their own parents
        for number, node in nodes.items():
            if node is not self.root and (node.kind, node.value) == (0, 0):
                self.root.children.append(node)

        self.nodes, self.symbols, self.modules = nodes, {}, []
        for i in range(symbols[1] // 64):
            number, name, _, _, _, _, node, offset, size = struct.unpack_from("<I32s7I", data, symbols[0] + 64 * i)
            expect(offset + size <= sections[1][1], "place of a symbol")
            symbol = Symbol(number, name.split(b"\0")[0].decode("latin1"), node, offset, size)
            self.symbols[number] = symbol
            if node != self.NOT_A_MODULE:
                self.modules.append(symbol)
                nodes[node].modules.setdefault(symbol.name, symbol)
        self.default = {node for node, n in nodes.items() if (n.kind, n.value) == (0, 0)}

    def u32(self, offset):
        return struct.unpack_from("<I", self.data, offset)[0]

    def bytes(self, symbol):
        start = self.base + symbol.offset
        return self.data[start : start + symbol.size]

    def rows(self, count, number, layout):
        """The elements a reference points to"""
        if not count:
            return []
        symbol = self.symbols[number]
        expect(symbol.size == count * struct.calcsize("<" + layout), "size of " + symbol.name)
        return list(struct.iter_unpack("<" + layout, self.bytes(symbol)))

    def first(self, name):
        """The module for all modes"""
        for symbol in self.modules:
            if symbol.name == name and symbol.node in self.default:
                return symbol
        raise Unusable("no " + name)

    def select(self, name, *modes):
        """The module for a list of modes as the camera library selects it: a more exact one replaces the one before"""
        node = self.root
        module = node.module(name)
        for kind, value in modes:
            node = node.find(kind, value)
            if not node:
                break
            module = node.module(name) or module
        expect(module, "no " + name)
        return module


def floats(data, offset=0, count=None):
    count = (len(data) - offset) // 4 if count is None else count
    return list(struct.unpack_from("<%df" % count, data, offset))


def ints(data, offset=0, count=1):
    return list(struct.unpack_from("<%di" % count, data, offset))


def single(value):
    """Rounded to a 32 bit float"""
    return struct.unpack("<f", struct.pack("<f", value))[0]


def shortest(value):
    """The shortest number that is the same 32 bit float"""
    if isinstance(value, (list, tuple)):
        return [shortest(x) for x in value]
    if value == int(value):
        return int(value)
    for digits in range(5, 10):
        short = float("%.*g" % (digits, value))
        if single(short) == value:
            return short
    return value


# ----------------------------------------------------------------------------------------------------------------------
# Modules of the regulation (exposure, white balance, focus). They have no type for a value, what looks like a float is
# one, with six digits.
# ----------------------------------------------------------------------------------------------------------------------


def guess(word):
    value = struct.unpack("<f", struct.pack("<I", word))[0]
    if word > 0x30000000 and 1e-6 < abs(value) < 1e9:
        return round(value, 6)
    return word if word < 1 << 31 else word - (1 << 32)


class Words:
    def __init__(self, container, symbol):
        self.container, self.name = container, symbol.name
        self.raw = struct.unpack_from("<%dI" % (symbol.size // 4), container.bytes(symbol))
        self.w = [guess(x) for x in self.raw]

    def __getitem__(self, index):
        return self.w[index]

    def at(self, index):
        """What the reference at a place points to"""
        return Words(self.container, self.container.symbols[self.raw[index + 1]])

    def table(self, index):
        """The same, with its rows and their length"""
        target = self.at(index)
        length = len(target.w) // self.raw[index]
        return target, [target.w[i : i + length] for i in range(0, len(target.w), length)], length

    def rows(self, index):
        return self.table(index)[1]

    def named(self, name):
        for i in range(len(self.raw) - 1):
            symbol = self.container.symbols.get(self.raw[i + 1])
            if symbol and symbol.name == name and self.raw[i]:
                return i
        raise Unusable("no %s in %s" % (name, self.name))


def interpolate(rows, x):
    """Rows of from, to, values: constant inside of a row, a line between two"""
    if x <= rows[0][1]:
        return rows[0][2:]
    for a, b in zip(rows, rows[1:]):
        if x < b[0]:
            t = (x - a[1]) / (b[0] - a[1])
            return [p * (1 - t) + q * t for p, q in zip(a[2:], b[2:])]
        if x <= b[1]:
            return b[2:]
    return rows[-1][2:]


# ----------------------------------------------------------------------------------------------------------------------
# Fixed values: not in the tuning files, or not found there
# ----------------------------------------------------------------------------------------------------------------------

# Raw images for a photo by gain (rows) and compression, the same for all cameras.
PHOTOS = {
    "gains": [5.5, 12.5, 15.5, 25, 64],
    "compressions": [1.2, 3, 5, 7],
    "images": [[3, 4, 5, 6, 7, 8], [4, 5, 5, 6, 7, 8], [5, 5, 6, 6, 8, 8], [5, 6, 6, 7, 8, 8], [6, 6, 7, 7, 8, 8]],
}

# Not from the manufacturer: how near the focus by hand goes, as a position of the motor. Measured on one
# phone, the lens follows up to 1072 (imx519) and 1064 (imx376).
NEAREST = 1040

# Positions of the lens and the highest one of the motor,
# and the parts to add at the far and the near end.
TRAVEL = {"positions": 400, "margin": [0.1, 0.3], "limit": 1023}

# Distances in cm for the entries 1 to 9 of the lens positions
DISTANCES = (7, 10, 14, 20, 30, 40, 50, 60, 120)

# Constants of the focus
FOCUS = {"darkGain": 10, "darkHysteresis": 0.5, "darkRegion": 1.5, "minSize": 400, "minSamples": 32, "aperture": 1.7}
CLEAR_DARK = [1.015, 0.989]
PHASE = {"minFrames": 2, "reverse": 0.5, "maxReversals": 2, "lowLight": 8}

# The sensor compares the phase itself (imx519): place of the values of the EEPROM in the image, and the scale of its
# confidence.
PHASE_SENSOR = {"confidenceScale": 1024 / 200, "nodes": [112, 88, 640, 640]}

# The phase comes out of the raw image (imx376): fields of the EEPROM values, the pixels in a block of 16 x 16, and the
# search.
PHASE_FIELDS = {"confidenceScale": 1.0, "fields": [8, 12, 320, 320]}
PHASE_PIXELS = {
    "size": [2592, 1940],
    "black": 64,
    "block": [16, 16],
    "origin": [8, 12],
    "grid": [161, 120],
    "left": [[1, 1], [5, 13], [9, 1], [13, 13]],
    "right": [[1, 5], [5, 9], [9, 5], [13, 9]],
    "shifts": [17, 4],
    "weights": [0.9, 0.1 / 4096],
    "limit": 100,
    "confidenceScale": 250 / 140,
}

# Sizes of the image the sensor gives, with the number of the sensor mode in the tuning. The first one is the usual one.
MODES = {
    "imx519": {(2328, 1748): 10, (4656, 3496): 0},
    "imx376": {(2592, 1940): 0},
    "imx371": {(2304, 1728): 1, (4608, 3456): 0},
}
# The full mode for the preview (imx371: the binned one, another does not run), scaled down to what the image processor
# gets
PREVIEW = {"imx519": [4656, 3496], "imx376": [2592, 1940], "imx371": [2304, 1728]}
PREVIEW_INPUT = [1440, 1080]

# Chosen: part of the compression the VFE does, as the manufacturer has it with the image processor
COMPRESSION_SHARE = 0.2
# Chosen: correct the tint of the shading from the picture, the manufacturer does as well
TINTLESS = True


# ----------------------------------------------------------------------------------------------------------------------
# Regulation: exposure, white balance and focus
# ----------------------------------------------------------------------------------------------------------------------

# Colour temperatures of the reference points of refPtV1
TEMPERATURES = ((0, 12000), (1, 7500), (2, 6500), (3, 5000), (5, 4000), (7, 2850), (8, 2300), (9, 1500))
TRIGGERS = ("index", "locusDistance", "usedShare", "averageRg", "averageBg", "zone0Rg", "zone0Bg", "zone0Share",
            "zone1Share", "zone2Share", "zone3Share")
SHAPES = ("rectangle", "triangle", "ct")


def regulation(file, name):
    return Words(file, file.first(name))


def flash_currents(file):
    """Metering and photo: current of both LEDs, colour, ratio of the light"""
    metering, photo = regulation(file, "Flash").rows(64)
    expect(metering[0] == metering[1] and photo[0] == photo[1], "current of the LEDs")
    return metering, photo


def weights_by_two(node, index, x, y):
    target, rows, _ = node.table(index)
    return {"x": TRIGGERS[x], "y": TRIGGERS[y],
            "table": [{"x": row[:2], "rows": target.rows(i * 4 + 2)} for i, row in enumerate(rows)]}


def by_temperature(node, index):
    """Rows by exposure index and colour temperature"""
    target, rows, _ = node.table(index)
    out = []
    for i, row in enumerate(rows):
        inner, temperatures, _ = target.table(i * 4 + 2)
        out.append({"index": row[:2], "temperatures": [
            {"ct": t[:2], "rows": inner.rows(j * 4 + 2)} for j, t in enumerate(temperatures)]})
    return out


def white_balance(file, sensor):
    out = {}
    calibration, reference = regulation(file, "sensorCalV1"), regulation(file, "refPtV1")
    if calibration[5]:
        out["reference"] = calibration[13:15]
    start = regulation(file, "initDataV1")
    out["startGains"], out["startTemperature"] = start[6:9], start[9]
    levels = regulation(file, "SFStatScrV1")
    out["dark"] = levels.rows(8)
    out["saturated"] = [[a, b, share / 100] for a, b, share, *_ in levels.rows(12)]
    out["maxLevel"] = regulation(file, "bgStatsConfigV1")[16]
    out["speed"] = regulation(file, "tmpConvV1")[6:9]
    out["skip"] = regulation(file, "DSFV1").rows(8)
    out["history"] = regulation(file, "histCtrlV1")[6]
    # Only these columns of the statistics count
    out["columnStep"] = regulation(file, "SFSubSmpV1")[7:].index(1, 1)
    out["locus"] = [[ct, *reference[6 + 2 * i : 8 + 2 * i]] for i, ct in TEMPERATURES]

    header = struct.unpack("<10I", file.bytes(file.first("SFIlluWVV1")))
    out["illuminantWeights"] = [{"index": [a, b], "rows": file.rows(n, i, "3f")}
                                for a, b, n, i in file.rows(header[8], header[9], "2f2I")]
    out["distanceWeights"] = by_temperature(regulation(file, "SFDistWVV1"), 8)
    points, rows, length = regulation(file, "custRefPtV1").table(6)
    out["specialPoints"] = [{"point": row[1:3], "distance": points.rows(i * length + 5), "index": points.rows(i * length + 9)}
                            for i, row in enumerate(rows) if row[0]]
    target, rows, length = regulation(file, "SAAGWV1").table(6)
    out["confidence"] = [weights_by_two(target, i * length + 5, row[1], row[2]) for i, row in enumerate(rows)]

    scenes = []
    target, rows, length = regulation(file, "SAGenV1DataArray").table(3)
    for i, row in enumerate(rows):
        if not row[4]:
            continue
        start = i * length
        inner, zones, size = target.table(start + 6)
        parts = []
        for j, zone in enumerate(zones):
            corners = [c[:4] if zone[3] == 2 else c[:8] for c in inner.rows(j * size + size - 2)]
            if zone[3] == 0:
                corners = [[*c[:6], 0, 0] for c in corners]
            parts.append({"group": zone[2], "shape": SHAPES[zone[3]], "corners": corners})
        inner, conditions, size = target.table(start + 9)
        scenes.append({
            "id": row[3], "weight": row[5], "reference": zones[0][3] != 2, "zones": parts,
            "conditions": [{"weight": c[0], **weights_by_two(inner, j * size + 5, c[1], c[2])}
                           for j, c in enumerate(conditions)],
            "combine": {1: "mean", 2: "min", 3: "max"}.get(row[8], "product"),
            "target": {"from": ("point", "average", "zone0", "zone1", "zone2")[row[11]],
                       **weights_by_two(target, start + 16, row[12], row[13])},
        })
    if scenes:
        out["scenes"] = scenes
        decision = regulation(file, "DAV1")
        out["decision"] = {"confidence": decision.rows(8), "rank": decision.rows(12), "average": decision.rows(16)}

    if sensor in FLASH:
        flash = regulation(file, "flashDecV1")
        inner, rows, _ = flash.table(15)
        expect(all(q[2] == 1 for i in range(len(rows)) for q in inner.rows(i * 4 + 2)), "share of the metering light")
        fixed = flash[6] == 0
        out["flash"] = {"colour": flash[7:9] if fixed else flash_currents(file)[0][2:4], "reference": fixed,
                        "share": flash.rows(11), "factors": by_temperature(flash, 19)}

    def cut(corner, shape):
        return corner[:2] if shape == 2 else [*corner[:4], 0, 0] if shape == 0 else corner[:6]

    def trigger(number):
        return {0: "index", 15: "none"}.get(number, number - 5)

    mixed = regulation(file, "SFMLCZV1")
    target, rows, length = mixed.table(6)
    zones = [{"group": row[2], "shape": SHAPES[row[3]],
              "corners": [[*c[:2], *cut(c[2:8], row[3])] for c in target.rows(i * length + 10)]}
             for i, row in enumerate(rows)]
    excluded = []
    target, rows, length = mixed.table(8)
    for i, row in enumerate(rows):
        expect(row[7] == 15 and row[3] != 2, "excluded zone")
        inner, outer, _ = target.table(i * length + 10)
        corners = []
        for j, a in enumerate(outer):
            last, middle, _ = inner.table(j * 4 + 2)
            corners.append({"x": a[:2], "rows": [
                [*b[:2], *cut(interpolate(last.rows(k * 4 + 2), 1.0), row[3])] for k, b in enumerate(middle)]})
        excluded.append({"shape": SHAPES[row[3]], "x": trigger(row[5]), "y": trigger(row[6]), "corners": corners})
    out["mixedLight"] = {"zones": zones, "excluded": excluded}

    fine = regulation(file, "triglGAV1")
    vertices, rows, _ = fine.table(8)
    temperature, indices, _ = fine.table(17)
    out["fineTuning"] = {
        "vertices": [{"point": row[:2], "gains": vertices.rows(i * 6 + 4)} for i, row in enumerate(rows)],
        "triangles": [[*t[:3], *(-1 if x == 255 else x for x in t[3:6])] for t in fine.rows(6)],
        "starts": fine[11 : 11 + fine[10]],
        "temperature": [{"index": row[:2], "rows": temperature.rows(i * 4 + 2)} for i, row in enumerate(indices)],
    }
    return out


# The cameras next to the flash
FLASH = ("imx519", "imx376")


def exposure(file, sensor):
    metering, convergence = regulation(file, "Metering"), regulation(file, "Convergence")
    startup, touch = regulation(file, "StartUp"), regulation(file, "Touch")
    knee = regulation(file, "Arbitration")
    knee = knee.at(next(i for i in range(len(knee.raw) - 1) if knee.raw[i] and knee.raw[i + 1] in file.symbols and
                        file.symbols[knee.raw[i + 1]].node == file.NOT_A_MODULE and knee.raw[i + 1] > 100))
    knee = knee.rows(1)
    # Behind the reference to the zones of dark and bright cells
    zones = metering.named("rgnAdjZone")
    bright, dark, bright_weight, bright_share, dark_weight, dark_share = metering[zones - 6 : zones]
    levels, histogram = metering.rows(zones), metering.rows(metering.named("histLumaTargetZone"))
    out = {
        "metering": "centre", "referenceTime": knee[0][1] / 1e3, "lumaWeights": metering[7:10],
        "centreWeights": metering[14 : 14 + 256], "indexSpeed": metering[5],
        "target": metering.rows(metering.named("luxLumaTargetZone")),
    }
    if bright == 1:
        out["brightCells"] = {"levels": [[r[0], r[1], r[2], r[3], r[6]] for r in levels], "minWeight": bright_weight,
                              "share": bright_share}
    if dark == 1:
        out["darkCells"] = {"levels": [[r[0], r[1], r[4], r[5], r[7]] for r in levels], "minWeight": dark_weight,
                            "share": dark_share}
    out["histogram"] = {"speed": 1 - metering[zones + 10], "limits": [r[:26] for r in histogram]}
    out["compression"] = {"limits": [[r[0], r[1], r[26]] for r in histogram], "raiseDark": metering[zones + 7] == 1}
    if metering[zones + 8] == 1:
        out["compression"]["flickerRange"] = metering[zones + 9]
    out["columnStep"] = {1: 2, 2: 4}.get(metering[6], 1)
    expect(metering[zones + 13] == 1, "colours of the exposure")
    x = metering[zones + 14 : zones + 28]
    out["colours"] = {"factors": metering.rows(metering.named("extrmClrLumaTargetZone")), "red": x[0:2],
                      "greenRed": x[2:4], "greenBlue": x[4:6], "greenDiagonal": x[6:8], "blue": x[8:10],
                      "share": x[10:12], "levels": x[12:14]}
    unit, c = convergence[46], convergence
    out["convergence"] = {"tolerance": c[4] * unit, "speed": c[6], "differenceSpeed": c[12], "step": unit,
                          "dark": [c[8], c[10]], "bright": [c[9], c[11]]}
    out["window"] = {"share": touch[4], "falloff": touch[6], "speed": touch[11]}
    s = startup[18:29]
    expect(s[1:5] == [100.0, 30.0, 50.0, 2.0], "start of the exposure")
    out["start"] = {"index": startup[3], "maxRise": s[1], "saturatedFrom": s[2], "saturatedTo": s[3], "factor": s[4],
                    "tolerance": s[6] * unit, "waitFrames": s[7], "stableFrames": s[9], "maxFrames": s[10]}
    # Gain, time, whether the time goes first, index. The one for the preview.
    out["exposureTable"] = [[r[0], r[1] / 1e3, r[4], int(r[3] != 0)] for r in knee]
    if sensor in FLASH:
        flash = regulation(file, "Flash")
        low, high = flash_currents(file)
        out["flash"] = {"meteringCurrent": low[0], "current": high[0], "ratio": high[4], "automatic": flash[56:58],
                        "influence": flash[6:8], "cellWeights": flash[8] == 1,
                        # Frames with a steady exposure to wait for, the switch for it is the last word
                        "holdFrames": flash[76] if flash[78] else 0}
    return out


def straight(rows):
    """Without the points that are on the line between their neighbours"""
    out = rows[:1]
    for row, after in zip(rows[1:], rows[2:]):
        before = out[-1]
        if (row[1] - before[1]) * (after[0] - before[0]) != (after[1] - before[1]) * (row[0] - before[0]):
            out.append(row)
    return out + rows[-1:]


def focus(file, sensor):
    contrast, phase, areas = regulation(file, "ContrastAF"), regulation(file, "PDAF"), regulation(file, "BAF")
    library, watch = regulation(file, "PDLib"), regulation(file, "AFMONITOR")
    out = {}

    def filters(start):
        """Curve, threshold, gain, then two filters with b0, b1, b2, a1, a2"""
        threshold, gain, enabled = areas[start + 17 : start + 20]
        c = areas[start + 20 : start + 30]
        expect(enabled == 1, "focus filter")
        both = [round(x * 16384) for x in c]
        return {"luma": areas[49:52], "horizontalIir": both, "verticalIir": both, "shift": [areas[251 - 207 + start]] * 2,
                "threshold": [threshold] * 2, "coring": areas[start : start + 17], "gain": gain}

    out["filter"], out["darkFilter"] = filters(207), filters(304)
    out["darkGain"], out["darkHysteresis"] = FOCUS["darkGain"], FOCUS["darkHysteresis"]
    out["region"], out["window"] = areas[6], areas[593:595]
    out["darkRegion"], out["minSize"] = FOCUS["darkRegion"], FOCUS["minSize"]
    out["weights"], out["levelWeights"] = contrast.at(250).w, contrast.rows(254)
    out["minSamples"], out["aperture"] = FOCUS["minSamples"], FOCUS["aperture"]
    by_pixels = sensor == "imx376"
    if by_pixels:
        out["phasePixels"] = PHASE_PIXELS

    places = contrast.at(10).w
    out["travel"] = {**TRAVEL, "nearest": NEAREST,
                     "dioptres": [[p, round(100 / cm, 3)] for p, cm in zip(places[1:10], DISTANCES)]}

    size = max(MODES[sensor])
    scale = PHASE_FIELDS if by_pixels else PHASE_SENSOR
    out["phase"] = {
        "size": list(size), "scale": 1.0, "confidenceScale": scale["confidenceScale"],
        "minConfidence": straight(phase.rows(11)), "soft": phase[60:62], "share": phase.rows(7), "noise": phase.rows(9),
        "tolerance": phase[24], "fineStep": phase[23], "minFrames": PHASE["minFrames"], "holdFrames": phase[27],
        "reverse": PHASE["reverse"], "maxReversals": PHASE["maxReversals"],
        "distant": [phase[39], phase[40], phase[38]], "lowLight": PHASE["lowLight"], "steadiness": phase[109],
    }
    if by_pixels:
        p = library.w
        out["phase"]["fields"] = PHASE_FIELDS["fields"]
        out["phase"]["learn"] = {
            "frames": [p[75] - 1, p[76]], "phase": [p[80], p[81]], "confidence": [p[78], p[79]], "timeout": p[73],
            "way": p[77], "limits": [struct.unpack("<f", struct.pack("<I", library.raw[i]))[0] for i in (83, 82)]}
    else:
        out["phase"]["nodes"] = PHASE_SENSOR["nodes"]

    steps, search = contrast[18:38], contrast[122:186]
    level = contrast[218:226]
    tables = [search[i : i + 8] for i in range(8, 64, 8)]
    out["scan"] = {
        "zones": places, "steps": steps[0:5], "darkSteps": steps[5:10], "fineSteps": steps[10:15],
        "fineDarkSteps": steps[15:20], "darkBelow": level[3], "brightness": [*level[:6], level[7]],
        "backOff": contrast[265] if contrast[264] else 1, "countFirst": contrast[226] == 0, "change": search[0:2],
        "clear": search[2:4], "clearDark": CLEAR_DARK, "nearEnd": search[4], "peak": tables[4], "twoFalling": tables[0],
        "riseAndFall": tables[1], "falling": tables[2], "fallingRestless": tables[3], "flat": tables[6],
    }

    groups = watch.rows(34)

    def monitor(group, part):
        """Threshold, frames, frames to wait, and the lengths of a median and a mean with a switch each"""
        threshold, count, wait, median, frames, mean, length = groups[group][4 + 11 * part :][:7]
        return {"threshold": threshold, "count": count, "wait": wait, "median": frames if median else 0,
                "mean": length if mean else 0}

    out["monitors"] = {
        "scene": monitor(0, 1), "motion": monitor(1, 1), "defocus": monitor(4, 1), "largeDefocus": monitor(5, 1),
        "sceneFrames": watch[31], "spread": phase[30] if phase.at(16)[1] else 0,
    }
    return out


# ----------------------------------------------------------------------------------------------------------------------
# Raw image in the VFE: linearization, black level, defects, noise, shading
# ----------------------------------------------------------------------------------------------------------------------


def light_regions(file, count, number):
    """Regions by compression, exposure (HDR), LED, and exposure index with gain: (LED, index, count, reference)"""
    for *_, n, i in file.rows(count, number, "2f2I"):
        for *_, n, i in file.rows(n, i, "4f2I"):
            for led, n, i in file.rows(n, i, "3I"):
                for low, high, *_, n, i in file.rows(n, i, "4f2I"):
                    yield led, [low, high], n, i


def tail(file, symbol, count):
    return struct.unpack("<%dI" % count, file.bytes(symbol)[-4 * count :])


def usual(file, name, layout):
    """The region for daylight and a bright scene"""
    regions = [(index, row) for led, index, n, i in light_regions(file, *tail(file, file.first(name), 2)) if not led
               for row in file.rows(n, i, layout)]

    def distance(region):
        index, row = region
        return max(index[0] - 200, 200 - index[1], 0) / 100 + max(row[0] - 5000, 5000 - row[1], 0) / 1000

    return list(min(regions, key=distance)[1][2:])


def by_gain(file, name):
    """Whether a module is on, and its regions by gain: index (2), gain (2), values"""
    symbol = file.first(name)
    out = []
    for *_, n, i in file.rows(*tail(file, symbol, 2), "2f2I"):
        for *_, n, i in file.rows(n, i, "4f2I"):
            values = floats(file.bytes(file.symbols[i]))
            length = len(values) // n
            out += [values[k : k + length] for k in range(0, len(values), length)]
    return struct.unpack("<I", file.bytes(symbol)[:4])[0], sorted(out, key=lambda r: r[2])


def raw_image(file, sensor):
    knees = usual(file, "linearization33_ife", "70f")
    knees = [knees[i : i + 17] for i in range(0, 68, 17)]
    out = {"Linearization": {"knees": [k[:8] for k in knees], "bases": [k[8:] for k in knees]},
           "BlackLevel": {"level": usual(file, "bls12_ife", "7f")[0]}}
    on, rows = by_gain(file, "pdpc11_ife")
    # The other sensors have no pixels for the phase in the image
    if on and sensor == "imx376":
        out["PhasePixels"] = {"gains": [{"gain": r[2:4], "maxRatio": r[4], "minRatio": r[5], "noiseOffset": r[6:8],
                                         "phaseOffset": r[8:10]} for r in rows]}
    on, rows = by_gain(file, "bpcbcc50_ife")
    if on:
        out["DefectPixels"] = {"gains": [
            {"gain": r[2:4], "keepHot": bool(r[4]), "keepCold": bool(r[5]), "sameChannel": bool(r[6]), "maxRatio": r[7],
             "minRatio": r[8], "crossOffset": r[9], "sameOffset": r[10], "threshold": r[11]} for r in rows]}
    on, rows = by_gain(file, "abf34_ife")
    if on:
        out["NoiseReduction"] = {"gains": [
            {"gain": r[2:4], "noise": r[11:76], "distance": [r[76:79], r[79:82]], "preserve": r[82:86],
             "activity": r[86:88], "strengthLow": r[88:90], "strengthHigh": r[90:92], "scale": r[102]} for r in rows]}
    return out


class Shading:
    """Each map is written once"""

    POINTS = 17 * 13

    def __init__(self, file):
        self.file, self.tables = file, {}

    def maps(self, values, digits):
        n = self.POINTS
        return [[round(x, digits) for x in values[c * n : c * n + n]] for c in range(4)]

    def table(self, values):
        maps = self.maps(values, 5)
        for name, known in self.tables.items():
            if known == maps:
                return {"table": name}
        name = "t%d" % len(self.tables)
        self.tables[name] = maps
        return {"table": name}

    def known(self, data):
        """The number of a map the VFE has got as well"""
        maps = self.maps(floats(data), 5)
        same = [name for name, known in self.tables.items()
                if all(abs(a - b) < 2e-5 for p, q in zip(known, maps) for a, b in zip(p, q))]
        expect(len(same) == 1, "shading of the BPS alone")
        return {"table": same[0]}

    def regions(self, symbol, led=False):
        return [{"index": index, "ct": list(row[:2]), **self.table(row[2:])}
                for *_, n, i in self.file.rows(*tail(self.file, symbol, 4)[:2], "2f2I")
                for lit, index, n, i in light_regions(self.file, n, i) if bool(lit) == led
                for row in self.file.rows(n, i, "886f")]

    def algorithm(self):
        name, file = "lsc34_ife", self.file
        symbol = file.first(name)
        out = {"tintless": TINTLESS, "tables": self.tables, "regions": self.regions(symbol)}
        flash = self.regions(symbol, True)
        if flash:
            out["flash"] = flash
        uses = {}
        for use, value in (("still", 1), ("video", 2)):
            for other in file.modules:
                if other.name == name and any(m.kind == 2 and m.value == value for m in [file.nodes[other.node]]):
                    count = len(self.tables)
                    regions = self.regions(other)
                    edges = [(r["index"], r["ct"]) for r in regions]
                    if edges != [(r["index"], r["ct"]) for r in out["regions"]]:
                        uses[use] = regions
                    else:
                        for key in list(self.tables)[count:]:
                            del self.tables[key]
                    break
        if uses:
            out["uses"] = uses
        reference = file.rows(*tail(file, symbol, 4)[2:], "886f")[0]
        out["reference"] = self.maps(reference[2:], 2)
        return out


# ----------------------------------------------------------------------------------------------------------------------
# Image processor (IPE) and raw processor for photos (BPS)
#
# The values of a region are in a structure of the library. The tables below give the names the IPA has for them, with
# the places in bytes: s = float of the region, i = integer of the stage in the head of the module, n = the same as a
# switch the other way round, e = switch in the head behind the first word, v = integer and f = float in the reserved
# part of the head.
# ----------------------------------------------------------------------------------------------------------------------

ANR = [
    ("radial", [("i", 0x7C, 1)]),
    ("lumaRadius", [("s", 0x218, 34)]),
    ("chromaRadius", [("s", 0x2A0, 34)]),
    ("centre", [("s", 0x20C, 2)]),
    ("horizontal", [("s", 0x214, 1)]),
    ("lumaValue", [("s", 0x54C, 17)]),
    ("lumaSlope", [("s", 0x590, 8)]),
    ("lumaLimit", [("s", 0x5B0, 2)]),
    ("lumaCbValue", [("s", 0x5E0, 17)]),
    ("lumaCbSlope", [("s", 0x624, 8)]),
    ("lumaCbLimit", [("s", 0x644, 2)]),
    ("lumaCrValue", [("s", 0x65C, 17)]),
    ("lumaCrSlope", [("s", 0x6A0, 8)]),
    ("lumaCrLimit", [("s", 0x6C0, 2)]),
    ("chromaValue", [("s", 0x6D8, 17)]),
    ("chromaSlope", [("s", 0x71C, 8)]),
    ("chromaLimit", [("s", 0x73C, 2)]),
    ("chromaCbValue", [("s", 0x74C, 17)]),
    ("chromaCbSlope", [("s", 0x790, 8)]),
    ("chromaCbLimit", [("s", 0x7B0, 2)]),
    ("chromaCrValue", [("s", 0x7C8, 17)]),
    ("chromaCrSlope", [("s", 0x80C, 8)]),
    ("chromaCrLimit", [("s", 0x82C, 2)]),
        ("lumaScale", [("s", 0x5B8, 6), ("s", 0x64C, 2), ("s", 0x6C8, 2), ("s", 0x5D0, 4), ("s", 0x654, 2), ("s",
        0x6D0, 2)]),
    ("chromaScale", [("s", 0x744, 2), ("s", 0x7B8, 2), ("s", 0x834, 2), ("s", 0x7C0, 2), ("s", 0x83C, 2)]),
    ("lumaGain", [("i", 0xC8, 1)]),
    ("chromaGain", [("i", 0xCC, 1)]),
    ("greyScale", [("s", 0x164, 2)]),
    ("lumaSize", [("s", 0x30, 1), ("s", 0x6C, 1)]),
    ("lumaShift", [("i", 0x44, 2)]),
    ("chromaSize", [("s", 0xA0, 1)]),
    ("listed", [("i", 0x40, 1)]),
    ("kernel", [("s", 0x38, 12)]),
    ("kernel2", [("s", 0x70, 12)]),
    ("lumaReference", [("s", 0xF4, 1)]),
    ("chromaReference", [("s", 0xF8, 1)]),
    ("greyLuma", [("s", 0x124, 3)]),
    ("greyChroma", [("s", 0x130, 3)]),
    ("greyFactor", [("s", 0x13C, 2)]),
    ("greyLevel", [("s", 0x15C, 2)]),
    ("greySlope", [("s", 0x16C, 2)]),
    ("greyBlend", [("s", 0x120, 1)]),
    ("greyFilter", [("i", 0x60, 1), ("i", 0x5C, 1)]),
    ("greyThreshold", [("s", 0x144, 3)]),
    ("greyLumaFactor", [("s", 0x150, 2)]),
    ("greyLumaMode", [("s", 0x158, 1)]),
    ("second", [("i", 0xC, 1)]),
    ("secondEdge", [("i", 0x64, 1)]),
    ("secondReference", [("i", 0x68, 1)]),
    ("secondMode", [("s", 0x18C, 1)]),
    ("secondShift", [("s", 0x190, 1)]),
    ("secondThreshold", [("s", 0x194, 4)]),
    ("edge", [("s", 0x174, 3)]),
    ("edge2", [("s", 0x180, 3)]),
    ("blend", [("i", 0xD0, 3)]),
    ("blendLuma", [("s", 0x844, 5)]),
    ("blendDetail", [("s", 0x68, 1)]),
    ("blendChroma", [("s", 0x858, 6)]),
    ("indications", [("i", 0x54, 2)]),
    ("indicationsLuma", [("s", 0x100, 4), ("s", 0xFC, 1)]),
    ("indicationsChroma", [("s", 0x114, 3), ("s", 0x110, 1)]),
    ("lumaLowpass", [("i", 0x6C, 2)]),
    ("lumaLowpassKernel", [("s", 0x1A4, 3)]),
    ("lumaLowpassRange", [("s", 0x1B0, 1)]),
    ("lumaLowpassLevel", [("s", 0x1B4, 2)]),
    ("lumaLowpassLevels", [("s", 0x1BC, 1)]),
    ("lumaLowpassWeight", [("s", 0x1C0, 2)]),
    ("lumaLowpassThreshold", [("s", 0x1C8, 1)]),
    ("lumaLowpassShare", [("s", 0x1CC, 2)]),
    ("lowpassKernel", [("s", 0x1DC, 1)]),
    ("lowpassThreshold", [("s", 0x1FC, 1)]),
    ("lowpass", [("s", 0x200, 1)]),

]
TF = [
    ("enabled", [("s", 0x4, 1)]),
    ("single", [("i", 0x8, 1)]),
    ("singleWeight", [("s", 0x444, 4)]),
    ("singleThreshold", [("s", 0x454, 4)]),
    ("ghost", [("n", 0xC, 2)]),
    ("smear", [("i", 0x44, 1)]),
    ("decide", [("i", 0x24, 2)]),
    ("noiseBy", [("i", 0x2C, 2)]),
    ("blendMode", [("i", 0x4, 1)]),
    ("sameWeights", [("s", 0x164, 1)]),
    ("invert", [("i", 0x4C, 1)]),
    ("reflect", [("i", 0x34, 2)]),
    ("indications", [("s", 0x3E4, 1)]),
    ("indicationsFirst", [("s", 0x3E8, 1)]),
    ("erode", [("s", 0x3EC, 1)]),
    ("dilate", [("s", 0x3F0, 1)]),
    ("confidence", [("s", 0x40C, 1)]),
    ("confidenceLoss", [("i", 0x48, 1)]),
    ("compare", [("s", 0x3DC, 2)]),
    ("smooth", [("s", 0x3D4, 2)]),
    ("dither", [("s", 0x1F8, 3)]),
    ("lumaNoise", [("s", 0x8, 17)]),
    ("lumaSlope", [("s", 0x4C, 8)]),
    ("lumaLimit", [("s", 0x6C, 2)]),
    ("cbNoise", [("s", 0x74, 17)]),
    ("cbSlope", [("s", 0xB8, 8)]),
    ("cbLimit", [("s", 0xD8, 2)]),
    ("crNoise", [("s", 0xE0, 17)]),
    ("crSlope", [("s", 0x124, 8)]),
    ("crLimit", [("s", 0x144, 2)]),
    ("chromaLimit", [("i", 0x18, 3)]),
    ("lumaLowOffset", [("s", 0x294, 9), ("s", 0x324, 1)]),
    ("lumaLowFactor", [("s", 0x2B8, 9), ("s", 0x328, 1)]),
    ("lumaHighOffset", [("s", 0x2DC, 9), ("s", 0x32C, 1)]),
    ("lumaHighFactor", [("s", 0x300, 9), ("s", 0x330, 1)]),
    ("chromaLowOffset", [("s", 0x334, 9), ("s", 0x3C4, 1)]),
    ("chromaLowFactor", [("s", 0x358, 9), ("s", 0x3C8, 1)]),
    ("chromaHighOffset", [("s", 0x37C, 9), ("s", 0x3CC, 1)]),
    ("chromaHighFactor", [("s", 0x3A0, 9), ("s", 0x3D0, 1)]),
    ("edge", [("s", 0x410, 1)]),
    ("edgeLowFactor", [("s", 0x414, 1), ("s", 0x424, 1)]),
    ("edgeHighFactor", [("s", 0x41C, 1), ("s", 0x42C, 1)]),
    ("edgeLowOffset", [("s", 0x418, 1), ("s", 0x428, 1)]),
    ("edgeHighOffset", [("s", 0x420, 1), ("s", 0x430, 1)]),
    ("lumaWeight", [("s", 0x168, 9), ("s", 0x1B0, 9)]),
    ("chromaWeight", [("s", 0x18C, 9), ("s", 0x1D4, 9)]),
    ("constantWeight", [("s", 0x434, 2)]),
    ("lumaReduced", [("s", 0x150, 1), ("s", 0x14C, 1), ("s", 0x154, 1)]),
    ("chromaReduced", [("s", 0x15C, 1), ("s", 0x158, 1), ("s", 0x160, 1)]),
    ("startWeight", [("s", 0x43C, 1)]),
    ("radial", [("i", 0x14, 1)]),
    ("centre", [("s", 0x284, 2)]),
    ("distance", [("s", 0x28C, 2)]),
    ("lumaRadius", [("s", 0x204, 16)]),
    ("chromaRadius", [("s", 0x244, 16)]),
    ("blocks", [("s", 0x3F4, 1)]),
    ("blockCount", [("s", 0x3F8, 2)]),
    ("blockThreshold", [("s", 0x400, 1)]),
    ("blockDeadZone", [("s", 0x404, 1)]),
]
ASF = [
    ("highPass", [("s", 0x0, 10)]),
    ("lowPass", [("s", 0x28, 10)]),
    ("activityFilter", [("s", 0x50, 6)]),
    ("coarseHighPass", [("s", 0x690, 6)]),
    ("coarseLowPass", [("s", 0x6A8, 6)]),
    ("coarseActivityFilter", [("s", 0x6C0, 6)]),
    ("activity", [("s", 0x68, 64), ("s", 0x6D8, 64)]),
    ("weight", [("s", 0x168, 64), ("s", 0x7D8, 64)]),
    ("threshold", [("s", 0x268, 64), ("s", 0x8D8, 64)]),
    ("gainPositive", [("s", 0x368, 64), ("s", 0x9D8, 64)]),
    ("gainNegative", [("s", 0x468, 64), ("s", 0xAD8, 64)]),
    ("gainWeight", [("s", 0x568, 64), ("s", 0xBD8, 64)]),
    ("clamp", [("s", 0x670, 2), ("s", 0xCD8, 2)]),
    ("clampShift", [("s", 0x678, 1), ("s", 0xCE0, 1)]),
    ("clampScale", [("s", 0x67C, 1), ("s", 0xCE4, 1)]),
    ("median", [("s", 0x680, 1), ("s", 0xCE8, 1)]),
    ("medianBlend", [("s", 0x684, 2)]),
    ("normalization", [("s", 0x68C, 1)]),
    ("totalMax", [("s", 0x668, 1)]),
    ("totalScale", [("s", 0x66C, 1)]),
    ("contrastPositive", [("s", 0xD48, 32)]),
    ("contrastNegative", [("s", 0xDC8, 32)]),
    ("chromaPositive", [("s", 0xED0, 32)]),
    ("chromaNegative", [("s", 0xF50, 32)]),
    ("edge", [("s", 0xD38, 4)]),
    ("radialGain", [("s", 0xCFC, 4)]),
    ("radialActivity", [("s", 0xCEC, 4)]),
    ("skinHue", [("s", 0xD0C, 2)]),
    ("skinLuma", [("s", 0xD14, 2)]),
    ("skinSaturation", [("s", 0xD1C, 4)]),
    ("skinTransition", [("s", 0xD2C, 3)]),
    ("skinGain", [("s", 0xE48, 17)]),
    ("skinActivity", [("s", 0xE8C, 17)]),
]
LTM = [
    ("level", [("s", 0x0, 65)]),
    ("contrast", [("s", 0x104, 65)]),
    ("contrastFactor", [("s", 0x294, 1)]),
    ("contrastScale", [("s", 0x208, 34)]),
    ("maxRatio", [("s", 0x290, 1)]),
]
PDPC = [
    ("phase", [("e", 0x4, 1)]),
    ("maxRatio", [("s", 0x0, 1)]),
    ("minRatio", [("s", 0x4, 1)]),
    ("keep", [("s", 0x8, 2)]),
    ("offset", [("s", 0x10, 2)]),
    ("phaseOffset", [("s", 0x18, 2)]),
    ("threshold", [("s", 0x20, 1)]),
    ("alongEdge", [("s", 0x24, 1)]),
    ("crossChannel", [("s", 0x28, 1)]),
    ("saturation", [("s", 0x2C, 1)]),
]
GIC = [
    ("imbalance", [("s", 0x0, 1)]),
    ("noise", [("s", 0x4, 1)]),
    ("curve", [("s", 0x8, 65)]),
    ("curveScale", [("s", 0x10C, 1)]),
    ("strength", [("s", 0x110, 1)]),
    ("max", [("s", 0x114, 1)]),
    ("noiseScale", [("s", 0x118, 4)]),
    ("noiseStrength", [("s", 0x128, 1)]),
    ("radius", [("f", 0x0, 7)]),
    ("radial", [("s", 0x12C, 7)]),
]
ABF = [
    ("crossPlane", [("v", 0x0, 1)]),
    ("darkDesaturate", [("v", 0x4, 1)]),
    ("darkSmooth", [("v", 0x8, 1)]),
    ("activityOn", [("v", 0xC, 1)]),
    ("minMax", [("e", 0x8, 1)]),
    ("directional", [("e", 0xC, 1)]),
    ("matchPattern", [("v", 0x10, 1)]),
    ("match", [("s", 0x10, 2)]),
    ("curve", [("s", 0x18, 65)]),
    ("softness", [("s", 0x174, 4)]),
    ("offset", [("s", 0x11C, 4)]),
    ("preserve", [("s", 0x184, 4)]),
    ("distance", [("s", 0x12C, 18)]),
    ("minMaxShift", [("s", 0x0, 2)]),
    ("minMaxOffset", [("s", 0x8, 1)]),
    ("minMaxBlack", [("s", 0xC, 1)]),
    ("radius", [("f", 0x14, 5)]),
    ("radialSoftness", [("s", 0x1D0, 5)]),
    ("radialPreserve", [("s", 0x1E4, 5)]),
    ("level", [("s", 0x194, 5)]),
    ("levelPreserve", [("s", 0x1A8, 10)]),
    ("activity", [("s", 0x278, 3)]),
    ("activityFactor", [("s", 0x1F8, 32)]),
    ("dark", [("s", 0x284, 4)]),
    ("darkFactor", [("s", 0x294, 42)]),
    ("edgeShift", [("s", 0x33C, 1)]),
    ("edgeCount", [("s", 0x340, 1)]),
    ("edgeThreshold", [("s", 0x344, 1)]),
    ("edgePreserve", [("s", 0x348, 1)]),
    ("edgeSoftness", [("s", 0x34C, 4)]),
]
HNR = [
    ("lumaOn", [("v", 0x0, 1)]),
    ("radialOn", [("v", 0x4, 1)]),
    ("chromaOn", [("v", 0x8, 1)]),
    ("skinOn", [("v", 0xC, 1)]),
    ("fineOn", [("v", 0x14, 1)]),
    ("lowpassOn", [("v", 0x18, 1)]),
    ("blendOn", [("e", 0x8, 1)]),
    ("blendChromaOn", [("v", 0x1C, 1)]),
    ("blendSkin", [("v", 0x20, 1)]),
    ("radius", [("f", 0x24, 7)]),
    ("radial", [("s", 0x88, 7)]),
    ("luma", [("s", 0x0, 33)]),
    ("lumaShift", [("s", 0x84, 1)]),
    ("chroma", [("s", 0xA4, 25)]),
    ("chromaLow", [("s", 0x108, 2)]),
    ("chromaGap", [("s", 0x110, 2)]),
    ("chromaGain", [("s", 0x118, 1)]),
    ("chromaScale", [("s", 0x11C, 1)]),
    ("fineThreshold", [("s", 0x120, 17)]),
    ("fineGain", [("s", 0x164, 17)]),
    ("fineLevel", [("s", 0x1A8, 17)]),
    ("fineShift", [("s", 0x1EC, 1)]),
    ("blend", [("s", 0x1F0, 33)]),
    ("blendShift", [("s", 0x274, 1)]),
    ("blendLimit", [("s", 0x2C8, 1)]),
    ("blendChroma", [("s", 0x2CC, 17)]),
    ("lowpassThreshold", [("s", 0x278, 2)]),
    ("lowpassShift", [("s", 0x280, 1)]),
    ("lowpass", [("s", 0x284, 17)]),
    ("skinHue", [("s", 0x310, 2)]),
    ("skinLuma", [("s", 0x318, 2)]),
    ("skinSaturation", [("s", 0x320, 4)]),
    ("skinTransition", [("s", 0x330, 3)]),
    ("skinGain", [("s", 0x344, 17)]),
    ("skinStrength", [("s", 0x388, 1)]),
]

# Levels of the regions from the outside, with the number of limits. None: there is only one region, a number: the only
# value of the IPA for this trigger, KEEP: a trigger of the IPA. "aec" is the exposure index and the gain.
KEEP = object()
LENS, ZOOM, HDR = ("lens", 2, None), ("zoom", 2, None), ("hdr", 4, None)
SCALE, COMPRESSION, AEC, CT = ("scale", 2, KEEP), ("compression", 2, KEEP), ("aec", 4, KEEP), ("ct", 2, KEEP)
SCALED = [LENS, ZOOM, SCALE, ("ife", 2, 1.0), COMPRESSION, HDR, AEC, CT]
COLOUR = [COMPRESSION, HDR, ("led", 1, None), AEC, CT]
LEVELS = {
    "anr10_ipe": SCALED, "tf10_ipe": SCALED, "asf30_ipe": [SCALE, COMPRESSION, HDR, AEC],
    "ltm13_ipe": [COMPRESSION, HDR, AEC], "tmc10_sw": [AEC], "pdpc20_bps": [COMPRESSION, HDR, AEC],
    "abf40_bps": [COMPRESSION, HDR, AEC], "gic30_bps": [HDR, AEC], "hnr10_bps": [SCALE, COMPRESSION, HDR, AEC],
    "lsc34_bps": [LENS, *COLOUR], "lsc34_ife": [LENS, *COLOUR], "cac22_ipe": [("compression", 2, None), AEC],
    "cc13_ipe": COLOUR, "gamma15_ipe": COLOUR, "gamma16_ife": COLOUR, "cv12_ipe": COLOUR, "tdl10_ipe": COLOUR,
}
# Size of the values of a region in bytes
SIZES = {
    "anr10_ipe": 4 * 0x870, "tf10_ipe": 4 * 0x464, "asf30_ipe": 0xFD8, "ltm13_ipe": 716, "tmc10_sw": 44,
    "pdpc20_bps": 0x30, "abf40_bps": 0x35C, "gic30_bps": 0x148, "hnr10_bps": 0x38C, "lsc34_bps": 3536, "lsc34_ife": 3536,
    "cac22_ipe": 20, "cc13_ipe": 48, "gamma15_ipe": 8, "gamma16_ife": 8, "cv12_ipe": 56, "tdl10_ipe": 3092,
}
# The places in the head are those of the structure in memory. It has got two more words at the start and a pointer
# behind each reference: (first word in the file, words to add)
HEADS = {
    "anr10_ipe": ((0, 2), (2, 3), (6, 4), (14, 5)), "tf10_ipe": ((0, 2), (1, 3), (5, 4), (13, 5), (15, 7)),
    "asf30_ipe": ((0, 2), (3, 3), (6, 4), (10, 5), (13, 7)), "ltm13_ipe": ((0, 2), (1, 3), (5, 4), (8, 5)),
    "tdl10_ipe": ((0, 2), (1, 3), (5, 4), (10, 5), (11, 6)), "pdpc20_bps": ((0, 2), (2, 3), (6, 4), (8, 5), (11, 7)),
    "gic30_bps": ((0, 2), (1, 3), (4, 4), (6, 5), (9, 7)), "abf40_bps": ((0, 2), (3, 3), (7, 4), (9, 5), (12, 7)),
    "hnr10_bps": ((0, 2), (2, 3), (5, 4), (9, 5), (12, 7)),
}
USES = ("preview", "still", "video")
# Photos of several images: the ones to blend and the result
MULTIPLE = {"blend": 4, "blended": 5}


def named(places, region, head=b"", reserved=0, stage=None):
    out = {}
    for name, parts in places:
        values = []
        for source, place, count in parts:
            if source == "s":
                values += floats(region, place, count)
            elif source == "f":
                values += floats(head, reserved + place, count)
            else:
                data, start = {"i": (stage, 0), "n": (stage, 0), "e": (head, 4), "v": (head, reserved)}[source]
                numbers = ints(data, start + place, count)
                values += [float(1 - x if source == "n" else x) for x in numbers]
        out[name] = shortest(values if len(values) > 1 else values[0])
    return out


class Processor:
    def __init__(self, file, sensor):
        self.file, self.sensor, self.modes = file, sensor, MODES[sensor]

    def module(self, name, mode, use):
        """use: 0 preview, 1 photo, 2 video, or one of MULTIPLE"""
        if use in MULTIPLE:
            return self.file.select(name, (1, mode), (2, 1), (3, 0), (4, MULTIPLE[use]))
        return self.file.select(name, (1, mode), (2, use))

    def usual(self, name):
        return self.module(name, next(iter(self.modes.values())), 0)

    def all(self, name):
        """The modules of all modes, each once"""
        found = {}
        for mode in self.modes.values():
            for use in range(3):
                symbol = self.module(name, mode, use)
                found[symbol.id] = symbol
        return list(found.values())

    def same(self, name, read):
        """What is the same in all modes"""
        found = [read(symbol) for symbol in self.all(name)]
        expect(all(x == found[0] for x in found), name + " depends on the mode")
        return found[0]

    def head(self, symbol):
        words = struct.unpack("<%dI" % (symbol.size // 4), self.file.bytes(symbol))
        parts, out = HEADS[symbol.name], []
        for (start, extra), end in zip(parts, [p[0] for p in parts[1:]] + [len(words)]):
            out += [0] * (start + extra - len(out)) + list(words[start:end])
        return struct.pack("<%dI" % len(out), *out)

    def on(self, symbol, word=0):
        return struct.unpack_from("<I", self.file.bytes(symbol), 4 * word)[0] == 1

    def regions(self, symbol, led=False):
        """[({trigger: limits}, values)]"""
        levels, size, out = LEVELS[symbol.name], SIZES[symbol.name], []

        def walk(count, number, depth, above):
            name, limits, only = levels[depth]
            last = depth == len(levels) - 1
            elements = self.file.rows(count, number, "%ds" % (4 * limits + (size if last else 8)))
            rows = []
            for (data,) in elements:
                if name == "led":
                    if (ints(data)[0] != 0) == led:
                        rows.append(([], data[4:]))
                else:
                    rows.append((floats(data, 0, limits), data[4 * limits :]))
            if only is None:
                if name == "led" and led and not rows:
                    return
                expect(len(rows) == 1, "%s has regions for %s" % (symbol.name, name))
            elif only is not KEEP:
                rows = [r for r in rows if r[0][0] <= only <= r[0][1]]
                expect(len(rows) == 1, "%s has no region for %s" % (symbol.name, name))
            for limit, data in rows:
                triggers = dict(above)
                if name == "aec":
                    triggers["index"], triggers["gain"] = limit[:2], limit[2:]
                elif only is KEEP and (len(rows) > 1 or name == "ct"):
                    triggers[name] = limit
                if last:
                    out.append((triggers, data))
                else:
                    walk(*struct.unpack("<2I", data), depth + 1, triggers)

        reference = tail(self.file, symbol, 4)[:2] if symbol.name.startswith("lsc34") else tail(self.file, symbol, 2)
        walk(*reference, 0, {})
        return out

    def table(self, name, read, trigger="index", differences=True, without=(), more=(), on=0):
        """The regions of a module, with "uses" and "sizes" where they differ. Values that are the same as in the region
        before in the file are left out."""
        last = [None]

        def changed(values, before):
            if before is None or not differences:
                return values
            return {k: v for k, v in values.items() if before.get(k) != v}

        def nest(rows, names):
            for i, key in enumerate(names):
                if key in rows[0][0]:
                    groups = []
                    for triggers, values in rows:
                        limit = tuple(triggers[key])
                        group = next((g for g in groups if g[0] == limit), None)
                        if not group:
                            group = (limit, [])
                            groups.append(group)
                        group[1].append((triggers, values))
                    return [{key: shortest(limit), "regions": nest(group, names[i + 1 :])} for limit, group in groups]
            out = []
            for triggers, values in rows:
                region = {trigger: shortest(triggers[trigger])}
                if "ct" in triggers:
                    region["ct"] = shortest(triggers["ct"])
                if isinstance(values, list):
                    region["stages"] = [
                        changed(v, last[0][i] if last[0] else values[i - 1] if i else None) or "{}"
                        for i, v in enumerate(values)]
                else:
                    region.update(changed(values, last[0]))
                last[0] = values
                out.append(region)
            return out

        def regions(symbol):
            if not self.on(symbol, on):
                return []
            return nest([(t, read(symbol, v)) for t, v in self.regions(symbol)], ("scale", "compression"))

        def modules(mode):
            return [self.module(name, mode, use) for use in (0, 1, 2, *more)]

        def of_mode(mode):
            found = modules(mode)
            out = {"regions": regions(found[0]) if 0 not in without else []}
            uses = {}
            for i in (1, 2):
                if found[i] is not found[0] or i in without or 0 in without:
                    uses[USES[i]] = regions(found[i]) if i not in without else []
            if uses:
                out["uses"] = uses
            for key, symbol in zip(more, found[3:]):
                if symbol is not found[1] or 1 in without:
                    out[key] = regions(symbol)
            return out

        usual, *others = self.modes.items()
        out = of_mode(usual[1])
        sizes = [{"size": list(size), **of_mode(mode)} for size, mode in others if modules(mode) != modules(usual[1])]
        if sizes:
            out["sizes"] = sizes
        return out

    # The blocks

    def noise(self, symbol, data):
        """Four stages, the radius tables of the full one are for all"""
        head, stages, size = self.head(symbol), {}, 0x870
        for i in range(4):
            stage = data[i * size : (i + 1) * size]
            stages[ints(stage)[0]] = stage
        expect(sorted(stages) == [0, 1, 2, 3], "stages of the noise reduction")
        out = []
        for i in range(4):
            reserved = head[0x54 + i * 0xE4 : 0x54 + (i + 1) * 0xE4]
            expect(floats(stages[i], 0x378, 3) == [128.0] * 3 and floats(stages[i], 0x1D4, 2) == [0.0] * 2 and
                   ints(reserved, 0x80)[0] == 1, "noise reduction")
            values = named(ANR, stages[i], stage=reserved)
            values.update({k: v for k, v in named(ANR[1:3], stages[0]).items()})
            out.append(values)
        return out

    def temporal(self, symbol, data):
        head = self.head(symbol)
        return [named(TF, data[i * 0x464 : (i + 1) * 0x464], stage=head[0x74 + i * 0x50 : 0x74 + (i + 1) * 0x50])
                for i in range(4)]

    def sharpening(self, symbol, data):
        head, values = self.head(symbol), named(ASF, data)
        switch = [ints(head, x)[0] for x in (0x80, 0x84, 0x8C, 0x10, 0x7C, 0xC, 0x88)]
        first = dict(zip(("layers", "contrast", "chroma", "align", "skin", "radial"), (switch[:2], *switch[2:])))
        return {**first, "radius": shortest(floats(head, 0x68, 4)), **values}

    def local_tone(self, symbol, data):
        expect(floats(data, 0x2A0, 2) == [1.0, 1.0], "local tone mapping of dark and bright regions")
        scale = floats(data, 0x2A8, 1)[0]
        out = named(LTM, data)
        out["contrastScale"] = shortest([single(x * scale) for x in floats(data, 0x208, 34)])
        return out

    def local_tone_setup(self, symbol):
        head = self.head(symbol)

        def get(place, count=1, read=ints):
            return [float(x) for x in read(head, 0x38 + place, count)]

        expect(get(0x18) == [1.0], "curve of the local tone mapping")
        weight = []
        for i in range(12):
            place = 4 * ((i & ~1) * 2 - (i & 1))
            weight += get(0x34 + place) + get(0x3C + place)
        return {k: shortest(v) for k, v in {
            "luma": get(0x20, 4, floats), "smooth": get(0x14)[0], "smoothMask": get(0x90, 6), "localContrast": get(0x10)[0],
            "contrastThreshold": get(0x2B0)[0], "weight": weight, "average": get(0xA8, 65),
            "averageScale": get(0x1AC, 65)}.items()}

    def compression(self, symbol, data):
        v = floats(data)
        expect(abs(v[0] + v[1] - 1) < 1e-6 and v[5] == 1, "shares of the compression")
        out = {"knee": shortest(v[4])}
        if v[6]:
            out["raise"] = shortest(v[6])
        out["localShare"] = shortest(v[0])
        return out

    def matrix(self, symbol, data):
        v = shortest(floats(data))
        return {"ccm": v[:9], "offset": v[9:]}

    def gamma(self, symbol, data):
        """The same curve for all channels, each behind its number"""
        count, number = struct.unpack("<2I", data)
        points = 65 if symbol.name == "gamma16_ife" else 257
        curves = [row[1:] for row in self.file.rows(count, number, "I%df" % points)]
        expect(all(c == curves[0] for c in curves), "gamma of the channels")
        return {"curve": shortest(curves[0])}

    def conversion(self, symbol, data):
        v = shortest(floats(data))
        return {"luma": v[:3], "lumaOffset": v[3], "chroma": v[4:12], "chromaOffset": v[12:]}

    def colours(self, symbol, data):
        v = shortest(floats(data))
        return {"hue": v[:384], "saturation": v[384:768], "ramp": v[768:772], "boundary": v[772]}

    def image(self):
        out = {}
        out["IpeNoiseReduction"] = self.table("anr10_ipe", self.noise, "gain", more=tuple(MULTIPLE))
        out["IpeNoiseReduction"]["preview"] = {"sensor": PREVIEW[self.sensor], "input": PREVIEW_INPUT}
        # imx376: the manufacturer runs the filter without the image before in a stream
        without = (0, 2) if self.sensor == "imx376" else ()
        out["IpeTemporalFilter"] = self.table("tf10_ipe", self.temporal, "gain", without=without, more=tuple(MULTIPLE))
        out["Sharpening"] = self.table("asf30_ipe", self.sharpening, "gain", more=("blended",))
        setup = self.same("ltm13_ipe", self.local_tone_setup)
        local = {"setup": setup, **self.table("ltm13_ipe", self.local_tone)}
        out["ToneMapping"] = {"local": local, **self.table("tmc10_sw", self.compression, differences=False),
                              "share": COMPRESSION_SHARE}

        out["Ccm"] = self.table("cc13_ipe", self.matrix, differences=False)
        symbol = self.usual("cc13_ipe")
        flash = [{"index": shortest(t["index"]), "ct": shortest(t["ct"]), **self.matrix(symbol, v)}
                 for t, v in self.regions(symbol, True)]
        if flash:
            out["Ccm"]["flash"] = flash
        out["Gamma"] = self.table("gamma15_ipe", self.gamma, differences=False)
        flat = self.same("gamma16_ife", lambda s: [self.gamma(s, v) for _, v in self.regions(s)])
        expect(all(f == flat[0] for f in flat), "gamma of the VFE")
        out["Gamma"]["flat"] = flat[0]
        out["ColorConversion"] = self.table("cv12_ipe", self.conversion)
        symbol = self.usual("tdl10_ipe")
        if self.on(symbol):
            head = self.head(symbol)
            v = shortest(floats(head, 0x4C, 43))
            shifts = ints(head, 0x4C + 0xAC, 2)
            out["ColorTable"] = {**self.table("tdl10_ipe", self.colours), "setup": {
                "hueKnee": v[:25], "saturationKnee": v[25:41], "luma": v[41:43], "hueShift": shifts[0],
                "saturationShift": shifts[1]}}
        fringe = self.same("cac22_ipe", self.regions)
        expect(len(fringe) == 1, "chromatic aberration")
        if self.on(self.usual("cac22_ipe")):
            data = fringe[0][1]
            out["ChromaticAberration"] = {
                **dict(zip(("luma", "chroma", "flatness", "saturation"), shortest(floats(data, 4, 4)))),
                "second": ints(data)[0]}
        return out

    def photo(self, shading, maps):
        """The BPS, for photos only"""
        out = {}
        for name, algorithm, places, reserved, more in (
                ("pdpc20_bps", "BpsDefectPixels", PDPC, 0, ("blend",)),
                ("gic30_bps", "BpsGreenImbalance", GIC, 0x58, ("blend",)),
                ("abf40_bps", "BpsBayerNoiseReduction", ABF, 0x64, ("blend",)),
                ("hnr10_bps", "BpsNoiseReduction", HNR, 0x64, tuple(MULTIPLE))):

            def read(symbol, data):
                head = self.head(symbol)
                if name == "pdpc20_bps":
                    expect(ints(head, 0xC)[0] == 1, "defects in the BPS")
                if name == "abf40_bps":
                    expect(ints(head, 8)[0] == 1 or sum(ints(head, 0xC, 2)) == 0, "noise reduction of the BPS")
                return named(places, data, head, reserved)

            # The first switch of pdpc20 is for the phase pixels, the defects have got the second one
            out[algorithm] = self.table(name, read, "gain", without=(0, 2), more=more, on=int(name == "pdpc20_bps"))

        def regions(name):
            return self.table(name, lambda _, data: maps.known(data), differences=False, without=(0, 2))

        photo = regions("lsc34_bps")
        if photo != regions("lsc34_ife"):
            shading["bps"] = photo
        return out


# ----------------------------------------------------------------------------------------------------------------------
# Output
# ----------------------------------------------------------------------------------------------------------------------


def model(file, sensor):
    """All algorithms in the order of the file"""
    maps = Shading(file)
    out = raw_image(file, sensor)
    out["Agc"] = exposure(file, sensor)
    out["Photos"] = PHOTOS
    processor = Processor(file, sensor)
    image = processor.image()
    out["ToneMapping"] = image.pop("ToneMapping")
    out["LensShading"] = maps.algorithm()
    out["Awb"] = white_balance(file, sensor)
    out["Ccm"], out["Gamma"] = image.pop("Ccm"), image.pop("Gamma")
    if sensor in FLASH:
        # The cameras with a lens that moves are the same ones
        out["Af"] = focus(file, sensor)
    out.update(image)
    out.update(processor.photo(out["LensShading"], maps))
    return out


def flat(value):
    return not isinstance(value, dict) and (not isinstance(value, (list, tuple)) or all(flat(x) for x in value))


def inline(value):
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return "%.9g" % value
    return "[" + ", ".join([inline(x) for x in value]) + "]"


def lines(value, indent, out):
    """YAML with lists of numbers in one line"""
    space = "  " * indent
    if isinstance(value, dict):
        for key, x in value.items():
            if flat(x):
                out.append("%s%s: %s\n" % (space, key, inline(x)))
            else:
                out.append("%s%s:\n" % (space, key))
                lines(x, indent + 1, out)
    else:
        for x in value:
            if flat(x):
                out.append("%s- %s\n" % (space, inline(x)))
            else:
                start = len(out)
                lines(x, indent + 1, out)
                out[start] = space + "- " + out[start][len(space) + 2 :]


def tuning(mark, algorithms):
    out = [MARK % mark + "\n%YAML 1.1\n---\nversion: ", "%d\nalgorithms:\n" % FORMAT]
    lines([{name: values} for name, values in algorithms.items()], 1, out)
    return "".join(out) + "...\n"


def replace(path, content):
    folder, name = os.path.split(path)
    temporary = os.path.join(folder, ".%s.new" % name)
    try:
        with open(temporary, "wb") as f:
            f.write(content)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            os.fsync(f.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def output_path(folder, sensor):
    return os.path.join(folder, sensor + "-model.yaml")


def find(folder, names):
    """The places of the original files, anywhere below the folder"""
    found = {name: [] for name in names}
    for place, folders, files in os.walk(folder):
        folders.sort()
        for name in found.keys() & set(files):
            found[name].append(os.path.join(place, name))
    return found


def read_known(name, checksum, paths):
    if not paths:
        raise Unusable("%s not found" % name)
    for path in paths:
        with open(path, "rb") as f:
            data = f.read()
        if hashlib.sha256(data).hexdigest() == checksum:
            return data
    raise Unusable("%s is of another version, it has to be checked first" % paths[0])


def update(path, content):
    """Returns whether something has been written"""
    try:
        with open(path, "rb") as f:
            if f.read() == content:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    replace(path, content)
    return True


def export(sensor, found, path):
    name, checksum = SOURCES[sensor]
    data = read_known(name, checksum, found[name])
    try:
        content = tuning((EXPORT, checksum), model(Container(data), sensor))
    except Unusable:
        raise
    except Exception as e:
        raise Unusable("unexpected content: %r" % e) from e
    return update(path, content.encode())


def stabiliser(data, place):
    """Each part follows its address and size, big endian"""
    content = b""
    for address, size in STABILISER_PARTS:
        values = struct.unpack_from("<%dI" % size, data, place)
        expect(max(values) < 0x100, "program of the image stabiliser")
        content += struct.pack(">2H", address, size) + bytes(values)
        place += 4 * size
    return content


def export_stabiliser(found, path):
    errors = []
    for name, checksum, place in STABILISER_SOURCES:
        try:
            data = read_known(name, checksum, found[name])
        except (Unusable, OSError) as e:
            errors.append(str(e))
            continue
        return update(path, stabiliser(data, place))
    raise Unusable("; ".join(errors))


def main(args):
    if len(args) not in (2, 3) or args[0].startswith("-"):
        print(__doc__, file=sys.stderr)
        return 2
    if not os.path.isdir(args[0]):
        print("no folder: " + args[0], file=sys.stderr)
        return 2
    names = [name for name, _ in SOURCES.values()]
    if args[2:]:
        names += [name for name, _, _ in STABILISER_SOURCES]
    found = find(args[0], names)
    work = [(output_path(args[1], sensor), lambda path, sensor=sensor: export(sensor, found, path)) for sensor in SOURCES]
    if args[2:]:
        work.append((os.path.join(args[2], STABILISER), lambda path: export_stabiliser(found, path)))
    failed = 0
    for output, make in work:
        try:
            print("%s %s" % (output, "written" if make(output) else "is up to date"))
        except (Unusable, OSError, MemoryError) as e:
            print("%s not written: %s" % (output, e), file=sys.stderr)
            failed = 1
    return failed


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
