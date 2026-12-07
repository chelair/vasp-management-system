"""Deterministic checks of the same local input files used by project delivery.

No source edits, synchronization, execution or scientific-convergence claims.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from ai_workspace import project_root
from batch_check import parse_poscar_layout
from dates import now_iso
from input_state import parse_incar_text
from project_export import collect
from path_exclusions import is_excluded, normalize_exclusions
from structure_check_evidence import open_directory, read_file
from task_paths import task_dir
import os

VERSION = "source-check.3"
STAGES = {"opt": "结构优化", "static": "静态", "dos": "DOS/PDOS", "frequency": "频率", "neb": "NEB", "md": "分子动力学", "unknown": "未声明"}
ALIASES = {"relax": "opt", "optimization": "opt", "ele": "static", "scf": "static", "pdos": "dos", "frac": "frequency", "freq": "frequency"}


@dataclass(frozen=True)
class ParameterRule:
    tag: str
    family: str
    level: str


# Add a tag here to extend cross-stage comparability checks without changing the UI.
PARAMETER_RULES = tuple(ParameterRule(tag, family, level) for family, level, tags in (
    ("核心精度", "FAIL", ("ENCUT", "SIGMA", "EDIFF", "EDIFFG")),
    ("横向可比性", "WARN", ("PREC", "ISMEAR", "IVDW", "GGA", "METAGGA", "LREAL", "LASPH")),
    ("自旋与磁性", "FAIL", ("ISPIN", "LSORBIT", "LNONCOLLINEAR")),
    ("自旋与磁性", "WARN", ("NUPDOWN",)),
    ("功能与泛函", "WARN", ("LDAU", "LDAUTYPE", "LHFCALC", "AEXX", "HFSCREEN")),
) for tag in tags)
REQUIRED = {"ENCUT", "SIGMA", "EDIFF", "EDIFFG"}


def canonical(value: str) -> str:
    text = " ".join(value.upper().split())
    if text in {"T", "TRUE", ".TRUE."}:
        return "TRUE"
    if text in {"F", "FALSE", ".FALSE."}:
        return "FALSE"
    try:
        number = Decimal(text.replace("D", "E"))
        if not number.is_finite():
            return text
        return str(number.normalize()) if number else "0"
    except InvalidOperation:
        return text


def vector(value: str) -> list[str]:
    values = []
    for token in value.replace(",", " ").split():
        match = re.fullmatch(r"(?:(\d+)\*)?([-+]?\d*\.?\d+(?:[EeDd][-+]?\d+)?)", token)
        if not match:
            raise ValueError(f"无法解析数组项 {token}")
        count = int(match[1] or 1)
        if count < 1 or len(values) + count > 60000:
            raise ValueError("数组重复数量无效或超过60000项")
        values.extend([canonical(match[2])] * count)
    if not values:
        raise ValueError("数组为空")
    return values


def poscar(text: str) -> dict:
    lines = text.splitlines()
    if len(lines) < 8:
        raise ValueError("POSCAR 不完整")
    fifth = lines[5].split("!", 1)[0].split("#", 1)[0].split()
    index = 5 if fifth and all(re.fullmatch(r"\d+", token) for token in fifth) else 6
    counts = lines[index].split("!", 1)[0].split("#", 1)[0].split()
    if not counts or any(not re.fullmatch(r"\d+", token) for token in counts) or not 1 <= sum(map(int, counts)) <= 20000:
        raise ValueError("POSCAR 原子计数无效，读取范围为1至20000原子")
    layout = parse_poscar_layout(text)
    if index == 5:
        layout["species"] = None
    mode = index + 1
    selective = lines[mode].strip().lower().startswith("s")
    mode += int(selective)
    if mode >= len(lines) or lines[mode].strip().lower()[:1] not in {"d", "c", "k"}:
        raise ValueError("POSCAR 缺少坐标模式")
    coordinates = lines[mode + 1:mode + 1 + layout["n_atoms"]]
    if len(coordinates) != layout["n_atoms"]:
        raise ValueError("POSCAR 坐标数量与原子数不一致")
    axes = []
    for line in coordinates:
        tokens = line.split()
        if len(tokens) < 3:
            raise ValueError("POSCAR 坐标不完整")
        for token in tokens[:3]:
            if not Decimal(token.replace("D", "E").replace("d", "e")).is_finite():
                raise ValueError("POSCAR 坐标必须有限")
        flags = [token.upper() for token in tokens[3:6]]
        if selective and (len(flags) != 3 or any(flag not in {"T", "F"} for flag in flags)):
            raise ValueError("Selective dynamics 三方向标志不完整")
        axes.append([flag == "F" for flag in flags] if selective else [False] * 3)
    return {**layout, "axes": axes,
            "atoms": [symbol for symbol, count in zip(layout["species"] or [], layout["counts"]) for _ in range(count)]}


def stage_for(path: str, task: dict, declarations: dict, metadata: dict) -> tuple[str, str]:
    for value, source in ((declarations.get(path), "本次声明"), (metadata.get(path), "项目元数据"),
                          (task.get("source_check_stage") or task.get("stage"), "任务元数据")):
        if value:
            stage = ALIASES.get(str(value).lower(), str(value).lower())
            return (stage if stage in STAGES else "unknown"), source
    for part in reversed(path.lower().split("/")):
        for token in reversed(re.split(r"[_@\-]", part)):
            stage = ALIASES.get(token, token)
            if stage in STAGES and stage != "unknown":
                return stage, "目录命名"
    fallback = {"opt": "opt", "ele": "static", "ele_diff": "static", "frac": "frequency", "neb": "neb"}
    return fallback.get(task.get("task_type"), "unknown"), "任务类型"


def load_records(project: dict, declarations: dict, exclusions: list[str]) -> tuple[list[dict], list[str]]:
    root = project_root(project)
    files, warnings = collect(project)
    folders = defaultdict(dict)
    for entry in files:
        if entry.name.startswith("计算文件/") and Path(entry.name).name in {"INCAR", "POSCAR", "POTCAR"}:
            folder, name = entry.name[len("计算文件/"):].rsplit("/", 1)
            folders[folder][name] = entry.source
    tasks = {}
    for task in project.get("tasks", []):
        tasks.setdefault(task_dir(project["name"], task).relative_to(root).as_posix(), task)
    cache = {}

    def read(path):
        if path is None:
            return {"status": "MISSING", "error": "本地文件缺失"}
        if path not in cache:
            fd = None
            try:
                fd = open_directory(path.parent)
                text, info = read_file(fd, path.name)
                cache[path] = {"status": "AVAILABLE", "text": text, "file": path.relative_to(root).as_posix(), **info}
            except (OSError, ValueError) as exc:
                cache[path] = {"status": "UNREADABLE", "error": str(exc), "file": path.relative_to(root).as_posix()}
            finally:
                if fd is not None:
                    os.close(fd)
        return cache[path]

    records = []
    all_paths = sorted(set(tasks) | set(folders))
    neb_roots = [path for path, task in tasks.items() if task.get("task_type") == "neb"]
    for path in all_paths:
        if any(path.startswith(parent + "/") and re.fullmatch(r"[0-9]+", path[len(parent) + 1:]) for parent in neb_roots):
            continue
        task = tasks.get(path) or next((task for parent, task in sorted(tasks.items(), key=lambda item: -len(item[0])) if path.startswith(parent + "/")), {})
        stage, stage_source = stage_for(path, task, declarations, project.get("source_check_stages") or {})
        if is_excluded(path, exclusions):
            records.append({"directory": path, "stage": stage, "stage_source": stage_source,
                            "params": {}, "inputs": {}, "images": [], "excluded": True})
            continue
        inputs = {name: read(folders[path].get(name)) for name in ("INCAR", "POSCAR", "POTCAR")}
        images = []
        if task.get("task_type") == "neb":
            for folder in sorted(folders):
                if folder.startswith(path + "/") and re.fullmatch(r"[0-9]+", folder[len(path) + 1:]):
                    images.append({"directory": folder, "input": read(folders[folder].get("POSCAR"))})
            if images:
                inputs["POSCAR"] = images[0]["input"]
        params = {}
        if inputs["INCAR"]["status"] == "AVAILABLE":
            statements = [part for line in inputs["INCAR"]["text"].splitlines() for part in line.split("#", 1)[0].split("!", 1)[0].split(";")]
            params = parse_incar_text("\n".join(statements))
        records.append({"directory": path, "stage": stage, "stage_source": stage_source,
                        "params": params, "inputs": inputs, "images": images})
    unknown = set(declarations) - {row["directory"] for row in records}
    if unknown:
        raise ValueError("阶段声明包含当前项目之外或不存在的目录：" + ", ".join(sorted(unknown)))
    return records, warnings


def check_records(records: list[dict]) -> list[dict]:
    findings = []

    def emit(rule, family, level, title, message, rows, parameter=None, values=None, source_file="INCAR"):
        evidence = []
        for index, row in enumerate(rows):
            source = row["inputs"].get(source_file, {})
            evidence.append({"directory": row["directory"], "stage": row["stage"],
                             "value": values[index] if values is not None else row["params"].get(parameter, "未设置"),
                             "file": source.get("file"), "sha256": source.get("sha256"),
                             "sources": [{"file": info.get("file"), "sha256": info.get("sha256")} for info in row["inputs"].values() if info.get("sha256")]})
        findings.append({"rule_id": rule, "family": family, "level": level, "title": title, "message": message,
                         "parameter": parameter, "directories": [row["directory"] for row in rows], "evidence": evidence})

    active = [row for row in records if row["inputs"]["INCAR"]["status"] == "AVAILABLE"]
    for rule in PARAMETER_RULES:
        comparable = [row for row in active if rule.tag != "SIGMA" or row["stage"] != "frequency"]
        rows = [row for row in comparable if rule.tag in row["params"]]
        if not rows:
            if rule.tag in REQUIRED and comparable:
                emit("consistency." + rule.tag, rule.family, "WARN", f"{rule.tag} 未显式设置", "不能把省略值当成已核实的一致参数。", comparable, rule.tag)
            continue
        groups = set()
        try:
            groups = {canonical(row["params"][rule.tag]) for row in rows}
        except ValueError:
            emit("consistency." + rule.tag, rule.family, "FAIL", f"{rule.tag} 包含无效数值", "数值必须有限。", rows, rule.tag)
            continue
        emit("consistency." + rule.tag, rule.family, rule.level if len(groups) > 1 else "PASS",
             f"{rule.tag} {'跨目录不一致' if len(groups) > 1 else '显式值一致'}",
             ("SIGMA 在非频率目录间比较；频率阶段按0.05独立校验。" if rule.tag == "SIGMA" else "可比性参数跨阶段比较；阶段声明不会豁免此项。") if len(rows) > 1 else "只有一个显式值，尚无跨目录对照。", rows, rule.tag)
        missing = [row for row in comparable if rule.tag not in row["params"]]
        if missing:
            emit("missing." + rule.tag, rule.family, "WARN", f"部分目录未设置 {rule.tag}", "这些目录的有效值尚未核实，不与显式设置自动视为相同。", missing, rule.tag)

    magnetism = defaultdict(list)
    hubbard = defaultdict(list)
    if any("MAGMOM" in row["params"] for row in active):
        missing = [row for row in active if "MAGMOM" not in row["params"]]
        if missing:
            emit("magmom.missing", "自旋与磁性", "WARN", "部分目录未显式设置 MAGMOM", "默认初始磁矩尚未核实，不能与其他目录自动视为一致。", missing, "MAGMOM")
    for row in records:
        path, params, inputs = row["directory"], row["params"], row["inputs"]
        missing = [name for name, info in inputs.items() if info["status"] != "AVAILABLE"]
        if missing:
            emit("inputs.available", "输入完整性", "WARN", "本地输入不完整或不可读取", "、".join(missing) + "：缺失、符号链接、空文件、变化中或超出读取范围均不会当作已通过。", [row], values=[", ".join(missing)])
        structure = None
        if inputs["POSCAR"]["status"] == "AVAILABLE":
            try:
                structure = poscar(inputs["POSCAR"]["text"])
            except (ValueError, IndexError, InvalidOperation) as exc:
                emit("poscar.valid", "跨文件", "FAIL", "POSCAR 无法解析", str(exc), [row], values=[inputs["POSCAR"].get("file")], source_file="POSCAR")
        row["structure"] = structure
        if structure and inputs["POTCAR"]["status"] == "AVAILABLE":
            titles = re.findall(r"^\s*TITEL\s*=\s*\S+\s+([A-Z][a-z]?)(?:[_\s]|$)", inputs["POTCAR"]["text"], re.M)
            species = structure["species"]
            level = "WARN" if not species or not titles else "PASS" if species == titles else "FAIL"
            emit("potcar.order", "跨文件", level, "POSCAR / POTCAR 元素顺序",
                 "按 TITEL 中的元素顺序逐项核对；缺元素名或 TITEL 时不能验证。", [row],
                 values=[f"POSCAR: {species}; POTCAR: {titles}; 来源: {inputs['POSCAR'].get('file')} / {inputs['POTCAR'].get('file')}"], source_file="POTCAR")
        for tag in ("LDAU", "LHFCALC", "LSORBIT", "LNONCOLLINEAR", "LASPH"):
            if tag in params and canonical(params[tag]) not in {"TRUE", "FALSE"}:
                emit("parameter.valid." + tag, "参数有效性", "FAIL", f"{tag} 布尔值无效", "应为 VASP 可识别的 T/F 或 .TRUE./.FALSE.。", [row], tag)
        for tag in ("ENCUT", "SIGMA", "EDIFF", "EDIFFG", "NSW", "IBRION", "ISPIN", "POTIM", "NELM", "NUPDOWN"):
            if tag not in params:
                continue
            try:
                value = Decimal(canonical(params[tag]))
                valid = value.is_finite()
                if tag in {"ENCUT", "EDIFF", "NELM"}:
                    valid &= value > 0
                if tag in {"SIGMA", "NSW"}:
                    valid &= value >= 0
                if tag in {"NSW", "IBRION", "ISPIN", "NELM"}:
                    valid &= value == value.to_integral_value()
                if tag == "ISPIN":
                    valid &= value in (1, 2)
                if not valid:
                    raise ValueError("数值范围或整数约束不符合 VASP 参数定义")
            except (ValueError, InvalidOperation):
                emit("parameter.valid." + tag, "参数有效性", "FAIL", f"{tag} 数值无效", "检查有限数、正负范围与整数要求。", [row], tag)

        expectations = {"static": {"IBRION": {"-1"}, "NSW": {"0"}}, "dos": {"IBRION": {"-1"}, "NSW": {"0"}},
                        "opt": {"IBRION": {"1", "2", "3"}}, "neb": {"IBRION": {"1", "2", "3"}},
                        "frequency": {"IBRION": {"5", "6", "7", "8"}, "SIGMA": {"0.05"}}, "md": {"IBRION": {"0"}}}
        if row["stage"] == "unknown":
            emit("stage.declared", "阶段匹配", "WARN", "计算阶段未确定", "请在阶段声明中明确用途；不按 INCAR 内容反推阶段以掩盖冲突。", [row])
        for tag, allowed in expectations.get(row["stage"], {}).items():
            value = canonical(params[tag]) if tag in params else None
            emit("stage." + tag, "阶段匹配", "WARN" if value is None else "PASS" if value in allowed else "FAIL",
                 f"{STAGES[row['stage']]}阶段的 {tag}", "本阶段允许值：" + ", ".join(sorted(allowed)), [row], tag)
        if row["stage"] in {"opt", "neb", "md"}:
            try:
                valid = Decimal(canonical(params.get("NSW", "0"))) > 0
            except (ValueError, InvalidOperation):
                valid = False
            emit("stage.NSW", "阶段匹配", "PASS" if valid else "WARN" if "NSW" not in params else "FAIL", "离子运动阶段需要 NSW > 0", "仅在优化、NEB和分子动力学阶段检查，不要求各阶段NSW相同。", [row], "NSW")
        if row["stage"] == "md":
            try:
                valid = Decimal(canonical(params.get("POTIM", "0"))) > 0
            except (ValueError, InvalidOperation):
                valid = False
            emit("stage.POTIM", "阶段匹配", "PASS" if valid else "WARN" if "POTIM" not in params else "FAIL", "分子动力学需要正的 POTIM", "时间步长必须大于0；优化/VTST NEB不套用此约束。", [row], "POTIM")
        if structure:
            atoms, species = structure["atoms"], structure["species"]
            if "MAGMOM" in params:
                try:
                    values = vector(params["MAGMOM"])
                    noncollinear = any(canonical(params.get(tag, "F")) == "TRUE" for tag in ("LNONCOLLINEAR", "LSORBIT"))
                    width = 3 if noncollinear else 1
                    expected = width * structure["n_atoms"]
                    valid = len(values) == expected
                    emit("magmom.length", "自旋与磁性", "PASS" if valid else "FAIL", "MAGMOM 数量与 POSCAR 原子数", f"期望 {expected} 项，实际 {len(values)} 项；支持 n*value 展开及非共线3N。", [row], "MAGMOM")
                    if valid and atoms:
                        per_element = defaultdict(list)
                        for index, element in enumerate(atoms):
                            per_element[element].append(tuple(values[index * width:(index + 1) * width]))
                        identity = (tuple(sorted(Counter(atoms).items())), width)
                        magnetism[identity].append((row, dict(per_element)))
                except ValueError as exc:
                    emit("magmom.length", "自旋与磁性", "FAIL", "MAGMOM 数组无效", str(exc), [row], "MAGMOM")
            for tag in ("LDAUL", "LDAUU", "LDAUJ"):
                if tag not in params:
                    if canonical(params.get("LDAU", "F")) == "TRUE":
                        emit("hubbard.missing." + tag, "功能与泛函", "WARN", f"已启用 LDAU 但未设置 {tag}", "有效默认值尚未核实。", [row], tag)
                    continue
                try:
                    values = vector(params[tag])
                    valid = len(values) == len(structure["counts"])
                    if tag == "LDAUL":
                        valid &= all(Decimal(value) == Decimal(value).to_integral_value() and Decimal(value) >= -1 for value in values)
                    emit("hubbard.length." + tag, "功能与泛函", "PASS" if valid else "FAIL", f"{tag} 数量与 POSCAR 元素种类", f"期望 {len(structure['counts'])} 项，实际 {len(values)} 项；U/J/L按元素种类定义，再映射到对应原子，不能按原子总数检查。", [row], tag)
                    if valid and species and canonical(params.get("LDAU", "T")) != "FALSE":
                        if len(set(species)) == len(species):
                            for element, value in zip(species, values):
                                hubbard[tag, element].append((row, value))
                        else:
                            emit("hubbard.mapping", "功能与泛函", "WARN", "重复元素物种的 U 分组需确认", "不能仅按元素名称合并不同赝势/U分组。", [row], tag)
                except ValueError as exc:
                    emit("hubbard.length." + tag, "功能与泛函", "FAIL", f"{tag} 数组无效", str(exc), [row], tag)

        images = row["images"]
        if images:
            masks = []
            for image in images:
                try:
                    if image["input"]["status"] != "AVAILABLE":
                        raise ValueError("映像POSCAR缺失或不可读取")
                    parsed = poscar(image["input"]["text"])
                    masks.append((image["directory"], parsed, image["input"]))
                except (ValueError, InvalidOperation, IndexError) as exc:
                    emit("neb.fixed", "NEB固定原子", "WARN", "NEB 映像约束无法完整核对", f"{image['directory']}: {exc}", [row])
            if masks:
                ref = masks[0][1]
                incompatible = [path for path, parsed, _ in masks if parsed["atoms"] != ref["atoms"] or parsed["counts"] != ref["counts"]]
                changed = [path for path, parsed, _ in masks if parsed["axes"] != ref["axes"]]
                mask_rows = [{**row, "directory": path, "inputs": {"POSCAR": source}} for path, _, source in masks]
                mask_values = []
                for _, parsed, _ in masks:
                    different = [index for index, (reference, current) in enumerate(zip(ref["axes"], parsed["axes"])) if reference != current]
                    detail = [{"atom": index + 1, "reference_fixed_axes": ref["axes"][index], "fixed_axes": parsed["axes"][index]} for index in different[:20]]
                    mask_values.append(f"原子数 {parsed['n_atoms']}；与参考的约束差异 {len(different)} 项（最多列出20项）：{detail}")
                emit("neb.fixed", "NEB固定原子", "FAIL" if incompatible or changed else "PASS" if ref["species"] else "WARN", "同一 NEB 路径固定原子与方向",
                     "原子数/元素顺序不同：" + str(incompatible) + "；三方向约束不同：" + str(changed) if incompatible or changed else "已读取映像的 T/F 标志一致，但缺少元素名，原子对应尚未核实。" if not ref["species"] else "已读取的映像按原子序号及三个方向的 T/F 逐项一致。", mask_rows, values=mask_values, source_file="POSCAR")
            try:
                expected = int(params["IMAGES"]) + 2
            except (KeyError, ValueError):
                expected = None
            labels = sorted(int(image["directory"].rsplit("/", 1)[1]) for image in images)
            if expected is None or labels != list(range(expected)):
                emit("neb.coverage", "NEB固定原子", "WARN", "NEB 映像覆盖尚未完整核实", f"本地映像 {labels}；IMAGES={params.get('IMAGES', '未设置')}，缺图不能作为全路径通过。", [row])
        elif row["stage"] == "neb":
            emit("neb.fixed", "NEB固定原子", "WARN", "NEB 尚无本地映像 POSCAR", "无法核对固定原子。", [row])

    for entries in magnetism.values():
        if len(entries) > 1:
            different = any(value != entries[0][1] for _, value in entries[1:])
            emit("magmom.drift", "自旋与磁性", "WARN" if different else "PASS", "MAGMOM 按对应原子比较",
                 "仅比较元素组成相同、分量数相同的目录，按元素及组内原子序号对齐初始磁矩；不证明物理位点或最终磁态相同。", [row for row, _ in entries], "MAGMOM")
    if len(magnetism) > 1:
        emit("magmom.mapping", "自旋与磁性", "WARN", "部分目录 MAGMOM 无法逐原子对齐", "不同组成或自旋分量数不直接比较原始数组；各目录长度仍独立校验。", [row for entries in magnetism.values() for row, _ in entries], "MAGMOM")
    for (tag, element), entries in hubbard.items():
        if len(entries) > 1:
            different = len({value for _, value in entries}) > 1
            emit("hubbard.drift." + tag, "功能与泛函", "WARN" if different else "PASS", f"{tag} 的 {element} 参数映射",
                 "按POSCAR元素身份映射，不直接比较不同元素排序的数组文本。", [row for row, _ in entries], tag, [f"{element}: {value}" for _, value in entries])
    grouped = {}
    for item in findings:
        key = (item["rule_id"], item["family"], item["level"], item["title"], item["parameter"])
        evidence = [{**entry, "message": item["message"]} for entry in item["evidence"]]
        if key not in grouped:
            grouped[key] = {**item, "evidence": evidence}
        else:
            existing = grouped[key]
            existing["directories"] = list(dict.fromkeys(existing["directories"] + item["directories"]))
            existing["evidence"].extend(evidence)
            if existing["message"] != item["message"]:
                existing["message"] = "同类检查已合并；具体原因见各目录证据。"
    return list(grouped.values())


def check_project(project: dict, declarations: dict | None = None, exclude_directories: list[str] | None = None) -> dict:
    exclusions = normalize_exclusions(exclude_directories)
    all_records, warnings = load_records(project, declarations or {}, exclusions)
    unknown = [path for path in exclusions if not any(is_excluded(row["directory"], [path]) for row in all_records)]
    if unknown:
        raise ValueError("排除项不是当前项目的计算目录：" + ", ".join(unknown))
    records = [row for row in all_records if not row.get("excluded")]
    excluded = [row["directory"] for row in all_records if row.get("excluded")]
    if excluded:
        warnings.append(f"本次已排除 {len(excluded)} 个计算目录；结论仅适用于其余 {len(records)} 个目录，不代表全项目通过。")
    findings = check_records(records)
    counts = {level: sum(item["level"] == level for item in findings) for level in ("PASS", "WARN", "FAIL")}
    return {"version": VERSION, "checked_at": now_iso(), "project_name": project["name"],
            "status": "FAIL" if counts["FAIL"] else "WARN" if counts["WARN"] or warnings or not records else "PASS",
            "summary": {**counts, "directories": len(records), "excluded_directories": len(excluded), "readable_incar": sum(row["inputs"]["INCAR"]["status"] == "AVAILABLE" for row in records)},
            "directories": [{"directory": row["directory"], "stage": row["stage"], "stage_source": row["stage_source"], "excluded": bool(row.get("excluded")),
                             "inputs": {name: {key: value for key, value in info.items() if key != "text"} for name, info in row["inputs"].items()}} for row in all_records],
            "exclude_directories": exclusions,
            "findings": findings, "warnings": warnings,
            "stages": [{"value": key, "label": label} for key, label in STAGES.items()],
            "rules": [{"id": "consistency." + rule.tag, "parameter": rule.tag, "family": rule.family, "level": rule.level, "scope": "project_non_frequency" if rule.tag == "SIGMA" else "project_cross_stage"} for rule in PARAMETER_RULES]}
