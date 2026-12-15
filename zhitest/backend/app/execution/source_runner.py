"""Execute reviewed source cases in a bounded, network-disabled container."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from app.execution.coverage import parse_coverage_json

IMAGE = "zhitest-pytest:1"
SOURCE_COMMAND = """
python -m zipfile -e /input/source.zip /work/source || exit 3
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export COVERAGE_FILE=/work/.coverage
coverage run --source=/work/source -m pytest -q -p no:cacheprovider /input/test_source.py
result=$?
if coverage json -q -o /work/coverage.json && [ -f /work/coverage.json ]; then
  printf '\nZHITEST_COVERAGE '
  cat /work/coverage.json
fi
exit "$result"
"""


def execute_source_test(archive: bytes, code: str) -> tuple[int, str, dict]:
    name = f"zhitest-source-{uuid4().hex}"
    unavailable = {"status": "unavailable", "message": "源码覆盖率未生成", "files": []}
    with TemporaryDirectory(prefix="zhitest-source-") as directory:
        root = Path(directory)
        (root / "source.zip").write_bytes(archive)
        (root / "test_source.py").write_text(code, encoding="utf-8")
        try:
            subprocess.run(
                [
                    "docker", "run", "--detach", "--pull", "never", "--name", name,
                    "--network", "none", "--user", "10001:10001", "--read-only",
                    "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--memory", "256m", "--memory-swap", "256m", "--cpus", "1", "--pids-limit", "64",
                    "--log-driver", "json-file", "--log-opt", "max-size=256k", "--log-opt", "max-file=1",
                    "--mount", f"type=bind,source={root.resolve()},target=/input,readonly",
                    "--tmpfs", "/work:rw,nosuid,nodev,noexec,size=80m,mode=1777",
                    "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777",
                    "--workdir", "/work", IMAGE, "sh", "-c", SOURCE_COMMAND,
                ],
                check=True, capture_output=True, timeout=10,
            )
            waited = subprocess.run(["docker", "wait", name], check=True, capture_output=True, timeout=35)
            exit_code = int(waited.stdout.strip())
            logs = subprocess.run(["docker", "logs", name], capture_output=True, timeout=5)
            output = (logs.stdout + logs.stderr).decode("utf-8", errors="replace")
            lines = output.splitlines()
            for line in lines:
                if line.startswith("ZHITEST_COVERAGE "):
                    try:
                        coverage = parse_coverage_json(line.removeprefix("ZHITEST_COVERAGE "))
                        coverage.update(status="available", source="pytest")
                        return exit_code, output.split("ZHITEST_COVERAGE ", 1)[0][-12000:], coverage
                    except (ValueError, json.JSONDecodeError):
                        break
            return exit_code, output[-12000:], unavailable
        except subprocess.TimeoutExpired:
            return 124, "隔离执行超过时间限制", unavailable
        except (FileNotFoundError, subprocess.CalledProcessError, OSError, ValueError):
            return 125, "Docker 引擎或本地 zhitest-pytest:1 镜像不可用", unavailable
        finally:
            try:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
