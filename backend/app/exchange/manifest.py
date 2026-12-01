"""绘图交换清单读取：识别旧版中文表头与新版比例契约表头。

旧清册（LEGACY-V1）只含中文列名和比例文本，没有任何契约版本信息；
新清册（EXCHANGE-V2）在同一张 CSV 上增加比例契约版本、比例来源、
数字比例与清册版本列。两种文件都通过本模块读取，业务层据此决定
比例来源是否可直接采纳。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.exchange.scale import SCALE_CONTRACT_VERSION

# 新旧两版都必须具备的历史口径列名。
COL_ARCHIVE_NO = "原编号"
COL_DRAWING_NAME = "图件名称"
COL_ORIGINAL_SCALE = "原比例"

# 新版契约列。
COL_CONTRACT = "比例契约版本"
COL_SOURCE = "比例来源"
COL_NUMERIC = "数字比例"
COL_MANIFEST_VERSION = "清册版本"

LEGACY_COLUMNS = [COL_ARCHIVE_NO, COL_DRAWING_NAME, COL_ORIGINAL_SCALE]
NEW_COLUMNS = [
    COL_ARCHIVE_NO,
    COL_DRAWING_NAME,
    COL_ORIGINAL_SCALE,
    COL_CONTRACT,
    COL_SOURCE,
    COL_NUMERIC,
    COL_MANIFEST_VERSION,
]

LEGACY_MANIFEST_KIND = "LEGACY-V1"
NEW_MANIFEST_KIND = "EXCHANGE-V2"


class ManifestError(ValueError):
    """清册格式不符合新旧任一契约时抛出。"""


@dataclass(frozen=True)
class ManifestRow:
    row_number: int
    archive_no: str
    drawing_name: str
    original_scale_text: str
    contract_version: str | None
    scale_source: str | None
    numeric_scale: float | None
    manifest_version: str | None


@dataclass(frozen=True)
class ManifestFile:
    kind: str
    contract_version: str | None
    default_manifest_version: str
    rows: tuple[ManifestRow, ...]


def _to_float(raw: str) -> float | None:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise ManifestError(f"数字比例列不是合法数值：{raw!r}") from exc


def load_manifest(path: str | Path) -> ManifestFile:
    """从磁盘读取交换清单，路径由调用方提供，读取进程不进入该目录。"""
    csv_path = Path(path)
    if not csv_path.is_file():
        raise ManifestError(f"清册文件不存在：{csv_path}")
    # utf-8-sig 兼容带 BOM 的历史导出文件。
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise ManifestError("清册为空，缺少表头") from None
        header = [column.strip() for column in header]
        return _parse_rows(header, reader, csv_path)


def _parse_rows(
    header: list[str], reader: Any, csv_path: Path
) -> ManifestFile:
    if all(column in header for column in NEW_COLUMNS):
        kind = NEW_MANIFEST_KIND
        expected_contract = SCALE_CONTRACT_VERSION
    elif all(column in header for column in LEGACY_COLUMNS):
        kind = LEGACY_MANIFEST_KIND
        expected_contract = None
    else:
        raise ManifestError(
            f"表头既不符合旧清册也不符合新清册契约：{header}"
        )
    index = {column: position for position, column in enumerate(header)}
    rows: list[ManifestRow] = []
    seen: set[str] = set()
    default_version = ""
    for line_number, raw in enumerate(reader, start=2):
        if not raw or not any(cell.strip() for cell in raw):
            continue

        def cell(column: str) -> str:
            position = index[column]
            return raw[position].strip() if position < len(raw) else ""

        archive_no = cell(COL_ARCHIVE_NO)
        if not archive_no:
            raise ManifestError(f"第 {line_number} 行缺少{COL_ARCHIVE_NO}")
        if archive_no in seen:
            raise ManifestError(f"第 {line_number} 行{COL_ARCHIVE_NO} {archive_no} 在清册内重复")
        seen.add(archive_no)
        contract_version: str | None = None
        scale_source: str | None = None
        numeric_scale: float | None = None
        manifest_version: str | None = None
        if kind == NEW_MANIFEST_KIND:
            contract_version = cell(COL_CONTRACT) or None
            if contract_version != expected_contract:
                raise ManifestError(
                    f"第 {line_number} 行比例契约版本应为 {expected_contract}，"
                    f"实际为 {contract_version!r}"
                )
            scale_source = cell(COL_SOURCE) or None
            if not scale_source:
                raise ManifestError(f"第 {line_number} 行缺少{COL_SOURCE}")
            numeric_scale = _to_float(cell(COL_NUMERIC))
            if numeric_scale is None:
                raise ManifestError(
                    f"第 {line_number} 行缺少{COL_NUMERIC}，新版清册必须给出数字比例"
                )
            manifest_version = cell(COL_MANIFEST_VERSION) or None
            if not manifest_version:
                raise ManifestError(f"第 {line_number} 行缺少{COL_MANIFEST_VERSION}")
            default_version = default_version or manifest_version
            if manifest_version != default_version:
                raise ManifestError(
                    f"第 {line_number} 行清册版本 {manifest_version} 与本文件 "
                    f"{default_version} 不一致，一份清册只能对应一个版本"
                )
        rows.append(
            ManifestRow(
                row_number=line_number,
                archive_no=archive_no,
                drawing_name=cell(COL_DRAWING_NAME),
                original_scale_text=cell(COL_ORIGINAL_SCALE),
                contract_version=contract_version,
                scale_source=scale_source,
                numeric_scale=numeric_scale,
                manifest_version=manifest_version,
            )
        )
    if not rows:
        raise ManifestError(f"清册 {csv_path.name} 没有任何数据行")
    if kind == LEGACY_MANIFEST_KIND:
        default_manifest_version = LEGACY_MANIFEST_KIND
    else:
        default_manifest_version = default_version
    return ManifestFile(
        kind=kind,
        contract_version=expected_contract,
        default_manifest_version=default_manifest_version,
        rows=tuple(rows),
    )
