"""逐原子受力读取（巡检详情页 3D 视图「查看原子受力」，v0.9.41）。

数据来源：远端**结构来源目录**里 OUTCAR 的最后一个 `TOTAL-FORCE` 块，元素与固定原子标志取
同一目录的 CONTCAR；NEB 初末态在 CONTCAR 缺失或为空时取同目录 POSCAR。
解析**直接复用 `batch_check`**（不复制一套）。
OPT/frac 保持原始原子力。NEB 中间映像用同一步的切线/投影重建普通或爬山修正力，
并核对优化器 max/RMS 摘要；端点仍取原始力。无法核实修正时不以原始力代替。

**目录口径（关键）**：受力必须与界面显示的 CONTCAR 来自**同一个目录**——所以按巡检同步结构时
记录的 `task.last_structure_dirs.CONTCAR`（如 `con5`；`""` = 任务主目录）取力，而不是"当前最新 conN"。
老数据没有该字段时退回 `last_analysis_dir`。

- opt / frac：取结构来源目录（`last_structure_dirs.CONTCAR`，缺省退回 `last_analysis_dir`）；
- NEB：一次把**所有映像目录**（`00..NN`）的受力全取回来（仍然只发**一次**远端调用），
  每个映像各自落盘，前端切换映像即时可见、不再重复连远端。

远端读取一次 exec（遵守项目"合并远端调用"约定）：进入结构来源目录 → stat 指纹 + base64 CONTCAR
  + base64 OUTCAR 尾部 128KB。OUTCAR 实测 30–57MB，只读尾部（**不做全文件扫描**，否则每张要读几十 MB）。
尾部窗口里没有完整的 `TOTAL-FORCE` 块时（有的映像在最后一个离子步之后又写了大块内容，把力块挤出窗口），
再发一次**定点**调用：远端 grep 出最后一个 `TOTAL-FORCE` 行号、算出字节偏移，只把那一段取回来
（`_deep_block_script`，上限 512KB；2026-10-13 Ag24@Al2O3_neb 映像 01 就是这么取到的）。

首/末映像也照常着色：端点的 OUTCAR 是建 NEB 时从初/末态 opt 复制来的，与它显示的初/末态结构
来自同一目录，属于有效结果；中间映像要等 NEB 真跑出离子步才会有 OUTCAR（没有就不显示受力）。

缓存落盘到该任务本地镜像 `<任务目录>/reports/atomic_forces[_<映像>].json`（与 files/ 同级）：
任务已结束（status 不在 queued/running）时命中缓存直接返回、不再连远端；任务在跑则重新取并覆盖；
refresh=True 强制重取。
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from batch_check import (
    compute_force_stats,
    parse_poscar_layout,
    parse_total_force_blocks,
)
from checks_store import merged_results
from config import DATA_DIR
from dates import now_iso
import ssh
from task_paths import task_dir, task_remote_dir

#: 任务目录写不进去时（权限异常）退回这里，保证功能不至于直接报错
FALLBACK_DIR = DATA_DIR / "forces"
#: 只读 OUTCAR 尾部这些字节，足够覆盖最后一个 TOTAL-FORCE 块（140 原子一块约 10KB，留足余量）
TAIL_BYTES = 131072
RUNNING_STATUSES = ("queued", "running")
DEFAULT_THRESHOLDS = {"max_force_threshold": 0.02, "rms_force_threshold": 0.01}
#: NEB 一次最多取多少个映像（防目录里混入奇怪编号）
MAX_IMAGES = 200
#: 缓存载荷版本：字段口径变化时递增，旧缓存自动作废（不必手动清 data/）
CACHE_SCHEMA = 6  # v6：固定标记/元素取同目录 CONTCAR，旧 POSCAR 缓存作废
#: 远端单次调用超时（秒）：只读尾部 + 两个 grep，正常 2–5s 内
REMOTE_TIMEOUT = 120


class AtomicForceError(Exception):
    """受力读取失败（带 HTTP 状态码）。"""

    def __init__(self, status_code: int, message: str, *, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.extra = extra or {}


class NebForceError(AtomicForceError):
    """已经取得力块，但缺少可核实的 NEB 修正信息，无需再深读 OUTCAR。"""


# ---------------------------------------------------------------- 缓存


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_@" else "_" for ch in str(name))


def _forces_dir(project_name: str, task: Dict[str, Any]) -> Path:
    """受力缓存落到该任务本地镜像的 reports/ 里（与 files/ 同级，不混进 VASP 输入文件）。"""
    try:
        reports_dir = task_dir(project_name, task) / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        return reports_dir
    except OSError:
        FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
        return FALLBACK_DIR


def _cache_path(base_dir: Path, task_id: str, image: Optional[str]) -> Path:
    # 落在任务自己的 reports/ 时用固定名；退回 FALLBACK_DIR 时带 task_id 防撞
    suffix = f"_{_safe(image)}" if image else ""
    if base_dir == FALLBACK_DIR:
        return base_dir / f"{_safe(task_id)}{suffix}.json"
    return base_dir / f"atomic_forces{suffix}.json"


def _read_cache(
    base_dir: Path, task_id: str, image: Optional[str]
) -> Optional[Dict[str, Any]]:
    path = _cache_path(base_dir, task_id, image)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA:
            return None  # 口径变化后的旧缓存直接作废（例如端点伪结果那版）
        if data.get("task_type") == "neb" and "force_kind" not in data:
            return None  # NEB 旧缓存存的是原始力；OPT 缓存保持有效。
        return data
    except Exception:  # noqa: BLE001 - 缓存损坏当作没有
        return None


def _write_cache(
    base_dir: Path, task_id: str, image: Optional[str], payload: Dict[str, Any]
) -> str:
    base_dir.mkdir(parents=True, exist_ok=True)
    path = _cache_path(base_dir, task_id, image)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return str(path)


# ---------------------------------------------------------------- 远端脚本


def _work_dir_lines(remote_dir: str, analysis_dirs: List[str]) -> List[str]:
    """挑出**真正存在且有结果**的工作目录。

    候选子目录按优先级排列（`""` = 任务主目录本身）。顺序试：谁的 OUTCAR 非空（opt）
    或谁的映像子目录里有非空 OUTCAR（NEB）就用谁 —— 这样"记录里的 conN 已经被删/换过"
    时不会取到空目录（2026-10-08 用户：PAYH3_TS2 记录里还是 con8，但远端只剩 con1–con6）。

    **失败原因要说清楚**（2026-10-15 修）：以前"所有候选都没有可用 OUTCAR"和"任务主目录不存在"
    都打同一个 `@@@NODIR`，本地一律翻译成"远端结构目录不存在：<主目录>"→ 明明目录在、
    只是 OUTCAR 正在重写（作业刚重启）时，报错把人引偏（用户 FS-1opt 反馈）。
    现在分三种标记，并且**逐个候选上报状态**（`@@@CAND=<子目录或主目录>:<字节数|MISSING>`），
    本地据此给出"试过哪些目录、各自什么状态"。
    """
    subs = " ".join(f'"{d}"' for d in analysis_dirs)
    return [
        "set -e",
        f'RD="{remote_dir}"',
        'WORK=""',
        '[ -d "$RD" ] || { echo "@@@NODIR"; exit 3; }',
        f"for SUB in {subs}; do",
        '  CAND="$RD/$SUB"',
        '  if [ -d "$CAND" ]; then',
        '    SZ=$(stat -c %s "$CAND/OUTCAR" 2>/dev/null || echo 0)',
        '    echo "@@@CAND=$SUB:$SZ"',
        '    if [ "$SZ" -gt 0 ]; then WORK="$CAND"; break; fi',
        '    for f in "$CAND"/[0-9]*/OUTCAR; do',
        '      if [ -s "$f" ]; then WORK="$CAND"; break 2; fi',
        "    done",
        "  else",
        '    echo "@@@CAND=$SUB:MISSING"',
        "  fi",
        "done",
        '[ -n "$WORK" ] || { echo "@@@NODATA"; exit 3; }',
        'echo "@@@WORK"',
        'echo "$WORK"',
    ]


def _image_probe_lines(prefix: str, structure: str = "CONTCAR") -> List[str]:
    """按目录前缀回传实际结构来源 / 指纹 / 结构 / 尾部 OUTCAR。

    不在这里做 `grep -c TOTAL-FORCE`（要整读 30–57MB 的 OUTCAR，NEB 一张一张读会明显变慢）；
    只 `grep -m1` 取尾部…也不需要——尾部里就有完整块，交给本地解析。
    """
    return [
        'echo "@@@STRUCTURE"',
        f'echo "{structure}"',
        "echo \"@@@META\"",
        f"stat -c '%s %Y' \"{prefix}OUTCAR\"",
        'echo "@@@CONTCAR"',
        f"base64 \"{prefix}{structure}\" | tr -d '\\n'",
        "echo",
        'echo "@@@TAIL"',
        f"tail -c {TAIL_BYTES} \"{prefix}OUTCAR\" | base64 | tr -d '\\n'",
        "echo",
        # 每个映像的探测块显式收尾：后面的 "@@@SKIP xx" 等标记必须落在块外，
        # 否则会被当成 base64 内容拼进去（曾导致首个映像解析失败）
        'echo "@@@IMGDONE"',
    ]


#: 深度兜底：尾部窗口里没有 TOTAL-FORCE 时，远端定位最后一个块起点后最多取这么多字节
DEEP_BLOCK_BYTES = 512 * 1024


def _deep_block_script(image_dir: str) -> str:
    """远端定位 `OUTCAR` 里**最后一个** `TOTAL-FORCE` 行，从该行起取回文本。

    为什么需要它：只读尾部 128KB 是为了省流量，但某些映像的 OUTCAR 在最后一个离子步之后
    又写了大块内容（实测 Ag24@Al2O3_neb 的映像 01：546KB 文件、TOTAL-FORCE 只有 1 次、
    被挤出了尾部窗口），于是"看起来还没有离子步"。这里回远端 grep 出行号、算出字节偏移，
    只把那一块（到 EOF 或上限）取回来，代价是远端一次全文件顺序读，网络传输仍然很小。
    """
    return "\n".join(
        [
            f'D="{image_dir}"',
            'LINE=$(grep -n "TOTAL-FORCE" "$D/OUTCAR" 2>/dev/null | tail -1 | cut -d: -f1)',
            '[ -n "$LINE" ] || { echo "@@@NOBLOCK"; exit 0; }',
            'OFF=$(head -n "$((LINE - 1))" "$D/OUTCAR" | wc -c)',
            f'tail -c +"$((OFF + 1))" "$D/OUTCAR" | head -c {DEEP_BLOCK_BYTES} | base64 | tr -d "\\n"',
        ]
    )


def _deep_block(server: str, image_dir: str) -> str:
    """取回最后一个 TOTAL-FORCE 块（没有则返回空串）。"""
    script = base64.b64encode(_deep_block_script(image_dir).encode("utf-8")).decode("ascii")
    out = _run(server, script)
    if "@@@NOBLOCK" in out:
        return ""
    return _decode(out.strip())


def _single_script(remote_dir: str, analysis_dirs: List[str]) -> str:
    """opt / frac 的单目录脚本（结构来源目录）。"""
    lines = _work_dir_lines(remote_dir, analysis_dirs)
    lines += [
        'cd "$WORK" 2>/dev/null || { echo "@@@NODIR"; exit 3; }',
        '[ -s OUTCAR ] || { echo "@@@NOOUTCAR"; exit 4; }',
        '[ -s CONTCAR ] || { echo "@@@NOCONTCAR"; exit 5; }',
    ]
    lines += _image_probe_lines("")
    lines.append('echo "@@@END"')
    return "\n".join(lines)


def _all_images_script(remote_dir: str, analysis_dirs: List[str]) -> str:
    """NEB：一次 exec 遍历所有映像目录（`00..NN`）。"""
    lines = _work_dir_lines(remote_dir, analysis_dirs)
    lines += [
        "FIRST=$(find \"$WORK\" -maxdepth 1 -type d -name '[0-9]*' -printf '%f\\n' | sort -n | head -1)",
        "LAST=$(find \"$WORK\" -maxdepth 1 -type d -name '[0-9]*' -printf '%f\\n' | sort -n | tail -1)",
        "COUNT=0",
        'for d in "$WORK"/[0-9]*; do',
        '  [ -d "$d" ] || continue',
        "  img=$(basename \"$d\")",
        "  COUNT=$((COUNT + 1))",
        f"  [ $COUNT -le {MAX_IMAGES} ] || break",
        '  STRUCTURE=CONTCAR',
        '  if [ ! -s "$d/CONTCAR" ] && { [ "$img" = "$FIRST" ] || [ "$img" = "$LAST" ]; }; then',
        '    STRUCTURE=POSCAR',
        '  fi',
        '  if [ ! -s "$d/OUTCAR" ] || [ ! -s "$d/$STRUCTURE" ]; then',
        '    echo "@@@SKIP $img"',
        "    continue",
        "  fi",
        '  echo "@@@IMG $img"',
        '  echo "@@@ENDPOINT"',
        '  if [ "$img" = "$FIRST" ] || [ "$img" = "$LAST" ]; then echo 1; else echo 0; fi',
    ]
    lines += [f"  {line}" for line in _image_probe_lines('$d/', '$STRUCTURE')]
    lines += [
        "done",
        'echo "@@@END"',
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- 输出解析


def _after(text: str, marker: str) -> str:
    idx = text.find(marker)
    return text[idx + len(marker) :] if idx >= 0 else ""


def _slice(text: str, start: str, end: str) -> str:
    rest = _after(text, start)
    if not rest:
        return ""
    idx = rest.find(end)
    return rest[:idx] if idx >= 0 else rest


def _decode(text: str) -> str:
    try:
        return base64.b64decode(text).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        raise AtomicForceError(502, f"远端返回内容解码失败：{e}") from None


def _probe_of(chunk: str) -> Dict[str, Any]:
    """解析探测输出；contcar 字段兼容原协议，实际文件名记录在 structure 中。"""
    meta = _slice(chunk, "@@@META\n", "@@@CONTCAR").split()
    contcar_b64 = _slice(chunk, "@@@CONTCAR\n", "@@@TAIL").strip()
    # 用 _slice 而不是 _after：最后一段后面跟着 "@@@END" 标记，不能混进 base64
    tail_b64 = _slice(chunk, "@@@TAIL\n", "@@@IMGDONE").strip()
    return {
        "neb_endpoint": _slice(chunk, "@@@ENDPOINT\n", "@@@STRUCTURE").strip() == "1",
        "structure": _slice(chunk, "@@@STRUCTURE\n", "@@@META").strip() or "CONTCAR",
        "contcar": _decode(contcar_b64),
        "tail": _decode(tail_b64),
        "size": int(meta[0]) if len(meta) > 0 and meta[0].isdigit() else None,
        "mtime": int(meta[1]) if len(meta) > 1 and meta[1].isdigit() else None,
    }


# ---------------------------------------------------------------- 组装载荷


_NUMBER = r"[-+]?\d*\.?\d+(?:[EeDd][-+]?\d+)?"


def _neb_forces(text, forces, fixed):
    """从同一离子步重建 NEB 矢量，以优化器摘要区分普通/爬山映像。

    VTST 不打印爬山映像编号。比较同一步的 max/RMS，避免从异步写入的
    其他映像能量或已被编辑的 INCAR 猜测。摘要不足以区分时不返回猜测矢量。
    """
    step = text[text.rfind("TOTAL-FORCE"):]

    def values(pattern):
        match = re.search(pattern, step)
        if not match:
            raise NebForceError(409, "NEB 末步修正受力尚不完整，稍后刷新重试")
        return tuple(float(v.replace("D", "E").replace("d", "e")) for v in match.groups())

    if "NEBCELL:" in step:
        raise NebForceError(409, "该 NEB 使用晶胞耦合，暂不支持重建逐原子修正受力")
    tangent_match = re.search(r"NEB:\s*Tangent\s*\n\s*-+\s*\n", step)
    if not tangent_match:
        raise NebForceError(409, "NEB 末步缺少路径切线，暂时无法计算修正受力")
    tangent = []
    for line in step[tangent_match.end():].splitlines():
        if not re.fullmatch(rf"\s*({_NUMBER})\s+({_NUMBER})\s+({_NUMBER})\s*", line):
            break
        tangent.append(tuple(float(v.replace("D", "E").replace("d", "e")) for v in line.split()))
    if len(tangent) != len(forces):
        raise NebForceError(409, "NEB 末步切线与原子数不一致，稍后刷新重试")
    spring, real = values(rf"NEB: projections on to tangent \(spring, REAL\)\s+({_NUMBER})\s+({_NUMBER})")
    _, _, dneb = values(rf"NEB: forces: par spring, perp REAL, dneb\s+({_NUMBER})\s+({_NUMBER})\s+({_NUMBER})")
    if dneb != 0:
        raise NebForceError(409, "该 NEB 含额外 DNEB 力，OUTCAR 未提供其逐原子矢量，暂无法重建")
    maximum, rms = values(rf"FORCES:\s*max atom,\s*RMS\s*=?\s*({_NUMBER})\s+({_NUMBER})")
    # TOTAL-FORCE 六位小数，切线五位小数，投影系数六位小数。
    tolerance = 2e-5 * max(1, abs(spring) + 2 * abs(real))
    candidates = []
    for kind, coefficient in (("neb", spring - real), ("neb_climbing", -2 * real)):
        corrected = [
            tuple(0.0 if fixed[i] else f + coefficient * t for f, t in zip(force, direction))
            for i, (force, direction) in enumerate(zip(forces, tangent))
        ]
        norms = [sum(v * v for v in force) for force in corrected]
        candidate_max = math.sqrt(max(norms))
        candidate_rms = math.sqrt(sum(norms) / len(norms))
        if (abs(candidate_max - maximum) <= tolerance
                and abs(candidate_rms - rms) <= tolerance * math.sqrt(len(forces))):
            candidates.append((corrected, kind))
    if not candidates:
        raise NebForceError(409, "重建的 NEB 受力与 OUTCAR 优化器摘要不符，暂不显示逐原子修正受力")
    if len(candidates) == 2 and any(
        abs(a - b) > tolerance for f, g in zip(candidates[0][0], candidates[1][0]) for a, b in zip(f, g)
    ):
        raise NebForceError(409, "OUTCAR 摘要无法区分普通与爬山映像，暂无法确定逐原子修正受力")
    corrected, kind = candidates[0]
    return corrected, kind, (maximum, rms)


def _elements_of(layout: Optional[Dict[str, Any]]) -> Optional[List[str]]:
    """把 CONTCAR 布局的「元素名 + 计数」摊平成逐原子元素表；VASP4 无名称时返回 None。"""
    if not layout:
        return None
    species = layout.get("species")
    counts = layout.get("counts") or []
    if not species or len(species) != len(counts):
        return None
    out: List[str] = []
    for name, count in zip(species, counts):
        out.extend([str(name)] * int(count))
    return out


def _thresholds(task_id: str) -> Dict[str, Any]:
    """阈值口径与巡检判定一致：优先用巡检归档里那条（可能来自 INCAR 的 EDIFFG）。"""
    entry = (merged_results() or {}).get(task_id) or {}
    got = entry.get("force_thresholds")
    if isinstance(got, dict) and got.get("max_force_threshold") is not None:
        return dict(got)
    return {**DEFAULT_THRESHOLDS, "source": "registry"}


def _structure_dirs(task: Dict[str, Any]) -> List[str]:
    """受力该读哪个子目录：按优先级给一串候选（`""` = 任务主目录），远端会挑第一个真有结果的。

    用户口径："**CONTCAR 来自哪个文件夹，受力就来自哪里**"。候选顺序：
      1. `last_structure_dirs`（巡检同步结构时记的真实来源，含"回退主目录"的情况）；
      2. `input_state.source.con` —— **本地镜像（files/ 里的 CONTCAR/POSCAR）是从哪个 conN 同步来的**，
         也就是界面/文件里看到的那份 CONTCAR 的实际来源；
      3. `last_analysis_dir`（老数据只有这个字段）；
      4. `""` 任务主目录。
    为什么要给一串：记录里的 conN 可能已经被清理/换名（2026-10-08 PAYH3_TS2 记录还是 con8、
    远端只剩 con1–con6），只认死一个就会取到空目录、白屏或报"没有 OUTCAR"。
    """
    candidates: List[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip().strip("/")
        if text and text not in candidates:
            candidates.append(text)

    dirs = task.get("last_structure_dirs")
    if isinstance(dirs, dict):
        for key in ("CONTCAR", "POSCAR", "OUTCAR"):
            if key in dirs:
                _add(dirs.get(key))
    source = (task.get("input_state") or {}).get("source") or {}
    _add(source.get("con"))
    _add(task.get("last_analysis_dir"))
    # 兜底：**任务主目录本身**（`""`）。
    # 2026-10-15 修 bug：以前这里写的是 `_add("")`，而 `_add` 里有 `if text` 过滤 ——
    # 空串被判为假，于是"回退主目录"这个候选**从来没进过列表**。后果：记录里的 conN
    # 一旦不可用（被清理 / OUTCAR 正在重写），就一个候选都没有 → 远端打 `@@@NODIR`
    # → 本地报"远端结构目录不存在：<主目录>"，而主目录里其实躺着一份好好的 OUTCAR
    # （用户 FS-1opt 反馈的就是这个）。现在显式追加，且**放在最后**当兜底。
    if "" not in candidates:
        candidates.append("")
    return candidates


def _relative_dir(remote_dir: str, work_dir: str) -> str:
    """远端返回的工作目录（绝对路径）→ 相对任务目录的子目录（主目录本身 = ""）。"""
    base = str(remote_dir or "").rstrip("/")
    work = str(work_dir or "").rstrip("/")
    if not base or not work.startswith(base):
        return ""
    return work[len(base) :].lstrip("/")


def _build_payload(
    *,
    task_id: str,
    task_type: str,
    image: Optional[str],
    work_dir: str,
    probe: Dict[str, Any],
    thresholds: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[str]]:
    """由一个目录的探测结果组装逐原子受力载荷；返回 `(payload, warnings)`。"""
    blocks = parse_total_force_blocks(probe["tail"])
    if not blocks:
        raise AtomicForceError(
            409, "OUTCAR 里还没有完整的离子步（TOTAL-FORCE）块，暂时没有逐原子受力"
        )
    last = blocks[-1]
    forces: List[Any] = last.get("forces") or []
    if not forces:
        raise AtomicForceError(409, "最后一个 TOTAL-FORCE 块没有原子行")

    structure = probe.get("structure", "CONTCAR")
    layout = parse_poscar_layout(probe["contcar"])
    fixed: List[bool] = list((layout or {}).get("fixed") or [])
    elements = _elements_of(layout)
    warnings: List[str] = []
    if layout is None:
        warnings.append(f"{structure} 解析失败，无法确定固定原子与元素名")
    elif layout.get("n_atoms") != len(forces):
        warnings.append(
            f"{structure} 原子数（{layout.get('n_atoms')}）与 OUTCAR 受力行数（{len(forces)}）不一致"
        )

    neb_stats = None
    force_kind = "raw_endpoint"
    if task_type == "neb" and not probe.get("neb_endpoint", False):
        if layout is None or layout.get("n_atoms") != len(forces) or len(fixed) != len(forces):
            raise NebForceError(409, "NEB 原子数或固定标记不完整，暂无法计算修正受力")
        forces, force_kind, neb_stats = _neb_forces(probe["tail"], forces, fixed)

    atoms: List[Dict[str, Any]] = []
    for index, (fx, fy, fz) in enumerate(forces):
        fx = float(fx)
        fy = float(fy)
        fz = float(fz)
        atom: Dict[str, Any] = {
            "index": index,
            "fx": round(fx, 6),
            "fy": round(fy, 6),
            "fz": round(fz, 6),
            # 历史字段名保留 fmax，含义统一为逐原子合力模长 |F|
            "fmax": round((fx * fx + fy * fy + fz * fz) ** 0.5, 6),
            "fixed": bool(fixed[index]) if index < len(fixed) else False,
        }
        if elements and index < len(elements):
            atom["element"] = elements[index]
        atoms.append(atom)

    stats = neb_stats if neb_stats is not None else compute_force_stats(forces, fixed or None)
    return (
        {
            "task_id": task_id,
            "schema": CACHE_SCHEMA,
            "task_type": task_type,
            **({"force_kind": force_kind} if task_type == "neb" else {}),
            "image": image,
            "work_dir": work_dir,
            "structure": structure,
            "fixed_source": structure,
            "energy": last.get("energy"),
            "force_max": stats[0] if stats else None,
            "force_rms": stats[1] if stats else None,
            "threshold": thresholds,
            "atom_count": len(atoms),
            "fixed_count": sum(1 for a in atoms if a["fixed"]),
            "elements": elements,
            "atoms": atoms,
            "warnings": warnings,
            "outcar": {"size": probe["size"], "mtime": probe["mtime"]},
            "fetched_at": now_iso(),
        },
        warnings,
    )


# ---------------------------------------------------------------- 主入口


def build_atomic_forces(
    project: Dict[str, Any],
    task: Dict[str, Any],
    *,
    image: Optional[str] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """读取逐原子受力（带本地缓存）。失败抛 `AtomicForceError`。

    - opt / frac：取最新 conN 的 OUTCAR；
    - NEB：一次 exec 取回**全部映像**并各自落盘，返回所请求的那个映像。
    """
    task_id = str(task.get("task_id") or "")
    task_type = str(task.get("task_type") or "")
    if task_type not in ("opt", "frac", "neb"):
        raise AtomicForceError(400, "仅结构优化 / 频率矫正 / NEB 任务支持查看原子受力")
    image = (str(image).strip() or None) if image else None
    if task_type != "neb":
        image = None  # 只有 NEB 分映像

    server = project.get("server")
    remote_dir = task_remote_dir(server, task).rstrip("/")
    if not remote_dir:
        raise AtomicForceError(404, "任务缺少远程目录")

    reports_dir = _forces_dir(str(project.get("name") or ""), task)
    structure_dirs = _structure_dirs(task)
    structure_key = ",".join(structure_dirs)  # 候选变了（换过 conN / 重新同步结构）就要重取
    running = str(task.get("status") or "") in RUNNING_STATUSES
    cached = _read_cache(reports_dir, task_id, image)
    if (
        cached
        and cached.get("source_dirs") == structure_key
        and not running
        and not refresh
    ):
        return {**cached, "cached": True}

    if task_type == "neb":
        if not image:
            raise AtomicForceError(400, "NEB 请指定映像编号（image），或直接切换映像后重试")
        payloads, fetch_warnings = _fetch_all_images(
            server, remote_dir, structure_dirs, task_id, reports_dir
        )
        if image not in payloads:
            got = "、".join(sorted(payloads)) or "无"
            detail = next(
                (w.split("：", 1)[1] for w in fetch_warnings if w.startswith(f"映像 {image}：")),
                "该映像还没开始或还没算完",
            )
            raise AtomicForceError(
                404,
                f"映像 {image} 暂时没有受力（{detail}）；本次已取到映像 {got}",
                extra={"warnings": fetch_warnings},
            )
        payload = payloads[image]
        others = sorted(k for k in payloads if k != image)
        payload["cached"] = False
        payload["sibling_images"] = others
        return payload

    thresholds = _thresholds(task_id)
    script = base64.b64encode(
        _single_script(remote_dir, structure_dirs).encode("utf-8")
    ).decode("ascii")
    out = _run(server, script)
    _raise_for_flags(out, remote_dir)
    work_dir = _after(out, "@@@WORK\n").split("\n", 1)[0].strip()
    probe = _probe_of(out)
    try:
        payload, warnings = _build_payload(
            task_id=task_id,
            task_type=task_type,
            image=None,
            work_dir=work_dir,
            probe=probe,
            thresholds=thresholds,
        )
    except AtomicForceError:
        # 同上：尾部窗口里没有力块时回远端定位最后一个 TOTAL-FORCE
        try:
            deep = _deep_block(server, work_dir)
        except Exception:  # noqa: BLE001 - 深度兜底失败就按原始错误报告
            raise
        if not (deep and "TOTAL-FORCE" in deep):
            raise
        payload, warnings = _build_payload(
            task_id=task_id,
            task_type=task_type,
            image=None,
            work_dir=work_dir,
            probe={**probe, "tail": deep},
            thresholds=thresholds,
        )
        warnings = [*warnings, "受力来自深度兜底（尾部窗口里没有力块）"]
    payload["source_dir"] = _relative_dir(remote_dir, work_dir)
    payload["source_dirs"] = structure_key
    # 2026-10-15：受力来源与"记录里的结构来源"不一致时**明确提示**（用户 FS-1opt 反馈：
    # 界面显示的是某个 conN 的 CONTCAR，受力却因为那份 conN 失效而回退到别处 →
    # 两者可能不是同一份结构，不能再默默返回）。
    recorded_source = structure_dirs[0] if structure_dirs else ""
    if recorded_source and payload["source_dir"] != recorded_source:
        actual = payload["source_dir"] or "主目录"
        warnings = [
            *warnings,
            f"受力来源与记录的结构来源不一致（记录 {recorded_source} → 实际 {actual}）："
            "可能与界面显示的 CONTCAR 不同源，确认后再用这组受力",
        ]
    payload["cache_path"] = _write_cache(reports_dir, task_id, None, payload)
    if warnings:
        payload["warnings"] = warnings
    payload["cached"] = False
    return payload


def _run(server: str, script_b64: str) -> str:
    # base64 传输（避免引号转义；本地模拟模式也认这个形式），整段一次 exec
    result = ssh.run_remote(
        server, f"echo {script_b64} | base64 -d | bash", timeout=REMOTE_TIMEOUT
    )
    out = str(result.get("stdout") or "")
    # 脚本主动打标记（@@@NODIR / @@@NODATA 等）退出属于"可解释失败"，交给调用方映射成 404/409
    # （@@@NODATA 是 2026-10-15 新增：目录在、但没有可用的 OUTCAR —— 漏了它就会掉进 502 兜底，
    #   把"试过哪些候选目录"的诊断全丢掉）
    flagged = any(
        flag in out for flag in ("@@@NODIR", "@@@NODATA", "@@@NOOUTCAR", "@@@NOCONTCAR")
    )
    if result.get("exit_code") != 0 and "@@@END" not in out and not flagged:
        raise AtomicForceError(
            502, f"读取远端受力失败：{(result.get('stderr') or out).strip()[:200]}"
        )
    return out


def _raise_for_flags(out: str, remote_dir: str) -> None:
    """把远端标记翻译成人话（`@@@NODIR` = 任务主目录不存在 / `@@@NODATA` = 目录在但没有可用 OUTCAR）。"""
    if "@@@NODIR" in out:
        raise AtomicForceError(404, f"远端任务目录不存在：{remote_dir}")
    if "@@@NODATA" in out:
        raise AtomicForceError(
            409,
            "候选目录里没有可用的 OUTCAR（作业可能刚刚重启、OUTCAR 正在重写；"
            "等一会儿再点「查看原子受力」）"
            + _candidate_note(out),
        )
    if "@@@NOOUTCAR" in out:
        raise AtomicForceError(404, "该目录还没有 OUTCAR（作业可能尚未开始或尚未产生输出）")
    if "@@@NOCONTCAR" in out:
        raise AtomicForceError(404, "该目录缺少 CONTCAR，无法确定固定原子与原子序号")


def _candidate_note(out: str) -> str:
    """把脚本上报的候选目录状态拼成一句诊断：`· 试过：con1（OUTCAR 4.4 MB）、主目录（不存在）`。"""
    items: List[str] = []
    for line in out.splitlines():
        text = line.strip()
        if not text.startswith("@@@CAND="):
            continue
        payload = text[len("@@@CAND=") :]
        sub, _, size = payload.rpartition(":")
        label = f"{sub}" if sub else "主目录"
        if size == "MISSING":
            items.append(f"{label}（目录不存在）")
        else:
            try:
                size_int = int(size)
            except ValueError:
                size_int = 0
            shown = (
                f"{size_int / 1024 / 1024:.1f} MB"
                if size_int >= 1024 * 1024
                else f"{size_int} B"
            )
            items.append(f"{label}（OUTCAR {shown}）")
    if not items:
        return ""
    return " · 试过：" + "、".join(items)


def _fetch_all_images(
    server: str,
    remote_dir: str,
    structure_dirs: List[str],
    task_id: str,
    reports_dir: Path,
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """NEB：一次 exec 取回所有映像的受力，逐个落盘；返回 `({映像: payload}, 警告)`。"""
    script = base64.b64encode(
        _all_images_script(remote_dir, structure_dirs).encode("utf-8")
    ).decode("ascii")
    out = _run(server, script)
    if "@@@NODIR" in out:
        tried = "、".join(d or "任务主目录" for d in structure_dirs)
        raise AtomicForceError(404, f"远端没有可用的结构目录（试过：{tried}）")

    work_base = _after(out, "@@@WORK\n").split("\n", 1)[0].strip()
    thresholds = _thresholds(task_id)
    payloads: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = []
    for chunk in _after(out, "@@@IMG ").split("@@@IMG "):
        label, _, rest = chunk.partition("\n")
        label = label.strip()
        if not label:
            continue
        image_dir = f"{work_base}/{label}"
        probe = _probe_of(rest)
        try:
            payload, block_warnings = _build_payload(
                task_id=task_id,
                task_type="neb",
                image=label,
                work_dir=image_dir,
                probe=probe,
                thresholds=thresholds,
            )
        except NebForceError as e:
            warnings.append(f"映像 {label}：{e.message}")
            continue
        except AtomicForceError as e:
            # 尾部窗口里没有力块 → 回远端定位最后一个 TOTAL-FORCE 再取一次（见 _deep_block_script）
            deep = ""
            try:
                deep = _deep_block(server, image_dir)
            except Exception as exc:  # noqa: BLE001 - 深度兜底失败就按原错误报告
                warnings.append(f"映像 {label}：深度取受力失败：{exc}")
            if not (deep and "TOTAL-FORCE" in deep):
                warnings.append(f"映像 {label}：{e.message}")
                continue
            try:
                payload, block_warnings = _build_payload(
                    task_id=task_id,
                    task_type="neb",
                    image=label,
                    work_dir=image_dir,
                    probe={**probe, "tail": deep},
                    thresholds=thresholds,
                )
                block_warnings = [*block_warnings, "受力来自深度兜底（尾部窗口里没有力块）"]
            except AtomicForceError as e2:
                warnings.append(f"映像 {label}：{e2.message}")
                continue
        payload["warnings"] = block_warnings
        payload["source_dir"] = _relative_dir(remote_dir, work_base)
        payload["source_dirs"] = ",".join(structure_dirs)
        payload["cache_path"] = _write_cache(reports_dir, task_id, label, payload)
        payloads[label] = payload
    if not payloads:
        raise AtomicForceError(
            409, "没有取到任何映像的逐原子受力（" + ("；".join(warnings) or "映像还没有跑出离子步") + "）",
            extra={"warnings": warnings},
        )
    return payloads, warnings
