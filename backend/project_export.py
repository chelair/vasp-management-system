"""Read-only project extraction; local mirrors are not complete remote archives."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile

from ai_workspace import directory, project_root
from task_paths import task_dir
from path_exclusions import is_excluded, normalize_exclusions


VASP_FILES = {
    "INCAR", "KPOINTS", "POSCAR", "POTCAR", "CONTCAR", "OUTCAR", "OSZICAR",
    "LOCPOT", "CHG", "CHGCAR", "WAVECAR", "WAVEDER", "DOSCAR", "EIGENVAL",
    "PROCAR", "IBZKPT", "PCDAT", "XDATCAR", "REPORT", "vasprun.xml", "vaspout.h5",
    "DYNMAT", "HESSIAN", "PARCHG", "ELFCAR", "AECCAR0", "AECCAR1", "AECCAR2", "result",
}
RESULT_SUFFIXES = {".json", ".dat", ".csv", ".txt", ".cif", ".png", ".jpg", ".jpeg", ".svg", ".pdf"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".svg", ".cif"}


@dataclass
class ExportFile:
    name: str
    size: int
    source: Path | None = None
    content: bytes | None = None


def report_file(project: dict, report_id: str) -> ExportFile:
    from report_store import list_reports, render_saved_html

    def belongs(metadata):
        return (str(metadata["project_id"]) == str(project.get("project_id")) if metadata.get("project_id")
                else metadata.get("project_name") == project["name"])

    entry = next((entry for entry in list_reports() if entry.get("report_id") == report_id and belongs(entry)), None)
    if entry is None:
        raise ValueError("所选项目报告不存在或不属于当前项目，请刷新后重新选择")
    doc, html = render_saved_html(report_id)
    metadata = doc.get("metadata") or {}
    if not belongs(metadata):
        raise ValueError("报告内容与当前项目不匹配")
    date = str(metadata.get("generated_at") or "")[:10]
    suffix = "_" + date if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date) else ""
    content = html.encode("utf-8")
    return ExportFile(f"结果文件/{project['name']}_项目报告{suffix}.html", len(content), content=content)


def collect(project: dict, report_id: str | None = None) -> tuple[list[ExportFile], list[str]]:
    root = project_root(project)
    entries: dict[str, ExportFile] = {}
    warnings = set()

    def safe(path: Path) -> bool:
        relative = path.relative_to(root)
        current = root
        for part in ("", *relative.parts):
            current = current / part
            if current.is_symlink():
                warnings.add("已跳过符号链接，避免提取到其他目录的数据。")
                return False
        return True

    def add(path: Path, name: str) -> None:
        if safe(path) and path.is_file():
            entries[name] = ExportFile(name, path.stat().st_size, source=path)

    def raw(base: Path, target: str) -> None:
        if not safe(base) or not base.is_dir():
            return
        for path in sorted(base.iterdir()):
            if path.name in VASP_FILES or re.fullmatch(r"PARCHG\.[0-9.]+", path.name):
                add(path, f"计算文件/{target}/{path.name}")

    def structures(base: Path, target: str) -> None:
        if not safe(base) or not base.is_dir():
            return
        for path in sorted(base.iterdir()):
            if path.name.startswith(".") or not safe(path):
                continue
            if path.is_dir():
                if path.name in {"files", "images", "neb_images", "reports", "structure"}:
                    structures(path, target)
                elif path.name in {"bader", "pdos", "workfunction", "diffcharge_files"} or re.fullmatch(r"[0-9]+", path.name):
                    structures(path, f"{target}/{path.name}")
            elif path.suffix.lower() == ".cif":
                add(path, f"结构文件/{target}/{path.name}")

    def results(base: Path, target: str, suffixes=RESULT_SUFFIXES, *, unwrap_images=False) -> None:
        if not safe(base) or not base.is_dir():
            return
        for path in sorted(base.iterdir()):
            if path.name.startswith(".") or path.name in {"meta.json", "status.json"}:
                continue
            if not safe(path):
                continue
            if path.is_dir():
                child_target = target if unwrap_images and path.name == "images" else f"{target}/{path.name}"
                results(path, child_target, suffixes, unwrap_images=unwrap_images)
            elif path.suffix.lower() in suffixes or path.name in {"CONTCAR", "POSCAR", "DOSCAR"}:
                add(path, f"结果文件/{target}/{path.name}")

    def summary(base: Path, target: str, fields: tuple[str, ...]) -> None:
        meta = base / "meta.json"
        if not safe(meta) or not meta.is_file():
            return
        try:
            with directory(meta.parent) as fd:
                file_fd = os.open(meta.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                with os.fdopen(file_fd, "r", encoding="utf-8") as stream:
                    value = json.load(stream)
            selected = {key: value[key] for key in fields if value.get(key) is not None}
            if selected:
                data = (json.dumps(selected, ensure_ascii=False, indent=2) + "\n").encode()
                name = f"结果文件/{target}/summary.json"
                entries[name] = ExportFile(name, len(data), content=data)
        except (ValueError, OSError, AttributeError):
            warnings.add(f"{target} 的分析摘要不可读取，其余已有文件仍可提取。")

    locations = {}
    for task in project.get("tasks", []):
        base = task_dir(project["name"], task)
        try:
            rel = base.relative_to(root)
        except ValueError:
            raise ValueError("任务目录不在当前项目内，无法提取") from None
        if not rel.parts or any(p in {".", ".."} or "\\" in p for p in rel.parts):
            raise ValueError("任务目录不合法，无法提取")
        locations.setdefault(base, task)

    missing = 0
    for base, task in sorted(locations.items()):
        if not safe(base):
            continue
        if not base.is_dir():
            missing += 1
            continue
        target = base.relative_to(root).as_posix()
        structures(base, target)
        # The standard files/<image>/ mirror wins over legacy NEB layouts.
        raw(base, target)
        raw(base / "files", target)
        if task.get("task_type") == "neb":
            for source in (base, base / "files" / "neb_images", base / "files"):
                if not safe(source) or not source.is_dir():
                    continue
                for image in sorted(source.iterdir()):
                    if re.fullmatch(r"[0-9]+", image.name):
                        raw(image, f"{target}/{image.name}")

        for folder in ("bader", "pdos", "workfunction"):
            results(base / folder, f"{target}/{folder}")
        summary(base / "bader", f"{target}/bader", ("zval", "charge_header", "result"))
        summary(base / "workfunction", f"{target}/workfunction", ("result",))
        # CIFs needed to use the images are kept beside them, without reports/structure wrappers.
        results(base / "reports" / "structure", f"{target}/images", IMAGE_SUFFIXES, unwrap_images=True)
        results(base / "images", f"{target}/images", IMAGE_SUFFIXES)
        diff = base / "diffcharge_files"
        if safe(diff) and diff.is_dir():
            for block in sorted(diff.iterdir()):
                if re.fullmatch(r"[0-9]+", block.name):
                    raw(block, f"{target}/diffcharge_files/{block.name}")
                    raw(block / "files", f"{target}/diffcharge_files/{block.name}")
            for name in ("CHGCAR_diff", "CHGCAR_diff.vasp"):
                add(diff / "chgfiles" / name, f"结果文件/{target}/diffcharge/{name}")
            results(diff / "images", f"{target}/images", IMAGE_SUFFIXES)
    if report_id is not None:
        report = report_file(project, report_id)
        entries[report.name] = report
    if missing:
        warnings.add(f"{missing} 个任务目录尚无本地数据，已跳过。")
    return sorted(entries.values(), key=lambda entry: entry.name), sorted(warnings)


def preview(project: dict, report_id: str | None = None, exclude_paths: list[str] | None = None) -> dict:
    exclusions = normalize_exclusions(exclude_paths)
    all_files, warnings = collect(project, report_id)
    files = [item for item in all_files if not is_excluded(item.name, exclusions)]
    return {
        "project_name": project["name"],
        "file_count": len(files),
        "bytes": sum(item.size for item in files),
        "calculation_count": sum(item.name.startswith("计算文件/") for item in files),
        "result_count": sum(item.name.startswith("结果文件/") for item in files),
        "structure_count": sum(item.name.startswith("结构文件/") for item in files),
        "paths": [item.name for item in files],
        "available_paths": [item.name for item in all_files],
        "exclude_paths": exclusions,
        "excluded_count": len(all_files) - len(files),
        "warnings": warnings,
    }


def build_archive(project: dict, report_id: str | None = None, exclude_paths: list[str] | None = None) -> Path:
    exclusions = normalize_exclusions(exclude_paths)
    files, _ = collect(project, report_id)
    files = [item for item in files if not is_excluded(item.name, exclusions)]
    if not files:
        raise ValueError("排除后没有可打包的文件，请调整排除项" if exclusions else "此项目还没有可提取的本地计算、结果或 CIF 结构文件")
    fd, name = tempfile.mkstemp(prefix="vasp-export-", suffix=".zip")
    os.close(fd)
    archive = Path(name)
    try:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as output:
            for item in files:
                if item.source is None:
                    output.writestr(item.name, item.content)
                    continue
                with directory(item.source.parent) as parent_fd:
                    file_fd = os.open(item.source.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
                    with os.fdopen(file_fd, "rb") as source, output.open(item.name, "w", force_zip64=True) as target:
                        before = os.fstat(source.fileno())
                        if before.st_size != item.size:
                            raise ValueError("提取期间文件发生变化，请稍后重试")
                        remaining = item.size
                        while remaining:
                            chunk = source.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise ValueError("提取期间文件发生变化，请稍后重试")
                            target.write(chunk)
                            remaining -= len(chunk)
                        after = os.fstat(source.fileno())
                        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                            raise ValueError("提取期间文件发生变化，请稍后重试")
        return archive
    except BaseException:
        archive.unlink(missing_ok=True)
        raise
