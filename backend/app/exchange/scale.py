"""比例契约：把清册里的比例文本收敛为可识别单位与版本的结构化比例信息。

契约版本 ``SCALE-1.0`` 的约定：

- ``original_scale_text`` 永远保留清册原始文本（含空白），迁移过程不改写；
- 仅承认形如 ``1:N``（N 为正整数）的比例文本，允许全角字符与空白；
- ``numeric_scale`` 是无量纲比值（1:N 即 1/N），单位统一登记为
  ``ratio:1``，避免把文本比例与数字比例混为一谈；
- 空白或无法解析的比例一律标记为 ``UNPARSEABLE``，本模块不会猜测、
  也不会自动套用任何比例（例如 1:20）；
- 补交的比例证明通过 :func:`merge_proof` 合入，原比例文本仍保持不变。
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from enum import Enum

SCALE_CONTRACT_VERSION = "SCALE-1.0"
RATIO_UNIT = "ratio:1"

# 全角数字与全角冒号归一化表。
_FULLWIDTH_DIGITS = {ord(ch): str(index) for index, ch in enumerate("０１２３４５６７８９")}
_FULLWIDTH_COLON = "："
_SCALE_PATTERN = re.compile(r"^1\s*:\s*(\d+)$")


class ScaleStatus(str, Enum):
    """比例证据状态。"""

    CONFIRMED = "已证实"        # 有可解析的比例文本或补交证明
    PENDING_PROOF = "待补证"    # 原比例空白，等待外部比例证明
    UNPARSEABLE = "不可换算"    # 原比例文本无法按契约解析


@dataclass(frozen=True)
class ScaleInfo:
    """结构化比例信息，所有字段都可序列化回字典。"""

    original_scale_text: str
    scale_text: str | None
    numeric_scale: float | None
    ratio_unit: str | None
    scale_source: str | None
    contract_version: str
    status: ScaleStatus

    def to_dict(self) -> dict[str, object]:
        return {
            "original_scale_text": self.original_scale_text,
            "scale_text": self.scale_text,
            "numeric_scale": self.numeric_scale,
            "ratio_unit": self.ratio_unit,
            "scale_source": self.scale_source,
            "contract_version": self.contract_version,
            "status": self.status.value,
        }


def blank_scale(original_text: str, *, source: str | None = None) -> ScaleInfo:
    """构造没有比例依据的 ScaleInfo，空白与不可解析分别落状态。"""
    text = (original_text or "").strip()
    status = ScaleStatus.PENDING_PROOF if not text else ScaleStatus.UNPARSEABLE
    return ScaleInfo(
        original_scale_text=original_text or "",
        scale_text=None,
        numeric_scale=None,
        ratio_unit=None,
        scale_source=source,
        contract_version=SCALE_CONTRACT_VERSION,
        status=status,
    )


def _normalize(text: str) -> str:
    return (
        (text or "")
        .translate(_FULLWIDTH_DIGITS)
        .replace(_FULLWIDTH_COLON, ":")
        .strip()
    )


def parse_scale(text: str, *, source: str | None = None) -> ScaleInfo:
    """按 SCALE-1.0 解析比例文本，绝不猜测无法识别的内容。"""
    original = text or ""
    normalized = _normalize(original)
    if not normalized:
        return blank_scale(original, source=source)
    match = _SCALE_PATTERN.match(normalized)
    if match is None:
        return blank_scale(original, source=source)
    denominator = int(match.group(1))
    if denominator <= 1:
        # 1:1 及更小分母不属于测绘缩比比例，按不可换算处理。
        return blank_scale(original, source=source)
    return ScaleInfo(
        original_scale_text=original,
        scale_text=f"1:{denominator}",
        numeric_scale=1 / denominator,
        ratio_unit=RATIO_UNIT,
        scale_source=source,
        contract_version=SCALE_CONTRACT_VERSION,
        status=ScaleStatus.CONFIRMED,
    )


def evaluate_scale(
    text: str,
    numeric_scale: float | None = None,
    *,
    source: str | None = None,
) -> tuple[ScaleInfo, str | None]:
    """解析比例文本并核验清册自带的数字比例。

    返回 ``(ScaleInfo, 错误说明)``：数字比例缺失、越界或与文本比例
    对不上时返回错误，调用方必须拒绝该行而不是静默采用其中一个值。
    """
    info = parse_scale(text, source=source)
    if numeric_scale is None:
        return info, None
    if not (0 < float(numeric_scale) < 1):
        return info, f"数字比例 {numeric_scale} 超出 (0,1) 合法区间"
    if info.status is not ScaleStatus.CONFIRMED:
        return info, "原比例无法按 SCALE-1.0 解析，数字比例缺乏文本依据"
    if not math.isclose(info.numeric_scale or 0.0, float(numeric_scale), rel_tol=1e-4):
        return (
            info,
            f"数字比例 {numeric_scale} 与文本比例 {info.scale_text} 不一致",
        )
    return info, None


def merge_proof(
    base: ScaleInfo,
    proof_text: str,
    *,
    proof_source: str,
    numeric_scale: float | None = None,
) -> tuple[ScaleInfo, str | None]:
    """合入补交的比例证明，保留原比例文本，不做任何覆盖。"""
    proof = parse_scale(proof_text, source=proof_source)
    if proof.status is not ScaleStatus.CONFIRMED:
        return base, "比例证明无法按 SCALE-1.0 解析，不予采信"
    if numeric_scale is not None and not math.isclose(
        proof.numeric_scale or 0.0, float(numeric_scale), rel_tol=1e-4
    ):
        return base, "补交数字比例与证明文本不一致"
    if (
        base.status is ScaleStatus.CONFIRMED
        and base.numeric_scale is not None
        and not math.isclose(base.numeric_scale, proof.numeric_scale or 0.0, rel_tol=1e-4)
    ):
        return base, f"比例证明 {proof.scale_text} 与已登记比例 {base.scale_text} 冲突"
    merged = ScaleInfo(
        original_scale_text=base.original_scale_text,
        scale_text=proof.scale_text,
        numeric_scale=proof.numeric_scale,
        ratio_unit=proof.ratio_unit,
        scale_source=proof_source,
        contract_version=SCALE_CONTRACT_VERSION,
        status=ScaleStatus.CONFIRMED,
    )
    return merged, None
