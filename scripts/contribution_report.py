#!/usr/bin/env python3
"""从 git 历史生成成员贡献统计（提交数 / 增删行 / 涉及文件 / 贡献比例）。

用于答辩或迭代评审里的「Git 成员贡献值」材料，纯标准库实现，不依赖第三方包。

用法：
    python scripts/contribution_report.py                      # 统计当前 HEAD 可达历史
    python scripts/contribution_report.py --ref origin/main    # 指定分支
    python scripts/contribution_report.py --out docs/贡献统计.md
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

# 同一人的多个 git 身份（按邮箱合并）。未列出的邮箱按原样单列。
# 说明：魏慧妍本地提交与 GitHub 上的 CAC177 账号使用同一邮箱，故合并展示。
ALIASES: dict[str, str] = {
    "211296006+cac177@users.noreply.github.com": "CAC177（魏慧妍）",
    "2814027809@qq.com": "CAC177（魏慧妍）",
    "integration@local": "WorkBuddy（代 CAC177 提交）",
    "duyiil@users.noreply.github.com": "duyiil",
    "3293890006@qq.com": "duyiil",
    "cursoragent@cursor.com": "Cursor Agent（AI 辅助）",
    "195461034@qq.com": "杨蓓蓓（Rosalyn）",
    "2635144392@qq.com": "teddyl24（李欣逾）",
    "2831967548@qq.com": "A-af-123",
}


@dataclass
class AuthorStat:
    name: str
    emails: set[str] = field(default_factory=set)
    commits: int = 0
    insertions: int = 0
    deletions: int = 0
    files: set[str] = field(default_factory=set)
    first_date: str = ""
    last_date: str = ""
    subjects: list[tuple[str, str, str]] = field(default_factory=list)  # (date, short sha, subject)


def _run_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit(proc.returncode)
    return proc.stdout


def collect(repo: Path, ref: str) -> dict[str, AuthorStat]:
    raw = _run_git(
        ["log", ref, "--no-merges", "--date=short", "--pretty=format:@@@%h|%an|%ae|%ad|%s", "--numstat"],
        repo,
    )
    stats: dict[str, AuthorStat] = {}
    current: AuthorStat | None = None
    for line in raw.splitlines():
        if line.startswith("@@@"):
            short, author, email, date, subject = line[3:].split("|", 4)
            email = email.strip().lower()
            key = ALIASES.get(email, email or author)
            current = stats.get(key)
            if current is None:
                current = stats[key] = AuthorStat(name=key)
            current.emails.add(email)
            current.commits += 1
            current.subjects.append((date, short, subject))
            if not current.first_date or date < current.first_date:
                current.first_date = date
            if date > current.last_date:
                current.last_date = date
            continue
        if current is None or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        current.files.add(path)
        if added.isdigit():
            current.insertions += int(added)
        if deleted.isdigit():
            current.deletions += int(deleted)
    return stats


def render(stats: dict[str, AuthorStat], ref: str, repo: Path) -> str:
    total_commits = sum(s.commits for s in stats.values())
    total_lines = sum(s.insertions + s.deletions for s in stats.values())
    head = _run_git(["log", "-1", "--format=%h %ad", "--date=short", ref], repo).strip()

    rows = sorted(stats.values(), key=lambda s: (s.commits, s.insertions + s.deletions), reverse=True)
    lines = [
        "# 成员贡献统计（Git 历史自动生成）",
        "",
        f"- 统计范围：`{ref}`（HEAD {head}），不含合并提交",
        f"- 提交总数：{total_commits}；变更行总数（增+删）：{total_lines}",
        "- 生成方式：`python scripts/contribution_report.py`",
        "",
        "## 总览",
        "",
        "| 成员 | 提交数 | 提交占比 | 新增行 | 删除行 | 涉及文件 | 首次提交 | 最近提交 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for s in rows:
        share = f"{s.commits / total_commits * 100:.1f}%" if total_commits else "-"
        lines.append(
            f"| {s.name} | {s.commits} | {share} | +{s.insertions} | -{s.deletions} | {len(s.files)} | {s.first_date} | {s.last_date} |"
        )

    lines += ["", "> 口径说明：提交数按 git 作者（合并同一人的多个邮箱）统计；增删行含文档与资产文本文件，二进制文件不计行数。", ""]

    highlight = [s for s in rows if s.name.startswith("CAC177") or s.name.startswith("WorkBuddy")]
    if highlight:
        own_commits = sum(s.commits for s in highlight)
        own_share = f"{own_commits / total_commits * 100:.1f}%" if total_commits else "-"
        lines += [
            "## CAC177 的提交明细（含 WorkBuddy 代提）",
            "",
            f"合计 {own_commits} 个提交（占全部 {total_commits} 个提交的 {own_share}）；"
            f"新增 {sum(s.insertions for s in highlight)} 行、删除 {sum(s.deletions for s in highlight)} 行。",
            "",
        ]
        merged = sorted(
            (item for s in highlight for item in s.subjects), key=lambda item: item[0]
        )
        for date, short, subject in merged:
            lines.append(f"- {date} `{short}` {subject}")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 Git 成员贡献统计")
    parser.add_argument("--ref", default="HEAD", help="统计的 git 引用，默认 HEAD")
    parser.add_argument("--repo", default=".", help="仓库路径，默认当前目录")
    parser.add_argument("--out", default="", help="输出 Markdown 路径；不传则打印到标准输出")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    stats = collect(repo, args.ref)
    text = render(stats, args.ref, repo)
    if args.out:
        out = Path(args.out)
        if not out.is_absolute():
            out = repo / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"已生成：{out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
