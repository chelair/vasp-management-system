"""FastAPI 应用入口：统一信封、校验错误翻译、后台依赖检查、静态托管 dist。"""

import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from config import PROJECT_ROOT, ensure_data_dirs, load_servers
from dependencies import INSTALL_HINT, check_dependencies
from envelope import fail
from middleware.auth import install as install_auth_middleware
from permissions import PermissionDenied
from routers import auth as auth_router
from routers import pending_actions as pending_actions_router
from routers import ai as ai_router
from routers import ai_chat as ai_chat_router
from routers import report_assistant
from routers import agent_execution as agent_execution_router
from routers import automation as automation_router
from routers import auxiliary as aux
from routers import free_energy
from routers import managed as managed_router
from routers import (
    dashboard,
    groups,
    inspections,
    jobs,
    meta,
    paths,
    project_reports,
    properties as properties_router,
    report_compositions,
    topic_reports as topic_reports_router,
    projects,
    reports,
    settings,
    ssh,
)
from ssh import warmup_connection


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_data_dirs()
    from checks_store import enforce_retention
    retention = enforce_retention()
    print(f"[checks] 每任务最多5个计算目录，每目录一个最新结果；本次清理{retention['removed_records']}条旧记录", flush=True)
    try:
        from ai_chat_store import recover_runs
        recover_runs()
        from ai_chat_service import migrate_project_conversations
        migrate_project_conversations()
        from work_experience import recover
        recover()
    except Exception:
        print("[ai-chat] AI 私有存储暂不可用，请检查磁盘权限；其他模块继续运行", flush=True)

    # 路径解析自检（v0.9.22）：隔离实例的本地镜像必须落在自己的数据目录里，
    # 一眼能从日志看到解析结果；写在绝对路径上且跑到数据目录外时给醒目提示
    try:
        from config import DATA_DIR
        from paths import local_root as _local_root

        root = _local_root()
        outside = ""
        if os.environ.get("VASP_WEB_DATA_DIR") and not str(root).startswith(str(DATA_DIR.resolve())):
            outside = " ⚠️ 不在数据目录内（local_root 写的是绝对路径，注意别串到别的实例的数据）"
        print(f"[paths] 本地项目根目录：{root}｜数据目录：{DATA_DIR}{outside}", flush=True)
    except Exception as e:  # noqa: BLE001 - 自检失败不阻塞启动
        print(f"[paths] 路径解析自检失败（不影响启动）：{e}", flush=True)

    # 账号底座（第 1 步）：users.json 不存在时自动创建默认管理员（随机密码打印一次）
    # 目前只做"文件与账号初始化"，**没有任何接口依赖它**（认证/授权见后续步骤）
    try:
        from auth import ensure_users_file, purge_expired_sessions

        created = ensure_users_file()
        if created.get("created"):
            print(f"[auth] 已创建默认管理员 {created['username']}，初始密码见上方提示", flush=True)
        purged = purge_expired_sessions()
        if purged:
            print(f"[auth] 已清理过期会话 {purged} 个", flush=True)
    except Exception as e:  # noqa: BLE001 - 账号底座初始化失败不阻塞服务启动
        print(f"[auth] 初始化失败（不影响现有功能）：{e}", flush=True)

    def _check_deps() -> None:
        missing = [d for d in check_dependencies() if not d["installed"]]
        if missing:
            names = "、".join(f"{d['name']}（{d['purpose']}）" for d in missing)
            print(f"[deps] 缺失依赖：{names}")
            print(f"[deps] 安装命令：{INSTALL_HINT}")
        else:
            print("[deps] 依赖检查通过")

    # 后台线程检查依赖，不阻塞启动
    threading.Thread(target=_check_deps, daemon=True).start()

    def _warmup_ssh() -> None:
        try:
            servers = load_servers()
            if servers:
                warmup_connection(next(iter(servers)))
        except Exception:  # noqa: BLE001 - 预热失败不阻塞启动
            pass

    # 启动时后台建立常驻 SSH 连接（保持登录状态）
    threading.Thread(target=_warmup_ssh, daemon=True).start()

    # 自动巡检调度：距上次巡检超过 inspection_interval_hours 即触发全局巡检
    try:
        from inspection_scheduler import start_scheduler

        start_scheduler()
    except Exception as e:  # noqa: BLE001 - 调度器启动失败不影响服务
        print(f"[auto-inspection] 调度器启动失败：{e}")

    # 自动/定时执行动作系统（v0.9.6）：事件总线 + 动作队列 + cron 触发
    try:
        from automation import start_automation

        start_automation()
    except Exception as e:  # noqa: BLE001 - 自动化启动失败不影响主服务
        print(f"[automation] 启动失败：{e}")
    yield

    try:
        from automation import stop_automation

        stop_automation()
    except Exception:  # noqa: BLE001
        pass


app = FastAPI(title="VASP 计算项目管理系统 API", version="1.1.4", lifespan=lifespan)

# 认证中间件（第 2 步）：除白名单（POST /api/auth/login、GET /api/health）外，
# /api/** 与 /docs、/openapi.json 一律要求登录
install_auth_middleware(app)


def _loc_to_path(loc) -> str:
    parts = []
    for item in loc:
        if item == "body":
            continue
        if isinstance(item, int):
            parts.append(f"[{item}]")
        else:
            parts.append(f".{item}" if parts else str(item))
    return "".join(parts)


def _translate_error(err: dict) -> str:
    etype = err.get("type")
    if etype == "missing":
        return "缺少必填字段"
    if etype == "extra_forbidden":
        loc = err.get("loc", ())
        extra = err.get("ctx", {}).get("extra_keys") or (
            [str(loc[-1])] if loc else []
        )
        return f"不允许的字段 {[str(x) for x in extra]}"
    if etype == "string_pattern_mismatch":
        return f"格式不合法（须匹配 {err.get('ctx', {}).get('pattern', '')}）"
    if etype == "literal_error":
        expected = err.get("ctx", {}).get("expected")
        if isinstance(expected, str):
            expected = [expected]
        return f"必须是 {list(expected) if expected is not None else ''} 之一，当前为 {err.get('input')!r}"
    if etype == "list_too_short":
        return f"至少需要 {err.get('ctx', {}).get('min_length', '')} 个元素"
    if etype == "too_short":
        return f"至少需要 {err.get('ctx', {}).get('min_length', '')} 个元素"
    if etype == "value_error":
        return str(err.get("msg", "")).removeprefix("Value error, ")
    return str(err.get("msg", ""))


@app.exception_handler(RequestValidationError)
async def validation_handler(_, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        loc = _loc_to_path(err.get("loc", ()))
        msg = _translate_error(err)
        errors.append(f"{loc}: {msg}" if loc else msg)
    return JSONResponse(
        status_code=400,
        content=fail("输入校验失败，请按错误信息修改后重试", {"errors": errors}),
    )


@app.exception_handler(PermissionDenied)
async def permission_handler(_, exc: PermissionDenied):
    """越权统一 403（统一 JSON 信封；不返回 404，避免探测资源是否存在）。"""
    return JSONResponse(status_code=403, content=fail(exc.message or "无权访问"))


app.include_router(meta.router, prefix="/api")
app.include_router(auth_router.router, prefix="/api")
app.include_router(automation_router.router, prefix="/api")
app.include_router(agent_execution_router.router, prefix="/api")
app.include_router(managed_router.router, prefix="/api")
app.include_router(dashboard.router, prefix="/api")
app.include_router(projects.router, prefix="/api")
app.include_router(jobs.router, prefix="/api")
app.include_router(groups.router, prefix="/api")
app.include_router(aux.router, prefix="/api")
app.include_router(free_energy.router, prefix="/api")
app.include_router(paths.router, prefix="/api")
app.include_router(settings.router, prefix="/api")
app.include_router(reports.router, prefix="/api")
app.include_router(project_reports.router, prefix="/api")
app.include_router(report_assistant.router, prefix="/api")
app.include_router(report_compositions.router, prefix="/api")
app.include_router(topic_reports_router.router, prefix="/api")
app.include_router(properties_router.router, prefix="/api")
app.include_router(ssh.router, prefix="/api")
app.include_router(inspections.router, prefix="/api")
app.include_router(pending_actions_router.router, prefix="/api")
app.include_router(ai_router.router, prefix="/api")
app.include_router(ai_chat_router.router, prefix="/api")


class HashedAssets(StaticFiles):
    """仅 Vite 哈希资源可长期复用，入口 HTML 和固定文件名的 3Dmol 仍需校验。"""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


# 生产模式：同时托管前端 dist/（单端口部署）
dist_dir = PROJECT_ROOT / "dist"
if (dist_dir / "index.html").exists():
    assets_dir = dist_dir / "assets"
    if assets_dir.exists():
        app.mount("/assets", GZipMiddleware(HashedAssets(directory=assets_dir), compresslevel=3), name="assets")
    # 3Dmol 本地库（public/3dmol → dist/3dmol），不挂载会被 SPA 兜底当页面返回
    dmol_dir = dist_dir / "3dmol"
    if dmol_dir.exists():
        app.mount("/3dmol", GZipMiddleware(StaticFiles(directory=dmol_dir), compresslevel=3), name="3dmol")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        if path.startswith("api"):
            raise HTTPException(status_code=404, detail="Not Found")
        # index.html 必须每次校验：否则浏览器会拿缓存里的旧 index → 继续引用旧 bundle，
        # 前端改了也"刷新了还是老样子"（2026-10-07 踩到）
        return FileResponse(
            dist_dir / "index.html",
            headers={"Cache-Control": "no-store, must-revalidate"},
        )
