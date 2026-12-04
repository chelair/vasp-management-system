"""Project ZIP layout and authenticated downloads, using temporary local data only."""

import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
_TEMP = tempfile.TemporaryDirectory(prefix="vasp-export-test-")
os.environ["VASP_WEB_DATA_DIR"] = str(Path(_TEMP.name) / "data")
os.environ["VASP_AI_KEY_FILE"] = str(Path(_TEMP.name) / "ai.key")

import config
if config.DATA_DIR != Path(os.environ["VASP_WEB_DATA_DIR"]):
    raise unittest.SkipTest("Run tests/test_project_export.py in its own process")

import auth
import permissions
import project_export as export
import storage
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from middleware.auth import install
from routers.projects import router
import uvicorn


class ProjectExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.ensure_data_dirs()
        cls.alice, _ = auth.create_user("alice", "MockPassword123!", role="user")
        cls.bob, _ = auth.create_user("bob", "MockPassword123!", role="user")
        cls.token, _ = auth.create_session(cls.alice)
        cls.bob_token, _ = auth.create_session(cls.bob)
        app = FastAPI()
        app.include_router(router, prefix="/api")
        install(app)

        @app.exception_handler(permissions.PermissionDenied)
        async def denied(request, exc):
            return JSONResponse(status_code=403, content={"success": False, "message": exc.message})

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        cls.server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        cls.thread = threading.Thread(target=cls.server.run, kwargs={"sockets": [sock]}, daemon=True)
        cls.thread.start()
        deadline = time.monotonic() + 10
        while not cls.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Test server did not start")
            time.sleep(0.02)

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(5)
        _TEMP.cleanup()

    def setUp(self):
        self.name = self._testMethodName
        self.root = config.PROJECTS_DIR / self.name
        self.project = {"name": self.name, "project_id": self.name, "owner": "alice", "tasks": []}
        self.ssh = patch("ssh.run_remote", side_effect=AssertionError("Export must not contact HPC"))
        self.ssh.start()
        self.addCleanup(self.ssh.stop)

    def task(self, path, kind="opt"):
        self.project["tasks"].append({"dir_path": f"{self.name}/{path}", "task_type": kind})

    def put(self, path, content="original\n"):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return target

    def test_layout_preserves_calculations_and_analysis_without_internal_wrappers(self):
        self.task("opt/model1")
        self.task("opt/model1/con2")
        self.task("ele/model2", "ele")
        self.task("ele/model2/diffcharge_files/1", "ele_diff")
        self.task("free_energy/PATH/1")
        self.task("free_energy/PATH/1/frac", "frac")
        self.task("neb/PATH/opt/IS")
        self.task("neb/PATH/opt/FS")
        self.task("neb/PATH/neb", "neb")
        for path in ["opt/model1", "ele/model2", "free_energy/PATH/1", "free_energy/PATH/1/frac",
                     "neb/PATH/opt/IS", "neb/PATH/opt/FS", "neb/PATH/neb"]:
            self.put(f"{path}/files/INCAR")
        self.put("opt/model1/INCAR", "old template")
        self.put("opt/model1/files/OUTCAR", "raw output\n")
        self.put("opt/model1/files/vasp.lsf")
        self.put("opt/model1/files/old_POSCAR")
        self.put("opt/model1/files/POSCAR.cif")
        self.put("opt/model1/continuation/con2/OUTCAR")
        self.put("opt/model1/reports/outcar_tail.txt")
        self.put("neb/PATH/neb/files/00/POSCAR")
        self.put("neb/PATH/neb/files/01/OUTCAR")
        self.put("neb/PATH/neb/files/01/CONTCAR", "latest geometry")
        self.put("neb/PATH/neb/files/neb_images/01/CONTCAR", "old geometry")
        self.put("ele/model2/files/LOCPOT")
        self.put("ele/model2/files/CHGCAR")
        self.put("ele/model2/diffcharge_files/1/OUTCAR")
        self.put("ele/model2/diffcharge_files/2/files/OUTCAR")
        self.put("ele/model2/diffcharge_files/chgfiles/CHGCAR_diff.vasp", "derived charge")
        self.put("ele/model2/diffcharge_files/images/chgdiff_a.png")
        self.put("ele/model2/bader/ACF.dat")
        self.put("ele/model2/bader/CONTCAR")
        self.put("ele/model2/bader/meta.json", json.dumps({"zval": {"O": 6}, "result": {"charge": 1}, "run_id": "internal"}))
        self.put("ele/model2/pdos/dos.json", '{"metadata":{"efermi":1}}')
        self.put("ele/model2/pdos/meta.json", '{"run_id":"internal"}')
        self.put("ele/model2/workfunction/PLANAR_AVERAGE.dat")
        self.put("ele/model2/workfunction/meta.json", '{"result":{"work_function_ev":4.2},"status":"done"}')
        self.put("ele/model2/images/.view_version")
        self.put("ele/model2/images/contcar_a.png")
        self.put("ele/model2/reports/structure/CONTCAR.cif")
        self.put("neb/PATH/neb/reports/structure/images/01.cif")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        archive = export.build_archive(self.project)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as z:
            names = z.namelist()
            self.assertEqual(len(names), len(set(names)))
            self.assertTrue(all(not name.endswith("/") for name in names))
            self.assertTrue(all(not any(part in {"files", "neb_images", "continuation", "reports"} for part in name.split("/")) for name in names))
            self.assertEqual(z.read("计算文件/opt/model1/INCAR"), b"original\n")
            self.assertEqual(z.read("计算文件/opt/model1/OUTCAR"), b"raw output\n")
            self.assertEqual(z.read("计算文件/neb/PATH/neb/01/CONTCAR"), b"latest geometry")
            self.assertIn("结果文件/neb/PATH/neb/images/01.cif", names)
            self.assertIn("结构文件/opt/model1/POSCAR.cif", names)
            self.assertIn("结构文件/ele/model2/CONTCAR.cif", names)
            self.assertIn("结构文件/neb/PATH/neb/01.cif", names)
            self.assertFalse(any("/images/images/" in name for name in names))
            for path in ["free_energy/PATH/1/INCAR", "free_energy/PATH/1/frac/INCAR", "neb/PATH/opt/IS/INCAR",
                         "neb/PATH/opt/FS/INCAR", "neb/PATH/neb/00/POSCAR", "neb/PATH/neb/01/OUTCAR",
                         "ele/model2/diffcharge_files/1/OUTCAR", "ele/model2/diffcharge_files/2/OUTCAR",
                         "ele/model2/CHGCAR", "ele/model2/LOCPOT"]:
                self.assertIn("计算文件/" + path, names)
            for path in ["bader/ACF.dat", "bader/CONTCAR", "pdos/dos.json", "workfunction/PLANAR_AVERAGE.dat",
                         "diffcharge/CHGCAR_diff.vasp", "images/chgdiff_a.png", "images/contcar_a.png", "images/CONTCAR.cif"]:
                self.assertIn("结果文件/ele/model2/" + path, names)
            scientific = json.loads(z.read("结果文件/ele/model2/bader/summary.json"))
            self.assertEqual(scientific, {"zval": {"O": 6}, "result": {"charge": 1}})
            self.assertNotIn("status", json.loads(z.read("结果文件/ele/model2/workfunction/summary.json")))
            self.assertFalse(any("meta.json" in name or "vasp.lsf" in name or "old_POSCAR" in name or ".view_version" in name for name in names))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_symlinks_and_cross_project_task_paths_are_not_exported(self):
        self.task("opt/M")
        outside = Path(_TEMP.name) / "private"
        outside.mkdir(exist_ok=True)
        (outside / "OUTCAR").write_text("private")
        self.put("opt/M/files/INCAR")
        (self.root / "opt/M/files/OUTCAR").symlink_to(outside / "OUTCAR")
        (self.root / "opt/M/files/POSCAR.cif").symlink_to(outside / "OUTCAR")
        (self.root / "opt/M/bader").symlink_to(outside, target_is_directory=True)
        files, warnings = export.collect(self.project)
        self.assertEqual([f.name for f in files], ["计算文件/opt/M/INCAR"])
        self.assertTrue(warnings)
        self.task("../other/opt/M")
        with self.assertRaises(ValueError):
            export.collect(self.project)

    def test_structure_directory_contains_only_existing_cif_and_supports_structure_only_projects(self):
        self.task("opt/M")
        self.task("neb/PATH/neb", "neb")
        self.task("ele/M", "ele")
        self.task("ele/M/diffcharge_files/1", "ele_diff")
        self.put("opt/M/files/POSCAR.cif", "older CIF")
        self.put("opt/M/reports/structure/POSCAR.cif", "current CIF")
        self.put("opt/M/files/CONTCAR.CIF", "optimized CIF")
        self.put("opt/M/files/.hidden.cif")
        self.put("opt/M/continuation/con1/POSCAR.cif")
        self.put("neb/PATH/neb/files/neb_images/01/CONTCAR.cif")
        self.put("neb/PATH/neb/reports/structure/images/00.cif")
        self.put("ele/M/diffcharge_files/1/POSCAR.cif")
        self.put("ele/M/bader/structure.cif")
        self.put("ele/M/bader/CONTCAR")
        files, _ = export.collect(self.project)
        structures = [item.name for item in files if item.name.startswith("结构文件/")]
        self.assertEqual(set(structures), {
            "结构文件/opt/M/POSCAR.cif", "结构文件/opt/M/CONTCAR.CIF",
            "结构文件/neb/PATH/neb/01/CONTCAR.cif", "结构文件/neb/PATH/neb/00.cif",
            "结构文件/ele/M/diffcharge_files/1/POSCAR.cif", "结构文件/ele/M/bader/structure.cif",
        })
        view = export.preview(self.project)
        self.assertEqual(view["structure_count"], 6)
        self.assertEqual(view["file_count"], view["calculation_count"] + view["result_count"] + view["structure_count"])
        archive = export.build_archive(self.project)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(z.read("结构文件/opt/M/POSCAR.cif"), b"current CIF")
        only = {**self.project, "tasks": self.project["tasks"][:1]}
        view = export.preview(only)
        self.assertEqual(view["calculation_count"], 0)
        self.assertEqual(view["structure_count"], 2)
        archive = export.build_archive(only)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as z:
            self.assertTrue(any(name.startswith("结构文件/") for name in z.namelist()))

    def test_empty_and_missing_data_never_produce_an_empty_archive(self):
        self.task("opt/missing")
        view = export.preview(self.project)
        self.assertEqual(view["file_count"], 0)
        self.assertTrue(view["warnings"])
        with self.assertRaisesRegex(ValueError, "没有可提取"):
            export.build_archive(self.project)

    def test_authenticated_http_download_and_cleanup(self):
        self.task("opt/M")
        self.put("opt/M/files/OUTCAR", "raw output")
        self.put("opt/M/files/POSCAR.cif", "CIF structure")
        storage.save_db({"projects": [self.project]}, backup=False)
        prefix = self.base + f"/api/projects/{self.name}"
        for token, expected in [(None, 401), (self.bob_token, 403)]:
            headers = {"Authorization": "Bearer " + token} if token else {}
            with patch.object(export, "collect", side_effect=AssertionError("Unauthorized read")):
                for path in ("/files/preview", "/files.zip"):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(Request(prefix + path, headers=headers))
                    self.assertEqual(error.exception.code, expected)
                    error.exception.close()
        headers = {"Cookie": "vasp_token=" + self.token}
        with urlopen(Request(prefix + "/files/preview", headers=headers)) as response:
            preview = json.load(response)["data"]
            self.assertEqual(preview["file_count"], 2)
            self.assertEqual(preview["structure_count"], 1)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        existing = set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip"))
        with urlopen(Request(prefix + "/files.zip", headers=headers)) as response:
            self.assertEqual(response.headers["Content-Type"], "application/zip")
            self.assertIn("attachment;", response.headers["Content-Disposition"])
            with zipfile.ZipFile(io.BytesIO(response.read())) as z:
                self.assertEqual(z.read("计算文件/opt/M/OUTCAR"), b"raw output")
                self.assertEqual(z.read("结构文件/opt/M/POSCAR.cif"), b"CIF structure")
        for _ in range(100):
            if set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip")) == existing:
                break
            time.sleep(0.01)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip")), existing)

    def test_changed_file_aborts_archive_and_removes_temporary_zip(self):
        self.task("opt/M")
        source = self.put("opt/M/files/OUTCAR", "before")
        files, warnings = export.collect(self.project)
        source.write_text("changed size")
        existing = set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip"))
        with patch.object(export, "collect", return_value=(files, warnings)):
            with self.assertRaisesRegex(ValueError, "文件发生变化"):
                export.build_archive(self.project)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip")), existing)


if __name__ == "__main__":
    unittest.main()
