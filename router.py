#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
双卡思考-执行路由器 (dual-gpu thinker / executor router)
====================================================

把两张 RTX 5090 按角色分工, 而不是跑两个重复的对话窗口:

  思考卡 (Thinker)  GPU1 / 端口 5091  Qwen3.6-35B-A3B Q5  194 tok/s
      精度更高, 负责想: 理解任务 -> 拆解步骤 -> 出结构化计划 -> 终审校验.
      思考是一次性长推理, 速度不是瓶颈, 质量才是.
  执行卡 (Executor) GPU0 / 端口 5090  Qwen3.6-35B-A3B Q4  220+ tok/s
      速度最快, 负责干: 按计划一步步执行, 写文件 / 跑命令 / 给答案.
      执行是高频多轮调用, 速度直接决定任务总耗时.
  前置 Jesse (可选)  CPU / 端口 5092  Qwen2.5-0.5B 等小模型
      只做分流: 简单任务直发执行卡, 复杂任务走思考卡, 无关任务挡掉.
      Jesse 不在线时自动降级为启发式分流, 不阻塞主流程.

工作流:
  任务 -> [Jesse 分流] -> DIRECT: 执行卡直出
                       -> PLAN:   思考卡出计划 -> 执行卡逐步执行
                                  -> 思考卡按验收标准校验 -> 不通过则修计划重跑
                       -> REJECT: 直接回绝并说明原因

依赖: 只用 Python 3.10+ 标准库, 不需要 pip 装任何包.
两端都是 llama-server 的 OpenAI 兼容接口 (/v1/chat/completions).
注意: 单模型 llama-server 会忽略请求里的 model 字段, 只跑启动时加载的模型,
所以请先用各自的 bat 把正确的模型起在正确的端口上, 本脚本只负责路由.

用法:
  python router.py --check                    # 健康检查: 两卡 + Jesse 是否在线
  python router.py "把桌面上的周报整理成表格"  # 自动分流并执行
  python router.py --plan "重构 xx 模块"       # 强制走思考卡
  python router.py --direct "翻译这段话"       # 强制直发执行卡
  python router.py --task-file 任务.txt --auto # 文件读任务, 执行命令时不逐条确认

环境变量 (也可全部用默认值):
  THINKER_URL   默认 http://127.0.0.1:5091/v1
  EXECUTOR_URL  默认 http://127.0.0.1:5090/v1
  JESSE_URL     默认 http://127.0.0.1:5092/v1
  REQUEST_TIMEOUT 默认 600 秒
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

VERSION = "1.0.0"

# ---------------------------------------------------------------- 配置

DEFAULT_THINKER_URL = "http://127.0.0.1:5091/v1"
DEFAULT_EXECUTOR_URL = "http://127.0.0.1:5090/v1"
DEFAULT_JESSE_URL = "http://127.0.0.1:5092/v1"

MAX_VERIFY_ROUNDS = 2        # 校验失败后最多修计划重跑几轮
MAX_STEP_RETRIES = 2         # 单步 JSON 解析失败最多重试几次
CMD_TIMEOUT = 180            # 单条命令最长跑多久 (秒)
OBS_MAX_CHARS = 2000         # 回填给模型的单步观测上限 (字符)

# 无论如何都不执行的危险命令 (即使 --auto 也拦截)
DANGEROUS_PATTERNS = [
    r"\bformat\s+[a-z]:",
    r"\bdel\s+/[fsq]",
    r"\brmdir\s+/s",
    r"\brm\s+-[rf]",
    r"\bshutdown\b",
    r"\breg\s+delete\b",
    r"Remove-Item\s+.*-Recurse",
    r"\bdd\s+if=",
    r":\(\)\{\s*:\|\:&\s*\};:",  # fork 炸弹
]

# 启发式分流: 命中这些词, 或任务较长, 就走思考卡
MULTI_STEP_MARKERS = [
    "然后", "接着", "步骤", "先", "再", "并且", "同时",
    "分析", "设计", "开发", "重构", "对比", "调研", "规划", "方案",
    "整理", "汇总", "报告", "流程", "架构", "部署",
]


class Cfg:
    def __init__(self, args):
        self.thinker_url = os.environ.get("THINKER_URL", DEFAULT_THINKER_URL).rstrip("/")
        self.executor_url = os.environ.get("EXECUTOR_URL", DEFAULT_EXECUTOR_URL).rstrip("/")
        self.jesse_url = os.environ.get("JESSE_URL", DEFAULT_JESSE_URL).rstrip("/")
        self.timeout = int(os.environ.get("REQUEST_TIMEOUT", "600"))
        self.auto = args.auto
        self.no_jesse = args.no_jesse
        self.allow_any_path = args.allow_any_path
        self.max_rounds = args.max_rounds
        self.workdir = Path(args.workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.run_dir = self.workdir / datetime.now().strftime("%Y%m%d-%H%M%S")
        _i = 2
        while self.run_dir.exists():  # 同一秒内多次运行不互相覆盖报告
            self.run_dir = Path(str(self.workdir / datetime.now().strftime("%Y%m%d-%H%M%S")) + f"-{_i}")
            _i += 1
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.trace_path = self.run_dir / "trace.jsonl"
        self.report_path = self.run_dir / "report.md"


# ---------------------------------------------------------------- 基础调用

_model_cache = {}


def log(cfg, event, **fields):
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event}
    rec.update(fields)
    with open(cfg.trace_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def fetch_model(base_url, timeout):
    """取该服务实际跑的模型 id (llama-server 会忽略请求字段, 但 id 不能为空)."""
    if base_url in _model_cache:
        return _model_cache[base_url]
    req = urllib.request.Request(
        base_url + "/models", headers={"Authorization": "Bearer local"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    model_id = data["data"][0]["id"]
    _model_cache[base_url] = model_id
    return model_id


def chat(base_url, messages, temperature, max_tokens, timeout, model=None):
    """调一次 OpenAI 兼容 /v1/chat/completions, 返回纯文本."""
    if model is None:
        model = fetch_model(base_url, timeout)
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base_url + "/chat/completions", data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer local"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def extract_json(text):
    """从模型输出里抠出第一个完整的 JSON 对象 (容忍 markdown 围栏和前后废话)."""
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    start = text.find("{")
    if start < 0:
        raise ValueError("输出里没有 JSON 对象")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:i + 1])
    raise ValueError("JSON 对象不完整")


def chat_json(base_url, messages, temperature, max_tokens, timeout, retries=MAX_STEP_RETRIES):
    """调模型并解析 JSON, 解析失败时追加一句纠错提示重试."""
    text = chat(base_url, messages, temperature, max_tokens, timeout)
    for _ in range(retries):
        try:
            return extract_json(text), text
        except Exception:
            messages = messages + [
                {"role": "user", "content": "你上次的输出解析失败, 请只输出一个合法 JSON 对象, 不要加任何解释文字."},
            ]
            text = chat(base_url, messages, temperature, max_tokens, timeout)
    return extract_json(text), text  # 最后一次失败就直接抛错, 让上层记录


# ---------------------------------------------------------------- 分流 / 计划 / 执行 / 校验

JESSE_SYSTEM = (
    "你是 Jesse, 一个前置分流员, 只做分类不做任务本身. "
    "根据用户任务输出 JSON, 不要任何解释文字:\n"
    '{"route": "DIRECT 或 PLAN 或 REJECT", "reason": "一句话原因"}\n'
    "DIRECT: 单步小事, 一次就能做完 (翻译、改写、查一个数、写一小段文字).\n"
    "PLAN: 需要多步、要分析设计、要反复验证的任务.\n"
    "REJECT: 与用户工作无关的闲聊、测试、或无意义输入."
)

THINKER_PLAN_SYSTEM = (
    "你是思考卡, 负责把任务拆解成可执行的计划, 自己不执行. "
    "只输出 JSON, 不要任何解释文字:\n"
    '{"goal": "任务目标一句话", '
    '"steps": [{"id": 1, "title": "步骤名", "tool": "run 或 write_file 或 answer", '
    '"hint": "给执行卡的具体提示, run 写建议命令, write_file 写建议路径"}], '
    '"acceptance": ["验收标准1", "验收标准2"], "risks": ["风险点"]}\n'
    "要求: 步骤 3-8 个, 每步只做一件事, 验收标准要能逐条打勾验证."
)

THINKER_REPLAN_SYSTEM = (
    "你是思考卡, 上一轮执行没有通过验收, 请只针对未通过的问题出补救计划. "
    "只输出 JSON, 格式同出计划时, steps 里只放补救步骤."
)

THINKER_VERIFY_SYSTEM = (
    "你是思考卡, 负责按验收标准终审执行结果, 自己不执行. "
    "只输出 JSON, 不要任何解释文字:\n"
    '{"verdict": "pass 或 fail", "issues": ["未通过项, 通过则为空"], '
    '"summary": "给用户的最终汇报, 讲清做了什么、结果如何"}.'
)

EXECUTOR_SYSTEM = (
    "你是执行卡, 只按给定的当前步骤行动, 不发散、不重规划. "
    "只输出 JSON, 不要任何解释文字:\n"
    '{"action": "run 或 write_file 或 answer", "command": "run 时填命令", '
    '"path": "write_file 时填路径", "content": "write_file 或 answer 时填内容", '
    '"summary": "这步做了什么, 一句话", "status": "done 或 blocked"}.'
)


def heuristic_route(task):
    """Jesse 不在线时的降级分流: 短任务直发, 长任务或含多步词走思考卡."""
    if len(task) <= 40 and not any(k in task for k in MULTI_STEP_MARKERS):
        return "DIRECT", "降级分流: 短单步任务"
    return "PLAN", "降级分流: 长任务或含多步关键词"


def triage(cfg, task):
    if cfg.no_jesse:
        route, reason = heuristic_route(task)
        log(cfg, "triage", method="heuristic", route=route, reason=reason)
        return route, reason
    try:
        data, _ = chat_json(cfg.jesse_url,
                            [{"role": "system", "content": JESSE_SYSTEM},
                             {"role": "user", "content": task}],
                            temperature=0.1, max_tokens=256, timeout=60)
        route = str(data.get("route", "PLAN")).upper()
        if route not in ("DIRECT", "PLAN", "REJECT"):
            route = "PLAN"
        log(cfg, "triage", method="jesse", route=route, reason=data.get("reason", ""))
        return route, data.get("reason", "")
    except Exception as e:
        route, reason = heuristic_route(task)
        log(cfg, "triage", method="heuristic-fallback", route=route,
            reason=reason, jesse_error=str(e)[:200])
        print(f"[Jesse 未响应, 已降级启发式分流: {e}]")
        return route, reason


def thinker_plan(cfg, task, extra_context=""):
    user = task if not extra_context else task + "\n\n上一轮未通过的问题:\n" + extra_context
    system = THINKER_PLAN_SYSTEM if not extra_context else THINKER_REPLAN_SYSTEM
    data, raw = chat_json(cfg.thinker_url,
                          [{"role": "system", "content": system},
                           {"role": "user", "content": user}],
                          temperature=0.6, max_tokens=4096, timeout=cfg.timeout)
    log(cfg, "plan", goal=data.get("goal", ""), steps=len(data.get("steps", [])),
        acceptance=data.get("acceptance", []), raw=raw[:2000])
    return data


def thinker_verify(cfg, task, plan, step_results):
    summary_lines = []
    for r in step_results:
        summary_lines.append(
            f"- 步骤 {r['id']} {r['title']}: {r['status']} | {r['summary']} | 观测: {r['observation'][:500]}")
    user = (f"任务: {task}\n\n计划目标: {plan.get('goal', '')}\n"
            f"验收标准:\n" + "\n".join(f"- {a}" for a in plan.get("acceptance", [])) +
            "\n\n各步执行结果:\n" + "\n".join(summary_lines))
    data, raw = chat_json(cfg.thinker_url,
                          [{"role": "system", "content": THINKER_VERIFY_SYSTEM},
                           {"role": "user", "content": user}],
                          temperature=0.2, max_tokens=2048, timeout=cfg.timeout)
    log(cfg, "verify", verdict=data.get("verdict"), issues=data.get("issues", []), raw=raw[:2000])
    return data


# ---------------------------------------------------------------- 工具执行 (带安全门)

def is_dangerous(command):
    return any(re.search(p, command, re.I) for p in DANGEROUS_PATTERNS)


def confirm(prompt):
    try:
        ans = input(prompt + " [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans in ("y", "yes")


def run_tool(cfg, action, command="", path="", content=""):
    """执行执行卡给出的动作, 返回观测文本."""
    if action == "answer":
        return content or ""
    if action == "write_file":
        p = Path(path)
        if not p.is_absolute():
            p = cfg.workdir / p
        if cfg.auto and not cfg.allow_any_path:
            try:
                p.resolve().relative_to(cfg.workdir.resolve())
            except ValueError:
                return f"拦截: --auto 模式下只允许写到工作目录 {cfg.workdir} 内, 请用 --allow-any-path 放行."
        if not cfg.auto and not confirm(f"写文件 {p} ({len(content)} 字)?"):
            return "用户拒绝写文件."
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content or "", encoding="utf-8")
        return f"已写入 {p} ({len(content or '')} 字)."
    if action == "run":
        if is_dangerous(command or ""):
            return f"拦截: 命令命中危险模式, 拒绝执行: {command}"
        if not cfg.auto and not confirm(f"执行命令: {command} ?"):
            return "用户拒绝执行命令."
        try:
            proc = subprocess.run(command, shell=True, capture_output=True, text=True,
                                  timeout=CMD_TIMEOUT, cwd=str(cfg.workdir))
            out = (proc.stdout or "") + (proc.stderr or "")
            return f"退出码 {proc.returncode}\n" + (out[:OBS_MAX_CHARS] or "(无输出)")
        except subprocess.TimeoutExpired:
            return f"超时: 命令超过 {CMD_TIMEOUT} 秒未结束, 已终止."
    return f"未知动作 {action}, 已跳过."


def execute_steps(cfg, plan):
    """按计划逐步调执行卡并执行动作, 返回每步结果."""
    results = []
    observations = []
    for step in plan.get("steps", []):
        ctx = ("任务目标: " + str(plan.get("goal", "")) + "\n"
               f"当前步骤: {step.get('id')} {step.get('title')}\n"
               f"建议工具: {step.get('tool', '')}\n建议: {step.get('hint', '')}\n"
               "此前各步观测:\n" + ("\n".join(observations) if observations else "(无)"))
        try:
            data, _ = chat_json(cfg.executor_url,
                                [{"role": "system", "content": EXECUTOR_SYSTEM},
                                 {"role": "user", "content": ctx}],
                                temperature=0.2, max_tokens=4096, timeout=cfg.timeout)
        except Exception as e:
            results.append({"id": step.get("id"), "title": step.get("title", ""),
                            "status": "blocked", "summary": f"执行卡调用失败: {e}",
                            "observation": ""})
            observations.append(f"步骤 {step.get('id')} 调用失败: {e}")
            continue
        action = data.get("action", "answer")
        obs = run_tool(cfg, action, data.get("command", ""), data.get("path", ""),
                       data.get("content", ""))
        status = data.get("status", "done")
        if "用户拒绝" in obs or obs.startswith("拦截"):
            status = "blocked"
        rec = {"id": step.get("id"), "title": step.get("title", ""), "status": status,
               "summary": data.get("summary", ""), "observation": obs}
        results.append(rec)
        observations.append(f"步骤 {step.get('id')} {status}: {rec['summary']} | {obs[:500]}")
        log(cfg, "step", **{k: (v if k != "observation" else v[:1000]) for k, v in rec.items()})
        print(f"  [{status}] 步骤 {rec['id']} {rec['title']}: {rec['summary']}")
    return results


# ---------------------------------------------------------------- 健康检查 / 报告 / 主流程

def health_check(cfg):
    print(f"路由器 v{VERSION} 健康检查")
    for name, url in (("思考卡 GPU1", cfg.thinker_url),
                      ("执行卡 GPU0", cfg.executor_url),
                      ("Jesse", cfg.jesse_url)):
        t0 = time.time()
        try:
            model = fetch_model(url, timeout=15)
            print(f"  [OK] {name} {url} 模型={model} 延迟={int((time.time() - t0) * 1000)}ms")
        except Exception as e:
            print(f"  [FAIL] {name} {url} 原因={str(e)[:150]}")
    print("提示: llama-server 会忽略请求里的 model 字段, 请确认各端口 bat 起的是对应模型.")


def write_report(cfg, task, route, plan, results, verdict):
    lines = [f"# 双卡路由器运行报告", "", f"- 任务: {task}", f"- 路线: {route}",
             f"- 思考卡: {cfg.thinker_url}", f"- 执行卡: {cfg.executor_url}", ""]
    if plan:
        lines += [f"## 计划: {plan.get('goal', '')}", ""]
        for s in plan.get("steps", []):
            lines.append(f"- {s.get('id')} {s.get('title', '')} ({s.get('tool', '')})")
        lines += ["", "## 验收标准", ""]
        lines += [f"- {a}" for a in plan.get("acceptance", [])]
        lines += ["", "## 执行结果", ""]
    for r in results:
        lines.append(f"- 步骤 {r['id']} {r['title']}: **{r['status']}** {r['summary']}")
    lines += ["", f"## 终审: {verdict.get('verdict', '-') if verdict else '-'}", ""]
    if verdict:
        lines.append(verdict.get("summary", ""))
        for issue in verdict.get("issues", []):
            lines.append(f"- 未通过: {issue}")
    cfg.report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="双卡思考-执行路由器")
    ap.add_argument("task", nargs="?", help="任务描述, 不填则交互输入")
    ap.add_argument("--task-file", help="从文件读任务")
    ap.add_argument("--check", action="store_true", help="只做健康检查")
    ap.add_argument("--auto", action="store_true", help="执行命令/写文件时不逐条确认")
    ap.add_argument("--allow-any-path", action="store_true", help="--auto 下也允许写工作目录之外")
    ap.add_argument("--direct", action="store_true", help="强制直发执行卡, 跳过思考卡")
    ap.add_argument("--plan", action="store_true", help="强制走思考卡出计划")
    ap.add_argument("--no-jesse", action="store_true", help="不用 Jesse, 用启发式分流")
    ap.add_argument("--max-rounds", type=int, default=MAX_VERIFY_ROUNDS, help="校验失败重跑轮数")
    ap.add_argument("--workdir", default="runs", help="工作目录与运行记录目录")
    args = ap.parse_args()

    cfg = Cfg(args)
    if args.check:
        health_check(cfg)
        return 0

    if args.task_file:
        task = Path(args.task_file).read_text(encoding="utf-8").strip()
    elif args.task:
        task = args.task
    else:
        task = input("任务: ").strip()
    if not task:
        print("任务为空, 退出.")
        return 1
    log(cfg, "task", task=task)
    print(f"任务: {task}")

    if args.direct:
        route, reason = "DIRECT", "命令行强制"
    elif args.plan:
        route, reason = "PLAN", "命令行强制"
    else:
        route, reason = triage(cfg, task)
    print(f"路线: {route} ({reason})")

    plan, results, verdict = None, [], None
    if route == "REJECT":
        print(f"已回绝: {reason}")
    elif route == "DIRECT":
        data, _ = chat_json(cfg.executor_url,
                            [{"role": "system", "content": EXECUTOR_SYSTEM},
                             {"role": "user", "content": "任务目标: " + task + "\n当前步骤: 直接完成任务"}],
                            temperature=0.2, max_tokens=4096, timeout=cfg.timeout)
        obs = run_tool(cfg, data.get("action", "answer"), data.get("command", ""),
                       data.get("path", ""), data.get("content", ""))
        results = [{"id": 1, "title": "直接执行", "status": data.get("status", "done"),
                    "summary": data.get("summary", ""), "observation": obs}]
        print(f"  [{results[0]['status']}] {results[0]['summary']}")
        if obs:
            print(obs[:1000])
    else:  # PLAN
        plan = thinker_plan(cfg, task)
        print(f"计划: {plan.get('goal', '')} ({len(plan.get('steps', []))} 步)")
        for s in plan.get("steps", []):
            print(f"  - {s.get('id')} {s.get('title', '')}")
        results = execute_steps(cfg, plan)
        verdict = thinker_verify(cfg, task, plan, results)
        print(f"终审: {verdict.get('verdict')}")
        rounds = 0
        while verdict.get("verdict") == "fail" and rounds < cfg.max_rounds:
            rounds += 1
            print(f"第 {rounds} 轮补救...")
            issues = "\n".join(f"- {i}" for i in verdict.get("issues", []))
            fix_plan = thinker_plan(cfg, task, extra_context=issues)
            fix_results = execute_steps(cfg, fix_plan)
            results += fix_results
            verdict = thinker_verify(cfg, task, fix_plan, results)
            print(f"终审: {verdict.get('verdict')}")

    write_report(cfg, task, route, plan, results, verdict)
    print(f"\n报告: {cfg.report_path}")
    print(f"Trace: {cfg.trace_path}")
    if verdict:
        print(f"\n{verdict.get('summary', '')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
