#!/usr/bin/env python3
"""Extract GTA San Andreas RenderWare DFF files and export OBJ or STL.

The raw parser is dependency-free.  Optional voxel mode uses NumPy.  The first version understands the
non-native RenderWare geometry used by the PC San Andreas assets, plus the
GTA IMG v2 archive format.  It is aimed at getting geometry out reliably;
print-specific mesh repair is a separate stage.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import struct
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen


SECTOR_SIZE = 2048
MAX_REMOTE_DFF_BYTES = 256 * 1024 * 1024


class DffError(RuntimeError):
    """Raised when a RenderWare stream cannot be interpreted safely."""


class ImgError(RuntimeError):
    """Raised when a GTA IMG archive is invalid or cannot be read."""


@dataclass(frozen=True)
class ImgEntry:
    name: str
    offset_sector: int
    size_sector: int

    @property
    def offset(self) -> int:
        return self.offset_sector * SECTOR_SIZE

    @property
    def size(self) -> int:
        return self.size_sector * SECTOR_SIZE


class ImgArchive:
    """Reader for the embedded-directory VER2 IMG format used by GTA SA."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.entries: list[ImgEntry] = []
        self._entries_by_name: dict[str, ImgEntry] = {}
        self._entries_by_stem: dict[str, ImgEntry] = {}
        self._read_directory()

    def _read_directory(self) -> None:
        try:
            with self.path.open("rb") as stream:
                header = stream.read(16)
                if len(header) < 16 or header[:4] != b"VER2":
                    raise ImgError(f"not a GTA IMG VER2 archive: {self.path}")

                count = struct.unpack_from("<I", header, 4)[0]
                directory_size = count * 32
                directory = stream.read(directory_size)
        except OSError as exc:
            raise ImgError(f"cannot read IMG archive {self.path}: {exc}") from exc

        if len(directory) != directory_size:
            raise ImgError(
                f"truncated IMG directory in {self.path}: "
                f"expected {directory_size} bytes, got {len(directory)}"
            )

        for index in range(count):
            record = directory[index * 32 : (index + 1) * 32]
            raw_name = record[:24].split(b"\0", 1)[0]
            name = raw_name.decode("ascii", errors="replace")
            offset_sector, size_sector = struct.unpack_from("<II", record, 24)
            entry = ImgEntry(name, offset_sector, size_sector)
            self.entries.append(entry)
            self._entries_by_name.setdefault(name.casefold(), entry)
            self._entries_by_stem.setdefault(Path(name).stem.casefold(), entry)

    def find(self, name: str) -> ImgEntry | None:
        """Find an entry by case-insensitive filename or stem."""

        wanted = Path(name).name.lower()
        if not wanted.endswith(".dff"):
            wanted += ".dff"

        entry = self._entries_by_name.get(wanted.casefold())
        if entry is not None:
            return entry
        return self._entries_by_stem.get(Path(wanted).stem.casefold())

    def read_entry(self, entry: ImgEntry) -> bytes:
        try:
            with self.path.open("rb") as stream:
                stream.seek(entry.offset)
                data = stream.read(entry.size)
        except OSError as exc:
            raise ImgError(f"cannot read {entry.name} from {self.path}: {exc}") from exc

        if len(data) != entry.size:
            raise ImgError(
                f"truncated IMG entry {entry.name}: "
                f"expected {entry.size} bytes, got {len(data)}"
            )
        return data

    def read_name(self, name: str) -> tuple[ImgEntry, bytes]:
        entry = self.find(name)
        if entry is None:
            raise ImgError(f"{name!r} was not found in {self.path}")
        return entry, self.read_entry(entry)


Vec3 = tuple[float, float, float]
Face = tuple[int, int, int]


@dataclass(frozen=True)
class RwChunk:
    type: int
    size: int
    version: int
    payload_start: int
    end: int


RW_TYPES = {
    1: "STRUCT",
    3: "EXTENSION",
    8: "MATERIAL_LIST",
    14: "FRAME_LIST",
    15: "GEOMETRY",
    16: "CLUMP",
    20: "ATOMIC",
    26: "GEOMETRY_LIST",
    270: "BONE_PLG",
    278: "SKIN_PLG",
    287: "USER_DATA_PLG",
    288: "MATERIAL_EFFECTS_PLG",
    1294: "BIN_MESH_PLG",
    1296: "NATIVE_DATA_PLG",
    39056126: "FRAME_NAME",
}


def chunk_name(chunk_type: int) -> str:
    return RW_TYPES.get(chunk_type, f"TYPE_{chunk_type}")


def read_chunk(data: bytes, offset: int, limit: int) -> RwChunk:
    if offset < 0 or offset + 12 > limit or offset + 12 > len(data):
        raise DffError(f"truncated RenderWare chunk header at 0x{offset:x}")

    chunk_type, size, version = struct.unpack_from("<III", data, offset)
    payload_start = offset + 12
    end = payload_start + size
    if end > limit or end > len(data):
        raise DffError(
            f"chunk {chunk_name(chunk_type)} at 0x{offset:x} exceeds its parent "
            f"(end 0x{end:x}, limit 0x{limit:x})"
        )
    return RwChunk(chunk_type, size, version, payload_start, end)


def iter_chunks(data: bytes, start: int, end: int) -> Iterator[RwChunk]:
    position = start
    while position < end:
        chunk = read_chunk(data, position, end)
        yield chunk
        position = chunk.end


def rw_version(library_id: int) -> int:
    """Decode RenderWare's packed library ID into a comparable version."""

    if library_id & 0xFFFF0000:
        return (
            ((library_id >> 14) & 0x3FF00)
            + 0x30000
            | ((library_id >> 16) & 0x3F)
        )
    return library_id << 8


def unpack_vec3(data: bytes, offset: int) -> Vec3:
    return struct.unpack_from("<3f", data, offset)


@dataclass
class Geometry:
    flags: int
    vertex_count: int
    triangle_count: int
    vertices: list[Vec3] = field(default_factory=list)
    triangles: list[Face] = field(default_factory=list)
    native: bool = False
    bin_triangles: list[Face] = field(default_factory=list)


@dataclass
class Frame:
    right: Vec3
    up: Vec3
    at: Vec3
    position: Vec3
    parent: int
    name: str = ""


def is_non_render_frame(name: str) -> bool:
    lowered = name.casefold()
    return "_vlo" in lowered or "_dam" in lowered


@dataclass
class Atomic:
    frame: int = 0
    geometry: int | None = None


@dataclass
class Clump:
    frames: list[Frame] = field(default_factory=list)
    geometries: list[Geometry] = field(default_factory=list)
    atomics: list[Atomic] = field(default_factory=list)


MAX_VERTICES = 2_000_000
MAX_TRIANGLES = 4_000_000


def _checked_count(value: int, label: str, maximum: int) -> int:
    if value > maximum:
        raise DffError(f"unreasonable {label} count: {value}")
    return value


def _ensure(payload: bytes, position: int, amount: int, label: str) -> None:
    if position < 0 or position + amount > len(payload):
        raise DffError(
            f"truncated {label}: need {amount} bytes at 0x{position:x}, "
            f"payload has {len(payload)} bytes"
        )


def _geometry_uv_count(flags: int) -> int:
    count = (flags >> 16) & 0xFF
    if count:
        return count
    if flags & 0x80:
        return 2
    if flags & 0x04:
        return 1
    return 0


def parse_bin_mesh(payload: bytes) -> list[Face]:
    """Read the optional Bin Mesh PLG triangle split.

    It is primarily a fallback for geometry streams that omit usable face
    data from their ordinary geometry struct.  Material assignments are not
    needed for STL, so only the triangle indices are returned.
    """

    _ensure(payload, 0, 12, "Bin Mesh header")
    strip_flag, mesh_count, total_indices = struct.unpack_from("<III", payload, 0)
    _checked_count(mesh_count, "mesh", MAX_TRIANGLES)
    _checked_count(total_indices, "index", MAX_TRIANGLES * 3)

    position = 12
    headers: list[tuple[int, int]] = []
    for _ in range(mesh_count):
        _ensure(payload, position, 8, "Bin Mesh split header")
        index_count, material = struct.unpack_from("<II", payload, position)
        position += 8
        headers.append((index_count, material))

    remaining = len(payload) - position
    if remaining >= total_indices * 4 and remaining != total_indices * 2:
        index_stride = 4
    else:
        index_stride = 2

    if remaining < total_indices * index_stride:
        raise DffError("truncated Bin Mesh index data")

    result: list[Face] = []
    for index_count, _material in headers:
        indices: list[int] = []
        for _ in range(index_count):
            _ensure(payload, position, index_stride, "Bin Mesh index")
            indices.append(struct.unpack_from("<H", payload, position)[0])
            position += index_stride

        if strip_flag == 1:
            for index in range(2, len(indices)):
                a, b, c = indices[index - 2 : index + 1]
                if a == b or b == c or a == c:
                    continue
                result.append((b, a, c) if index % 2 == 0 else (a, b, c))
        else:
            for index in range(0, len(indices) - 2, 3):
                a, b, c = indices[index : index + 3]
                if a != b and b != c and a != c:
                    result.append((b, a, c))
    return result


def parse_geometry(data: bytes, geometry_chunk: RwChunk) -> Geometry:
    children = list(iter_chunks(data, geometry_chunk.payload_start, geometry_chunk.end))
    struct_chunk = next((item for item in children if item.type == 1), None)
    if struct_chunk is None:
        raise DffError("Geometry chunk has no Struct child")

    payload = data[struct_chunk.payload_start : struct_chunk.end]
    _ensure(payload, 0, 16, "geometry header")
    flags, triangle_count, vertex_count, _morph_target_count = struct.unpack_from(
        "<4I", payload, 0
    )
    triangle_count = _checked_count(triangle_count, "triangle", MAX_TRIANGLES)
    vertex_count = _checked_count(vertex_count, "vertex", MAX_VERTICES)
    geometry = Geometry(
        flags=flags,
        vertex_count=vertex_count,
        triangle_count=triangle_count,
        native=bool(flags & 0x01000000),
    )

    if geometry.native:
        # Native platform buffers live in a later plugin and differ between
        # D3D, PS2, Xbox, etc.  Keep the geometry visible in diagnostics and
        # let the caller report it cleanly rather than misreading bytes.
        return geometry

    position = 16
    if rw_version(geometry_chunk.version) < 0x34000:
        _ensure(payload, position, 12, "legacy geometry surface properties")
        position += 12

    if flags & 0x08:  # prelit colours
        _ensure(payload, position, vertex_count * 4, "prelit colours")
        position += vertex_count * 4

    uv_count = _geometry_uv_count(flags)
    _ensure(payload, position, uv_count * vertex_count * 8, "texture coordinates")
    position += uv_count * vertex_count * 8

    _ensure(payload, position, triangle_count * 8, "geometry triangles")
    for _ in range(triangle_count):
        first, second, _material, third = struct.unpack_from("<4H", payload, position)
        # RenderWare stores the first two indices in reverse order in this
        # record.  This matches the convention used by existing RW readers.
        geometry.triangles.append((second, first, third))
        position += 8

    _ensure(payload, position, 24, "morph target header")
    position += 16  # bounding sphere
    has_vertices, has_normals = struct.unpack_from("<2I", payload, position)
    position += 8

    if has_vertices:
        _ensure(payload, position, vertex_count * 12, "vertices")
        geometry.vertices = [
            unpack_vec3(payload, position + index * 12) for index in range(vertex_count)
        ]
        position += vertex_count * 12

    if has_normals:
        _ensure(payload, position, vertex_count * 12, "normals")

    for child in children:
        if child.type == 3:
            _read_geometry_extensions(data, child, geometry)
    return geometry


def _read_geometry_extensions(data: bytes, extension: RwChunk, geometry: Geometry) -> None:
    for child in iter_chunks(data, extension.payload_start, extension.end):
        if child.type == 1294:
            # Some PC models contain a Bin Mesh header whose aggregate index
            # count is inconsistent with the per-material split counts.  The
            # ordinary geometry triangle list is authoritative for this
            # exporter, so keep parsing it if the optional split cannot be
            # consumed safely.
            try:
                geometry.bin_triangles = parse_bin_mesh(
                    data[child.payload_start : child.end]
                )
            except DffError:
                geometry.bin_triangles = []
        elif child.type == 3:
            _read_geometry_extensions(data, child, geometry)


def parse_frame_list(data: bytes, frame_chunk: RwChunk) -> list[Frame]:
    children = list(iter_chunks(data, frame_chunk.payload_start, frame_chunk.end))
    struct_chunk = next((item for item in children if item.type == 1), None)
    if struct_chunk is None:
        raise DffError("Frame List chunk has no Struct child")

    payload = data[struct_chunk.payload_start : struct_chunk.end]
    _ensure(payload, 0, 4, "frame count")
    count = _checked_count(struct.unpack_from("<I", payload, 0)[0], "frame", MAX_VERTICES)
    position = 4
    frames: list[Frame] = []
    for _ in range(count):
        _ensure(payload, position, 56, "frame")
        right = unpack_vec3(payload, position)
        up = unpack_vec3(payload, position + 12)
        at = unpack_vec3(payload, position + 24)
        frame_position = unpack_vec3(payload, position + 36)
        parent = struct.unpack_from("<i", payload, position + 48)[0]
        frames.append(Frame(right, up, at, frame_position, parent))
        position += 56
    extensions = [child for child in children if child.type == 3]
    for frame, extension in zip(frames, extensions):
        for child in iter_chunks(data, extension.payload_start, extension.end):
            if child.type == 39056126:
                raw_name = data[child.payload_start : child.end]
                frame.name = raw_name.split(b"\0", 1)[0].decode("utf-8", errors="replace")
                break
    return frames


def parse_geometry_list(data: bytes, geometry_list_chunk: RwChunk) -> list[Geometry]:
    children = list(
        iter_chunks(data, geometry_list_chunk.payload_start, geometry_list_chunk.end)
    )
    struct_chunk = next((item for item in children if item.type == 1), None)
    if struct_chunk is None:
        raise DffError("Geometry List chunk has no Struct child")
    payload = data[struct_chunk.payload_start : struct_chunk.end]
    _ensure(payload, 0, 4, "geometry count")
    count = _checked_count(
        struct.unpack_from("<I", payload, 0)[0], "geometry", MAX_TRIANGLES
    )
    geometries: list[Geometry] = []
    for child in children:
        if child.type == 15 and len(geometries) < count:
            geometries.append(parse_geometry(data, child))
    if len(geometries) != count:
        raise DffError(
            f"Geometry List declares {count} geometries but contains {len(geometries)}"
        )
    return geometries


def parse_atomic(data: bytes, atomic_chunk: RwChunk, clump: Clump) -> Atomic:
    atomic = Atomic()
    for child in iter_chunks(data, atomic_chunk.payload_start, atomic_chunk.end):
        if child.type == 1:
            payload = data[child.payload_start : child.end]
            if len(payload) >= 16:
                atomic.frame, atomic.geometry, _flags, _unused = struct.unpack_from(
                    "<4I", payload, 0
                )
            elif len(payload) >= 12:
                atomic.frame, _flags, _unused = struct.unpack_from("<3I", payload, 0)
        elif child.type == 15:
            clump.geometries.append(parse_geometry(data, child))
            atomic.geometry = len(clump.geometries) - 1
    return atomic


def parse_clump(data: bytes, clump_chunk: RwChunk) -> Clump:
    clump = Clump()
    for child in iter_chunks(data, clump_chunk.payload_start, clump_chunk.end):
        if child.type == 14:
            clump.frames = parse_frame_list(data, child)
        elif child.type == 26:
            clump.geometries = parse_geometry_list(data, child)
        elif child.type == 20:
            clump.atomics.append(parse_atomic(data, child, clump))
    return clump


def parse_dff(data: bytes) -> list[Clump]:
    """Parse all top-level clumps in a RenderWare DFF stream."""

    if len(data) < 12:
        raise DffError("DFF is too small to contain a RenderWare chunk")

    clumps: list[Clump] = []
    position = 0
    while position + 12 <= len(data):
        # IMG entries are sector padded.  Do not interpret the zero padding as
        # thousands of empty chunks after the actual DFF root.
        if data[position : position + 12] == b"\0" * 12:
            break
        root = read_chunk(data, position, len(data))
        if root.type == 16:
            clumps.append(parse_clump(data, root))
        elif root.type == 20:
            clump = Clump()
            clump.atomics.append(parse_atomic(data, root, clump))
            clumps.append(clump)
        position = root.end
    if not clumps:
        raise DffError("DFF does not contain a Clump or Atomic root")
    return clumps


@dataclass(frozen=True)
class Transform:
    matrix: tuple[tuple[float, float, float], ...]
    translation: Vec3

    def apply(self, point: Vec3) -> Vec3:
        matrix = self.matrix
        x, y, z = point
        return (
            matrix[0][0] * x + matrix[0][1] * y + matrix[0][2] * z + self.translation[0],
            matrix[1][0] * x + matrix[1][1] * y + matrix[1][2] * z + self.translation[1],
            matrix[2][0] * x + matrix[2][1] * y + matrix[2][2] * z + self.translation[2],
        )


IDENTITY = Transform(
    ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    (0.0, 0.0, 0.0),
)


def frame_transform(frames: Sequence[Frame], index: int) -> Transform:
    cache: dict[int, Transform] = {}
    visiting: set[int] = set()

    def make(frame_index: int) -> Transform:
        if frame_index in cache:
            return cache[frame_index]
        if frame_index in visiting:
            raise DffError("cycle in frame hierarchy")
        if frame_index < 0 or frame_index >= len(frames):
            return IDENTITY

        visiting.add(frame_index)
        frame = frames[frame_index]
        local = Transform(
            (
                (frame.right[0], frame.up[0], frame.at[0]),
                (frame.right[1], frame.up[1], frame.at[1]),
                (frame.right[2], frame.up[2], frame.at[2]),
            ),
            frame.position,
        )
        if frame.parent >= 0:
            parent = make(frame.parent)
            a = parent.matrix
            b = local.matrix
            matrix = tuple(
                tuple(sum(a[row][k] * b[k][column] for k in range(3)) for column in range(3))
                for row in range(3)
            )
            translation = parent.apply(local.translation)
            result = Transform(matrix, translation)
        else:
            result = local
        visiting.remove(frame_index)
        cache[frame_index] = result
        return result

    return make(index)


@dataclass
class Mesh:
    vertices: list[Vec3] = field(default_factory=list)
    faces: list[Face] = field(default_factory=list)


def build_mesh(clumps: Sequence[Clump]) -> tuple[Mesh, list[str]]:
    mesh = Mesh()
    warnings: list[str] = []
    skipped_low_detail = 0
    skipped_damaged = 0

    for clump_index, clump in enumerate(clumps):
        if clump.atomics:
            uses = [
                (atomic.geometry, atomic.frame)
                for atomic in clump.atomics
                if atomic.geometry is not None
            ]
        else:
            uses = [(index, -1) for index in range(len(clump.geometries))]

        wheel_source_uses = [
            (atomic.geometry, atomic.frame)
            for atomic in clump.atomics
            if atomic.geometry is not None
            and 0 <= atomic.frame < len(clump.frames)
            and clump.frames[atomic.frame].name.casefold() == "wheel"
        ]
        wheel_dummy_frames = [
            index
            for index, frame in enumerate(clump.frames)
            if frame.name.casefold().startswith("wheel_")
            and frame.name.casefold().endswith("_dummy")
        ]
        bogie_source_uses = [
            (atomic.geometry, atomic.frame)
            for atomic in clump.atomics
            if atomic.geometry is not None
            and 0 <= atomic.frame < len(clump.frames)
            and clump.frames[atomic.frame].name.casefold() == "bogie_front"
        ]
        bogie_rear_frames = [
            index
            for index, frame in enumerate(clump.frames)
            if frame.name.casefold() == "bogie_rear"
            and not any(atomic.frame == index for atomic in clump.atomics)
        ]
        wheel_source_keys = set(wheel_source_uses)

        def append_geometry(geometry: Geometry, transform: Transform) -> None:
            vertex_offset = len(mesh.vertices)
            mesh.vertices.extend(transform.apply(vertex) for vertex in geometry.vertices)
            faces = geometry.triangles or geometry.bin_triangles
            for a, b, c in faces:
                if (
                    0 <= a < len(geometry.vertices)
                    and 0 <= b < len(geometry.vertices)
                    and 0 <= c < len(geometry.vertices)
                ):
                    mesh.faces.append((vertex_offset + a, vertex_offset + b, vertex_offset + c))

        for geometry_index, frame_index in uses:
            if geometry_index is None or geometry_index >= len(clump.geometries):
                warnings.append(
                    f"clump {clump_index}: atomic references missing geometry "
                    f"{geometry_index}"
                )
                continue
            if 0 <= frame_index < len(clump.frames):
                frame_name = clump.frames[frame_index].name
                if is_non_render_frame(frame_name):
                    if "_dam" in frame_name.casefold():
                        skipped_damaged += 1
                    else:
                        skipped_low_detail += 1
                    continue
            if (geometry_index, frame_index) in wheel_source_keys and wheel_dummy_frames:
                continue
            geometry = clump.geometries[geometry_index]
            if geometry.native:
                warnings.append(
                    f"clump {clump_index}, geometry {geometry_index}: native geometry "
                    "was skipped (platform-specific buffer)"
                )
                continue
            if not geometry.vertices:
                warnings.append(
                    f"clump {clump_index}, geometry {geometry_index}: has no vertices"
                )
                continue

            transform = frame_transform(clump.frames, frame_index) if frame_index >= 0 else IDENTITY
            append_geometry(geometry, transform)

        bogie_instances = 0
        for geometry_index, _source_frame_index in bogie_source_uses:
            if geometry_index is None or geometry_index >= len(clump.geometries):
                continue
            geometry = clump.geometries[geometry_index]
            if geometry.native or not geometry.vertices:
                continue
            for target_frame_index in bogie_rear_frames:
                append_geometry(geometry, frame_transform(clump.frames, target_frame_index))
                bogie_instances += 1
        if bogie_instances > 0:
            warnings.append(
                f"clump {clump_index}: instanced bogie geometry at "
                f"{bogie_instances} rear dummy frame(s)"
            )

        wheel_instances = 0
        for geometry_index, source_frame_index in wheel_source_uses:
            if geometry_index is None or geometry_index >= len(clump.geometries):
                continue
            geometry = clump.geometries[geometry_index]
            if geometry.native or not geometry.vertices:
                continue
            targets = wheel_dummy_frames or [source_frame_index]
            local_wheel = (
                Transform(
                    (
                        (clump.frames[source_frame_index].right[0], clump.frames[source_frame_index].up[0], clump.frames[source_frame_index].at[0]),
                        (clump.frames[source_frame_index].right[1], clump.frames[source_frame_index].up[1], clump.frames[source_frame_index].at[1]),
                        (clump.frames[source_frame_index].right[2], clump.frames[source_frame_index].up[2], clump.frames[source_frame_index].at[2]),
                    ),
                    clump.frames[source_frame_index].position,
                )
                if 0 <= source_frame_index < len(clump.frames)
                else IDENTITY
            )
            for target_frame_index in targets:
                target_transform = frame_transform(clump.frames, target_frame_index)
                wheel_transform = compose_transforms(target_transform, local_wheel)
                if wheel_transform.translation[0] < 0:
                    wheel_transform = compose_transforms(
                        wheel_transform,
                        Transform(
                            ((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, -1.0)),
                            (0.0, 0.0, 0.0),
                        ),
                    )
                append_geometry(geometry, wheel_transform)
                wheel_instances += 1
        if wheel_instances > 1:
            warnings.append(
                f"clump {clump_index}: instanced wheel geometry at "
                f"{wheel_instances} wheel dummy frames"
            )
    if skipped_damaged:
        warnings.append(f"skipped {skipped_damaged} damaged DFF frame(s)")
    if skipped_low_detail:
        warnings.append(f"skipped {skipped_low_detail} low-detail DFF frame(s)")
    return mesh, warnings


@dataclass(frozen=True)
class ModelJsonGeometry:
    face_type: str
    vertices: list[Vec3]
    texture_indices: list[list[int]]


@dataclass(frozen=True)
class ModelJsonFrame:
    frame: int
    parent: int
    matrix: tuple[tuple[float, float, float, float], ...]
    geometry: ModelJsonGeometry | None
    name: str
    damaged: bool


def _json_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DffError(f"JSON field {label} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise DffError(f"JSON field {label} must be finite")
    return result


def _json_integer(value: Any, label: str) -> int:
    result = _json_number(value, label)
    if not result.is_integer():
        raise DffError(f"JSON field {label} must be an integer")
    return int(result)


def _json_object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DffError(f"JSON field {label} must be an object")
    return value


def parse_model_json(payload: Any) -> list[ModelJsonFrame]:
    """Read the ModelExport JSON shape used by open.mp's model viewer."""

    if isinstance(payload, dict) and isinstance(payload.get("frames"), list):
        payload = payload["frames"]
    if not isinstance(payload, list):
        raise DffError("model JSON must contain a frame array")
    if len(payload) > MAX_VERTICES:
        raise DffError(f"unreasonable frame count: {len(payload)}")

    frames: list[ModelJsonFrame] = []
    for frame_index, raw_frame in enumerate(payload):
        frame = _json_object(raw_frame, f"frames[{frame_index}]")
        frame_id = _json_integer(frame.get("frame"), f"frames[{frame_index}].frame")
        parent = _json_integer(frame.get("parent"), f"frames[{frame_index}].parent")
        name = frame.get("name")
        if not isinstance(name, str):
            raise DffError(f"JSON field frames[{frame_index}].name must be a string")
        damaged = frame.get("damaged")
        if not isinstance(damaged, bool):
            raise DffError(f"JSON field frames[{frame_index}].damaged must be a boolean")

        raw_matrix = frame.get("matrix")
        if not isinstance(raw_matrix, list) or len(raw_matrix) != 4:
            raise DffError(f"JSON field frames[{frame_index}].matrix must be a 4x4 array")
        matrix_rows: list[tuple[float, float, float, float]] = []
        for row_index, raw_row in enumerate(raw_matrix):
            if not isinstance(raw_row, list) or len(raw_row) != 4:
                raise DffError(
                    f"JSON field frames[{frame_index}].matrix[{row_index}] must have four values"
                )
            matrix_rows.append(
                tuple(
                    _json_number(value, f"frames[{frame_index}].matrix[{row_index}][{column}]")
                    for column, value in enumerate(raw_row)
                )
            )

        geometry: ModelJsonGeometry | None = None
        raw_geometry = frame.get("geometry")
        if raw_geometry is not None:
            geometry_object = _json_object(raw_geometry, f"frames[{frame_index}].geometry")
            face_type = geometry_object.get("facetype")
            if face_type not in ("Triangles", "Triangle_Strip"):
                raise DffError(
                    f"JSON field frames[{frame_index}].geometry.facetype is unsupported"
                )

            raw_vertices = geometry_object.get("vertices")
            if not isinstance(raw_vertices, list):
                raise DffError(
                    f"JSON field frames[{frame_index}].geometry.vertices must be an array"
                )
            _checked_count(len(raw_vertices), "JSON vertex", MAX_VERTICES)
            vertices: list[Vec3] = []
            for vertex_index, raw_vertex in enumerate(raw_vertices):
                vertex = _json_object(
                    raw_vertex,
                    f"frames[{frame_index}].geometry.vertices[{vertex_index}]",
                )
                vertices.append(
                    (
                        _json_number(vertex.get("x"), f"vertex {vertex_index}.x"),
                        _json_number(vertex.get("y"), f"vertex {vertex_index}.y"),
                        _json_number(vertex.get("z"), f"vertex {vertex_index}.z"),
                    )
                )

            raw_textures = geometry_object.get("textures")
            if not isinstance(raw_textures, list):
                raise DffError(
                    f"JSON field frames[{frame_index}].geometry.textures must be an array"
                )
            texture_indices: list[list[int]] = []
            for texture_index, raw_texture in enumerate(raw_textures):
                texture = _json_object(
                    raw_texture,
                    f"frames[{frame_index}].geometry.textures[{texture_index}]",
                )
                raw_indices = texture.get("indices")
                if not isinstance(raw_indices, list):
                    raise DffError(
                        f"JSON texture {texture_index}.indices must be an array"
                    )
                _checked_count(len(raw_indices), "JSON index", MAX_TRIANGLES * 3)
                texture_indices.append(
                    [
                        _json_integer(
                            value,
                            f"frames[{frame_index}].geometry.textures[{texture_index}].indices[{index}]",
                        )
                        for index, value in enumerate(raw_indices)
                    ]
                )

            geometry = ModelJsonGeometry(face_type, vertices, texture_indices)

        frames.append(
            ModelJsonFrame(
                frame_id,
                parent,
                tuple(matrix_rows),
                geometry,
                name,
                damaged,
            )
        )
    return frames


def compose_transforms(parent: Transform, local: Transform) -> Transform:
    a = parent.matrix
    b = local.matrix
    matrix = tuple(
        tuple(sum(a[row][k] * b[k][column] for k in range(3)) for column in range(3))
        for row in range(3)
    )
    return Transform(matrix, parent.apply(local.translation))


def model_json_transform(matrix: tuple[tuple[float, float, float, float], ...]) -> Transform:
    return Transform(
        (
            (matrix[0][0], matrix[0][1], matrix[0][2]),
            (matrix[1][0], matrix[1][1], matrix[1][2]),
            (matrix[2][0], matrix[2][1], matrix[2][2]),
        ),
        (matrix[0][3], matrix[1][3], matrix[2][3]),
    )


def build_model_json_mesh(
    frames: Sequence[ModelJsonFrame],
) -> tuple[Mesh, list[str]]:
    """Build a mesh from open.mp ModelExport frames and triangle strips."""

    mesh = Mesh()
    warnings: list[str] = []
    by_id: dict[int, ModelJsonFrame] = {}
    for frame in frames:
        if frame.frame in by_id:
            raise DffError(f"duplicate JSON frame id: {frame.frame}")
        by_id[frame.frame] = frame

    world_cache: dict[int, Transform | None] = {}
    visiting: set[int] = set()
    missing_parent_warnings: set[int] = set()

    def world_transform(frame_id: int) -> Transform | None:
        cached = world_cache.get(frame_id)
        if cached is not None or frame_id in world_cache:
            return cached
        if frame_id in visiting:
            raise DffError("cycle in model JSON frame hierarchy")
        frame = by_id.get(frame_id)
        if frame is None:
            return IDENTITY
        if frame.damaged:
            world_cache[frame_id] = None
            return None

        visiting.add(frame_id)
        local = model_json_transform(frame.matrix)
        if frame.parent < 0:
            result = local
        elif frame.parent not in by_id:
            if frame.frame not in missing_parent_warnings:
                warnings.append(
                    f"JSON frame {frame.frame} ({frame.name}) references missing parent "
                    f"{frame.parent}; treating it as a root"
                )
                missing_parent_warnings.add(frame.frame)
            result = local
        else:
            parent = world_transform(frame.parent)
            result = None if parent is None else compose_transforms(parent, local)
        visiting.remove(frame_id)
        world_cache[frame_id] = result
        return result

    invalid_indices = 0
    skipped_damaged = 0
    skipped_low_detail = 0
    def append_geometry(geometry: ModelJsonGeometry, transform: Transform) -> None:
        nonlocal invalid_indices
        vertex_offset = len(mesh.vertices)
        mesh.vertices.extend(transform.apply(vertex) for vertex in geometry.vertices)
        vertex_count = len(geometry.vertices)
        for indices in geometry.texture_indices:
            if geometry.face_type == "Triangles":
                face_indices = (
                    (indices[index], indices[index + 1], indices[index + 2])
                    for index in range(0, len(indices) - 2, 3)
                )
            else:
                face_indices = (
                    (
                        indices[index],
                        indices[index + 2] if index % 2 else indices[index + 1],
                        indices[index + 1] if index % 2 else indices[index + 2],
                    )
                    for index in range(len(indices) - 2)
                )
            for first, second, third in face_indices:
                if not all(0 <= index < vertex_count for index in (first, second, third)):
                    invalid_indices += 1
                    continue
                mesh.faces.append(
                    (vertex_offset + first, vertex_offset + second, vertex_offset + third)
                )

    wheel_frames = [
        frame
        for frame in frames
        if not frame.damaged and frame.geometry is not None and frame.name.casefold() == "wheel"
    ]
    wheel_dummies = [
        frame
        for frame in frames
        if not frame.damaged
        and frame.name.casefold().startswith("wheel_")
        and frame.name.casefold().endswith("_dummy")
    ]
    bogie_frames = [
        frame
        for frame in frames
        if not frame.damaged
        and frame.name.casefold() == "bogie_front"
        and frame.geometry is not None
    ]
    bogie_rear_frames = [
        frame
        for frame in frames
        if not frame.damaged
        and frame.name.casefold() == "bogie_rear"
        and frame.geometry is None
    ]
    wheel_frame_ids = {frame.frame for frame in wheel_frames}

    for frame in frames:
        if frame.damaged:
            skipped_damaged += 1
            continue
        if is_non_render_frame(frame.name):
            skipped_low_detail += 1
            continue
        geometry = frame.geometry
        if geometry is None or not geometry.vertices or frame.frame in wheel_frame_ids:
            continue
        transform = world_transform(frame.frame)
        if transform is not None:
            append_geometry(geometry, transform)

    bogie_instances = 0
    for bogie_frame in bogie_frames:
        if bogie_frame.geometry is None:
            continue
        for target in bogie_rear_frames:
            transform = world_transform(target.frame)
            if transform is None:
                continue
            append_geometry(bogie_frame.geometry, transform)
            bogie_instances += 1
    if bogie_instances > 0:
        warnings.append(
            f"instanced bogie geometry at {bogie_instances} rear dummy frame(s)"
        )

    wheel_instances = 0
    for wheel_frame in wheel_frames:
        if wheel_frame.geometry is None:
            continue
        local_wheel_transform = model_json_transform(wheel_frame.matrix)
        targets = wheel_dummies or [wheel_frame]
        for target in targets:
            transform = world_transform(target.frame)
            if transform is None:
                continue
            wheel_transform = compose_transforms(transform, local_wheel_transform)
            if target.name.casefold().startswith("wheel_l") or transform.translation[0] < 0:
                wheel_transform = compose_transforms(
                    wheel_transform,
                    Transform(((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, -1.0)), (0.0, 0.0, 0.0)),
                )
            append_geometry(wheel_frame.geometry, wheel_transform)
            wheel_instances += 1

    if wheel_instances > 1:
        warnings.append(
            f"instanced wheel geometry at {wheel_instances} wheel dummy frames"
        )

    if skipped_damaged:
        warnings.append(f"skipped {skipped_damaged} damaged JSON frame(s)")
    if skipped_low_detail:
        warnings.append(f"skipped {skipped_low_detail} low-detail JSON frame(s)")
    if invalid_indices:
        warnings.append(f"skipped {invalid_indices} JSON faces with invalid vertex indices")
    return mesh, warnings


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _length_squared(value: Vec3) -> float:
    return value[0] * value[0] + value[1] * value[1] + value[2] * value[2]


def scale_mesh(mesh: Mesh, factor: float, ground: bool = False, flip: bool = False) -> Mesh:
    vertices = [(x * factor, y * factor, z * factor) for x, y, z in mesh.vertices]
    if ground and vertices:
        minimum_z = min(vertex[2] for vertex in vertices)
        vertices = [(x, y, z - minimum_z) for x, y, z in vertices]
    faces = [(a, c, b) if flip else (a, b, c) for a, b, c in mesh.faces]
    return Mesh(vertices, faces)


def clean_mesh(mesh: Mesh, merge_epsilon: float = 0.0) -> Mesh:
    """Remove invalid, zero-area, and duplicate faces.

    This is deliberately conservative.  It does not pretend to fill holes or
    boolean-union separate game parts; the report makes those next repairs
    visible to the user.
    """

    vertices = mesh.vertices
    remap = list(range(len(vertices)))
    if merge_epsilon > 0:
        representatives: dict[tuple[int, int, int], int] = {}
        for index, vertex in enumerate(vertices):
            key = tuple(round(value / merge_epsilon) for value in vertex)
            representative = representatives.get(key)
            if representative is None:
                representatives[key] = index
            else:
                remap[index] = representative

        compact: list[Vec3] = []
        compact_map: dict[int, int] = {}
        for index, vertex in enumerate(vertices):
            representative = remap[index]
            if representative not in compact_map:
                compact_map[representative] = len(compact)
                compact.append(vertices[representative])
            remap[index] = compact_map[representative]
        vertices = compact
    else:
        remap = list(range(len(vertices)))

    faces: list[Face] = []
    seen: set[tuple[int, int, int]] = set()
    for old_a, old_b, old_c in mesh.faces:
        if old_a >= len(remap) or old_b >= len(remap) or old_c >= len(remap):
            continue
        a, b, c = remap[old_a], remap[old_b], remap[old_c]
        if a == b or b == c or a == c:
            continue
        normal = _cross(_sub(vertices[b], vertices[a]), _sub(vertices[c], vertices[a]))
        if _length_squared(normal) <= 1e-18:
            continue
        key = tuple(sorted((a, b, c)))
        if key in seen:
            continue
        seen.add(key)
        faces.append((a, b, c))

    used = sorted({index for face in faces for index in face})
    compact_index = {old: new for new, old in enumerate(used)}
    return Mesh(
        [vertices[index] for index in used],
        [tuple(compact_index[index] for index in face) for face in faces],
    )


def ground_mesh(mesh: Mesh) -> Mesh:
    if not mesh.vertices:
        return mesh
    minimum_z = min(vertex[2] for vertex in mesh.vertices)
    return Mesh(
        [(x, y, z - minimum_z) for x, y, z in mesh.vertices],
        list(mesh.faces),
    )


def voxelize_surface(
    mesh: Mesh,
    pitch: float,
    thickness: float,
    max_voxels: int,
) -> Mesh:
    """Make a closed, thickened voxel surface from a triangle mesh.

    This mode intentionally does not try to infer whether a game surface is
    an exterior shell, a window, or an interior prop.  Every occupied voxel
    is a small solid cell, and the exposed faces of the union form a closed
    printable mesh.  The result is low-resolution by design, but it is a
    useful automatic fallback for open or duplicated game geometry.
    """

    if pitch <= 0 or thickness <= 0:
        raise ValueError("voxel pitch and thickness must be positive")

    try:
        import numpy as np
    except ImportError as exc:  # pragma: no cover - depends on the host
        raise DffError(
            "voxel mode requires numpy; install it or export a raw OBJ/STL"
        ) from exc

    if not mesh.vertices or not mesh.faces:
        raise DffError("cannot voxelize an empty mesh")

    minimum = tuple(min(vertex[index] for vertex in mesh.vertices) for index in range(3))
    maximum = tuple(max(vertex[index] for vertex in mesh.vertices) for index in range(3))
    padding = 2.0 * pitch
    origin = tuple(value - padding for value in minimum)
    dimensions = tuple(
        max(1, int(math.ceil((maximum[index] - minimum[index] + 2.0 * padding) / pitch)))
        for index in range(3)
    )
    voxel_count = dimensions[0] * dimensions[1] * dimensions[2]
    if voxel_count > max_voxels:
        raise DffError(
            f"voxel grid would contain {voxel_count:,} cells, above the limit "
            f"of {max_voxels:,}; increase --voxel-pitch"
        )

    occupied = np.zeros(dimensions, dtype=np.bool_)

    def mark(point: Vec3) -> None:
        indices = tuple(
            max(0, min(dimensions[index] - 1, int(math.floor((point[index] - origin[index]) / pitch))))
            for index in range(3)
        )
        occupied[indices] = True

    # Sample each triangle at no more than half a voxel between samples. The
    # later dilation bridges tiny gaps caused by rasterisation and supplies
    # the requested physical thickness.
    for a_index, b_index, c_index in mesh.faces:
        a, b, c = mesh.vertices[a_index], mesh.vertices[b_index], mesh.vertices[c_index]
        edge_ab = math.sqrt(_length_squared(_sub(b, a)))
        edge_ac = math.sqrt(_length_squared(_sub(c, a)))
        edge_bc = math.sqrt(_length_squared(_sub(c, b)))
        steps = max(1, int(math.ceil(max(edge_ab, edge_ac, edge_bc) / (pitch * 0.5))))
        for first in range(steps + 1):
            for second in range(steps + 1 - first):
                weight_b = first / steps
                weight_c = second / steps
                weight_a = 1.0 - weight_b - weight_c
                mark(
                    (
                        a[0] * weight_a + b[0] * weight_b + c[0] * weight_c,
                        a[1] * weight_a + b[1] * weight_b + c[1] * weight_c,
                        a[2] * weight_a + b[2] * weight_b + c[2] * weight_c,
                    )
                )

    target_radius = max(0, int(math.ceil((thickness / pitch - 1.0) * 0.5)))
    for _ in range(target_radius):
        padded = np.pad(occupied, 1, mode="constant", constant_values=False)
        expanded = padded[1:-1, 1:-1, 1:-1].copy()
        # Include diagonal neighbours as well.  This closes the tiny
        # corner-only contacts that otherwise create non-manifold voxel edges.
        for delta_x in (-1, 0, 1):
            for delta_y in (-1, 0, 1):
                for delta_z in (-1, 0, 1):
                    if delta_x == delta_y == delta_z == 0:
                        continue
                    start_x, end_x = 1 + delta_x, 1 + delta_x + dimensions[0]
                    start_y, end_y = 1 + delta_y, 1 + delta_y + dimensions[1]
                    start_z, end_z = 1 + delta_z, 1 + delta_z + dimensions[2]
                    expanded |= padded[start_x:end_x, start_y:end_y, start_z:end_z]
        occupied = expanded

    # Marching tetrahedra gives the voxel field a continuous surface and
    # avoids the ambiguous edge cases of emitting one cube face at a time.
    return marching_tetra_surface(occupied, origin, pitch)


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _mul(value: Vec3, factor: float) -> Vec3:
    return (value[0] * factor, value[1] * factor, value[2] * factor)


def _average(points: Sequence[Vec3]) -> Vec3:
    if not points:
        return (0.0, 0.0, 0.0)
    result = (0.0, 0.0, 0.0)
    for point in points:
        result = _add(result, point)
    return _mul(result, 1.0 / len(points))


def _normalize(value: Vec3) -> Vec3:
    length = math.sqrt(_length_squared(value))
    if length <= 1e-18:
        return (0.0, 0.0, 0.0)
    return _mul(value, 1.0 / length)


def marching_tetra_surface(occupied, origin: Vec3, pitch: float) -> Mesh:
    """Extract a continuous surface from a boolean voxel field."""

    import numpy as np

    field = np.pad(occupied, 1, mode="constant", constant_values=False)
    cube_shape = tuple(axis - 1 for axis in field.shape)
    all_inside = field[:-1, :-1, :-1].copy()
    any_inside = all_inside.copy()
    for delta_x in (0, 1):
        for delta_y in (0, 1):
            for delta_z in (0, 1):
                if delta_x == delta_y == delta_z == 0:
                    continue
                view = field[
                    delta_x : delta_x + cube_shape[0],
                    delta_y : delta_y + cube_shape[1],
                    delta_z : delta_z + cube_shape[2],
                ]
                all_inside &= view
                any_inside |= view
    active_cubes = np.argwhere(all_inside != any_inside)
    if len(active_cubes) == 0:
        raise DffError("voxelization produced no transition cells")

    vertices: list[Vec3] = []
    faces: list[Face] = []
    edge_vertices: dict[tuple[tuple[int, int, int], tuple[int, int, int]], int] = {}

    corner_offsets = (
        (0, 0, 0),
        (1, 0, 0),
        (1, 1, 0),
        (0, 1, 0),
        (0, 0, 1),
        (1, 0, 1),
        (1, 1, 1),
        (0, 1, 1),
    )
    tetrahedra = (
        (0, 5, 1, 6),
        (0, 1, 2, 6),
        (0, 2, 3, 6),
        (0, 3, 7, 6),
        (0, 7, 4, 6),
        (0, 4, 5, 6),
    )

    def physical(grid_point: tuple[float, float, float]) -> Vec3:
        return tuple(
            origin[axis] + (grid_point[axis] + 0.5) * pitch for axis in range(3)
        )

    def edge_vertex(first: tuple[int, int, int], second: tuple[int, int, int]) -> int:
        key = (first, second) if first < second else (second, first)
        existing = edge_vertices.get(key)
        if existing is not None:
            return existing
        index = len(vertices)
        edge_vertices[key] = index
        midpoint = tuple((first[axis] + second[axis]) * 0.5 for axis in range(3))
        vertices.append(physical(midpoint))
        return index

    def add_oriented(first: int, second: int, third: int, direction: Vec3) -> None:
        a, b, c = vertices[first], vertices[second], vertices[third]
        normal = _cross(_sub(b, a), _sub(c, a))
        if _dot(normal, direction) < 0:
            faces.append((first, third, second))
        else:
            faces.append((first, second, third))

    for cube in active_cubes:
        base = (int(cube[0]), int(cube[1]), int(cube[2]))
        corners = [
            tuple(base[axis] + offset[axis] for axis in range(3))
            for offset in corner_offsets
        ]
        corner_values = [bool(field[point]) for point in corners]

        for tetra in tetrahedra:
            inside = [index for index in tetra if corner_values[index]]
            outside = [index for index in tetra if not corner_values[index]]
            if not inside or not outside:
                continue

            intersections: list[int] = []
            for inside_index in inside:
                for outside_index in outside:
                    intersections.append(edge_vertex(corners[inside_index], corners[outside_index]))
            # A tetrahedron can expose three or four distinct crossing edges.
            intersections = list(dict.fromkeys(intersections))
            inside_center = _average([physical(corners[index]) for index in inside])
            outside_center = _average([physical(corners[index]) for index in outside])
            direction = _sub(outside_center, inside_center)

            if len(intersections) == 3:
                add_oriented(intersections[0], intersections[1], intersections[2], direction)
            elif len(intersections) == 4:
                points = [vertices[index] for index in intersections]
                center = _average(points)
                normal = (0.0, 0.0, 0.0)
                for first in range(1, len(points) - 1):
                    normal = _cross(_sub(points[first], points[0]), _sub(points[first + 1], points[0]))
                    if _length_squared(normal) > 1e-18:
                        break
                normal = _normalize(normal)
                axis = _normalize(_sub(points[0], center))
                if _length_squared(axis) <= 1e-18:
                    axis = _normalize(_sub(points[1], center))
                tangent = _cross(normal, axis)
                ordered = sorted(
                    intersections,
                    key=lambda index: math.atan2(
                        _dot(_sub(vertices[index], center), tangent),
                        _dot(_sub(vertices[index], center), axis),
                    ),
                )
                add_oriented(ordered[0], ordered[1], ordered[2], direction)
                add_oriented(ordered[0], ordered[2], ordered[3], direction)

    if not faces:
        raise DffError("marching tetrahedra produced no faces")
    return Mesh(vertices, faces)


def mesh_report(mesh: Mesh) -> dict[str, int | float]:
    edges: Counter[tuple[int, int]] = Counter()
    for a, b, c in mesh.faces:
        for first, second in ((a, b), (b, c), (c, a)):
            edges[tuple(sorted((first, second)))] += 1
    boundary = sum(1 for count in edges.values() if count == 1)
    nonmanifold = sum(1 for count in edges.values() if count > 2)
    if mesh.vertices:
        minimum = tuple(min(vertex[index] for vertex in mesh.vertices) for index in range(3))
        maximum = tuple(max(vertex[index] for vertex in mesh.vertices) for index in range(3))
    else:
        minimum = maximum = (0.0, 0.0, 0.0)
    return {
        "vertices": len(mesh.vertices),
        "triangles": len(mesh.faces),
        "boundary_edges": boundary,
        "nonmanifold_edges": nonmanifold,
        "size_x": maximum[0] - minimum[0],
        "size_y": maximum[1] - minimum[1],
        "size_z": maximum[2] - minimum[2],
    }


def write_obj(path: Path, mesh: Mesh, name: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(f"# Exported from {name}.dff by dff2print\n")
        stream.write(f"o {name}\n")
        for x, y, z in mesh.vertices:
            stream.write(f"v {x:.9g} {y:.9g} {z:.9g}\n")
        for a, b, c in mesh.faces:
            stream.write(f"f {a + 1} {b + 1} {c + 1}\n")


def write_stl(path: Path, mesh: Mesh, name: str) -> None:
    header = f"dff2print {name}".encode("ascii", errors="replace")[:80].ljust(80, b" ")
    with path.open("wb") as stream:
        stream.write(header)
        stream.write(struct.pack("<I", len(mesh.faces)))
        for a, b, c in mesh.faces:
            first, second, third = mesh.vertices[a], mesh.vertices[b], mesh.vertices[c]
            normal = _cross(_sub(second, first), _sub(third, first))
            length = math.sqrt(_length_squared(normal))
            if length:
                normal = tuple(value / length for value in normal)
            else:
                normal = (0.0, 0.0, 0.0)
            stream.write(struct.pack("<3f", *normal))
            stream.write(struct.pack("<3f", *first))
            stream.write(struct.pack("<3f", *second))
            stream.write(struct.pack("<3f", *third))
            stream.write(struct.pack("<H", 0))


def parse_scale(value: str) -> float:
    """Parse a raw multiplier or a GTA-style ratio such as 1:64.

    San Andreas world units are treated as metres for the ratio form, so
    1:64 produces millimetres suitable for a slicer.
    """

    try:
        if ":" in value:
            numerator, denominator = value.split(":", 1)
            result = 1000.0 * float(numerator) / float(denominator)
        else:
            result = float(value)
    except ValueError as exc:
        raise ValueError(f"invalid scale {value!r}; use a number or ratio like 1:64") from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError("scale must be a finite positive number")
    return result


def find_loose_dff(game_dir: Path, model: str) -> Path | None:
    models_dir = game_dir / "models"
    wanted_path = Path(model)
    wanted_name = wanted_path.name.lower()
    wanted_stem = wanted_path.stem.lower()
    if not wanted_name.endswith(".dff"):
        wanted_name += ".dff"

    if wanted_path.is_absolute() and wanted_path.is_file():
        return wanted_path
    relative = game_dir / model
    if relative.is_file() and relative.suffix.lower() == ".dff":
        return relative
    if not models_dir.is_dir():
        return None
    for path in models_dir.rglob("*"):
        if not path.is_file() or path.suffix.lower() != ".dff":
            continue
        if path.name.lower() == wanted_name or path.stem.lower() == wanted_stem:
            return path
    return None


def archive_candidates(game_dir: Path) -> list[Path]:
    models_dir = game_dir / "models"
    return [
        models_dir / "gta3.img",
        models_dir / "gta_int.img",
        models_dir / "player.img",
    ]


def dff_root_frame_name(data: bytes) -> str | None:
    try:
        clumps = parse_dff(data)
    except DffError:
        return None
    for clump in clumps:
        if clump.frames and clump.frames[0].name:
            return clump.frames[0].name
    return None


def root_name_matches(root_name: str | None, wanted: str) -> bool:
    if root_name is None:
        return False
    root = root_name.casefold()
    wanted = Path(wanted).stem.casefold()
    if root == wanted:
        return True
    if not root.startswith(wanted + "_"):
        return False
    suffix = root[len(wanted) + 1 :]
    return suffix.startswith("l") and suffix[1:].isdigit()


def read_archive_model(
    archive: ImgArchive,
    model: str,
) -> tuple[ImgEntry, bytes, str | None]:
    """Read a model, compensating for archives with shifted DFF names.

    A damaged/repacked GTA IMG can have a filename directory one entry ahead
    of the data blocks.  The internal root frame name is a useful verification
    for vehicle DFFs, so check nearby blocks when the named entry disagrees.
    """

    entry = archive.find(model)
    if entry is None:
        raise ImgError(f"{model!r} was not found in {archive.path}")

    data = archive.read_entry(entry)
    wanted = Path(model).stem.casefold()
    root_name = dff_root_frame_name(data)
    if root_name_matches(root_name, wanted):
        return entry, data, root_name

    entry_index = archive.entries.index(entry)
    nearby: list[tuple[int, ImgEntry]] = []
    for distance in range(1, 9):
        for index in (entry_index - distance, entry_index + distance):
            if 0 <= index < len(archive.entries):
                candidate = archive.entries[index]
                nearby.append((index, candidate))

    for _index, candidate in nearby:
        candidate_data = archive.read_entry(candidate)
        candidate_root = dff_root_frame_name(candidate_data)
        if root_name_matches(candidate_root, wanted):
            return candidate, candidate_data, candidate_root

    return entry, data, root_name


def load_dff_url(url: str) -> tuple[str, str, bytes]:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ImgError("DFF URL must be a valid http:// or https:// URL")

    filename = Path(unquote(parsed.path)).name
    name = Path(filename).stem or "downloaded"
    request = Request(url, headers={"User-Agent": "dff2print/1.0"})
    try:
        with urlopen(request, timeout=60) as response:
            content_length = response.headers.get("Content-Length")
            if content_length is not None:
                try:
                    if int(content_length) > MAX_REMOTE_DFF_BYTES:
                        raise ImgError(
                            f"remote DFF is larger than the {MAX_REMOTE_DFF_BYTES:,}-byte limit"
                        )
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_REMOTE_DFF_BYTES:
                    raise ImgError(
                        f"remote DFF is larger than the {MAX_REMOTE_DFF_BYTES:,}-byte limit"
                    )
                chunks.append(chunk)
    except HTTPError as exc:
        raise ImgError(f"could not download DFF URL: HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ImgError(f"could not download DFF URL: {exc}") from exc

    safe_source = parsed._replace(query="", fragment="").geturl()
    return name, safe_source, b"".join(chunks)


def load_source(args: argparse.Namespace) -> tuple[str, str, bytes]:
    if args.dff_url:
        return load_dff_url(args.dff_url)

    if args.dff:
        path = Path(args.dff)
        try:
            return path.stem, str(path), path.read_bytes()
        except OSError as exc:
            raise ImgError(f"cannot read DFF {path}: {exc}") from exc

    if not args.model:
        raise ImgError("provide --dff, --dff-url, --model, or --list")

    game_dir = Path(args.game_dir) if args.game_dir else None
    if game_dir is not None:
        loose = find_loose_dff(game_dir, args.model)
        if loose is not None:
            try:
                return loose.stem, str(loose), loose.read_bytes()
            except OSError as exc:
                raise ImgError(f"cannot read DFF {loose}: {exc}") from exc

    if args.archive:
        archives = [Path(args.archive)]
    elif game_dir is not None:
        archives = archive_candidates(game_dir)
    else:
        raise ImgError("--model requires --game-dir or --archive")

    for archive_path in archives:
        if not archive_path.is_file():
            continue
        archive = ImgArchive(archive_path)
        try:
            entry, data, root_name = read_archive_model(archive, args.model)
        except ImgError:
            continue
        source = f"{archive_path}:{entry.name}"
        if root_name_matches(root_name, Path(args.model).stem):
            if Path(entry.name).stem.casefold() != Path(args.model).stem.casefold():
                source += f" (matched internal frame {root_name})"
            return root_name, source, data
        return Path(entry.name).stem, source, data

    raise ImgError(
        f"could not find model {args.model!r}; searched loose models and "
        + ", ".join(str(path) for path in archives)
    )


def load_json_source(args: argparse.Namespace) -> tuple[str, str, list[ModelJsonFrame]]:
    path = Path(args.json)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DffError(f"invalid model JSON {path}: {exc}") from exc
    except OSError as exc:
        raise ImgError(f"cannot read model JSON {path}: {exc}") from exc
    return path.stem, str(path), parse_model_json(payload)


def list_models(args: argparse.Namespace) -> int:
    game_dir = Path(args.game_dir) if args.game_dir else None
    pattern = (args.pattern or "*").lower()
    if args.archive:
        archives = [Path(args.archive)]
    elif game_dir is not None:
        archives = archive_candidates(game_dir)
    else:
        raise ImgError("--list requires --game-dir or --archive")

    if game_dir is not None:
        models_dir = game_dir / "models"
        for path in models_dir.rglob("*.dff") if models_dir.is_dir() else []:
            if fnmatch.fnmatch(path.name.lower(), pattern) or fnmatch.fnmatch(path.stem.lower(), pattern):
                print(f"loose:{path}")

    for archive_path in archives:
        if not archive_path.is_file():
            continue
        archive = ImgArchive(archive_path)
        for entry in archive.entries:
            if entry.name.lower().endswith(".dff") and fnmatch.fnmatch(entry.name.lower(), pattern):
                print(f"{archive_path}:{entry.name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract GTA San Andreas DFF or open.mp ModelExport JSON and export OBJ or STL geometry."
    )
    parser.add_argument("--dff", help="path to a loose .dff file")
    parser.add_argument(
        "--json",
        help="path to an open.mp ModelExport JSON file (frames, vertices, and indices)",
    )
    parser.add_argument("--model", help="model filename or stem, e.g. infernus")
    parser.add_argument(
        "--dff-url",
        help="direct HTTP(S) URL for a .dff file (downloaded before conversion)",
    )
    parser.add_argument(
        "--game-dir",
        help="GTA San Andreas root; required for --model/--list unless --archive is supplied",
    )
    parser.add_argument("--archive", help="search this IMG archive instead of the standard three")
    parser.add_argument("--output", default="printable.stl", help="output .stl or .obj path")
    parser.add_argument("--format", choices=("stl", "obj"), help="override output format")
    parser.add_argument(
        "--scale",
        default="1",
        help="raw multiplier, or a ratio like 1:64 (ratio outputs millimetres)",
    )
    parser.add_argument("--ground", action="store_true", help="move the lowest vertex to Z=0")
    parser.add_argument("--flip-winding", action="store_true", help="reverse triangle winding")
    parser.add_argument(
        "--merge-epsilon",
        type=float,
        default=0.0,
        help="merge vertices within this output-unit grid before export",
    )
    parser.add_argument(
        "--voxel-pitch",
        type=float,
        help="voxelize/thicken the surface at this output-unit resolution",
    )
    parser.add_argument(
        "--voxel-thickness",
        type=float,
        default=1.2,
        help="target thickness for voxel mode (default: 1.2)",
    )
    parser.add_argument(
        "--max-voxels",
        type=int,
        default=20_000_000,
        help="maximum voxel cells allowed (default: 20000000)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="list DFF entries instead of converting a model",
    )
    parser.add_argument("--pattern", help="filename glob used with --list, e.g. '*car*'")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.list:
            if args.dff or args.dff_url or args.json or args.model:
                parser.error("--list cannot be combined with a model source")
            return list_models(args)
        source_count = sum(
            bool(value) for value in (args.dff, args.dff_url, args.json, args.model)
        )
        if source_count != 1:
            parser.error(
                "exactly one of --dff, --dff-url, --json, --model, or --list is required"
            )
        if args.merge_epsilon < 0:
            parser.error("--merge-epsilon cannot be negative")
        if args.voxel_pitch is not None and args.voxel_pitch <= 0:
            parser.error("--voxel-pitch must be positive")
        if args.voxel_thickness <= 0:
            parser.error("--voxel-thickness must be positive")
        if args.max_voxels <= 0:
            parser.error("--max-voxels must be positive")

        if args.json:
            name, source, frames = load_json_source(args)
            mesh, warnings = build_model_json_mesh(frames)
        else:
            name, source, data = load_source(args)
            clumps = parse_dff(data)
            mesh, warnings = build_mesh(clumps)
        if not mesh.faces:
            details = "\n".join(f"  - {warning}" for warning in warnings)
            raise DffError("no triangles were extracted" + (f"\n{details}" if details else ""))

        mesh = scale_mesh(
            mesh,
            parse_scale(args.scale),
            ground=False,
            flip=args.flip_winding,
        )
        mesh = clean_mesh(mesh, args.merge_epsilon)
        if args.voxel_pitch is not None:
            mesh = voxelize_surface(
                mesh,
                args.voxel_pitch,
                args.voxel_thickness,
                args.max_voxels,
            )
        if args.ground:
            mesh = ground_mesh(mesh)
        mesh = clean_mesh(mesh)
        if not mesh.faces:
            raise DffError("all faces were removed during cleanup")

        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output_format = (args.format or output.suffix.lstrip(".") or "stl").lower()
        if output_format == "obj":
            write_obj(output, mesh, name)
        elif output_format == "stl":
            write_stl(output, mesh, name)
        else:
            raise DffError(f"unsupported output format {output_format!r}; use .stl or .obj")

        report = mesh_report(mesh)
        print(f"source:    {source}")
        print(f"output:    {output.resolve()}")
        print(f"vertices:  {report['vertices']}")
        print(f"triangles: {report['triangles']}")
        print(
            "size:      "
            f"{report['size_x']:.3f} x {report['size_y']:.3f} x {report['size_z']:.3f} output units"
        )
        print(f"boundary:  {report['boundary_edges']} edges")
        print(f"nonmanifold: {report['nonmanifold_edges']} edges")
        for warning in warnings:
            print(f"warning:   {warning}", file=sys.stderr)
        return 0
    except (DffError, ImgError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
