"""Source checks use temporary mirrors, real HTTP auth and no SSH/model calls."""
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
_TEMP = tempfile.TemporaryDirectory(prefix="vasp-source-check-")
os.environ["VASP_WEB_DATA_DIR"] = str(Path(_TEMP.name) / "data")
os.environ["VASP_AI_KEY_FILE"] = str(Path(_TEMP.name) / "ai.key")
import config
if config.DATA_DIR != Path(os.environ["VASP_WEB_DATA_DIR"]):
    raise unittest.SkipTest("Run this test in its own process")
import auth
import permissions
import source_checks as checks
import storage
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from middleware.auth import install
from routers.projects import router
import uvicorn

BASE = {"ENCUT": "500", "SIGMA": "0.05", "EDIFF": "1E-5", "EDIFFG": "-0.02", "PREC": "Accurate", "ISMEAR": "0", "IVDW": "12",
        "ISPIN": "2", "MAGMOM": "2*1 0", "NUPDOWN": "0", "LDAU": ".TRUE.", "LDAUL": "2 -1", "LDAUU": "5 0", "LDAUJ": "0 0", "LHFCALC": ".FALSE.", "IBRION": "2", "NSW": "80"}


def structure(elements="Fe O", counts="2 1", flags=None):
    n = sum(map(int, counts.split()))
    return f"test\n1\n10 0 0\n0 10 0\n0 0 10\n{elements}\n{counts}\n" + ("Selective dynamics\n" if flags else "") + "Direct\n" + "\n".join(f"0.1 0.2 {index / n}" + (" " + flags[index] if flags else "") for index in range(n)) + "\n"


class SourceCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.ensure_data_dirs()
        alice, _ = auth.create_user("alice", "MockPassword123!", role="user")
        bob, _ = auth.create_user("bob", "MockPassword123!", role="user")
        cls.token, _ = auth.create_session(alice)
        cls.bob_token, _ = auth.create_session(bob)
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
                raise RuntimeError("Test server startup timeout")
            time.sleep(0.01)

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(5)
        _TEMP.cleanup()

    def setUp(self):
        self.name = self._testMethodName
        self.root = config.PROJECTS_DIR / self.name
        self.project = {"name": self.name, "project_id": self.name, "owner": "alice", "tasks": []}
        mock = patch("ssh.run_remote", side_effect=AssertionError("No SSH during source checks"))
        mock.start()
        self.addCleanup(mock.stop)

    def put(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        return target

    def task(self, path, kind="opt", params=None, pos=None, pot=None, flat=False, **metadata):
        task = {"dir_path": f"{self.name}/{path}", "task_type": kind, **metadata}
        self.project["tasks"].append(task)
        folder = path if flat else path + "/files"
        self.put(folder + "/INCAR", "\n".join(f"{key}={value}" for key, value in (params or BASE).items()))
        self.put(folder + "/POSCAR", pos or structure())
        self.put(folder + "/POTCAR", pot or " TITEL = PAW_PBE Fe_pv 2000\n TITEL = PAW_PBE O 2000\n")
        return task

    def findings(self, rule, declarations=None):
        return [item for item in checks.check_project(self.project, declarations)["findings"] if item["rule_id"] == rule]

    def test_numeric_repetition_comments_semicolon_and_stage_specific_flags(self):
        self.task("opt/A")
        self.task("ele/B", "ele", {**BASE, "IBRION": "-1", "NSW": "0", "MAGMOM": "1.0 1 0", "ENCUT": "5D2", "EDIFF": "0.000010", "LDAU": "t"})
        self.put("ele/B/files/INCAR", "ENCUT=9 # old header\n" + "; ".join(f"{key}={value}" for key, value in {**BASE, "IBRION": "-1", "NSW": "0", "MAGMOM": "1.0 1 0", "ENCUT": "5D2", "EDIFF": "0.000010", "LDAU": "t"}.items()) + " ! comment")
        result = checks.check_project(self.project)
        self.assertEqual(result["status"], "PASS", [f for f in result["findings"] if f["level"] != "PASS"])
        self.assertFalse(any(f["parameter"] in {"NSW", "IBRION"} and f["level"] != "PASS" for f in result["findings"]))
        self.assertEqual(self.findings("magmom.drift")[0]["level"], "PASS")

    def test_core_and_comparability_drift_across_stages(self):
        self.task("opt/A")
        self.task("dos/B", "ele", {**BASE, "ENCUT": "600", "SIGMA": "0.1", "EDIFF": "1e-6", "EDIFFG": "-0.03", "PREC": "Normal", "ISMEAR": "1", "IVDW": "11", "IBRION": "-1", "NSW": "0"})
        for tag in ("ENCUT", "SIGMA", "EDIFF", "EDIFFG"):
            self.assertEqual(self.findings("consistency." + tag)[0]["level"], "FAIL")
        for tag in ("PREC", "ISMEAR", "IVDW"):
            self.assertEqual(self.findings("consistency." + tag)[0]["level"], "WARN")
        self.assertEqual(self.findings("stage.IBRION")[1]["level"], "PASS")

    def test_spin_drift_and_missing_values_are_visible(self):
        self.task("opt/A")
        self.task("opt/B", params={**BASE, "ISPIN": "1", "MAGMOM": "2 1 0", "NUPDOWN": "1"})
        self.assertEqual(self.findings("consistency.ISPIN")[0]["level"], "FAIL")
        self.assertEqual(self.findings("consistency.NUPDOWN")[0]["level"], "WARN")
        self.assertEqual(self.findings("magmom.drift")[0]["level"], "WARN")
        self.put("opt/B/files/INCAR", "IBRION=2\nNSW=80\n")
        self.assertTrue(self.findings("missing.ENCUT"))
        self.assertTrue(self.findings("magmom.missing"))

    def test_magmom_collinear_and_noncollinear_lengths(self):
        self.task("opt/A", params={**BASE, "MAGMOM": "2*1"})
        self.assertEqual(self.findings("magmom.length")[0]["level"], "FAIL")
        self.put("opt/A/files/INCAR", "\n".join(f"{k}={v}" for k, v in {**BASE, "LNONCOLLINEAR": ".TRUE.", "MAGMOM": "9*0"}.items()))
        self.assertEqual(self.findings("magmom.length")[0]["level"], "PASS")
        self.put("opt/A/files/INCAR", "ISPIN=2\nLSORBIT=T\nMAGMOM=3*0")
        self.assertEqual(self.findings("magmom.length")[0]["level"], "FAIL")

    def test_hubbard_maps_elements_and_atoms_without_false_array_text_drift(self):
        self.task("opt/A")
        self.task("opt/B", params={**BASE, "MAGMOM": "0 1 1", "LDAUL": "-1 2", "LDAUU": "0 5"}, pos=structure("O Fe", "1 2"), pot="TITEL = PAW_PBE O 2000\nTITEL = PAW_PBE Fe_pv 2000\n")
        self.assertTrue(all(f["level"] == "PASS" for f in self.findings("hubbard.drift.LDAUU")))
        self.assertEqual(self.findings("magmom.drift")[0]["level"], "PASS")
        self.put("opt/B/files/INCAR", "LDAU=T\nLDAUL=-1 2\nLDAUU=0 6\nLDAUJ=0 0")
        self.assertIn("WARN", [f["level"] for f in self.findings("hubbard.drift.LDAUU")])
        self.put("opt/B/files/INCAR", "LDAU=T\nLDAUL=2 2 -1\nLDAUU=5 5 0\nLDAUJ=0 0 0")
        for tag in ("LDAUL", "LDAUU", "LDAUJ"):
            self.assertIn("FAIL", [f["level"] for f in self.findings("hubbard.length." + tag)])

    def test_functional_drift_and_invalid_parameter_values(self):
        self.task("opt/A")
        self.task("opt/B", params={**BASE, "LDAU": "F", "LHFCALC": "T", "ENCUT": "NaN", "SIGMA": "-0.2", "NSW": "2.2"})
        self.assertEqual(self.findings("consistency.LDAU")[0]["level"], "WARN")
        self.assertEqual(self.findings("consistency.LHFCALC")[0]["level"], "WARN")
        for tag in ("ENCUT", "SIGMA", "NSW"):
            self.assertTrue(self.findings("parameter.valid." + tag))

    def test_phase_declarations_metadata_and_directory_priority(self):
        self.task("opt/model_static")
        self.assertEqual(self.findings("stage.IBRION")[0]["level"], "FAIL")
        result = checks.check_project(self.project, {"opt/model_static": "opt"})
        self.assertEqual(result["directories"][0]["stage_source"], "本次声明")
        self.assertFalse(any(f["level"] == "FAIL" for f in result["findings"]))
        self.project["tasks"][0]["source_check_stage"] = "opt"
        self.assertEqual(checks.check_project(self.project)["directories"][0]["stage_source"], "任务元数据")
        self.project["source_check_stages"] = {"opt/model_static": "frequency"}
        self.assertEqual(checks.check_project(self.project)["directories"][0]["stage"], "frequency")
        with self.assertRaises(ValueError):
            checks.check_project(self.project, {"../other": "static"})

    def test_frequency_static_and_dynamics_have_distinct_stage_rules(self):
        self.task("free_energy/P/1/frac", "frac", {**BASE, "IBRION": "5", "NSW": "1"})
        self.task("md/A", params={**BASE, "IBRION": "0", "NSW": "10"})
        self.task("static/B", "ele", {**BASE, "IBRION": "-1", "NSW": "0"})
        self.assertFalse(any(f["level"] == "FAIL" for f in checks.check_project(self.project)["findings"]))
        self.put("static/B/files/INCAR", "IBRION=2\nNSW=10")
        self.assertIn("FAIL", [f["level"] for f in self.findings("stage.NSW")])
        self.put("md/A/files/INCAR", "IBRION=0\nNSW=10\nPOTIM=-1")
        self.assertEqual(self.findings("stage.POTIM")[0]["level"], "FAIL")

    def test_frequency_sigma_is_checked_separately_from_other_stages(self):
        path = "free_energy/M2_NO3RR/1/frac"
        self.task(path, "frac", {**BASE, "IBRION": "5", "SIGMA": "5D-2"})
        self.task("opt/A", params={**BASE, "SIGMA": "0.1"})
        self.task("static/B", "ele", {**BASE, "IBRION": "-1", "NSW": "0", "SIGMA": "0.10"})
        self.assertEqual(self.findings("stage.SIGMA")[0]["level"], "PASS")
        comparison = self.findings("consistency.SIGMA")[0]
        self.assertEqual(comparison["level"], "PASS")
        self.assertNotIn(path, comparison["directories"])
        self.put("static/B/files/INCAR", "IBRION=-1\nNSW=0\nSIGMA=0.2")
        self.assertEqual(self.findings("consistency.SIGMA")[0]["level"], "FAIL")
        self.put(path + "/files/INCAR", "IBRION=5\nSIGMA=0.1")
        self.assertEqual(self.findings("stage.SIGMA")[0]["level"], "FAIL")
        self.put(path + "/files/INCAR", "IBRION=5")
        self.assertEqual(self.findings("stage.SIGMA")[0]["level"], "WARN")
        self.assertFalse(any(path in item["directories"] for item in self.findings("missing.SIGMA")))
        result = checks.check_project(self.project, {path: "static"})
        comparison = next(item for item in result["findings"] if item["rule_id"] == "consistency.SIGMA")
        self.assertNotIn(path, comparison["directories"])
        self.assertTrue(any(item["rule_id"] == "missing.SIGMA" and path in item["directories"] for item in result["findings"]))

    def test_same_rule_and_level_are_grouped_without_losing_directory_reasons(self):
        for index in range(8):
            path = f"opt/M{index}"
            self.task(path)
            (self.root / path / "files/POTCAR").unlink()
        (self.root / "opt/M1/files/POSCAR").unlink()
        result = checks.check_project(self.project)
        missing = [item for item in result["findings"] if item["rule_id"] == "inputs.available"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(len(missing[0]["directories"]), 8)
        self.assertEqual(len(missing[0]["evidence"]), 8)
        evidence = {row["directory"]: row for row in missing[0]["evidence"]}
        self.assertEqual(evidence["opt/M0"]["value"], "POTCAR")
        self.assertEqual(evidence["opt/M1"]["value"], "POSCAR, POTCAR")
        self.assertIn("POSCAR", evidence["opt/M1"]["message"])
        for level in ("PASS", "WARN", "FAIL"):
            self.assertEqual(result["summary"][level], sum(item["level"] == level for item in result["findings"]))
        self.put("opt/M2/files/INCAR", "IBRION=-1\nNSW=0")
        stages = self.findings("stage.IBRION")
        self.assertEqual({item["level"] for item in stages}, {"PASS", "FAIL"})
        self.assertEqual(next(item for item in stages if item["level"] == "FAIL")["directories"], ["opt/M2"])

    def test_potcar_order_and_input_source_identity(self):
        self.task("opt/A", pot="TITEL = PAW_PBE O 2000\nTITEL = PAW_PBE Fe_pv 2000\n")
        item = self.findings("potcar.order")[0]
        self.assertEqual(item["level"], "FAIL")
        self.assertTrue(item["evidence"][0]["file"].endswith("POTCAR"))
        self.assertEqual(len(item["evidence"][0]["sha256"]), 64)

    def test_vasp4_missing_element_names_is_unknown_not_a_fabricated_order_match(self):
        lines = structure().splitlines()
        del lines[5]
        lines[5] += " # counts"
        self.task("opt/A", pos="\n".join(lines))
        self.assertFalse(self.findings("poscar.valid"))
        self.assertEqual(self.findings("potcar.order")[0]["level"], "WARN")

    def neb(self):
        self.task("neb/P/neb", "neb", {**BASE, "IMAGES": "1"})
        (self.root / "neb/P/neb/files/POSCAR").unlink()
        for label in ("00", "01", "02"):
            self.put(f"neb/P/neb/files/{label}/POSCAR", structure(flags=["F T F", "T T T", "T T T"]))

    def test_neb_checks_three_axes_and_all_images_including_endpoints(self):
        self.neb()
        self.assertEqual(self.findings("neb.fixed")[0]["level"], "PASS")
        self.put("neb/P/neb/files/02/POSCAR", structure(flags=["F F T", "T T T", "T T T"]))
        item = self.findings("neb.fixed")[0]
        self.assertEqual(item["level"], "FAIL")
        self.assertIn("02", item["message"])
        self.assertTrue(all(row["file"].endswith("POSCAR") for row in item["evidence"]))
        self.assertIn("'atom': 1", item["evidence"][-1]["value"])
        (self.root / "neb/P/neb/files/01/POSCAR").unlink()
        self.assertEqual(self.findings("neb.coverage")[0]["level"], "WARN")

    def test_neb_constraints_still_checked_when_incar_is_missing(self):
        self.neb()
        (self.root / "neb/P/neb/files/INCAR").unlink()
        self.put("neb/P/neb/files/02/POSCAR", structure(flags=["T T T"] * 3))
        self.assertEqual(self.findings("neb.fixed")[0]["level"], "FAIL")
        self.assertTrue(self.findings("inputs.available"))

    def test_flat_inputs_continuation_dedup_and_no_mutation(self):
        self.task("ele/M/diffcharge_files/1", "ele_diff", {**BASE, "IBRION": "-1", "NSW": "0"}, flat=True)
        self.project["tasks"].append({"dir_path": f"{self.name}/ele/M/diffcharge_files/1/con2", "task_type": "ele_diff"})
        self.put("ele/M/diffcharge_files/1/con2/INCAR", "ENCUT=1")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        result = checks.check_project(self.project)
        self.assertEqual(result["summary"]["directories"], 1)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})

    def test_missing_unreadable_and_different_compositions_never_claim_complete_pass(self):
        self.task("opt/A")
        self.task("opt/B", pos=structure("Fe O", "1 2"))
        self.assertTrue(self.findings("magmom.mapping"))
        outside = Path(_TEMP.name) / "outside"
        outside.write_text("private")
        pot = self.root / "opt/A/files/POTCAR"
        pot.unlink()
        pot.symlink_to(outside)
        self.assertTrue(self.findings("inputs.available"))

    def test_registry_can_add_a_comparability_tag(self):
        self.task("opt/A", params={**BASE, "NELECT": "20"})
        self.task("opt/B", params={**BASE, "NELECT": "21"})
        with patch.object(checks, "PARAMETER_RULES", checks.PARAMETER_RULES + (checks.ParameterRule("NELECT", "横向可比性", "WARN"),)):
            self.assertEqual(self.findings("consistency.NELECT")[0]["level"], "WARN")

    def test_exclusions_remove_comparisons_and_reads_but_keep_selection_catalog(self):
        self.task("opt/A")
        self.task("opt/AB", params={**BASE, "ENCUT": "600"})
        self.task("free_energy/P/1/frac", "frac")
        original_read = checks.read_file
        reads = []
        def tracked_read(fd, name):
            reads.append(os.readlink(f"/proc/self/fd/{fd}"))
            return original_read(fd, name)
        with patch.object(checks, "read_file", side_effect=tracked_read):
            result = checks.check_project(self.project, exclude_directories=["opt/A", "free_energy"])
        self.assertEqual(result["summary"]["directories"], 1)
        self.assertEqual(result["summary"]["excluded_directories"], 2)
        self.assertEqual(result["status"], "WARN")
        self.assertEqual(len(result["directories"]), 3)
        self.assertTrue(all(path.endswith("opt/AB/files") for path in reads), reads)
        encut = next(item for item in result["findings"] if item["rule_id"] == "consistency.ENCUT")
        self.assertEqual(encut["level"], "PASS")
        self.assertEqual(encut["directories"], ["opt/AB"])
        self.assertTrue(any("不代表全项目通过" in warning for warning in result["warnings"]))
        restored = checks.check_project(self.project)
        self.assertEqual(restored["summary"]["directories"], 3)
        self.assertEqual(restored["status"], "FAIL")

    def test_excluding_frequency_child_keeps_parent_optimization(self):
        self.task("free_energy/P/1")
        self.task("free_energy/P/1/frac", "frac")
        result = checks.check_project(self.project, exclude_directories=["free_energy/P/1/frac"])
        self.assertEqual(result["summary"]["directories"], 1)
        self.assertEqual(result["summary"]["excluded_directories"], 1)
        self.assertEqual([row["directory"] for row in result["directories"] if not row["excluded"]], ["free_energy/P/1"])
        self.assertTrue(all(item["level"] == "PASS" for item in result["findings"]))

    def test_neb_exclusion_skips_entire_path_and_all_excluded_is_not_pass(self):
        self.neb()
        self.put("neb/P/neb/files/02/POSCAR", structure(flags=["T T T"] * 3))
        result = checks.check_project(self.project, exclude_directories=["neb/P"])
        self.assertEqual(result["status"], "WARN")
        self.assertEqual(result["summary"]["directories"], 0)
        self.assertEqual(result["summary"]["excluded_directories"], 1)
        self.assertEqual(result["findings"], [])
        for path in ("../opt", "/neb", "neb/./P", "neb/P/neb/00", "foreign/project"):
            with self.assertRaises(ValueError):
                checks.check_project(self.project, exclude_directories=[path])

    def test_authenticated_http_and_run_local_stage_metadata(self):
        self.task("static/A")
        storage.save_db({"projects": [self.project]}, backup=False)
        original = storage.DB_PATH.read_bytes()
        url = self.base + f"/api/projects/{self.name}/source-check"
        for token, code in [(None, 401), (self.bob_token, 403)]:
            for payload in (None, {"stages": {}}):
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = "Bearer " + token
                with patch.object(checks, "check_project", side_effect=AssertionError("Unauthorized read")):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(Request(url, headers=headers, data=json.dumps(payload).encode() if payload else None))
                    self.assertEqual(error.exception.code, code)
                    error.exception.close()
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        with urlopen(Request(url, headers=headers)) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(json.load(response)["data"]["status"], "FAIL")
        with urlopen(Request(url, headers=headers, data=json.dumps({"stages": {"static/A": "opt"}}).encode())) as response:
            self.assertEqual(json.load(response)["data"]["status"], "PASS")
        with urlopen(Request(url, headers=headers, data=json.dumps({"exclude_directories": ["static"]}).encode())) as response:
            result = json.load(response)["data"]
            self.assertEqual(result["summary"]["directories"], 0)
            self.assertEqual(result["exclude_directories"], ["static"])
            self.assertEqual(result["status"], "WARN")
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url, headers=headers, data=json.dumps({"exclude_directories": ["../other"]}).encode()))
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        self.assertEqual(storage.DB_PATH.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
