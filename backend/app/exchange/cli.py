"""绘图交换迁移命令行工具。

所有状态持久化在 SQLite（EXCHANGE_DB 或 --db 指定），不同子命令可在
不同进程、不同终端中执行，切换工具后仍能续办依据完整的独立图。

示例：
    python -I /path/to/backend/app/exchange/cli.py --db /tmp/ex.sqlite3 import /data/legacy.csv
    python -I /path/to/backend/app/exchange/cli.py --db /tmp/ex.sqlite3 claim J5 LEGACY-V1

``-I`` 隔离模式不会把当前目录加入 sys.path，因此脚本按自身位置自举
backend 根目录，保证从任何工作目录、任何终端都能续办。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))

from app.exchange.manifest import ManifestError  # noqa: E402
from app.exchange.service import ExchangeError, ExchangeService  # noqa: E402


def _print(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _service(db_path: str | None) -> ExchangeService:
    return ExchangeService(
        db_path or os.environ.get("EXCHANGE_DB", "runtime/exchange.sqlite3")
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="绘图交换清单迁移与测绘复核工具")
    parser.add_argument("--db", help="交换库 SQLite 路径（默认读 EXCHANGE_DB）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_import = sub.add_parser("import", help="导入旧版或新版交换清册 CSV")
    p_import.add_argument("path", help="清册 CSV 路径")

    p_archives = sub.add_parser("archives", help="列出版本化图件档案")
    p_archives.add_argument("--manifest-version", default=None)

    sub.add_parser("imports", help="列出历次清册导入记录")
    sub.add_parser("review", help="新版复核视图：比例可采纳性逐项结论")
    sub.add_parser("pending", help="列出待补项（比例证据不完整的图件）")
    sub.add_parser("accepted", help="列出已受理的实际测绘成果引用")
    sub.add_parser("counts", help="输出归档核验计数")

    p_claim = sub.add_parser("claim", help="从指定版本领取测绘复核单")
    p_claim.add_argument("archive_no")
    p_claim.add_argument("manifest_version")

    p_claims = sub.add_parser("claims", help="列出测绘复核单")
    p_claims.add_argument("--status", default=None)

    p_proof = sub.add_parser("proof", help="补交比例证明（不改写历史原比例）")
    p_proof.add_argument("archive_no")
    p_proof.add_argument("manifest_version")
    p_proof.add_argument("proof_text")
    p_proof.add_argument("proof_source")
    p_proof.add_argument("--numeric-scale", type=float, default=None)

    p_result = sub.add_parser("result", help="登记实际测绘成果引用")
    p_result.add_argument("archive_no")
    p_result.add_argument("manifest_version")
    p_result.add_argument("result_ref")

    p_archive = sub.add_parser("archive", help="测绘归档（四项核验）")
    p_archive.add_argument("archive_no")
    p_archive.add_argument("manifest_version")

    p_export = sub.add_parser("export-legacy", help="按历史口径导出 CSV")
    p_export.add_argument("--manifest-version", default=None)
    p_export.add_argument("--out", default=None, help="输出文件路径，缺省打印到标准输出")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    service = _service(args.db)
    try:
        if args.command == "import":
            summary = service.import_manifest(Path(args.path))
            _print(summary.to_dict())
        elif args.command == "archives":
            _print(service.list_archives(args.manifest_version))
        elif args.command == "imports":
            _print(service.list_imports())
        elif args.command == "review":
            _print(service.scale_review())
        elif args.command == "pending":
            _print(service.pending_items())
        elif args.command == "accepted":
            _print(service.accepted_results())
        elif args.command == "counts":
            _print(service.counts())
        elif args.command == "claim":
            _print(service.claim_for_survey(args.archive_no, args.manifest_version))
        elif args.command == "claims":
            _print(service.list_claims(args.status))
        elif args.command == "proof":
            _print(
                service.submit_scale_proof(
                    args.archive_no,
                    args.manifest_version,
                    args.proof_text,
                    args.proof_source,
                    args.numeric_scale,
                )
            )
        elif args.command == "result":
            _print(
                service.accept_survey_result(
                    args.archive_no, args.manifest_version, args.result_ref
                )
            )
        elif args.command == "archive":
            _print(service.archive_survey(args.archive_no, args.manifest_version))
        elif args.command == "export-legacy":
            text = service.export_legacy_csv(args.manifest_version)
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
                _print({"ok": True, "exported_to": args.out, "bytes": len(text.encode("utf-8"))})
            else:
                print(text, end="")
        else:  # pragma: no cover - argparse 已保证不会到达
            raise SystemExit(2)
    except (ManifestError, ExchangeError) as exc:
        _print({"ok": False, "error": str(exc)})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
