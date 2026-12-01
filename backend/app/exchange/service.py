"""绘图交换迁移的持久化与领域规则。

数据保存在独立 SQLite 表中，与通用模块仓库（``app.store``）隔离，
迁移过程不触碰任何既有业务数据。所有状态都落库，命令行工具或 HTTP
接口在不同进程里操作同一数据库即可续办，满足工具切换要求。

不可变红线：
- 历史原编号、原比例文本一经导入永不改写；
- 无比例证据的图件保持「待补证/不可换算」，绝不自动套用 1:20；
- 同一档案同一版本只允许一条测绘成果引用；
- 无法换算的旧档 ``converted_from_legacy`` 恒为 False，不能进入受理。
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from app.exchange.manifest import (
    LEGACY_MANIFEST_KIND,
    ManifestError,
    ManifestFile,
    load_manifest,
)
from app.exchange.scale import (
    RATIO_UNIT,
    SCALE_CONTRACT_VERSION,
    ScaleInfo,
    ScaleStatus,
    evaluate_scale,
    merge_proof,
    parse_scale,
)

# 测绘复核单状态机。
CLAIM_PENDING = "待补证"
CLAIM_READY = "可受理"
CLAIM_ACCEPTED = "已受理"
CLAIM_ARCHIVED = "已归档"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class ImportSummary:
    file_name: str
    kind: str
    manifest_version: str
    content_hash: str
    duplicate: bool
    inserted_versions: int
    revisited_versions: int
    rejected_rows: tuple[dict[str, str], ...]
    manifest_import_id: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_name": self.file_name,
            "kind": self.kind,
            "manifest_version": self.manifest_version,
            "content_hash": self.content_hash,
            "duplicate": self.duplicate,
            "inserted_versions": self.inserted_versions,
            "revisited_versions": self.revisited_versions,
            "rejected_rows": list(self.rejected_rows),
            "manifest_import_id": self.manifest_import_id,
        }


class ExchangeError(RuntimeError):
    """迁移与测绘复核业务规则被违反时抛出。"""


class ExchangeService:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(
            db_path or os.environ.get("EXCHANGE_DB", "runtime/exchange.sqlite3")
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _init_schema(self) -> None:
        with closing(self.connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS exchange_manifests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    manifest_version TEXT NOT NULL,
                    content_hash TEXT NOT NULL UNIQUE,
                    imported_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS archive_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    archive_no TEXT NOT NULL,
                    drawing_name TEXT NOT NULL,
                    manifest_version TEXT NOT NULL,
                    manifest_kind TEXT NOT NULL,
                    scale_json TEXT NOT NULL,
                    scale_status TEXT NOT NULL,
                    converted_from_legacy INTEGER NOT NULL DEFAULT 0,
                    first_manifest_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (archive_no, manifest_version)
                );

                CREATE TABLE IF NOT EXISTS scale_proofs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    archive_no TEXT NOT NULL,
                    manifest_version TEXT NOT NULL,
                    proof_text TEXT NOT NULL,
                    numeric_scale REAL,
                    proof_source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (archive_no, manifest_version)
                        REFERENCES archive_versions (archive_no, manifest_version)
                );

                CREATE TABLE IF NOT EXISTS survey_claims (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    claim_no TEXT NOT NULL UNIQUE,
                    archive_no TEXT NOT NULL,
                    manifest_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    basis_note TEXT NOT NULL,
                    result_ref TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (archive_no, manifest_version),
                    FOREIGN KEY (archive_no, manifest_version)
                        REFERENCES archive_versions (archive_no, manifest_version)
                );
                """
            )

    # ------------------------------------------------------------------
    # 清册导入
    # ------------------------------------------------------------------
    def import_manifest(self, path: str | Path) -> ImportSummary:
        manifest = load_manifest(path)
        content_hash = self._hash_file(path)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT id FROM exchange_manifests WHERE content_hash=?",
                (content_hash,),
            ).fetchone()
            if previous is not None:
                # 完全相同的文件重复提交：整份幂等，不产生任何新版本或引用。
                return ImportSummary(
                    file_name=Path(path).name,
                    kind=manifest.kind,
                    manifest_version=manifest.default_manifest_version,
                    content_hash=content_hash,
                    duplicate=True,
                    inserted_versions=0,
                    revisited_versions=0,
                    rejected_rows=(),
                    manifest_import_id=previous["id"],
                )
            rejected = self._validate_rows(db, manifest)
            if rejected:
                # 有一行不合约就整份拒绝，事务回滚，不写任何数据。
                raise ManifestError(
                    "清册存在不合约数据行，已整份拒收："
                    + json.dumps(rejected, ensure_ascii=False)
                )
            cursor = db.execute(
                "INSERT INTO exchange_manifests "
                "(file_name, kind, manifest_version, content_hash, imported_at) "
                "VALUES (?,?,?,?,?)",
                (
                    Path(path).name,
                    manifest.kind,
                    manifest.default_manifest_version,
                    content_hash,
                    _now(),
                ),
            )
            manifest_id = int(cursor.lastrowid)
            inserted = 0
            revisited = 0
            for row in manifest.rows:
                outcome = self._upsert_archive_version(db, row, manifest, manifest_id)
                inserted += 1 if outcome == "inserted" else 0
                revisited += 1 if outcome == "revisited" else 0
        return ImportSummary(
            file_name=Path(path).name,
            kind=manifest.kind,
            manifest_version=manifest.default_manifest_version,
            content_hash=content_hash,
            duplicate=False,
            inserted_versions=inserted,
            revisited_versions=revisited,
            rejected_rows=(),
            manifest_import_id=manifest_id,
        )

    @staticmethod
    def _hash_file(path: str | Path) -> str:
        digest = hashlib.sha256()
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _validate_rows(
        self, db: sqlite3.Connection, manifest: ManifestFile
    ) -> list[dict[str, str]]:
        rejected: list[dict[str, str]] = []
        for row in manifest.rows:
            if manifest.kind == LEGACY_MANIFEST_KIND:
                continue
            info, error = evaluate_scale(
                row.original_scale_text,
                row.numeric_scale,
                source=row.scale_source,
            )
            if error is not None:
                rejected.append(
                    {
                        "row_number": str(row.row_number),
                        "archive_no": row.archive_no,
                        "reason": error,
                    }
                )
                continue
            existing = db.execute(
                "SELECT drawing_name, scale_json FROM archive_versions "
                "WHERE archive_no=? AND manifest_version=?",
                (row.archive_no, row.manifest_version),
            ).fetchone()
            if existing is not None:
                previous = json.loads(existing["scale_json"])
                if existing["drawing_name"] != row.drawing_name:
                    rejected.append(
                        {
                            "row_number": str(row.row_number),
                            "archive_no": row.archive_no,
                            "reason": "重复导入试图改变历史图件名称，已拒绝",
                        }
                    )
                elif previous["original_scale_text"] != row.original_scale_text:
                    rejected.append(
                        {
                            "row_number": str(row.row_number),
                            "archive_no": row.archive_no,
                            "reason": "重复导入试图改变历史原比例，已拒绝",
                        }
                    )
        return rejected

    def _upsert_archive_version(
        self,
        db: sqlite3.Connection,
        row: Any,
        manifest: ManifestFile,
        manifest_id: int,
    ) -> str:
        # 旧清册行没有版本列，统一采用文件级版本号 LEGACY-V1。
        manifest_version = row.manifest_version or manifest.default_manifest_version
        existing = db.execute(
            "SELECT id FROM archive_versions WHERE archive_no=? AND manifest_version=?",
            (row.archive_no, manifest_version),
        ).fetchone()
        if existing is not None:
            # 历史记录不可变：重复导入只刷新时间戳，不覆盖任何比例字段。
            db.execute(
                "UPDATE archive_versions SET updated_at=? WHERE id=?",
                (_now(), existing["id"]),
            )
            return "revisited"
        if manifest.kind == LEGACY_MANIFEST_KIND:
            source = f"旧清册:{manifest.default_manifest_version}"
            info = parse_scale(row.original_scale_text, source=source)
            converted = info.status is ScaleStatus.CONFIRMED
        else:
            info, error = evaluate_scale(
                row.original_scale_text,
                row.numeric_scale,
                source=row.scale_source,
            )
            if error is not None:  # _validate_rows 已预先拦截，双保险。
                raise ManifestError(f"{row.archive_no} 比例核验失败：{error}")
            converted = False
        db.execute(
            "INSERT INTO archive_versions "
            "(archive_no, drawing_name, manifest_version, manifest_kind, "
            "scale_json, scale_status, converted_from_legacy, first_manifest_id, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                row.archive_no,
                row.drawing_name,
                manifest_version,
                manifest.kind,
                json.dumps(info.to_dict(), ensure_ascii=False),
                info.status.value,
                int(converted),
                manifest_id,
                _now(),
                _now(),
            ),
        )
        return "inserted"

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def list_archives(self, manifest_version: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if manifest_version:
                records = db.execute(
                    "SELECT * FROM archive_versions WHERE manifest_version=? "
                    "ORDER BY archive_no",
                    (manifest_version,),
                ).fetchall()
            else:
                records = db.execute(
                    "SELECT * FROM archive_versions "
                    "ORDER BY archive_no, manifest_version"
                ).fetchall()
            return [self._archive_dict(record) for record in records]

    def get_archive_version(
        self, archive_no: str, manifest_version: str
    ) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            record = db.execute(
                "SELECT * FROM archive_versions WHERE archive_no=? AND manifest_version=?",
                (archive_no, manifest_version),
            ).fetchone()
            return self._archive_dict(record) if record else None

    def _require_archive(
        self, db: sqlite3.Connection, archive_no: str, manifest_version: str
    ) -> sqlite3.Row:
        record = db.execute(
            "SELECT * FROM archive_versions WHERE archive_no=? AND manifest_version=?",
            (archive_no, manifest_version),
        ).fetchone()
        if record is None:
            raise ExchangeError(
                f"档案 {archive_no} 的 {manifest_version} 版本不存在，"
                "请先导入对应清册"
            )
        return record

    @staticmethod
    def _archive_dict(record: sqlite3.Row) -> dict[str, Any]:
        data = dict(record)
        data["scale"] = json.loads(data.pop("scale_json"))
        data["converted_from_legacy"] = bool(data["converted_from_legacy"])
        return data

    def list_imports(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM exchange_manifests ORDER BY id"
            ).fetchall()]

    # ------------------------------------------------------------------
    # 测绘复核：领取、补证、受理、归档
    # ------------------------------------------------------------------
    def claim_for_survey(
        self, archive_no: str, manifest_version: str
    ) -> dict[str, Any]:
        """从指定清册版本领取图件，同档同版重复领取返回同一条复核单。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            archive = self._require_archive(db, archive_no, manifest_version)
            existing = db.execute(
                "SELECT * FROM survey_claims WHERE archive_no=? AND manifest_version=?",
                (archive_no, manifest_version),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            status, note = self._basis(archive)
            claim_no = f"RC-{archive_no}-{manifest_version}"
            cursor = db.execute(
                "INSERT INTO survey_claims "
                "(claim_no, archive_no, manifest_version, status, basis_note, "
                "result_ref, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    claim_no,
                    archive_no,
                    manifest_version,
                    status,
                    note,
                    None,
                    _now(),
                    _now(),
                ),
            )
            return dict(db.execute(
                "SELECT * FROM survey_claims WHERE id=?", (cursor.lastrowid,)
            ).fetchone())

    @staticmethod
    def _basis(archive: sqlite3.Row) -> tuple[str, str]:
        scale = json.loads(archive["scale_json"])
        status = ScaleStatus(scale["status"])
        if status is ScaleStatus.CONFIRMED:
            return (
                CLAIM_READY,
                f"比例依据完整：{scale['scale_text']}（{scale['numeric_scale']} "
                f"{RATIO_UNIT}，来源：{scale['scale_source']}）",
            )
        if status is ScaleStatus.PENDING_PROOF:
            return CLAIM_PENDING, "原比例空白且无补交证明，列入待补项，不得套用任何比例"
        return CLAIM_PENDING, "原比例文本不可换算，列入待补项，需补交可解析的比例证明"

    def submit_scale_proof(
        self,
        archive_no: str,
        manifest_version: str,
        proof_text: str,
        proof_source: str,
        numeric_scale: float | None = None,
    ) -> dict[str, Any]:
        """补交比例证明：只增补证据，绝不改写历史原比例文本。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            archive = self._require_archive(db, archive_no, manifest_version)
            base_data = json.loads(archive["scale_json"])
            base = ScaleInfo(
                **{**base_data, "status": ScaleStatus(base_data["status"])}
            )
            merged, error = merge_proof(
                base,
                proof_text,
                proof_source=proof_source,
                numeric_scale=numeric_scale,
            )
            if error is not None:
                raise ExchangeError(error)
            db.execute(
                "UPDATE archive_versions SET scale_json=?, scale_status=?, "
                "updated_at=? WHERE id=?",
                (
                    json.dumps(merged.to_dict(), ensure_ascii=False),
                    merged.status.value,
                    _now(),
                    archive["id"],
                ),
            )
            db.execute(
                "INSERT INTO scale_proofs "
                "(archive_no, manifest_version, proof_text, numeric_scale, "
                "proof_source, created_at) VALUES (?,?,?,?,?,?)",
                (
                    archive_no,
                    manifest_version,
                    proof_text,
                    numeric_scale,
                    proof_source,
                    _now(),
                ),
            )
            claim = db.execute(
                "SELECT * FROM survey_claims WHERE archive_no=? AND manifest_version=?",
                (archive_no, manifest_version),
            ).fetchone()
            if claim is not None and claim["status"] == CLAIM_PENDING:
                db.execute(
                    "UPDATE survey_claims SET status=?, basis_note=?, updated_at=? "
                    "WHERE id=?",
                    (
                        CLAIM_READY,
                        f"补交比例证明后依据完整：{merged.scale_text}"
                        f"（来源：{proof_source}）",
                        _now(),
                        claim["id"],
                    ),
                )
            refreshed = db.execute(
                "SELECT * FROM archive_versions WHERE id=?", (archive["id"],)
            ).fetchone()
            return self._archive_dict(refreshed)

    def accept_survey_result(
        self,
        archive_no: str,
        manifest_version: str,
        result_ref: str,
    ) -> dict[str, Any]:
        """登记实际测绘成果引用；同档同版只允许一个引用。"""
        result_ref = (result_ref or "").strip()
        if not result_ref:
            raise ExchangeError("测绘成果引用编号不能为空")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            archive = self._require_archive(db, archive_no, manifest_version)
            claim = db.execute(
                "SELECT * FROM survey_claims WHERE archive_no=? AND manifest_version=?",
                (archive_no, manifest_version),
            ).fetchone()
            if claim is None:
                raise ExchangeError("请先领取测绘复核单，再登记成果引用")
            if claim["status"] == CLAIM_PENDING:
                raise ExchangeError(
                    "比例依据不完整（待补证），无法受理测绘成果引用"
                )
            if claim["result_ref"]:
                if claim["result_ref"] == result_ref:
                    return dict(claim)  # 同一引用重复提交：幂等。
                raise ExchangeError(
                    f"该档案版本已存在成果引用 {claim['result_ref']}，"
                    "同一档案同版只能产生一个实际测绘成果引用"
                )
            scale_status = archive["scale_status"]
            if scale_status != ScaleStatus.CONFIRMED.value:
                # 无法换算的旧档不得被当成已换算而进入受理。
                raise ExchangeError(
                    f"比例状态为{scale_status}，不得受理为已换算成果"
                )
            db.execute(
                "UPDATE survey_claims SET status=?, result_ref=?, basis_note=?, "
                "updated_at=? WHERE id=?",
                (
                    CLAIM_ACCEPTED,
                    result_ref,
                    claim["basis_note"] + f"；已受理成果引用 {result_ref}",
                    _now(),
                    claim["id"],
                ),
            )
            return dict(db.execute(
                "SELECT * FROM survey_claims WHERE id=?", (claim["id"],)
            ).fetchone())

    def archive_survey(
        self, archive_no: str, manifest_version: str
    ) -> dict[str, Any]:
        """测绘归档：逐项核验版本、比例来源、待补项与已受理成果。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            archive = self._require_archive(db, archive_no, manifest_version)
            claim = db.execute(
                "SELECT * FROM survey_claims WHERE archive_no=? AND manifest_version=?",
                (archive_no, manifest_version),
            ).fetchone()
            if claim is None:
                raise ExchangeError("缺少测绘复核单，无法归档")
            problems = self._archive_checklist(archive, claim)
            if problems:
                raise ExchangeError("归档核验未通过：" + "；".join(problems))
            db.execute(
                "UPDATE survey_claims SET status=?, updated_at=? WHERE id=?",
                (CLAIM_ARCHIVED, _now(), claim["id"]),
            )
            return dict(db.execute(
                "SELECT * FROM survey_claims WHERE id=?", (claim["id"],)
            ).fetchone())

    @staticmethod
    def _archive_checklist(
        archive: sqlite3.Row, claim: sqlite3.Row
    ) -> list[str]:
        problems: list[str] = []
        scale = json.loads(archive["scale_json"])
        if not archive["manifest_version"] or not archive["manifest_kind"]:
            problems.append("所用版本缺失")
        if scale["status"] != ScaleStatus.CONFIRMED.value:
            problems.append(f"比例状态为{scale['status']}，比例来源不可采信")
        elif not scale.get("scale_source"):
            problems.append("比例来源缺失")
        if claim["status"] == CLAIM_PENDING:
            problems.append("存在待补项（比例证明未齐）")
        if not claim["result_ref"]:
            problems.append("没有已受理的测绘成果引用")
        return problems

    def list_claims(self, status: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if status:
                rows = db.execute(
                    "SELECT * FROM survey_claims WHERE status=? "
                    "ORDER BY archive_no, manifest_version",
                    (status,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM survey_claims "
                    "ORDER BY archive_no, manifest_version"
                ).fetchall()
            return [dict(row) for row in rows]

    def list_proofs(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM scale_proofs ORDER BY id"
            ).fetchall()]

    # ------------------------------------------------------------------
    # 回查、导出与复核视图
    # ------------------------------------------------------------------
    def pending_items(self) -> list[dict[str, Any]]:
        """所有待补项：比例证据不完整的图件版本与复核单。"""
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT * FROM archive_versions "
                "WHERE scale_status != ? ORDER BY archive_no, manifest_version",
                (ScaleStatus.CONFIRMED.value,),
            ).fetchall()
            items = [self._archive_dict(row) for row in rows]
            for item in items:
                claim = db.execute(
                    "SELECT * FROM survey_claims WHERE archive_no=? "
                    "AND manifest_version=?",
                    (item["archive_no"], item["manifest_version"]),
                ).fetchone()
                item["claim"] = dict(claim) if claim else None
            return items

    def accepted_results(self) -> list[dict[str, Any]]:
        """已经受理的实际测绘成果引用。"""
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT * FROM survey_claims WHERE result_ref IS NOT NULL "
                "ORDER BY archive_no, manifest_version"
            ).fetchall()
            return [dict(row) for row in rows]

    def scale_review(self) -> dict[str, Any]:
        """新版复核视图：逐版本给出比例可否采纳及依据。"""
        items: list[dict[str, Any]] = []
        for archive in self.list_archives():
            scale = archive["scale"]
            admissible = scale["status"] == ScaleStatus.CONFIRMED.value
            items.append(
                {
                    "archive_no": archive["archive_no"],
                    "drawing_name": archive["drawing_name"],
                    "manifest_version": archive["manifest_version"],
                    "manifest_kind": archive["manifest_kind"],
                    "original_scale_text": scale["original_scale_text"],
                    "scale_text": scale["scale_text"],
                    "numeric_scale": scale["numeric_scale"],
                    "ratio_unit": scale["ratio_unit"],
                    "scale_source": scale["scale_source"],
                    "contract_version": scale["contract_version"],
                    "scale_status": scale["status"],
                    "converted_from_legacy": archive["converted_from_legacy"],
                    "admissible": admissible,
                    "reason": (
                        "比例依据完整，可采纳"
                        if admissible
                        else "无有效比例证据，不能采纳也不得套用其他比例"
                    ),
                }
            )
        return {
            "contract_version": SCALE_CONTRACT_VERSION,
            "admissible_count": sum(1 for item in items if item["admissible"]),
            "items": items,
        }

    def export_legacy_csv(
        self, manifest_version: str | None = None
    ) -> str:
        """按历史口径导出：仅三列中文表头，原比例文本逐字保留。"""
        import csv
        import io

        output = io.StringIO()
        output.write("﻿")  # 与通用导出一致的 UTF-8 BOM，历史口径不变。
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["原编号", "图件名称", "原比例"])
        for archive in self.list_archives(manifest_version):
            scale = archive["scale"]
            writer.writerow(
                [
                    archive["archive_no"],
                    archive["drawing_name"],
                    scale["original_scale_text"],
                ]
            )
        return output.getvalue()

    def counts(self) -> dict[str, int]:
        """归档核验常用计数。"""
        with closing(self.connect()) as db:
            def scalar(sql: str, *params: Any) -> int:
                return int(db.execute(sql, params).fetchone()[0])

            return {
                "archive_versions": scalar("SELECT COUNT(*) FROM archive_versions"),
                "legacy_versions": scalar(
                    "SELECT COUNT(*) FROM archive_versions "
                    "WHERE manifest_kind=?", LEGACY_MANIFEST_KIND
                ),
                "new_versions": scalar(
                    "SELECT COUNT(*) FROM archive_versions "
                    "WHERE manifest_kind!=?", LEGACY_MANIFEST_KIND
                ),
                "scale_confirmed": scalar(
                    "SELECT COUNT(*) FROM archive_versions WHERE scale_status=?",
                    ScaleStatus.CONFIRMED.value,
                ),
                "scale_pending_or_unparseable": scalar(
                    "SELECT COUNT(*) FROM archive_versions WHERE scale_status!=?",
                    ScaleStatus.CONFIRMED.value,
                ),
                "claims": scalar("SELECT COUNT(*) FROM survey_claims"),
                "claims_pending": scalar(
                    "SELECT COUNT(*) FROM survey_claims WHERE status=?",
                    CLAIM_PENDING,
                ),
                "accepted_result_refs": scalar(
                    "SELECT COUNT(*) FROM survey_claims WHERE result_ref IS NOT NULL"
                ),
                "archived_claims": scalar(
                    "SELECT COUNT(*) FROM survey_claims WHERE status=?",
                    CLAIM_ARCHIVED,
                ),
                "manifest_imports": scalar(
                    "SELECT COUNT(*) FROM exchange_manifests"
                ),
            }
