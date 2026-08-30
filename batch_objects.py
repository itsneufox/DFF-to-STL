#!/usr/bin/env python3
"""Batch-export the San Andreas object catalogue as conservative STL files."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from itertools import permutations
from pathlib import Path
from typing import Any

from dff2print import (
    DffError,
    ImgArchive,
    ImgError,
    build_mesh,
    clean_mesh,
    dff_root_frame_name,
    ground_mesh,
    mesh_report,
    parse_dff,
    parse_scale,
    read_archive_model,
    scale_mesh,
    write_stl,
)

class FilteredObject(DffError):
    """An object whose DFF contains only intentionally skipped detail frames."""


def safe_filename(name: str) -> str:
    result = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-.")
    return result.casefold() or "object"


def load_catalog(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid object catalogue JSON {path}: {exc}") from exc
    except OSError as exc:
        raise ImgError(f"cannot read object catalogue {path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError(f"object catalogue {path} must contain an array")

    records: list[dict[str, Any]] = []
    for index, record in enumerate(payload):
        if not isinstance(record, dict):
            raise ValueError(f"object catalogue record {index} must be an object")
        name = record.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"object catalogue record {index} has no name")
        records.append(record)
    return records


def archive_paths(game_dir: Path) -> list[Path]:
    preferred = [
        game_dir / "models" / "gta3.img",
        game_dir / "models" / "gta_int.img",
        game_dir / "models" / "player.img",
        game_dir / "SAMP" / "SAMP.img",
        game_dir / "models" / "cutscene.img",
    ]
    paths = [path for path in preferred if path.is_file()]
    paths.extend(path for path in sorted(game_dir.rglob("*.img")) if path not in paths)
    return paths


def load_archives(game_dir: Path) -> list[ImgArchive]:
    archives: list[ImgArchive] = []
    for path in archive_paths(game_dir):
        try:
            archives.append(ImgArchive(path))
        except ImgError:
            continue
    if not archives:
        raise ImgError(f"no readable IMG archives found below {game_dir}")
    return archives


def loose_dff_index(game_dir: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for path in game_dir.rglob("*.dff"):
        result.setdefault(path.stem.casefold(), path)
    return result


def source_label(archive: ImgArchive, entry_name: str, model: str, root: str | None) -> str:
    source = f"{archive.path}:{entry_name}"
    requested = Path(model).stem.casefold()
    if root is not None and root.casefold() == requested:
        if Path(entry_name).stem.casefold() != requested:
            source += f" (matched internal frame {root})"
    elif root is not None and root.casefold().startswith(requested + "_"):
        source += f" (matched internal frame {root})"
    return source


def dimensions_match(actual: tuple[float, float, float], expected: list[Any]) -> float | None:
    if len(expected) != 3 or any(not isinstance(value, (int, float)) for value in expected):
        return None
    expected_values = tuple(float(value) for value in expected)
    if any(value <= 0 for value in expected_values):
        return None

    best: float | None = None
    for order in permutations(range(3)):
        error = sum(
            abs(actual[axis] - expected_values[order[axis]]) / expected_values[order[axis]]
            for axis in range(3)
        ) / 3.0
        if best is None or error < best:
            best = error
    return best if best is not None and best <= 0.20 else None


def recover_blank_root_model(
    archive: ImgArchive,
    exact_entry_name: str,
    model: str,
    expected_borderbox: list[Any],
) -> tuple[str, bytes] | None:
    """Recover a DFF whose IMG label points at a non-DFF data block.

    Some supplied archives have a shifted directory and a few DFFs have no
    frame-name extension at all.  For those blocks, the catalogue dimensions
    provide a conservative way to identify the adjacent geometry without
    guessing from an unrelated object.
    """

    exact = next(
        (entry for entry in archive.entries if entry.name.casefold() == exact_entry_name.casefold()),
        None,
    )
    if exact is None:
        return None
    exact_index = archive.entries.index(exact)
    candidates: list[tuple[float, int, Any, bytes]] = []
    for distance in range(1, 9):
        for index in (exact_index - distance, exact_index + distance):
            if not 0 <= index < len(archive.entries):
                continue
            candidate = archive.entries[index]
            if not candidate.name.casefold().endswith(".dff"):
                continue
            data = archive.read_entry(candidate)
            if dff_root_frame_name(data) is not None:
                continue
            try:
                mesh, _warnings = build_mesh(parse_dff(data))
            except (DffError, ValueError):
                continue
            report = mesh_report(mesh)
            actual = (
                float(report["size_x"]),
                float(report["size_y"]),
                float(report["size_z"]),
            )
            error = dimensions_match(actual, expected_borderbox)
            if error is not None:
                candidates.append((error, distance, candidate, data))

    if not candidates:
        return None
    _error, _distance, candidate, data = min(candidates, key=lambda item: (item[0], item[1]))
    return (
        f"{archive.path}:{candidate.name} (recovered by catalogue dimensions for {model})",
        data,
    )


def read_object(
    game_dir: Path,
    archives: list[ImgArchive],
    loose: dict[str, Path],
    model: str,
    expected_borderbox: list[Any],
) -> tuple[str, bytes]:
    loose_path = loose.get(model.casefold())
    if loose_path is not None:
        return str(loose_path), loose_path.read_bytes()

    errors: list[str] = []
    for archive in archives:
        exact = archive.find(model)
        if exact is None:
            continue
        try:
            entry, data, root = read_archive_model(archive, model)
            parse_dff(data)
            return source_label(archive, entry.name, model, root), data
        except (DffError, ImgError, ValueError) as exc:
            errors.append(f"{archive.path}:{type(exc).__name__}: {exc}")
            recovered = recover_blank_root_model(
                archive,
                exact.name,
                model,
                expected_borderbox,
            )
            if recovered is not None:
                return recovered

    detail = "; ".join(errors[-3:])
    raise DffError(f"could not read object {model!r}" + (f" ({detail})" if detail else ""))


def export_one(
    *,
    game_dir: Path,
    archives: list[ImgArchive],
    loose: dict[str, Path],
    model: str,
    expected_borderbox: list[Any],
    output: Path,
    scale: float,
    ground: bool,
    merge_epsilon: float,
) -> dict[str, Any]:
    source, data = read_object(game_dir, archives, loose, model, expected_borderbox)
    mesh, warnings = build_mesh(parse_dff(data))
    if not mesh.faces:
        if warnings and all(
            "low-detail DFF frame" in warning or "damaged DFF frame" in warning
            for warning in warnings
        ):
            raise FilteredObject("; ".join(warnings))
        raise DffError("no triangles were extracted")

    mesh = scale_mesh(mesh, scale)
    mesh = clean_mesh(mesh, merge_epsilon)
    if ground:
        mesh = ground_mesh(mesh)
    mesh = clean_mesh(mesh)
    if not mesh.faces:
        raise DffError("all faces were removed during cleanup")

    output.parent.mkdir(parents=True, exist_ok=True)
    write_stl(output, mesh, model)
    report = mesh_report(mesh)
    return {
        "status": "ok",
        "source": source,
        "output": str(output),
        "vertices": report["vertices"],
        "triangles": report["triangles"],
        "boundary_edges": report["boundary_edges"],
        "nonmanifold_edges": report["nonmanifold_edges"],
        "size_x_mm": report["size_x"],
        "size_y_mm": report["size_y"],
        "size_z_mm": report["size_z"],
        "warnings": warnings,
    }


def write_manifests(output_dir: Path, rows: list[dict[str, Any]]) -> None:
    (output_dir / "manifest.json").write_text(
        json.dumps(rows, indent=2) + "\n",
        encoding="utf-8",
    )
    fields = [
        "id",
        "name",
        "model",
        "status",
        "source",
        "output",
        "vertices",
        "triangles",
        "boundary_edges",
        "nonmanifold_edges",
        "size_x_mm",
        "size_y_mm",
        "size_z_mm",
        "error",
        "warnings",
        "col",
        "breakable",
        "visibility",
        "anime",
        "radius",
        "borderbox",
        "txd",
    ]
    with (output_dir / "manifest.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            csv_row = dict(row)
            csv_row["warnings"] = " | ".join(row.get("warnings", []))
            csv_row["borderbox"] = " x ".join(str(value) for value in row.get("borderbox", []))
            writer.writerow(csv_row)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export every object in an open.mp San Andreas catalogue as STL."
    )
    parser.add_argument("--catalog", required=True, help="path to objects.json")
    parser.add_argument(
        "--game-dir",
        required=True,
        help="GTA San Andreas root",
    )
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).parent / "output" / "objects"),
        help="directory for STL files and manifests",
    )
    parser.add_argument(
        "--scale",
        default="1:64",
        help="raw multiplier or ratio such as 1:64 (default: 1:64)",
    )
    parser.add_argument(
        "--no-ground",
        action="store_true",
        help="keep each object's original vertical position",
    )
    parser.add_argument(
        "--merge-epsilon",
        type=float,
        default=0.0,
        help="merge vertices within this output-unit grid before export",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.merge_epsilon < 0:
            raise ValueError("--merge-epsilon cannot be negative")
        scale = parse_scale(args.scale)
        game_dir = Path(args.game_dir)
        catalog_path = Path(args.catalog)
        output_dir = Path(args.output_dir)
        records = load_catalog(catalog_path)
        archives = load_archives(game_dir)
        loose = loose_dff_index(game_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        rows: list[dict[str, Any]] = []
        failures = 0
        for index, record in enumerate(records, 1):
            model = str(record["name"])
            output = output_dir / f"{safe_filename(model)}.stl"
            row = dict(record)
            row["model"] = model
            try:
                row.update(
                    export_one(
                        game_dir=game_dir,
                        archives=archives,
                        loose=loose,
                        model=model,
                        expected_borderbox=record.get("borderbox", []),
                        output=output,
                        scale=scale,
                        ground=not args.no_ground,
                        merge_epsilon=args.merge_epsilon,
                    )
                )
            except FilteredObject as exc:
                row.update(status="filtered", output="", error=f"{type(exc).__name__}: {exc}")
                print(f"[{index:4}/{len(records)}] {model} FILTERED: {exc}")
            except (DffError, ImgError, OSError, ValueError) as exc:
                failures += 1
                row.update(
                    status="failed",
                    output=str(output),
                    error=f"{type(exc).__name__}: {exc}",
                )
                print(f"[{index:4}/{len(records)}] {model} FAILED: {exc}", file=sys.stderr)
            if index % 250 == 0 or index == len(records):
                print(f"processed {index}/{len(records)} objects", flush=True)
            rows.append(row)

        write_manifests(output_dir, rows)
        succeeded = sum(row.get("status") == "ok" for row in rows)
        filtered = sum(row.get("status") == "filtered" for row in rows)
        print(f"exported {succeeded}/{len(rows)} object STL files to {output_dir.resolve()}")
        print(f"filtered {filtered} low-detail/damage-only object entries")
        print(f"unavailable {failures} object entries")
        print(f"manifest: {output_dir.resolve() / 'manifest.csv'}")
        return 1 if failures else 0
    except (DffError, ImgError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
