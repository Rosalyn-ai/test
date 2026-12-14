"""US-08.3 行覆盖率采集。

两条铁律：
1. `collect_coverage` 永远不抛异常——覆盖率工具故障绝不能丢掉测试结果；
2. 采集地址要过 SSRF 校验，且 `trust_env=False`（不吃宿主机系统代理）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import httpx

from app.modules.testing.service import assert_base_url_allowed

MAX_FILES = 200
MAX_MESSAGE = 200
COVERAGE_TIMEOUT_SECONDS = 5.0


def parse_coverage_json(text: str) -> dict[str, Any]:
    """解析 coverage.py `coverage json` 报告。

    结构不合法时抛 `ValueError("不是 coverage.py JSON 报告")`。
    """

    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("不是 coverage.py JSON 报告") from exc
    if not isinstance(data, dict):
        raise ValueError("不是 coverage.py JSON 报告")
    raw_files = data.get("files")
    raw_totals = data.get("totals")
    if raw_files is None and raw_totals is None:
        raise ValueError("不是 coverage.py JSON 报告")
    if raw_files is not None and not isinstance(raw_files, dict):
        raise ValueError("不是 coverage.py JSON 报告")
    if raw_totals is not None and not isinstance(raw_totals, dict):
        raise ValueError("不是 coverage.py JSON 报告")

    rows: list[dict[str, Any]] = []
    summed_total = 0
    summed_covered = 0
    for path in sorted(raw_files or {}):
        entry = (raw_files or {})[path]
        if not isinstance(entry, dict):
            raise ValueError("不是 coverage.py JSON 报告")
        summary = entry.get("summary")
        if summary is not None and not isinstance(summary, dict):
            raise ValueError("不是 coverage.py JSON 报告")
        summary = summary or {}
        total_lines = _as_int(summary.get("num_statements"))
        covered_lines = _as_int(summary.get("covered_lines"))
        rows.append(
            {
                "path": str(path),
                "totalLines": total_lines,
                "coveredLines": covered_lines,
                "lineCoverage": _percent(covered_lines, total_lines),
            }
        )
        summed_total += total_lines
        summed_covered += covered_lines

    if isinstance(raw_totals, dict) and raw_totals:
        total_lines = _as_int(raw_totals.get("num_statements")) or summed_total
        covered_lines = _as_int(raw_totals.get("covered_lines")) or summed_covered
    else:
        # totals 缺失时用各文件求和，保证统计口径一致。
        total_lines = summed_total
        covered_lines = summed_covered

    return {
        "totalLines": total_lines,
        "coveredLines": covered_lines,
        "lineCoverage": _percent(covered_lines, total_lines),
        "files": rows[:MAX_FILES],
    }


def collect_coverage(
    endpoint: str | None, *, transport: httpx.BaseTransport | None = None
) -> dict[str, Any]:
    """采集行覆盖率。任何异常都被吞掉并落成 `unavailable`，绝不向外抛。"""

    target = (endpoint or "").strip()
    if not target:
        return _unavailable(None, "未配置覆盖率采集地址")
    try:
        assert_base_url_allowed(target)
        with httpx.Client(
            timeout=COVERAGE_TIMEOUT_SECONDS, trust_env=False, transport=transport
        ) as client:
            response = client.get(target)
        if response.status_code != 200:
            return _unavailable(target, f"覆盖率接口返回 {response.status_code}")
        try:
            report = parse_coverage_json(response.text)
        except ValueError as exc:
            return _unavailable(target, f"覆盖率报告无法解析：{exc}")
    except Exception as exc:  # noqa: BLE001 - 覆盖率工具故障不得影响执行结果
        return _unavailable(target, f"覆盖率工具不可用：{type(exc).__name__}")
    return {
        "status": "collected",
        "source": target,
        "message": "",
        "lineCoverage": report["lineCoverage"],
        "totalLines": report["totalLines"],
        "coveredLines": report["coveredLines"],
        "files": report["files"],
        "collectedAt": datetime.now(timezone.utc).isoformat(),
    }


def _unavailable(source: str | None, message: str) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "source": source,
        "message": str(message or "")[:MAX_MESSAGE],
        "lineCoverage": None,
        "totalLines": 0,
        "coveredLines": 0,
        "files": [],
    }


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _percent(covered: int, total: int) -> float | None:
    if total <= 0:
        # 没有可执行行时没有覆盖率可言，返回 None，
        # 不能把 0/0 说成 100%（那是虚假的"全覆盖"结论）。
        return None
    return round(covered / total * 100, 1)
