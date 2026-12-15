"""巡检接口：结果列表 / 触发巡检 / 调度信息。"""

import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from checks_store import list_runs, merged_results, to_frontend_rows
from cif_convert import read_neb_image_cifs, read_or_convert_cif
from config import load_settings, load_servers
from continuation import _remote_latest_con
from atomic_forces import AtomicForceError, build_atomic_forces
from ele_diff import diff_charge_blocks
from envelope import fail, ok
import permissions
from inspection_scheduler import scheduler_status, update_schedule
from inspection_runner import run_inspection
from paths import resolve_remote_path
import ssh
from storage import load_db
from structure_analysis import analyze as analyze_structure
from task_paths import task_remote_dir

router = APIRouter(prefix="/inspections", tags=["inspections"])

#: `_check_remote_files` 的短缓存：远端探文件要一次 SSH exec（约 0.5–1.5s），
#: 巡检详情/面板短期内会反复问同一批文件，缓存 120s（2026-10-13：ele 详情慢的主因）
_REMOTE_FILES_CACHE: dict = {}
REMOTE_FILES_TTL = 120.0


@router.get("")
def list_inspections(request: Request):
    """巡检结果列表（按任务合并最近一次结果，供巡检中心页面展示）。

    第 4 步：`data/checks/*` 是全局归档、不带项目信息，返回前按 task→project
    映射过滤出当前用户可见的项目（admin 全部）。
    """
    try:
        db = load_db()
        # 与总览/仪表盘同一口径：用**带 30s 缓存**的 merged_results（巡检归档后会 invalidate_cache），
        # 否则每次打开巡检列表/详情都要重扫 data/checks 下 20MB+ 归档（实测 1.5s，2026-10-13 用户反馈）
        merged = merged_results()
        rows = to_frontend_rows(db, merged)
        names = permissions.visible_project_names(db, getattr(request.state, "user", None))
        rows = [r for r in rows if str(r.get("project_name") or "") in names]
        return ok("查询成功", {"results": rows})
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:
        return JSONResponse(status_code=500, content=fail(f"读取巡检结果失败：{e}"))


@router.get("/meta")
def inspection_meta():
    """自动巡检调度信息：开关、间隔、上次 / 下次执行时间、调度器运行状态。"""
    try:
        status = scheduler_status()
        runs = list_runs()
        last = runs[0] if runs else None
        return ok(
            "查询成功",
            {
                "enabled": status["enabled"],
                "interval_hours": status["interval_hours"],
                "last_run_at": status["last_run_at"] or (last.get("checked_at") if last else None),
                "last_run_summary": last,
                "next_run_at": status["next_run_at"],
                "scheduler": status,
            },
        )
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:
        return JSONResponse(status_code=500, content=fail(f"读取巡检配置失败：{e}"))


@router.put("/auto")
def update_auto_inspection(request: Request, payload: dict = Body(default={})):
    """开关自动巡检 / 调整间隔（写入 settings.json，调度线程下一轮生效）。"""
    try:
        permissions.ensure_admin(
            getattr(request.state, "user", None), "只有管理员可以修改自动巡检设置"
        )
        return ok("自动巡检设置已保存", update_schedule(payload))
    except ValueError as e:
        return JSONResponse(status_code=400, content=fail(str(e)))
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:
        return JSONResponse(status_code=500, content=fail(f"保存自动巡检设置失败：{e}"))


@router.post("/run")
def trigger_inspection(
    request: Request,
    payload: dict = Body(default={"project_name": None, "task_id": None}),
):
    """立即巡检：可选限定项目或任务（第 4 步起**仅 admin** 可触发全局巡检）。"""
    project_name: Optional[str] = payload.get("project_name")
    task_id: Optional[str] = payload.get("task_id")
    try:
        permissions.ensure_admin(
            getattr(request.state, "user", None), "只有管理员可以触发全局巡检"
        )
        summary = run_inspection(project_name=project_name, task_id=task_id)
        return ok("巡检完成", summary)
    except ValueError as e:
        return JSONResponse(status_code=400, content=fail(str(e)))
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:
        return JSONResponse(status_code=500, content=fail(f"巡检失败：{e}"))


@router.post("/run-single/{task_id}")
def run_single_inspection(task_id: str, request: Request):
    """单任务巡检：对该任务执行完整检查、回填、归档（需任务归属）。"""
    try:
        db = load_db()
        owner = None
        for project in db.get("projects", []):
            for task in project.get("tasks", []):
                if task.get("task_id") == task_id:
                    owner = project
        permissions.ensure_project_owner(owner, getattr(request.state, "user", None))
        summary = run_inspection(task_id=task_id)
        return ok("巡检完成", summary)
    except ValueError as e:
        return JSONResponse(status_code=400, content=fail(str(e)))
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:
        return JSONResponse(status_code=500, content=fail(f"巡检失败：{e}"))


def _display_current_output(project: dict, current_output):
    """巡检详情展示用：归档/元数据中为相对路径，按当前远程根解析为完整路径。"""
    if not isinstance(current_output, dict):
        return current_output
    out = dict(current_output)
    server = project.get("server")
    for key in ("dir", "contcar_path", "outcar_path", "oszicar_path"):
        if out.get(key):
            out[key] = resolve_remote_path(server, str(out[key]))
    return out


def _build_analysis(project: dict, task: dict, entry: dict, history: list):
    """按任务类型构建详情分析数据（后续按四种类型分别扩展）。

    - opt（结构优化）：结构分析（晶格对比 + 原子位移 + 3Dmol 结构视图）；
    - frac（频率矫正）：预留——频率/热力学数据；
    - neb（NEB 过渡态）：预留——各映像能量/能垒；
    - ele（电子结构）：预留——PDOS/Bader/功函数等后处理结果。
    未实现的分析返回 None，前端展示"该类型暂无分析"占位。
    """
    task_type = task.get("task_type")
    if task_type == "opt":
        in_scope = bool(entry.get("analysis_needed", False))
        steps = len(history) if history else None
        struct = analyze_structure(project, task)
        # 3Dmol 结构视图：有 CIF 用 CIF；没有 CIF 但本地有 POSCAR/CONTCAR 时现场转换补缺
        poscar_cif = read_or_convert_cif(project, task, "POSCAR")
        contcar_cif = read_or_convert_cif(project, task, "CONTCAR")
        skipped = (
            None
            if poscar_cif and contcar_cif
            else "结构 CIF 未生成（本地无 CIF 且无 POSCAR/CONTCAR 源，或转换失败）"
        )
        return {
            "in_scope": in_scope,
            "steps": steps,
            "files": struct["files"],
            "isif": struct["isif"],
            "isif_source": struct["isif_source"],
            "cell_fixed": struct["cell_fixed"],
            "poscar": struct["poscar"],
            "contcar": struct["contcar"],
            "deltas": struct["deltas"],
            "displacements": struct["displacements"],
            "images": {"poscar": {}, "contcar": {}},
            "poscar_cif": poscar_cif,
            "contcar_cif": contcar_cif,
            "skipped": skipped,
            "warnings": struct["warnings"],
        }
    if task_type == "neb":
        # NEB 映像分析（v0.6.9）：展示优化后的 IS → 中间态 → FS 结构横向对比。
        # 与 opt 同步规则一致：运行期每 25 步、目录变化及完成时同步最终结构。
        cifs = read_neb_image_cifs(project, task)
        barrier = entry.get("neb_barrier") or {}
        # nebef.pl 的映像号是 0/1/2…，目录名是 00/01/02…：按数值归一化后再匹配
        def _norm_label(value) -> Any:
            text = str(value).strip()
            return int(text) if text.isdigit() else text

        by_label = {
            _norm_label(item.get("label")): item
            for item in (barrier.get("images") or [])
        }
        labels = sorted(
            cifs.keys(), key=lambda x: int(x) if str(x).isdigit() else 999
        )
        images = []
        for index, label in enumerate(labels):
            info = by_label.get(_norm_label(label)) or {}
            images.append(
                {
                    "label": str(label),
                    "role": (
                        "is"
                        if index == 0
                        else "fs"
                        if index == len(labels) - 1
                        else "middle"
                    ),
                    "cif": cifs[label],
                    "energy": info.get("energy"),
                    "relative": info.get("relative"),
                    "max_force": info.get("max_force"),
                }
            )
        band_steps = entry.get("neb_band_steps")
        return {
            "in_scope": bool(entry.get("analysis_needed", False)),
            "steps": band_steps if isinstance(band_steps, int) else None,
            "neb_images": images,
            "skipped": (
                None
                if images
                else "尚未同步 NEB 映像结构：巡检会在目录变化、每推进 25 离子步或计算完成时抓取结构，同步失败会重试"
            ),
            "warnings": [],
        }
    # TODO(frac/ele): 后续按任务类型补充专属分析数据
    return None


def _check_remote_files(server: str, remote_dir: str, filenames) -> dict:
    """检查远端任务目录中指定文件是否存在且非空（带 120s 缓存）。"""
    cache_key = f"{server}|{remote_dir}|{','.join(str(f) for f in filenames)}"
    now = time.time()
    cached = _REMOTE_FILES_CACHE.get(cache_key)
    if cached and now - float(cached.get("at") or 0) < REMOTE_FILES_TTL:
        return dict(cached.get("data") or {})
    result = {}
    conds = " ".join(
        f'[ -s "{remote_dir}/{name}" ] && echo OK_{i} || echo MISS_{i};'
        for i, name in enumerate(filenames)
    )
    try:
        r = ssh.run_remote(server, f"bash -c '{conds}'", timeout=30)
        out = r.get("stdout", "")
        for i, name in enumerate(filenames):
            result[name] = f"OK_{i}" in out
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception:  # noqa: BLE001 - 检查失败视为不可用
        for name in filenames:
            result[name] = False
    _REMOTE_FILES_CACHE[cache_key] = {"at": now, "data": dict(result)}
    return result


def _run_nebef(server: str, remote_dir: str):
    """在 NEB 最新**有结果**目录（含中间映像 OUTCAR，逐级回退到主目录）运行 nebef.pl。"""
    cmd = (
        "mid_outcar() { dir=$1; "
        'nums=$(ls -d "$dir"/[0-9]* 2>/dev/null | xargs -n1 basename | sort -n); '
        'first=$(echo "$nums" | head -1); last=$(echo "$nums" | tail -1); '
        "for n in $nums; do "
        '[ "$n" != "$first" ] && [ "$n" != "$last" ] && [ -f "$dir/$n/OUTCAR" ] && return 0; '
        "done; return 1; }; "
        f'D=""; for c in $(ls -d "{remote_dir}"/con[0-9]* 2>/dev/null | sed "s|.*/||" | sort -V | tail -r) MAIN; do '
        f'dir="{remote_dir}/$c"; [ "$c" = MAIN ] && dir="{remote_dir}"; '
        'if mid_outcar "$dir"; then D="$c"; break; fi; done; '
        f'if [ -n "$D" ]; then cd "{remote_dir}/$D" && perl /data/gpfs03/mdye/VTST/vtstscripts/nebef.pl; '
        "else echo NO_RESULT; fi"
    )
    r = ssh.run_remote(
        server,
        f"bash -c '{cmd}'",
        timeout=120, lane="inspection",
    )
    images = []
    for line in (r.get("stdout", "") or "").splitlines():
        m = re.match(r"^\s*(\d+)\s+([-\d.Ee+]+)\s+([-\d.Ee+]+)\s+([-\d.Ee+]+)", line)
        if m:
            images.append(
                {
                    "label": m.group(1),
                    "max_force": float(m.group(2)),
                    "energy": float(m.group(3)),
                    "relative": float(m.group(4)),
                }
            )
    return {"images": images} if images else None


@router.get("/{task_id}")
def inspection_detail(task_id: str, request: Request):
    """单任务巡检详情：能量/力曲线数据 + 结构分析（晶格对比 + VESTA 渲染图）。"""
    try:
        db = load_db()
        merged = merged_results()
        entry = merged.get(task_id)
        if entry is None:
            return JSONResponse(status_code=404, content=fail("该任务暂无巡检结果"))

        pair = None
        for project in db.get("projects", []):
            for task in project.get("tasks", []):
                if task.get("task_id") == task_id:
                    pair = (project, task)
                    break
            if pair:
                break
        if pair is None:
            return JSONResponse(status_code=404, content=fail("未找到任务"))
        permissions.ensure_project_owner(pair[0], getattr(request.state, "user", None))
        project, task = pair

        # 自由能组结构优化详情：附带其频率矫正子任务的巡检数据（列表不单独展示 frac）
        frac = None
        group = task.get("group") or {}
        if task.get("task_type") == "opt" and group.get("group_type") == "free_energy":
            frac_task = None
            for t in project.get("tasks", []):
                if (
                    t.get("task_type") == "frac"
                    and t.get("dir_path") == f"{task.get('dir_path', '')}/frac"
                ):
                    frac_task = t
                    break
            if frac_task is not None:
                frac_entry = merged.get(frac_task.get("task_id"))
                frac_co = frac_task.get("current_output") or (
                    frac_entry.get("current_output") if frac_entry else None
                ) or None
                frac = {
                    "task_id": frac_task.get("task_id"),
                    "task_name": frac_task.get("model_name"),
                    "status": frac_task.get("status"),
                    "has_inspection": frac_entry is not None,
                    "check_time": frac_entry.get("checked_at") if frac_entry else None,
                    "last_energy": frac_entry.get("last_energy") if frac_entry else None,
                    "errors": (frac_entry.get("error_messages") or []) if frac_entry else [],
                    "notes": (frac_entry.get("notes") or "") if frac_entry else "",
                    "queue_status": frac_entry.get("queue_status") if frac_entry else None,
                    "current_output": _display_current_output(project, frac_co),
                    "correction": frac_task.get("correction"),
                }

        # 电子结构任务：附带其差分电荷分块子任务的巡检数据（列表里不单独展示分块）
        diff_charge = None
        if str(task.get("task_type") or "") == "ele":
            blocks = diff_charge_blocks(project, task)
            if blocks:
                block_items = []
                for block in blocks:
                    block_entry = merged.get(block.get("task_id"))
                    block_co = block.get("current_output") or (
                        block_entry.get("current_output") if block_entry else None
                    )
                    block_items.append(
                        {
                            "task_id": block.get("task_id"),
                            "task_name": block.get("model_name"),
                            "block": int(block.get("ele_block") or 0),
                            "block_label": block.get("ele_block_label"),
                            "atoms_count": len(block.get("ele_block_atoms") or []),
                            "status": block.get("status"),
                            "has_inspection": block_entry is not None,
                            "check_time": block_entry.get("checked_at")
                            if block_entry
                            else None,
                            "last_energy": block_entry.get("last_energy")
                            if block_entry
                            else None,
                            "force_max": block_entry.get("force_max")
                            if block_entry
                            else None,
                            "queue_status": block_entry.get("queue_status")
                            if block_entry
                            else None,
                            "errors": (block_entry.get("error_messages") or [])
                            if block_entry
                            else [],
                            "notes": (block.get("notes") or "")
                            or ((block_entry.get("notes") or "") if block_entry else ""),
                            "current_output": _display_current_output(project, block_co),
                        }
                    )
                diff_charge = {
                    "group_id": blocks[0].get("diff_charge_group"),
                    "block_count": len(blocks),
                    # 差分电荷（2026-10-14 口径变更）：远端 chgsum.pl + chgdiff.pl 算好后
                    # **只回传一个 CHGCAR_diff**，本地落 diffcharge_files/chgfiles/CHGCAR_diff.vasp
                    "charge_diff": task.get("charge_diff") or None,
                    "blocks": block_items,
                }

        history = entry.get("force_history") or []
        analysis = _build_analysis(project, task, entry, history)

        # 电子结构"可分析内容"（要不要探测远端文件）不在这里做 —— 它要一次 SSH exec（~1s），
        # 会让每次打开详情都卡一下。改由前端按需调
        # `GET /api/inspections/{task_id}/available-analyses`（带 120s 缓存）。
        # 载荷里保留 available_analyses=None，老前端读不到就自己拉（2026-10-13）
        available_analyses = None

        # NEB 过渡态：nebef.pl 输出（受力/能量/相对能垒）
        # 巡检已回传 neb_barrier 则直接用，否则实时运行 nebef.pl 兜底
        neb_barrier = entry.get("neb_barrier")
        if task.get("task_type") == "neb" and not neb_barrier:
            neb_dir = task_remote_dir(project.get("server"), task).rstrip("/")
            try:
                neb_barrier = _run_nebef(project.get("server"), neb_dir)
            except permissions.PermissionDenied:
                raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
            except Exception:  # noqa: BLE001 - 实时运行失败不影响详情
                neb_barrier = None

        return ok(
            "查询成功",
            {
                "task_id": task_id,
                "project_name": project["name"],
                "model_name": task.get("model_name", ""),
                "task_type": task.get("task_type", ""),
                "status": task.get("status"),
                "check_time": entry.get("checked_at"),
                "queue_status": entry.get("queue_status"),
                "last_energy": entry.get("last_energy"),
                "force_max": entry.get("force_max"),
                "force_rms": entry.get("force_rms"),
                "force_converged": entry.get("force_converged"),
                # 力收敛阈值（结构优化取自 INCAR 的 EDIFFG，缺失时退回 registry 0.02/0.01）：
                # 前端画收敛基准线 / 标注「按哪个阈值判的」要用它，不能再写死 0.02。
                "force_thresholds": entry.get("force_thresholds") or None,
                "force_history": history,
                "errors": entry.get("error_messages", []) or [],
                # OUTCAR 报错诊断（知识库命中 → 结构化条目；未命中 → 兜底提取的原文）
                "check_errors": entry.get("errors") or [],
                "error_text": entry.get("error_text") or None,
                "notes": entry.get("notes", "") or "",
                "current_output": (
                    _display_current_output(
                        project,
                        task.get("current_output") or entry.get("current_output") or None,
                    )
                ),
                "frac": frac,
                "diff_charge": diff_charge,
                "analysis": analysis,
                "available_analyses": available_analyses,
                "neb_barrier": neb_barrier,
            },
        )
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:
        return JSONResponse(status_code=500, content=fail(f"读取巡检详情失败：{e}"))


@router.get("/{task_id}/available-analyses")
def inspection_available_analyses(task_id: str, request: Request):
    """电子结构任务"可分析内容"识别（**按需调用**，前端在展开分析面板/打开 PDOS 菜单时才拉）：
    `{pdos, bader, cohp, work_function, diff_charge}` —— 每项 = 远端对应输出文件存在且非空。

    为什么单独一个接口：探测要一次远端 exec（约 0.5–1.5s），放在详情载荷里会让每次打开
    电子结构详情都卡一下（2026-10-13 用户反馈"点详情加载很久"）。这里带 120s 缓存。
    """
    try:
        db = load_db()
        pair = None
        for project in db.get("projects", []):
            for task in project.get("tasks", []):
                if task.get("task_id") == task_id:
                    pair = (project, task)
                    break
            if pair:
                break
        if pair is None:
            return JSONResponse(status_code=404, content=fail("未找到任务"))
        project, task = pair
        permissions.ensure_project_owner(project, getattr(request.state, "user", None))
        if str(task.get("task_type") or "") != "ele":
            return ok("查询成功", {"applicable": False})
        ele_dir = task_remote_dir(project.get("server"), task).rstrip("/")
        files = _check_remote_files(
            project.get("server"),
            ele_dir,
            ["DOSCAR", "AECCAR0", "AECCAR1", "AECCAR2", "COHPCAR", "LOCPOT"],
        )
        return ok(
            "查询成功",
            {
                "applicable": True,
                "pdos": bool(files.get("DOSCAR")),
                "bader": bool(
                    files.get("AECCAR0") and files.get("AECCAR1") and files.get("AECCAR2")
                ),
                "cohp": bool(files.get("COHPCAR")),
                "work_function": bool(files.get("LOCPOT")),
                # 差分电荷：口径 = 该 ele 任务下已经划了分块（计算入口在巡检详情，
                # 由后端 charge_diff 链路按需连远端校验/计算，见 backend/charge_diff.py）
                "diff_charge": bool(diff_charge_blocks(project, task)),
                "remote_dir": ele_dir,
            },
        )
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content=fail(f"识别可分析内容失败：{e}"))


@router.get("/{task_id}/atomic-forces")
def task_atomic_forces(
    task_id: str,
    request: Request,
    image: str = "",
    refresh: bool = False,
):
    """逐原子受力（巡检详情页 3D 视图「查看原子受力」）。

    数据来自远端**结构来源目录** OUTCAR 的最后一个 `TOTAL-FORCE` 块，元素/固定原子标志取同一目录
    的 CONTCAR，NEB 初末态缺失或为空时回退同目录 POSCAR，structure/fixed_source 记录实际来源；
    结果落到**该任务自己的本地镜像** `<任务目录>/reports/atomic_forces[_<映像>].json`，
    任务已结束时直接复用本地缓存、不再连远端（任务在跑则每次重新取并覆盖）。
    """
    try:
        db = load_db()
        pair = None
        for project in db.get("projects", []):
            for task in project.get("tasks", []):
                if task.get("task_id") == task_id:
                    pair = (project, task)
                    break
            if pair:
                break
        if pair is None:
            return JSONResponse(status_code=404, content=fail("未找到任务"))
        project, task = pair
        permissions.ensure_project_owner(project, getattr(request.state, "user", None))
        data = build_atomic_forces(project, task, image=image or None, refresh=refresh)
        return ok("查询成功", data)
    except AtomicForceError as e:
        return JSONResponse(status_code=e.status_code, content=fail(e.message, e.extra or None))
    except permissions.PermissionDenied:
        raise  # 越权 403：交给全局异常处理器，不要被本地 except 吞掉
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content=fail(f"读取原子受力失败：{e}"))
