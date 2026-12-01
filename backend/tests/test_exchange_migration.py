"""绘图交换迁移的领域规则测试（标准库 unittest，无外部依赖）。

运行：
    cd backend && .venv/bin/python -I -m unittest discover -s tests -v
"""
from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.exchange.manifest import (  # noqa: E402
    LEGACY_MANIFEST_KIND,
    NEW_MANIFEST_KIND,
    ManifestError,
    load_manifest,
)
from app.exchange.scale import (  # noqa: E402
    SCALE_CONTRACT_VERSION,
    ScaleStatus,
    evaluate_scale,
    merge_proof,
    parse_scale,
)
from app.exchange.service import (  # noqa: E402
    CLAIM_ARCHIVED,
    CLAIM_PENDING,
    CLAIM_READY,
    ExchangeError,
    ExchangeService,
)
from app.routers import exchange as exchange_router  # noqa: E402

FIXTURES = Path("/workspace/fixtures/manifests")
LEGACY_CSV = FIXTURES / "legacy_submission_1" / "drawing_exchange_legacy.csv"
NEW_CSV = FIXTURES / "new_submission_1" / "drawing_exchange_new.csv"


class ScaleContractTests(unittest.TestCase):
    def test_parse_standard_and_fullwidth(self) -> None:
        info = parse_scale("1:20")
        self.assertEqual(info.status, ScaleStatus.CONFIRMED)
        self.assertEqual(info.scale_text, "1:20")
        self.assertAlmostEqual(info.numeric_scale, 0.05)
        self.assertEqual(info.ratio_unit, "ratio:1")
        self.assertEqual(info.contract_version, SCALE_CONTRACT_VERSION)
        wide = parse_scale("１：２０")
        self.assertEqual(wide.status, ScaleStatus.CONFIRMED)
        self.assertEqual(wide.scale_text, "1:20")

    def test_blank_is_pending_never_guessed(self) -> None:
        info = parse_scale("")
        self.assertEqual(info.status, ScaleStatus.PENDING_PROOF)
        self.assertIsNone(info.numeric_scale)
        self.assertIsNone(info.scale_text)

    def test_garbage_is_unparseable(self) -> None:
        info = parse_scale("见详图")
        self.assertEqual(info.status, ScaleStatus.UNPARSEABLE)
        self.assertEqual(info.original_scale_text, "见详图")
        self.assertIsNone(info.numeric_scale)

    def test_evaluate_rejects_mismatched_numeric(self) -> None:
        _, error = evaluate_scale("1:50", 0.05)
        self.assertIn("不一致", error)
        _, error = evaluate_scale("", 0.02)
        self.assertIn("缺乏文本依据", error)
        _, error = evaluate_scale("1:50", 0.0)
        self.assertIn("合法区间", error)
        info, error = evaluate_scale("1:50", 0.02)
        self.assertIsNone(error)
        self.assertEqual(info.status, ScaleStatus.CONFIRMED)

    def test_proof_keeps_original_text_and_rejects_conflict(self) -> None:
        base = parse_scale("")
        merged, error = merge_proof(
            base, "1:50", proof_source="补交单", numeric_scale=0.02
        )
        self.assertIsNone(error)
        self.assertEqual(merged.status, ScaleStatus.CONFIRMED)
        self.assertEqual(merged.scale_text, "1:50")
        self.assertEqual(merged.original_scale_text, "")  # 历史原文保持空白
        _, error = merge_proof(merged, "1:100", proof_source="补交单")
        self.assertIn("冲突", error)
        _, error = merge_proof(base, "见详图", proof_source="补交单")
        self.assertIn("不予采信", error)


class ManifestDetectionTests(unittest.TestCase):
    def test_legacy_manifest_shape(self) -> None:
        manifest = load_manifest(LEGACY_CSV)
        self.assertEqual(manifest.kind, LEGACY_MANIFEST_KIND)
        self.assertIsNone(manifest.contract_version)
        self.assertEqual(
            [row.archive_no for row in manifest.rows], ["J5", "J7"]
        )
        j7 = next(row for row in manifest.rows if row.archive_no == "J7")
        self.assertEqual(j7.original_scale_text, "")

    def test_new_manifest_shape(self) -> None:
        manifest = load_manifest(NEW_CSV)
        self.assertEqual(manifest.kind, NEW_MANIFEST_KIND)
        self.assertEqual(manifest.contract_version, SCALE_CONTRACT_VERSION)
        self.assertEqual(manifest.default_manifest_version, "V2026-2")
        j7 = next(row for row in manifest.rows if row.archive_no == "J7")
        self.assertEqual(j7.original_scale_text, "1:50")
        self.assertEqual(j7.numeric_scale, 0.02)

    def test_bad_headers_and_contract_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.csv"
            bad.write_text("原编号,原比例\nJ9,1:20\n", encoding="utf-8")
            with self.assertRaises(ManifestError):
                load_manifest(bad)
            wrong = Path(tmp) / "wrong.csv"
            wrong.write_text(
                "原编号,图件名称,原比例,比例契约版本,比例来源,数字比例,清册版本\n"
                "J9,x,1:20,SCALE-9.9,来源,0.05,V2\n",
                encoding="utf-8",
            )
            with self.assertRaises(ManifestError):
                load_manifest(wrong)

    def test_new_manifest_requires_numeric_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing_numeric.csv"
            missing.write_text(
                "原编号,图件名称,原比例,比例契约版本,比例来源,数字比例,清册版本\n"
                "J9,x,,SCALE-1.0,来源,,V2\n",
                encoding="utf-8",
            )
            with self.assertRaises(ManifestError):
                load_manifest(missing)


class ExchangeWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.data_dir = self.work / "incoming"
        self.data_dir.mkdir()
        self.legacy_path = self.data_dir / "legacy.csv"
        self.new_path = self.data_dir / "new.csv"
        shutil.copy(LEGACY_CSV, self.legacy_path)
        shutil.copy(NEW_CSV, self.new_path)
        self.db_path = self.work / "exchange.sqlite3"
        self.service = ExchangeService(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_legacy_import_keeps_history_immutable(self) -> None:
        summary = self.service.import_manifest(self.legacy_path)
        self.assertFalse(summary.duplicate)
        self.assertEqual(summary.inserted_versions, 2)
        j5 = self.service.get_archive_version("J5", "LEGACY-V1")
        j7 = self.service.get_archive_version("J7", "LEGACY-V1")
        self.assertTrue(j5["converted_from_legacy"])
        self.assertEqual(j5["scale"]["status"], ScaleStatus.CONFIRMED.value)
        self.assertEqual(j5["scale"]["original_scale_text"], "1:20")
        # J7 原比例空白：待补证，绝不自动套用 1:20。
        self.assertEqual(j7["scale"]["status"], ScaleStatus.PENDING_PROOF.value)
        self.assertFalse(j7["converted_from_legacy"])
        self.assertEqual(j7["scale"]["original_scale_text"], "")
        self.assertIsNone(j7["scale"]["numeric_scale"])

    def test_02_legacy_export_roundtrip_historical_columns(self) -> None:
        self.service.import_manifest(self.legacy_path)
        exported = self.service.export_legacy_csv()
        rows = list(csv.reader(io.StringIO(exported.lstrip("﻿"))))
        self.assertEqual(rows[0], ["原编号", "图件名称", "原比例"])
        with self.legacy_path.open(encoding="utf-8-sig") as handle:
            original = list(csv.reader(handle))
        self.assertEqual(rows, original)  # 历史口径逐行一致

    def test_03_new_manifest_import_twice_is_idempotent(self) -> None:
        self.service.import_manifest(self.legacy_path)
        first = self.service.import_manifest(self.new_path)
        self.assertEqual(first.inserted_versions, 2)
        second = self.service.import_manifest(self.new_path)
        self.assertTrue(second.duplicate)
        self.assertEqual(second.inserted_versions, 0)
        archives = self.service.list_archives()
        self.assertEqual(len(archives), 4)  # J5/J7 × 两个版本
        self.assertEqual(len(self.service.list_imports()), 2)
        # J5 现在确实来自两个版本。
        versions = {
            row["manifest_version"]
            for row in archives
            if row["archive_no"] == "J5"
        }
        self.assertEqual(versions, {"LEGACY-V1", "V2026-2"})

    def test_04_resubmitted_bytes_resurrect_without_mutation(self) -> None:
        self.service.import_manifest(self.legacy_path)
        self.service.import_manifest(self.new_path)
        # 同内容、不同字节（多一个空行）→ 哈希不同，但行值一致，只能重逢不能改写。
        variant = self.data_dir / "new_resaved.csv"
        variant.write_text(
            self.new_path.read_text(encoding="utf-8") + "\n", encoding="utf-8"
        )
        summary = self.service.import_manifest(variant)
        self.assertFalse(summary.duplicate)
        self.assertEqual(summary.inserted_versions, 0)
        self.assertEqual(summary.revisited_versions, 2)
        j5 = self.service.get_archive_version("J5", "V2026-2")
        self.assertEqual(j5["scale"]["original_scale_text"], "1:20")

    def test_05_tampered_history_is_rejected_whole_file(self) -> None:
        self.service.import_manifest(self.new_path)
        tampered = self.data_dir / "new_tampered.csv"
        tampered.write_text(
            "原编号,图件名称,原比例,比例契约版本,比例来源,数字比例,清册版本\n"
            "J5,TG02 探方平面图,1:25,SCALE-1.0,来源,0.04,V2026-2\n"
            "J7,TG04 遗迹剖面图,1:50,SCALE-1.0,来源,0.02,V2026-2\n",
            encoding="utf-8",
        )
        with self.assertRaises(ManifestError):
            self.service.import_manifest(tampered)
        j5 = self.service.get_archive_version("J5", "V2026-2")
        self.assertEqual(j5["scale"]["original_scale_text"], "1:20")

    def test_06_new_manifest_with_bad_numeric_rejected_entirely(self) -> None:
        bad = self.data_dir / "new_bad.csv"
        bad.write_text(
            "原编号,图件名称,原比例,比例契约版本,比例来源,数字比例,清册版本\n"
            "J9,图,1:20,SCALE-1.0,来源,0.99,V2026-9\n",
            encoding="utf-8",
        )
        with self.assertRaises(ManifestError):
            self.service.import_manifest(bad)
        self.assertEqual(self.service.list_archives(), [])

    def test_07_j5_two_versions_one_result_ref_per_version(self) -> None:
        self.service.import_manifest(self.legacy_path)
        self.service.import_manifest(self.new_path)
        legacy_claim = self.service.claim_for_survey("J5", "LEGACY-V1")
        new_claim = self.service.claim_for_survey("J5", "V2026-2")
        self.assertEqual(legacy_claim["status"], CLAIM_READY)
        self.assertEqual(new_claim["status"], CLAIM_READY)
        # 重复领取返回同一条复核单，不产生第二条。
        again = self.service.claim_for_survey("J5", "LEGACY-V1")
        self.assertEqual(again["id"], legacy_claim["id"])
        self.service.accept_survey_result("J5", "LEGACY-V1", "SUR-LEG-J5-01")
        self.service.accept_survey_result("J5", "V2026-2", "SUR-NEW-J5-01")
        # 同档同版第二个引用必须被拒绝。
        with self.assertRaises(ExchangeError):
            self.service.accept_survey_result("J5", "V2026-2", "SUR-DUP-99")
        accepted = self.service.accepted_results()
        self.assertEqual(len(accepted), 2)
        refs = {row["result_ref"] for row in accepted}
        self.assertEqual(refs, {"SUR-LEG-J5-01", "SUR-NEW-J5-01"})
        # 同一引用重复提交幂等。
        repeat = self.service.accept_survey_result("J5", "V2026-2", "SUR-NEW-J5-01")
        self.assertEqual(repeat["result_ref"], "SUR-NEW-J5-01")
        self.assertEqual(len(self.service.accepted_results()), 2)

    def test_08_j7_waits_for_proof_and_never_inherits_1_20(self) -> None:
        self.service.import_manifest(self.legacy_path)
        claim = self.service.claim_for_survey("J7", "LEGACY-V1")
        self.assertEqual(claim["status"], CLAIM_PENDING)
        with self.assertRaises(ExchangeError):
            self.service.accept_survey_result("J7", "LEGACY-V1", "SUR-X")
        with self.assertRaises(ExchangeError):
            self.service.archive_survey("J7", "LEGACY-V1")
        # 不可解析的“证明”同样不能采信。
        with self.assertRaises(ExchangeError):
            self.service.submit_scale_proof(
                "J7", "LEGACY-V1", "见详图", "口头说明"
            )
        archive = self.service.submit_scale_proof(
            "J7", "LEGACY-V1", "1:50",
            "补交的图纸比例尺核验单（J7-PROOF-01）", numeric_scale=0.02,
        )
        self.assertEqual(archive["scale"]["status"], ScaleStatus.CONFIRMED.value)
        self.assertEqual(archive["scale"]["original_scale_text"], "")
        self.assertEqual(archive["scale"]["scale_source"],
                         "补交的图纸比例尺核验单（J7-PROOF-01）")
        claim = self.service.claim_for_survey("J7", "LEGACY-V1")
        self.assertEqual(claim["status"], CLAIM_READY)
        self.service.accept_survey_result("J7", "LEGACY-V1", "SUR-LEG-J7-01")
        archived = self.service.archive_survey("J7", "LEGACY-V1")
        self.assertEqual(archived["status"], CLAIM_ARCHIVED)

    def test_09_archive_checklist_blocks_missing_basis(self) -> None:
        self.service.import_manifest(self.new_path)
        self.service.claim_for_survey("J7", "V2026-2")
        with self.assertRaises(ExchangeError) as ctx:
            self.service.archive_survey("J7", "V2026-2")
        self.assertIn("测绘成果引用", str(ctx.exception))
        self.service.accept_survey_result("J7", "V2026-2", "SUR-NEW-J7-01")
        archived = self.service.archive_survey("J7", "V2026-2")
        self.assertEqual(archived["status"], CLAIM_ARCHIVED)

    def test_10_unparseable_legacy_row_not_treated_as_converted(self) -> None:
        garbage = self.data_dir / "legacy_garbage.csv"
        garbage.write_text(
            "原编号,图件名称,原比例\nJ8,剖面图,见详图\n", encoding="utf-8"
        )
        self.service.import_manifest(garbage)
        row = self.service.get_archive_version("J8", "LEGACY-V1")
        self.assertEqual(row["scale"]["status"], ScaleStatus.UNPARSEABLE.value)
        self.assertFalse(row["converted_from_legacy"])
        self.service.claim_for_survey("J8", "LEGACY-V1")
        with self.assertRaises(ExchangeError):
            self.service.accept_survey_result("J8", "LEGACY-V1", "SUR-J8")
        self.service.submit_scale_proof(
            "J8", "LEGACY-V1", "1:100", "补证", numeric_scale=0.01
        )
        self.service.accept_survey_result("J8", "LEGACY-V1", "SUR-J8")
        self.assertEqual(len(self.service.accepted_results()), 1)

    def test_11_pending_items_and_review_admissibility(self) -> None:
        self.service.import_manifest(self.legacy_path)
        self.service.import_manifest(self.new_path)
        pending = self.service.pending_items()
        self.assertEqual(
            {(item["archive_no"], item["manifest_version"]) for item in pending},
            {("J7", "LEGACY-V1")},
        )
        review = self.service.scale_review()
        self.assertEqual(review["contract_version"], SCALE_CONTRACT_VERSION)
        self.assertEqual(review["admissible_count"], 3)
        rejected = [
            item for item in review["items"] if not item["admissible"]
        ]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["archive_no"], "J7")
        self.assertIn("不得套用", rejected[0]["reason"])

    def test_12_counts_snapshot(self) -> None:
        self.service.import_manifest(self.legacy_path)
        self.service.import_manifest(self.new_path)
        self.service.import_manifest(self.new_path)  # 幂等重复
        counts = self.service.counts()
        self.assertEqual(counts["archive_versions"], 4)
        self.assertEqual(counts["legacy_versions"], 2)
        self.assertEqual(counts["new_versions"], 2)
        self.assertEqual(counts["scale_confirmed"], 3)
        self.assertEqual(counts["scale_pending_or_unparseable"], 1)
        self.assertEqual(counts["manifest_imports"], 2)
        self.assertEqual(counts["accepted_result_refs"], 0)

    def test_13_router_endpoint_functions(self) -> None:
        os.environ["EXCHANGE_DB"] = str(self.db_path)
        result = exchange_router.import_manifest(
            exchange_router.ImportPayload(path=str(self.legacy_path))
        )
        self.assertTrue(result.ok)
        listing = exchange_router.list_archives()
        self.assertTrue(listing.ok)
        self.assertEqual(len(listing.data), 2)
        failed = exchange_router.accept_survey_result(
            exchange_router.ResultPayload(
                archive_no="J7", manifest_version="LEGACY-V1", result_ref="X"
            )
        )
        self.assertFalse(failed.ok)


class HttpRoutingTests(unittest.TestCase):
    """静态 /api/exchange 前缀不能被通用 /api/{module}/{entry_id} 抢走。"""

    def test_exchange_get_paths_resolve_to_exchange_router(self) -> None:
        import asyncio

        from app.main import app

        async def call(path: str, query: bytes = b"") -> tuple[int, bytes]:
            messages: list[dict] = []

            async def receive() -> dict:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message: dict) -> None:
                messages.append(message)

            with tempfile.TemporaryDirectory() as tmp:
                os.environ["EXCHANGE_DB"] = str(Path(tmp) / "ex.sqlite3")
                await app(
                    {
                        "type": "http",
                        "asgi": {"version": "3.0"},
                        "http_version": "1.1",
                        "method": "GET",
                        "scheme": "http",
                        "path": path,
                        "raw_path": path.encode(),
                        "query_string": query,
                        "headers": [(b"host", b"testserver")],
                        "client": ("127.0.0.1", 1234),
                        "server": ("testserver", 80),
                        "root_path": "",
                    },
                    receive,
                    send,
                )
            start = next(m for m in messages if m["type"] == "http.response.start")
            body = b"".join(
                m.get("body", b"")
                for m in messages
                if m["type"] == "http.response.body"
            )
            return int(start["status"]), body

        status, body = asyncio.run(call("/api/exchange/counts"))
        self.assertEqual(status, 200)
        self.assertIn("archive_versions", json.loads(body)["data"])
        status, body = asyncio.run(call("/api/exchange/pending-items"))
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        # 通用模块路由仍然可用，未被交换路由遮蔽。
        status, _ = asyncio.run(call("/api/drawing_archive", b"size=1"))
        self.assertEqual(status, 200)


class CrossProcessResumptionTests(unittest.TestCase):
    """工具切换：CLI 在独立进程中续办同一数据库的复核单。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.legacy_path = self.work / "legacy.csv"
        self.new_path = self.work / "new.csv"
        shutil.copy(LEGACY_CSV, self.legacy_path)
        shutil.copy(NEW_CSV, self.new_path)
        self.db_path = self.work / "exchange.sqlite3"
        self.service = ExchangeService(self.db_path)
        self.service.import_manifest(self.legacy_path)
        self.service.import_manifest(self.new_path)
        # 测绘员在旧工具里已从旧清册领取 J5。
        self.service.claim_for_survey("J5", "LEGACY-V1")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _cli(self, *args: str) -> dict:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "EXCHANGE_DB": str(self.db_path),
        }
        completed = subprocess.run(
            [
                sys.executable, "-I",
                str(BACKEND_ROOT / "app" / "exchange" / "cli.py"),
                "--db", str(self.db_path), *args,
            ],
            cwd=str(BACKEND_ROOT),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(
            completed.returncode, 0,
            msg=f"CLI 失败：{completed.stderr}\n{completed.stdout}",
        )
        return json.loads(completed.stdout)

    def test_resume_in_another_process(self) -> None:
        # 新进程：受理 J5 旧版成果并归档。
        self._cli("result", "J5", "LEGACY-V1", "SUR-LEG-J5-01")
        self._cli("archive", "J5", "LEGACY-V1")
        # 新进程：领取 J7 旧版（依据完整的独立图），补证、受理、归档。
        self._cli("claim", "J7", "LEGACY-V1")
        self._cli(
            "proof", "J7", "LEGACY-V1", "1:50",
            "补交的图纸比例尺核验单（J7-PROOF-01）",
            "--numeric-scale", "0.02",
        )
        self._cli("result", "J7", "LEGACY-V1", "SUR-LEG-J7-01")
        self._cli("archive", "J7", "LEGACY-V1")
        # 回到原进程验证状态已落库、可续查。
        claims = {
            (row["archive_no"], row["manifest_version"]): row
            for row in self.service.list_claims()
        }
        self.assertEqual(
            claims[("J5", "LEGACY-V1")]["status"], CLAIM_ARCHIVED
        )
        self.assertEqual(
            claims[("J7", "LEGACY-V1")]["status"], CLAIM_ARCHIVED
        )
        counts = self._cli("counts")
        self.assertEqual(counts["archived_claims"], 2)
        self.assertEqual(counts["accepted_result_refs"], 2)
        # 重复导入在新进程里同样幂等。
        again = self._cli("import", str(self.new_path))
        self.assertTrue(again["duplicate"])
        self.assertEqual(self.service.counts()["archive_versions"], 4)
        # 历史口径导出可在任意进程回查。
        export = self._cli(
            "export-legacy",
            "--manifest-version", "LEGACY-V1",
            "--out", str(self.work / "legacy_back.csv"),
        )
        self.assertTrue(export["ok"])
        back = list(csv.reader(
            Path(self.work / "legacy_back.csv").open(encoding="utf-8-sig")
        ))
        self.assertEqual(back[0], ["原编号", "图件名称", "原比例"])
        self.assertIn(["J7", "TG04 遗迹剖面图", ""], back)


if __name__ == "__main__":
    unittest.main(verbosity=2)
