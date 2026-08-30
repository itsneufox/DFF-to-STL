#!/usr/bin/env python3
"""Batch-export the San Andreas vehicle catalogue as conservative STL files."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any

from dff2print import (
    DffError,
    ImgArchive,
    ImgError,
    archive_candidates,
    build_mesh,
    clean_mesh,
    find_loose_dff,
    ground_mesh,
    mesh_report,
    parse_dff,
    parse_scale,
    read_archive_model,
    scale_mesh,
    write_stl,
)

def model_components(value: str) -> list[str]:
    """Split catalogue variants such as ``bloodra / bloodrb``."""

    return [part.strip() for part in value.split("/") if part.strip()]


def safe_filename(model: str) -> str:
    result = re.sub(r"[^A-Za-z0-9_.-]+", "-", model).strip("-.")
    return result.casefold() or "vehicle"


def load_catalog(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid catalogue JSON {path}: {exc}") from exc
    except OSError as exc:
        raise ImgError(f"cannot read catalogue {path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError(f"catalogue {path} must contain an array")
    records: list[dict[str, Any]] = []
    for index, record in enumerate(payload):
        if not isinstance(record, dict):
            raise ValueError(f"catalogue record {index} must be an object")
        model = record.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"catalogue record {index} has no model string")
        records.append(record)
    return records


def archive_list(game_dir: Path | None, requested: Path | None) -> list[ImgArchive]:
    paths = (
        [requested]
        if requested is not None
        else archive_candidates(game_dir)
        if game_dir is not None
        else []
    )
    archives: list[ImgArchive] = []
    for path in paths:
        if path is None or not path.is_file():
            continue
        try:
            archives.append(ImgArchive(path))
        except ImgError as exc:
            print(f"warning: skipping archive {path}: {exc}", file=sys.stderr)
    if not archives:
        searched = ", ".join(str(path) for path in paths if path is not None)
        raise ImgError(f"no readable IMG archives found; searched {searched}")
    return archives


def read_model(
    game_dir: Path | None,
    archives: list[ImgArchive],
    model: str,
) -> tuple[str, bytes]:
    loose = find_loose_dff(game_dir, model) if game_dir is not None else None
    if loose is not None:
        try:
            return str(loose), loose.read_bytes()
        except OSError as exc:
            raise ImgError(f"cannot read DFF {loose}: {exc}") from exc

    for archive in archives:
        try:
            entry, data, root_name = read_archive_model(archive, model)
        except ImgError:
            continue
        source = f"{archive.path}:{entry.name}"
        requested = Path(model).stem.casefold()
        if root_name is not None and root_name.casefold() == requested:
            if Path(entry.name).stem.casefold() != requested:
                source += f" (matched internal frame {root_name})"
        return source, data

    raise ImgError(f"could not find model {model!r} in the game DFF sources")


def export_one(
    *,
    game_dir: Path | None,
    archives: list[ImgArchive],
    model: str,
    output: Path,
    scale: float,
    ground: bool,
    merge_epsilon: float,
) -> dict[str, Any]:
    source, data = read_model(game_dir, archives, model)
    mesh, warnings = build_mesh(parse_dff(data))
    if not mesh.faces:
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


def build_jobs(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        expression = str(record["model"])
        for model in model_components(expression):
            key = model.casefold()
            if key in seen:
                continue
            seen.add(key)
            jobs.append(
                {
                    "id": record.get("id"),
                    "name": record.get("name", ""),
                    "category": record.get("cat", ""),
                    "catalog_model": expression,
                    "model": model,
                }
            )
    return jobs


def write_manifests(output_dir: Path, rows: list[dict[str, Any]]) -> None:
    manifest_json = output_dir / "manifest.json"
    manifest_json.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")

    fields = [
        "id",
        "name",
        "category",
        "catalog_model",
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
    ]
    with (output_dir / "manifest.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            csv_row = dict(row)
            csv_row["warnings"] = " | ".join(row.get("warnings", []))
            writer.writerow(csv_row)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export every vehicle in an open.mp San Andreas catalogue as STL."
    )
    parser.add_argument("--catalog", required=True, help="path to vehicles.json")
    parser.add_argument(
        "--game-dir",
        help="GTA San Andreas root; required unless --archive is supplied",
    )
    parser.add_argument("--archive", help="use one explicit IMG archive")
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).parent / "output" / "vehicles"),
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
        help="keep each model's original vertical position",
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
        catalog_path = Path(args.catalog)
        game_dir = Path(args.game_dir) if args.game_dir else None
        if game_dir is None and not args.archive:
            raise ImgError("--game-dir is required unless --archive is supplied")
        output_dir = Path(args.output_dir)
        records = load_catalog(catalog_path)
        jobs = build_jobs(records)
        archives = archive_list(game_dir, Path(args.archive) if args.archive else None)
        output_dir.mkdir(parents=True, exist_ok=True)

        rows: list[dict[str, Any]] = []
        failures = 0
        for index, job in enumerate(jobs, 1):
            output = output_dir / f"{safe_filename(job['model'])}.stl"
            row = dict(job)
            try:
                row.update(
                    export_one(
                        game_dir=game_dir,
                        archives=archives,
                        model=job["model"],
                        output=output,
                        scale=scale,
                        ground=not args.no_ground,
                        merge_epsilon=args.merge_epsilon,
                    )
                )
                print(
                    f"[{index:3}/{len(jobs)}] {job['model']:<12} "
                    f"{row['size_x_mm']:.1f} x {row['size_y_mm']:.1f} x {row['size_z_mm']:.1f} mm"
                )
            except (DffError, ImgError, OSError, ValueError) as exc:
                failures += 1
                row.update(status="failed", output=str(output), error=f"{type(exc).__name__}: {exc}")
                print(f"[{index:3}/{len(jobs)}] {job['model']:<12} FAILED: {exc}", file=sys.stderr)
            rows.append(row)

        write_manifests(output_dir, rows)
        succeeded = len(rows) - failures
        print(f"exported {succeeded}/{len(rows)} vehicle STL files to {output_dir.resolve()}")
        print(f"manifest: {output_dir.resolve() / 'manifest.csv'}")
        return 1 if failures else 0
    except (DffError, ImgError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
