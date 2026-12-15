"""巡检编排：上传 batch_check → 服务器批量解析 → 结果回填 → 归档（对齐参考 check_remote.py）。

Web 化改造：
- 不再生成 HTML 报告（由前端巡检中心页面呈现）；
- batch_check.py / check_registry.json 由本系统上传到服务器（无需手动部署）；
- 支持 VASP_SSH_MOCK 本地模拟，便于离线验证；
- 状态回填复用 storage.update_task_status（与 project_db.py 一致的状态机）。
"""

import base64
import json
import re
import shlex
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

import ssh
from checks_store import archive_results, invalidate_cache, record_run
from cif_convert import convert_structure_to_cif
from config import CONFIG_DIR, DEFAULTS_DIR, PROJECTS_DIR, ensure_data_dirs, load_servers
from continuation import compute_g_correction
from dates import now_iso
from input_state import SNAPSHOT_FILES, _download_mirror_file, _download_text, merge_snapshot, pending_files, snapshot_file_meta
from paths import to_remote_rel
from storage import db_transaction, get_project, load_db, update_task_status
from task_paths import local_files_dir, task_dir, task_remote_dir

SKIPPED_STATUSES = ("pending", "archived")
STRUCTURE_OPT_TYPE = "opt"
NEB_TYPE = "neb"


def _ionic_steps(result: Dict[str, Any], task_type: str = "") -> int:
    """离子步数（结构分析 25 步一桶的度量）。

    - opt：巡检结果 force_history 的长度（与详情页展示口径一致）；
    - neb：中间映像离子步的最大值（batch_check 回传的 neb_band_steps）。
    """
    if task_type == NEB_TYPE:
        value = result.get("neb_band_steps")
        try:
            return int(value) if value is not None else 0
        except (TypeError, ValueError):
            return 0
    history = result.get("force_history")
    return len(history) if isinstance(history, list) else 0


def _analysis_bucket(steps: int) -> int:
    """每 25 个离子步一个分析桶：0-24→0，25-49→1，50-74→2…"""
    return steps // 25 if steps > 0 else 0


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def _manifest_entry(project: Dict[str, Any], task: Dict[str, Any]) -> Dict[str, Any]:
    """远端 batch_check 的任务清单条目。"""
    return {
        "task_id": task["task_id"],
        "remote_dir": task_remote_dir(project["server"], task),
        "job_id": task.get("job_id") or "",
        "task_type": task.get("task_type", ""),
        "project_name": project["name"],
    }


def _plan_batches(
    db: Dict[str, Any],
    project_name: Optional[str],
    task_id: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """规划巡检批次：**每个项目一个批次**（同一服务器可多个批次）。

    - 全局巡检：跳过 pending / archived 任务与已关闭项目；无待巡检任务的项目记入 skipped。
    - 单任务巡检：不做状态筛选；自由能组的 opt 任务会带上同目录的 frac 子任务一起检查。
    返回 (batches, skipped_projects)，batch 结构：
      {server, project_name, task_ids, manifest}
    """
    batches: List[Dict[str, Any]] = []
    skipped: List[str] = []

    if task_id is not None:
        pair = _find_task(db, project_name, task_id)
        if pair is None:
            raise ValueError(f"任务 '{task_id}' 不存在")
        project, task = pair
        # 已关闭（归档）的任务不允许再巡检：否则观测状态会把 archived 覆盖回去
        if str(task.get("status") or "") == "archived":
            raise ValueError(
                f"任务「{task.get('model_name') or task_id}」已关闭（归档），"
                "请先「重新打开」再巡检"
            )
        server = project.get("server") or ""
        if not server:
            raise ValueError(f"任务 '{task_id}' 未配置服务器，无法巡检")
        targets = [task]
        # 自由能 opt 单任务巡检：顺带检查其 frac 频率矫正子任务
        # （frac 目录有输出才产生数据，未收敛/未生成时结果为空，不影响主任务）
        if (
            task.get("task_type") == STRUCTURE_OPT_TYPE
            and (task.get("group") or {}).get("group_type") == "free_energy"
        ):
            frac_task = next(
                (
                    t
                    for t in project.get("tasks", [])
                    if t.get("dir_path") == f"{task.get('dir_path', '')}/frac"
                ),
                None,
            )
            if frac_task is not None:
                targets.append(frac_task)
        # 电子结构单任务巡检：顺带检查其差分电荷分块子任务（分块是附属任务，
        # 列表里不单独成行，但状态要在 ele 详情里显示）
        if str(task.get("task_type") or "") == "ele":
            from ele_diff import diff_charge_blocks

            targets.extend(diff_charge_blocks(project, task))
        return (
            [
                {
                    "server": server,
                    "project_name": str(project.get("name") or ""),
                    "task_ids": [t["task_id"] for t in targets],
                    "manifest": [_manifest_entry(project, t) for t in targets],
                }
            ],
            [],
        )

    for project in db.get("projects", []):
        if project_name is not None and project.get("name") != project_name:
            continue
        name = str(project.get("name") or "")
        # 已关闭的项目不再巡检（关闭前提是全部任务已归档，正常情况下也不会命中）
        if project.get("closed"):
            skipped.append(name)
            continue
        targets = [
            t
            for t in project.get("tasks", [])
            if t.get("status") not in SKIPPED_STATUSES
        ]
        if not targets or not project.get("server"):
            skipped.append(name)
            continue
        batches.append(
            {
                "server": project.get("server"),
                "project_name": name,
                "task_ids": [t["task_id"] for t in targets],
                "manifest": [_manifest_entry(project, t) for t in targets],
            }
        )
    return batches, skipped


def _find_task(
    db: Dict[str, Any],
    project_name: Optional[str],
    task_id: str,
) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """直接定位任务（单任务巡检用，不做任何状态筛选）。"""
    for project in db.get("projects", []):
        if project_name is not None and project.get("name") != project_name:
            continue
        for task in project.get("tasks", []):
            if task.get("task_id") == task_id:
                return project, task
    return None


def _ensure_scripts(server: str) -> None:
    """把巡检脚本、共享LSF解析器及规则上传到服务器（每服务器每轮一次）。"""
    servers = load_servers()
    cfg = servers.get(server)
    if cfg is None:
        raise ValueError(f"服务器 '{server}' 未在 servers.json 中配置")
    batch_path = cfg.get("batch_check_path")
    if not batch_path:
        raise ValueError(f"服务器 '{server}' 未配置 batch_check_path")

    script_local = Path(__file__).resolve().parent / "batch_check.py"
    registry_local = Path(__file__).resolve().parent / "check_registry.json"
    # 报错知识库：优先用用户可编辑的 data/config/check_errors.json（改完下一轮生效），
    # 缺失时退回仓库默认值
    ensure_data_dirs()
    errors_local = CONFIG_DIR / "check_errors.json"
    if not errors_local.is_file():
        errors_local = DEFAULTS_DIR / "check_errors.json"
    # Windows 上 Path.__str__ 会把正斜杠转成反斜杠，远程路径必须统一为正斜杠
    script_dir = str(Path(batch_path).parent).replace("\\", "/")
    ssh.mkdir_remote(server, script_dir)
    ssh.upload_file(server, str(script_local.with_name('lsf_state.py')), f"{script_dir}/lsf_state.py")
    ssh.upload_file(server, str(script_local), batch_path)
    ssh.upload_file(server, str(registry_local), f"{script_dir}/check_registry.json")
    ssh.upload_file(server, str(errors_local), f"{script_dir}/check_errors.json")


def _run_server_batch(
    server: str,
    manifest: List[Dict[str, Any]],
    timestamp: str,
) -> List[Dict[str, Any]]:
    """上传任务清单 → 远端运行 batch_check → 下载结果（脚本/阈值由 _ensure_scripts 预置）。"""
    servers = load_servers()
    cfg = servers.get(server)
    if cfg is None:
        raise ValueError(f"服务器 '{server}' 未在 servers.json 中配置")
    batch_path = cfg.get("batch_check_path")
    if not batch_path:
        raise ValueError(f"服务器 '{server}' 未配置 batch_check_path")
    remote_input = f"/tmp/vasp_tasks_{timestamp}.json"
    remote_output = f"/tmp/vasp_results_{timestamp}.json"

    with tempfile.TemporaryDirectory() as tmp:
        local_input = Path(tmp) / "tasks_to_check.json"
        local_output = Path(tmp) / "check_results.json"
        local_input.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        ssh.upload_file(server, str(local_input), remote_input)
        result = ssh.run_remote(
            server,
            f"python3 {batch_path} {remote_input} {remote_output}",
            timeout=120, lane="inspection",
        )
        if result["exit_code"] != 0:
            raise RuntimeError(
                f"服务器批量检查失败：{(result['stderr'] or result['stdout']).strip()}"
            )
        ok = ssh.download_file(server, remote_output, str(local_output))
        if not ok:
            raise RuntimeError("下载批量检查结果失败")
        return json.loads(local_output.read_text(encoding="utf-8"))


def _sync_and_convert_structure(
    project: Dict[str, Any],
    task: Dict[str, Any],
    latest_dir: str = "",
    used: Optional[Dict[str, str]] = None,
    *, include_outputs: bool = False, metadata: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], bool]:
    """同步输入文件、结束时的输出，并转换本次取得的 POSCAR / CONTCAR。

    目录口径（v0.9.28 起统一为"最新续算目录优先"）：两者都取**最新续算目录 conN**，
    取不到才回退任务主目录 —— 与提交作业、续算、归档、`current_output` 的口径一致。

    为什么改：以前 POSCAR 固定取主目录，而「同步 POSCAR 到远端」是推到 conN 的
    （2026-09-24 用户踩坑：ABS/3 的 con1/POSCAR 是 48 原子 2× 胞，主目录还是 24 原子 1× 胞，
    界面/本地镜像每次都按主目录刷新，看起来"没同步 con1 的 POSCAR"）。
    """
    markers: List[str] = []
    downloaded: set = set()
    converted: set = set()
    current_contcar = False
    local_files = local_files_dir(project["name"], task)
    local_files.mkdir(parents=True, exist_ok=True)
    remote_dir = task_remote_dir(project["server"], task).rstrip("/")

    def _remote_of(name: str) -> str:
        """优先最新续算目录，回退主目录（下载为空时再回退一次，见下）。"""
        return f"{remote_dir}/{latest_dir}/{name}" if latest_dir else f"{remote_dir}/{name}"

    names = ["INCAR", "KPOINTS", "POTCAR", "POSCAR", "CONTCAR"]
    if include_outputs:
        names.extend(("OUTCAR", "OSZICAR", "result"))
    protected = pending_files(task)
    mirror_task = {**task, "project_name": project["name"]}
    pairs = [(name, _remote_of(name)) for name in names]
    if latest_dir:
        markers.append(f"结构对比使用续算输出 {latest_dir}/ 的 POSCAR 与 CONTCAR")
    for filename, remote_path in pairs:
        if filename in protected:
            markers.append(f"{filename} 有未生效草稿，保留本地副本")
            text = _download_text(project["server"], remote_path)
            if text and metadata is not None:
                metadata[filename] = {**snapshot_file_meta(filename, text), "protected": True}
            continue
        ok = False
        # 这次实际用的目录（"" = 任务主目录）：写进 task.last_structure_dirs，
        # 「查看原子受力」按它取力，保证受力与界面显示的 CONTCAR 来自同一个目录。
        source_dir = latest_dir
        try:
            ok = _download_mirror_file(project["server"], mirror_task, remote_path, filename)
        except Exception as e:  # noqa: BLE001 - 下载失败仅记录标记
            markers.append(f"{filename} 下载失败：{e}")
        if not ok and latest_dir and filename in {"POSCAR", "CONTCAR"}:
            # conN 里没有（老目录或异常情况）→ 回退主目录，别把本地镜像留成空的
            fallback = f"{remote_dir}/{filename}"
            try:
                ok = _download_mirror_file(project["server"], mirror_task, fallback, filename)
            except Exception as e:  # noqa: BLE001
                markers.append(f"{filename} 回退主目录下载失败：{e}")
            if ok:
                source_dir = ""
                markers.append(f"{latest_dir}/ 里没有 {filename}，改用主目录的")
        if used is not None and ok:
            used[filename] = source_dir
        if ok:
            downloaded.add(filename)
            if metadata is not None and filename in SNAPSHOT_FILES:
                metadata[filename] = snapshot_file_meta(filename, (local_files / filename).read_text(encoding="utf-8", errors="replace"))
            if filename == "CONTCAR":
                current_contcar = source_dir == latest_dir
        if not ok:
            markers.append(
                f"{filename} 未生成、为空或下载失败"
            )

    # 用 vasp2cif 脚本把下载的结构转为 CIF（触发=新结果，覆盖旧 CIF；失败保留旧文件）
    # **两处都要写**：`files/<name>.cif`（输入面板的 3D 结构视图读它）与
    # `reports/structure/<name>.cif`（详情/报告）；只写后者的话，界面上会留着上一次的旧结构。
    report_dir = local_files.parent / "reports" / "structure"
    report_dir.mkdir(parents=True, exist_ok=True)
    for name in ("POSCAR", "CONTCAR"):
        if name not in downloaded:
            continue
        src = local_files / name
        panel_out = local_files / f"{name}.cif"
        report_out = report_dir / f"{name}.cif"
        if not src.is_file() or src.stat().st_size == 0:
            markers.append(f"{name} 缺失或为空，跳过 CIF 转换")
            continue
        if not convert_structure_to_cif(src, panel_out, overwrite=True):
            markers.append(f"{name}.cif 转换失败（保留上一次结果）")
            continue
        try:
            report_out.write_bytes(panel_out.read_bytes())
            converted.add(name)
        except OSError as e:  # noqa: BLE001 - 报告目录写失败不影响面板
            markers.append(f"{name}.cif 写入报告目录失败：{e}")
    inputs_ok = {"INCAR", "KPOINTS", "POTCAR", "POSCAR"} <= downloaded | protected
    outputs_ok = not include_outputs or {"OUTCAR", "OSZICAR"} <= downloaded
    if task.get("task_type") == "frac" and "CONTCAR" not in downloaded:
        markers.append("频率计算未取得 CONTCAR，仅保留实际 POSCAR，不生成替代 CONTCAR")
        return markers, inputs_ok and outputs_ok and "POSCAR" in converted
    return markers, inputs_ok and outputs_ok and current_contcar and converted == {"POSCAR", "CONTCAR"}


def _merge_notes(existing: Optional[str], markers: List[str]) -> str:
    parts: List[str] = []
    if existing:
        parts.append(existing)
    for marker in markers:
        if marker not in (existing or "") and marker not in parts:
            parts.append(marker)
    return "；".join(parts)


NEB_IMAGE_DIR = "images"


def _neb_source_note(from_poscar: List[str]) -> str:
    """同步结果的来源说明：哪些端点用了 POSCAR（缺 CONTCAR）。"""
    if not from_poscar:
        return "，全部取 CONTCAR"
    ordered = sorted(from_poscar, key=lambda x: int(x) if x.isdigit() else 999)
    return f"；端点 {'、'.join(ordered)} 没有 CONTCAR，用 POSCAR（优化后的初/末态）"


def _sync_neb_image_structures(
    project: Dict[str, Any],
    task: Dict[str, Any],
    latest_dir: str = "",
    *, include_outputs: bool = False, used: Optional[Dict[str, str]] = None, metadata: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], bool]:
    """Mirror shared inputs and both image structures into files/00…NN/.

    One remote call returns small inputs and an output manifest. Large finished
    outputs use the existing SFTP downloader. Only endpoints may render POSCAR
    when CONTCAR is absent; initial image POSCARs are always retained separately.
    """
    markers: List[str] = []
    server = project["server"]
    remote_dir = task_remote_dir(server, task).rstrip("/")
    con_dir = f"{remote_dir}/{latest_dir}" if latest_dir else remote_dir
    script = "\n".join([
        "set -e", f"BASE={shlex.quote(con_dir)}",
        'send_file() { if [ -s "$BASE/$1" ]; then echo "@@@FILE:$1"; base64 "$BASE/$1" | tr -d "\\n"; echo; fi; }',
        'for f in INCAR KPOINTS POTCAR; do send_file "$f"; done',
        'for d in "$BASE"/[0-9]*; do',
        '  [ -d "$d" ] || continue', '  img=$(basename "$d")',
        '  case "$img" in *[!0-9]*) continue;; esac',
        '  echo "@@@EXPECTED:$img"',
        '  for f in POSCAR CONTCAR; do send_file "$img/$f"; done',
        ('  for f in OUTCAR OSZICAR; do [ ! -s "$d/$f" ] || echo "@@@OUTPUT:$img/$f"; done' if include_outputs else ':'),
        "done",
        ('[ ! -s "$BASE/result" ] || echo "@@@OUTPUT:result"' if include_outputs else ':'),
    ])
    result = ssh.run_remote(server, script, timeout=120, lane="inspection")
    if result.get("exit_code") != 0 or not result.get("stdout"):
        raise RuntimeError((result.get("stderr") or "远端读取 NEB 文件失败").strip()[:200])

    root = local_files_dir(project["name"], task)
    root.mkdir(parents=True, exist_ok=True)
    cif_dir = task_dir(project["name"], task) / "reports" / "structure" / NEB_IMAGE_DIR
    cif_dir.mkdir(parents=True, exist_ok=True)
    expected, downloaded, outputs = set(), set(), set()
    current = None
    protected = pending_files(task)
    for line in result["stdout"].splitlines():
        if line.startswith("@@@EXPECTED:"):
            label = line.split(":", 1)[1]
            if re.fullmatch(r"[0-9]+", label):
                expected.add(label)
                (root / label).mkdir(exist_ok=True)
            current = None
        elif line.startswith("@@@OUTPUT:"):
            name = line.split(":", 1)[1]
            if name == "result" or re.fullmatch(r"[0-9]+/(OUTCAR|OSZICAR)", name):
                outputs.add(name)
            current = None
        elif line.startswith("@@@FILE:"):
            name = line.split(":", 1)[1]
            current = name if name in {"INCAR", "KPOINTS", "POTCAR"} or re.fullmatch(r"[0-9]+/(POSCAR|CONTCAR)", name) else None
        elif current is not None:
            name, current = current, None
            try:
                data = base64.b64decode(line, validate=True)
                if not data:
                    continue
                if metadata is not None and "/" not in name:
                    metadata[name] = snapshot_file_meta(name, data.decode("utf-8", "replace"))
                    if name in protected:
                        metadata[name]["protected"] = True
                if name in protected:
                    markers.append(f"{name} 有未生效草稿，保留本地副本")
                    continue
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
                tmp.write_bytes(data)
                tmp.replace(target)
                downloaded.add(name)
                if used is not None and "/" not in name:
                    used[name] = latest_dir
            except (ValueError, OSError) as exc:
                markers.append(f"{name} 同步失败：{exc}")

    transfer_ok = True
    for name in sorted(outputs):
        ok = _download_mirror_file(server, {**task, "project_name": project["name"]}, f"{con_dir}/{name}", name)
        if not ok:
            markers.append(f"{name} 下载失败，下次巡检重试")
            transfer_ok = False
    labels = sorted(expected, key=int)
    rendered, from_poscar = set(), []
    for label in labels:
        source = "CONTCAR" if f"{label}/CONTCAR" in downloaded else "POSCAR" if label in (labels[0], labels[-1]) and f"{label}/POSCAR" in downloaded else None
        if source and convert_structure_to_cif(root / label / source, cif_dir / f"{label}.cif", overwrite=True):
            rendered.add(label)
            if source == "POSCAR":
                from_poscar.append(label)
    missing = {"INCAR", "KPOINTS", "POTCAR"} - downloaded - protected
    missing |= {f"{label}/POSCAR" for label in expected if f"{label}/POSCAR" not in downloaded}
    if missing:
        markers.append("NEB 输入未完整同步：" + "、".join(sorted(missing)) + "，下次巡检重试")
    if rendered:
        markers.append(f"NEB 映像文件已同步到 files/00…NN/（共 {len(labels)} 个{_neb_source_note(from_poscar)}）")
    if expected - rendered:
        markers.append("未同步映像结构：" + "、".join(sorted(expected - rendered)) + "，下次巡检重试")
    return markers, bool(expected) and rendered == expected and not missing and transfer_ok


def _apply_result(
    db: Dict[str, Any],
    project: Dict[str, Any],
    task: Dict[str, Any],
    result: Dict[str, Any],
) -> Dict[str, Any]:
    """将单个任务结果按状态机回填数据库，非法流转保持原状态并记录警告。"""
    task_id = task["task_id"]
    old_status = task.get("status")
    new_status = result.get("status", old_status)
    # 「低精度收敛」是巡检判定的细分结论：数据库里仍按 completed 记
    # （进度/看板口径不变），但归档结果与巡检列表保留这个更细的状态
    db_status = "completed" if new_status == "low_precision" else new_status
    # 未读红点/状态变化用落库口径比较：低精度收敛每轮都会重新判定，
    # 但数据库状态仍是 completed，不该每轮都算"状态变化"
    server_status = db_status
    observed_changed = server_status != old_status
    energy = result.get("last_energy")
    queue_status = result.get("queue_status")
    current_output = result.get("current_output")
    latest_dir = ""
    if isinstance(current_output, dict):
        latest_dir = str(current_output.get("latest_dir") or "")
        server = project.get("server")
        for key in ("dir", "contcar_path", "outcar_path", "oszicar_path"):
            if current_output.get(key):
                current_output[key] = to_remote_rel(server, str(current_output[key]))
    if not latest_dir:
        # 巡检没认出"正常结束"的 conN（NEB 的 OUTCAR 在映像子目录里，顶层没有）→
        # 用**本地镜像（files/）这次的同步来源**兜底：结构与受力都必须跟着界面上那份
        # CONTCAR 走（用户口径"CONTCAR 来自哪个文件夹，受力就来自哪里"，2026-10-08 PAYH3_TS2）。
        mirror_source = (task.get("input_state") or {}).get("source") or {}
        latest_dir = str(mirror_source.get("con") or "")
    old_output = task.get("current_output")
    old_latest = (
        old_output.get("latest_dir") if isinstance(old_output, dict) else None
    )
    latest_changed = (old_latest or "") != (latest_dir or "")
    notes_markers: List[str] = [str(m) for m in result.get("error_messages", []) or []]
    if not (task.get("job_id") or result.get("job_id")) and db_status != "completed":
        notes_markers.append("未见有效完成日志")

    # 运行期按 25 步节流；同目录重新计算可能使步数回退，不能沿用旧的高步数挡住同步。
    task_type = str(task.get("task_type") or "")
    steps = _ionic_steps(result, task_type)
    bucket = _analysis_bucket(steps)
    saved_bucket = task.get("last_analysis_bucket")
    prev_bucket = int(saved_bucket) if saved_bucket is not None else -1
    prev_dir = str(task.get("last_analysis_dir") or "")
    dir_changed = (latest_dir or "") != prev_dir
    effective_prev_bucket = -1 if dir_changed else prev_bucket
    # 成功标记与输出目录 / 作业 / 步数绑定；结束态补同步，失败下轮重试。
    completion = {
        "dir": latest_dir or "",
        "job_id": str(result.get("job_id") or task.get("job_id") or ""),
        "steps": steps,
        "files_version": 1,
    }
    ended = db_status in ("completed", "unconverged", "zombied")
    final_sync_needed = ended and (db_status == "completed" or steps > 0 or task_type == "frac") and (
        old_status != db_status or task.get("last_structure_completion") != completion
    )
    should_analyze = task_type in (STRUCTURE_OPT_TYPE, NEB_TYPE, "frac") and (
        (task_type in (NEB_TYPE, "frac") and saved_bucket is None) or final_sync_needed or dir_changed or (steps > 0 and bucket < effective_prev_bucket)
        or (bucket >= 1 and bucket > effective_prev_bucket)
    )

    markers: List[str] = []
    structure_synced = False
    extra_fields: Dict[str, Any] = {}
    if task_type in (STRUCTURE_OPT_TYPE, NEB_TYPE, "frac") and not ended:
        if task.get("last_structure_completion") is not None:
            extra_fields["last_structure_completion"] = None
    if should_analyze:
        if ended:
            # 任务可能被重新打开后再次结束，旧成功标记不能掩盖这次同步失败。
            extra_fields["last_structure_completion"] = None
        used_dirs: Dict[str, str] = {}
        metadata = {}
        try:
            if task_type == NEB_TYPE:
                markers, structure_synced = _sync_neb_image_structures(project, task, latest_dir, include_outputs=ended, used=used_dirs, metadata=metadata)
                # NEB 各映像取自 <latest_dir>/<映像>/，受力也按同一目录取
                used_dirs["CONTCAR"] = latest_dir or ""
            else:
                markers, structure_synced = _sync_and_convert_structure(
                    project, task, latest_dir, used=used_dirs, include_outputs=ended, metadata=metadata
                )
        except Exception as e:  # noqa: BLE001 - 结构同步异常不阻塞巡检
            markers.append(f"结构文件同步异常：{e}")
        if metadata:
            source = task_remote_dir(project["server"], task).rstrip("/")
            extra_fields["input_state"] = merge_snapshot(task, {
                "source": {"remote_dir": f"{source}/{latest_dir}" if latest_dir else source, "con": latest_dir,
                           "job_id": completion["job_id"], "kind": "inspection", "synced_at": now_iso(), "protected": sorted(pending_files(task))},
                "files": {**(task.get("input_state") or {}).get("files", {}), **metadata},
            })
        if structure_synced:
            extra_fields["last_analysis_bucket"] = bucket
            extra_fields["last_analysis_dir"] = latest_dir or ""
            if ended:
                extra_fields["last_structure_completion"] = completion
        if used_dirs and structure_synced:
            # 结构文件实际来源目录（"" = 任务主目录）；供「查看原子受力」对齐
            extra_fields["last_structure_dirs"] = used_dirs
    notes_markers.extend(markers)

    notes = _merge_notes(task.get("notes"), notes_markers)
    status_changed = False
    rejected: Optional[str] = None
    warnings: List[str] = []
    if energy is not None:
        extra_fields["last_energy"] = round(float(energy), 8)
    # job_id：本次巡检按最新输出目录匹配，匹配到则回填（用于 bjobs 判定）；
    # 匹配不到时**保留**已有 job_id（提交过的作业号是历史记录，不被巡检清除）
    if result.get("job_id"):
        extra_fields["job_id"] = str(result["job_id"])
    if (task.get('stop_requested_at') and result.get('scheduler_query_ok')
            and str(result.get('scheduler_job_id') or '') == str(task.get('stop_requested_job_id') or '')
            and queue_status in {'DONE', 'EXIT', 'NOT_FOUND'}):
        extra_fields.update(job_id=None, stop_requested_at=None, stop_requested_job_id=None)
    if notes:
        extra_fields["notes"] = notes
    if current_output:
        extra_fields["current_output"] = current_output
    try:
        update_task_status(
            db, project["name"], task_id, db_status, extra_fields or None
        )
        status_changed = db_status != old_status
    except ValueError as e:
        rejected = str(e)
        new_status = old_status
        warnings.append(f"状态更新被拒绝：{e}")

    return {
        "project": project["name"],
        "task_id": task_id,
        "model_name": task.get("model_name"),
        "task_type": task.get("task_type"),
        "old_status": old_status,
        "new_status": new_status,
        "energy": energy,
        "queue_status": queue_status,
        "notes": notes_markers,
        "markers": markers,
        "warnings": warnings,
        "status_changed": status_changed,
        "observed_changed": observed_changed,
        "latest_changed": latest_changed,
        "structure_synced": structure_synced,
        "steps": steps,
        "bucket": bucket,
        "server_status": server_status,
        "rejected": rejected,
    }


def run_inspection(
    project_name: Optional[str] = None, task_id: Optional[str] = None
) -> Dict[str, Any]:
    """执行一轮巡检并返回摘要（前端「立即巡检」/「单独巡检」调用）。

    批次划分：**每个项目一批**（见 `_plan_batches`）。远端检查在事务外加锁执行，
    只有"回填 + 归档"这一小段进入 `db_transaction`，因此：
    - 单个批次失败只影响该项目，其余项目照常回填（不再整轮回滚）；
    - 数据库写锁只持有回填的短暂时间，不会因一个 90 秒的远端调用锁住整个库。
    """
    db = load_db()
    batches, skipped_projects = _plan_batches(db, project_name, task_id)
    # 仅用于本地回填的并发保护，不改变远端manifest或巡检回传。
    expected_tasks = {t['task_id']: _execution_snapshot(t)
                      for p in db.get('projects', []) for t in p.get('tasks', [])}

    rows: List[Dict[str, Any]] = []
    archived_files: List[str] = []
    failures: List[Dict[str, str]] = []
    inspected = updated = unchanged = warnings_count = 0
    rejected: List[Dict[str, str]] = []
    ensured_servers: set = set()

    for batch in batches:
        server = str(batch["server"])
        try:
            if server not in ensured_servers:
                _ensure_scripts(server)
                ensured_servers.add(server)
            ts = _timestamp()
            # 远端检查在事务外：任务清单已在规划阶段生成，不需要持有数据库写锁
            results = _run_server_batch(server, batch["manifest"], ts)
            batch_rows, archived = _apply_batch(
                server, batch["project_name"], batch["task_ids"], results, ts,
                expected_tasks=expected_tasks,
            )
        except Exception as e:  # noqa: BLE001 - 单批次失败不影响其他项目
            failures.append(
                {
                    "server": server,
                    "project_name": str(batch["project_name"]),
                    "error": str(e),
                }
            )
            continue

        rows.extend(batch_rows)
        archived_files.append(archived)
        for row in batch_rows:
            inspected += 1
            if row["status_changed"]:
                updated += 1
            elif not row["rejected"]:
                unchanged += 1
            if row["rejected"]:
                rejected.append({"task_id": row["task_id"], "message": row["rejected"]})
            warnings_count += len(row["warnings"])

    summary = {
        "run_id": f"run_{_timestamp()}",
        "checked_at": now_iso(),
        "inspected": inspected,
        "updated": updated,
        "unchanged": unchanged,
        "warnings": warnings_count,
        "rejected": rejected,
        "skipped_projects": skipped_projects,
        "failed_batches": failures,
        "archived_files": archived_files,
        "scope": "single" if task_id is not None else "global",
    }
    record_run(summary)
    # 巡检归档后作废"最近巡检结论"缓存，让作业管理/总览立刻拿到新结论
    invalidate_cache()

    # 触发层（v0.9.6）：巡检**只发事件**，不直接调动作（SSH 抖动不连锁失败）。
    # 投递是非阻塞的：事件由 automation 的独立线程消费、匹配规则后入队执行。
    try:
        from automation import events as automation_events

        automation_events.publish_inspection_events(
            str(summary.get("run_id") or ""), rows
        )
    except Exception as e:  # noqa: BLE001 - 事件投递失败不影响巡检结果
        try:
            from automation import audit as automation_audit

            automation_audit.write(
                action="automation.event",
                status="failed",
                trigger="inspection_completed",
                trigger_id=str(summary.get("run_id") or ""),
                reason=f"巡检事件投递失败：{e}",
            )
        except Exception:  # noqa: BLE001
            pass

    # 全局巡检后静默刷新集群状态：作废快照缓存并后台预热（不阻塞返回）
    if task_id is None and not failures:
        try:
            from dashboard import invalidate_cluster_cache

            invalidate_cluster_cache(
                sorted({str(b["server"]) for b in batches if b.get("server")}),
                prewarm=True,
            )
        except Exception:  # noqa: BLE001 - 刷新集群状态失败不影响巡检结果
            pass
    return summary


def _execution_snapshot(task):
    return {key: task.get(key) for key in (
        'job_id', 'status', 'remote_dir', 'continuation_dir',
        'stop_requested_at', 'stop_requested_job_id',
    )}


def _apply_batch(
    server: str,
    project_name: str,
    task_ids: List[str],
    results: List[Dict[str, Any]],
    ts: str,
    *, expected_tasks=None,
) -> Tuple[List[Dict[str, Any]], str]:
    """在**独立事务**内回填一个项目的巡检结果并归档（锁只在本地写入期间持有）。"""
    with db_transaction() as db:
        project = get_project(db, project_name)
        if project is None:
            raise ValueError(f"项目 '{project_name}' 不存在（可能已被删除）")
        pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        for tid in task_ids:
            task = next(
                (t for t in project.get("tasks", []) if t.get("task_id") == tid), None
            )
            if task is not None:
                pairs.append((project, task))
        if not pairs:
            return [], ""

        results_by_id = {r.get("task_id"): r for r in results}
        server_rows: List[Dict[str, Any]] = []
        stale_ids = set()
        for project, task in pairs:
            expected = (expected_tasks or {}).get(task['task_id'])
            if (project.get('server') != server or
                    (expected is not None and _execution_snapshot(task) != expected)):
                # 查询期间人工停止/提交/续算/归档：不让迟到结果覆盖新状态或结构，
                # 也不覆盖该目录最新巡检归档。下次正常巡检再同步。
                stale_ids.add(task['task_id'])
                server_rows.append({
                    'project': project['name'], 'task_id': task['task_id'],
                    'task_type': task.get('task_type'), 'model_name': task.get('model_name'),
                    'old_status': task.get('status'), 'new_status': task.get('status'),
                    'status_changed': False, 'observed_changed': False, 'structure_synced': False,
                    'notes': [], 'markers': [], 'warnings': ['巡检期间作业身份或状态已变化，跳过旧结果回填'],
                    'rejected': '巡检期间作业身份或状态已变化，请重新巡检',
                })
                continue
            row = _apply_result(db, project, task, results_by_id.get(task["task_id"], {}))
            server_rows.append(row)
            # 自由能 frac 巡检完成（completed）且尚无矫正项：自动尝试计算矫正项
            if (
                task.get("task_type") == "frac"
                and row["new_status"] == "completed"
                and task.get("correction") is None
            ):
                try:
                    remote_dir = task_remote_dir(project.get("server"), task).rstrip("/")
                    task["correction"] = compute_g_correction(
                        project.get("server"), remote_dir
                    )
                    task["correction_at"] = now_iso()
                except Exception as e:  # noqa: BLE001 - 自动计算失败不阻塞巡检
                    row["warnings"].append(f"自动计算矫正项失败：{e}")

        # 富化（prev_status / observed_changed / analysis_needed）并归档
        row_by_id = {r["task_id"]: r for r in server_rows}
        enriched = []
        for entry in results:
            if entry.get('task_id') in stale_ids:
                continue
            enriched_entry = dict(entry)
            row = row_by_id.get(entry.get("task_id"))
            if row is not None:
                enriched_entry["prev_status"] = row["old_status"]
                enriched_entry["observed_changed"] = row["observed_changed"]
                # 结构分析范围：本轮是否触发了结构同步（离子步桶推进或目录变化）
                enriched_entry["analysis_needed"] = bool(
                    row.get("structure_synced", False)
                )
                enriched_entry["checked_at"] = now_iso()
                enriched_entry["project_name"] = row["project"]
                enriched_entry["notes"] = "；".join(row["notes"]) if row["notes"] else ""
                enriched_entry["markers"] = row["markers"]
            enriched.append(enriched_entry)
        archived = archive_results(enriched, server, ts)
    # 巡检回填结束：给"已收敛 / 已归档"的 opt、以及已完成的 NEB 排结构三视图渲染
    # （后台线程 + xvfb，串行；失败只写日志，不影响巡检）
    try:
        import structure_images

        structure_images.schedule_for_project_tasks(project_name)
    except Exception:  # noqa: BLE001 - 调度失败不影响巡检
        pass
    return server_rows, archived
