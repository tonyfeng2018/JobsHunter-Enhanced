#!/usr/bin/env python3
"""把用户手动指定的 BOSS 岗位加入待发送集合（并生成招呼语）。

用法（在仓库根目录执行）：
    .venv/bin/python scripts/add_manual_jobs.py <job_id> [<job_id> ...]

job_id 取 BOSS 链接里 job_detail/ 与 .html 之间那段，例如
    https://www.zhipin.com/job_detail/8b167b591fa250d20nN43926FVtT.html
    -> 8b167b591fa250d20nN43926FVtT

关键点（踩过的坑）：
1. 公司名取 page title 的 「(.+?)」_(.+?)招聘 分组，不要用 .company-info .name
   （猎头代招的详情页上那个选择器会抓到无关公司名）。
2. 预筛的「匿名公司岗位」正则会误杀猎头代招的区块链公司，手动指定岗位要
   绕过 score_jobs，直接置 status=approved 并标注 score_reason。
3. generate_greetings 跑完会把 status 置成 ready，而 deliver 接口只认
   approved/error，所以生成完必须再统一 UPDATE 回 approved，否则会漏发。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bosshunter.ai.greeter import generate_greetings  # noqa: E402
from bosshunter.config import load_config  # noqa: E402
from bosshunter.db import get_db, insert_job_if_new, job_identity_exists  # noqa: E402

DB = ROOT / "data" / "bosshunter.db"
CONFIG = ROOT / "config.yaml"

DETAIL_URL = "https://www.zhipin.com/job_detail/{jid}.html"
TITLE_RE = re.compile(r"「(.+?)」_(.+?)招聘")


def fetch_detail(jid: str) -> dict:
    """Open the BOSS detail page and read the visible job fields."""
    from bosshunter.browser import close_tab, evaluate, new_tab

    target = new_tab(DETAIL_URL.format(jid=jid), background=True)
    if not target:
        raise RuntimeError(f"无法打开岗位页: {jid}")
    try:
        time.sleep(9)
        script = """
        (() => {
          const t = document.body ? document.body.innerText : '';
          const pick = (sel) => { const e=document.querySelector(sel);
            return e ? (e.innerText||'').trim() : ''; };
          const m = (document.title||'').match(/「(.+?)」_(.+?)招聘/);
          const info = document.querySelector('.sider-company');
          return JSON.stringify({
            pageTitle: document.title,
            titleCompany: m ? m[2] : null,
            titleJob: m ? m[1] : null,
            jobName: pick('.job-banner .name, .name, .job-name'),
            salary: pick('.job-banner .salary, .salary'),
            city: pick('.job-banner .text-city'),
            experience: pick('.job-banner .text-experience'),
            education: pick('.job-banner .text-degree'),
            companyBlock: info ? (info.innerText||'').trim().slice(0,150) : null,
            clientCompany: (t.match(/客户公司：([^\\n]+)/)||[])[1] || null,
            jd: pick('.job-sec-text, .detail-content'),
            bodyHead: t.slice(0, 400)
          });
        })()
        """
        raw = evaluate(target, script)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = {}
        return raw if isinstance(raw, dict) else {}
    finally:
        close_tab(target)


def company_size_industry(block: str) -> tuple[str, str]:
    """Extract company size and industry from the sidebar block."""
    size = industry = ""
    for line in (block or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if re.fullmatch(r"\d+-?\d*人|10000人以上", line):
            size = line
        elif re.search(r"公司|集团|科技|网络|信息|游戏|传媒|咨询|金融|实业|研究", line) and len(line) <= 12:
            industry = line
    return size, industry


def ensure_job(jid: str) -> tuple[bool, str]:
    """Make sure the job row exists; returns (already_existed, status)."""
    con = get_db(DB)
    try:
        if job_identity_exists(con, "boss", jid):
            row = con.execute(
                "SELECT status FROM jobs WHERE source_job_id=?", (jid,)
            ).fetchone()
            return True, str(row["status"]) if row else ""
        detail = fetch_detail(jid)
        company = (
            detail.get("titleCompany")
            or detail.get("clientCompany")
            or "未知公司"
        )
        size, industry = company_size_industry(detail.get("companyBlock") or "")
        job = {
            "id": jid,
            "title": detail.get("jobName") or detail.get("titleJob") or jid,
            "company": company,
            "salary": detail.get("salary") or "",
            "city": detail.get("city") or "上海",
            "experience": detail.get("experience") or "",
            "education": detail.get("education") or "",
            "jd": detail.get("jd") or "",
            "url": DETAIL_URL.format(jid=jid),
            "source_platform": "boss",
            "source_job_id": jid,
            "source_keyword": "手动指定",
            "source_city_code": "101020100",
            "recruitment_type": "experienced",
            "company_size": size,
            "company_industry": industry,
        }
        insert_job_if_new(con, job)
        return False, "inserted"
    finally:
        con.close()


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    job_ids = [arg.strip() for arg in sys.argv[1:] if arg.strip()]

    for jid in job_ids:
        existed, status = ensure_job(jid)
        print(f"[{jid}] {'已在库' if existed else '新增'} (原状态 {status or '-'})")

    # 生成招呼语前必须先置 approved，否则 generate_greetings 会判状态冲突。
    con = sqlite3.connect(DB)
    for jid in job_ids:
        con.execute(
            "UPDATE jobs SET status='approved', score=0, score_reason=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE source_job_id=?",
            ("用户手动指定纳入发送计划", jid),
        )
    con.commit()
    con.row_factory = sqlite3.Row
    need = [
        jid
        for jid in job_ids
        if not (
            con.execute(
                "SELECT greeting FROM jobs WHERE source_job_id=?", (jid,)
            ).fetchone()["greeting"]
            or ""
        ).strip()
    ]
    con.close()

    if need:
        config = load_config(CONFIG)
        count = generate_greetings(config, job_ids=need, db_path=DB)
        report = config.get("_workbench_greeting_report", {})
        print(
            f"招呼语生成 {count} 条 | 失败 {report.get('failed_count')} "
            f"| 冲突 {report.get('conflict_ids')} | 暂停 {report.get('pause_reason')}"
        )

    # 生成后状态会被置为 ready；deliver 只认 approved/error，必须改回来。
    con = sqlite3.connect(DB)
    for jid in job_ids:
        con.execute(
            "UPDATE jobs SET status='approved', updated_at=CURRENT_TIMESTAMP "
            "WHERE source_job_id=?",
            (jid,),
        )
    con.commit()
    con.row_factory = sqlite3.Row
    print("\n最终状态：")
    for jid in job_ids:
        row = con.execute(
            "SELECT title, company, salary, status, greeting, greeting_selection "
            "FROM jobs WHERE source_job_id=?",
            (jid,),
        ).fetchone()
        print(
            f"  [{row['status']}/{row['greeting_selection']}] "
            f"{row['title']} @ {row['company']} {row['salary']}"
        )
        print(f"    → {row['greeting']}")
    total = con.execute(
        "SELECT COUNT(*) FROM jobs WHERE status IN ('approved','error') "
        "AND deleted_at IS NULL AND greeting IS NOT NULL AND TRIM(greeting) <> '' "
        "AND COALESCE(greeting_selection,'') <> 'pending' "
        "AND COALESCE(source_platform,'boss') IN ('boss','liepin')"
    ).fetchone()[0]
    print(f"\n7 点待发集合当前共 {total} 条")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
