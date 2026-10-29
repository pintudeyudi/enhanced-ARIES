#!/usr/bin/env python3
"""Render native local run evidence to offline HTML/JSON; no server or upload."""
import argparse
import html
import importlib.util
import json
from pathlib import Path


def cell(value, field):
    if value is None:
        return "未知 / 未采集"
    if field.endswith("_ns"):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"{value / 1_000_000_000:.6f} s"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return html.escape(str(value))


def table(rows, fields):
    if not rows:
        return "<p>没有可用记录；不能推断为零耗时或未发生。</p>"
    header = "".join("<th>" + html.escape(label) + "</th>" for _, label in fields)
    body = "".join("<tr>" + "".join("<td>" + cell(row.get(key), key) + "</td>" for key, _ in fields) + "</tr>" for row in rows)
    return '<div class="scroll"><table><thead><tr>' + header + "</tr></thead><tbody>" + body + "</tbody></table></div>"


def render(report):
    sections = [
        ("阶段耗时", "phases", [("name", "阶段"), ("duration_ns", "耗时"), ("status", "状态"), ("clock_domain", "时钟域")]),
        ("工具调用：Harness / Worker / 子进程", "tools", [("tool_name", "工具"), ("tool_call_id", "调用ID"),
            ("native_duration_ns", "Harness工具span"), ("worker_duration_ns", "关联Worker合计"),
            ("command_duration_ns", "关联子进程合计"), ("worker_count", "Worker数"), ("command_count", "进程数"),
            ("exit_codes", "退出码"), ("association_status", "关联状态"), ("clock_domain", "工具时钟域")]),
        ("Sandbox Worker", "worker_calls", [("tool_call_id", "工具ID"), ("invocation_id", "Worker调用ID"),
            ("duration_ns", "耗时"), ("outcome", "结果"), ("exit_code", "退出码"), ("clock_domain", "时钟域"), ("association_status", "关联")]),
        ("Sandbox 子进程", "commands", [("tool_call_id", "工具ID"), ("process_id", "进程ID"),
            ("duration_ns", "直接子进程墙钟"), ("exit_code", "退出码"), ("status", "状态"), ("clock_domain", "时钟域"), ("association_status", "关联")]),
        ("模型回放请求", "model_requests", [("request_id", "请求ID"), ("turn", "Turn"), ("duration_ns", "耗时"), ("status", "状态")]),
        ("任务与清理", "attempts", [("attempt_id", "Attempt"), ("status", "状态"), ("executed", "实际执行"),
            ("duration_ns", "耗时"), ("evaluation_status", "评估"), ("cleanup_status", "清理")]),
        ("证据覆盖", "coverage", [("source", "来源"), ("expected_count", "预期"), ("observed_count", "观察"),
            ("complete_count", "完整"), ("exact_match_count", "准确关联"), ("status", "覆盖状态")]),
        ("原始证据指纹", "sources", [("path", "本地相对路径"), ("bytes", "字节数"), ("sha256", "SHA256"), ("status", "读取状态")]),
    ]
    content = '<h1>ARIES 内网回放报告</h1><p>Run: ' + cell(report.get("run_id"), "run_id") + ' · 数据状态：' + cell(report.get("status"), "status") + '</p>'
    content += '<p>本页面只读本地原始证据，不连接 Console、不加载外部脚本或字体、不上传结果。<a href="report.json" download>下载结构化报告 JSON</a></p>'
    content += '<p class="warning">不同层耗时存在包含和重叠，不能相加或相减推导内核 / 网络开销。工具 span 不等于 sandbox 内 CPU 时间。</p>'
    content += "<ul>" + "".join("<li>" + html.escape(str(n)) + "</li>" for n in report.get("measurement_notes", [])) + "</ul>"
    if report.get("warnings"):
        content += '<h2>证据警告</h2><pre>' + html.escape(json.dumps(report["warnings"], ensure_ascii=False, indent=2)) + "</pre>"
    content += '<h2>概览</h2><pre>' + html.escape(json.dumps(report.get("summary", {}), ensure_ascii=False, indent=2)) + '</pre><p>概览的 *_ns 为原始纳秒值，下方表格换算为秒。</p>'
    for title, key, fields in sections:
        rows = report.get(key, [])
        content += "<h2>" + html.escape(title) + "（" + str(len(rows)) + " 条）</h2>" + table(rows, fields)
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>ARIES 内网回放报告</title><style>body{font:15px/1.6 system-ui,sans-serif;margin:32px;color:#172033;background:#f7f9fc}h1,h2{color:#173f72}h2{margin-top:36px}.warning{padding:14px;background:#fff0d6;border-left:4px solid #d89323}.scroll{overflow:auto}table{border-collapse:collapse;width:100%;background:white}th,td{padding:10px;text-align:left;border:1px solid #dce3ec;vertical-align:top}th{background:#e8eef6;white-space:nowrap}td{max-width:520px;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:white;padding:14px}a{color:#175caf}</style><body>''' + content + "</body></html>\n"


def generate(run_dir, output):
    run_dir = run_dir.absolute()
    if not (run_dir / "run-result.json").is_file():
        raise ValueError("run-dir must be the native run directory containing run-result.json")
    if output.exists():
        raise ValueError("report output must be a new directory; preserve old evidence")
    source = Path(__file__).resolve().parents[1] / "console/performance_report.py"
    spec = importlib.util.spec_from_file_location("aries_local_performance_report", source)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    report = module.build_report(run_dir, {})
    output.mkdir(parents=True, mode=0o700)
    for name, text in (("report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"), ("index.html", render(report))):
        path = output / name; path.write_text(text); path.chmod(0o600)
    return {"ok": True, "run_id": report.get("run_id"), "evidence_status": report.get("status"),
            "tools": len(report.get("tools", [])), "workers": len(report.get("worker_calls", [])),
            "processes": len(report.get("commands", [])), "output": str(output)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(generate(args.run_dir, args.output)))
    except (ValueError, OSError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
