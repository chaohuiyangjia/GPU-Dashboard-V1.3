# -*- coding: utf-8 -*-
"""
把 V1.2 的历史账本并入 V1.3 账本 (只做一次, 之后靠 stats_v13.json 自己记)。

数据来源: V1.2 前端写在 localStorage 里的 gpu_monitor_daily_stats (46 天),
已导出成 v12_history.json 随程序一起带过来。

  * 只信「端口级」数字 (portTotals): 它按 llama-server 的计数器做增量, 与 /metrics 同源;
  * V1.2 的 gpuTotals 在 12-07 之后被前端重复累加污染 (单日几百亿 token), 一律不采用;
  * 端口 → 显卡: 5090→GPU0, 5091→GPU1, 5092→GPU2, 5093→GPU3
    (这套工作台用 CUDA_VISIBLE_DEVICES 绑卡, 端口号与卡号一一对应);
  * 峰谷比例按 V1.2 当天记录的比例还原, 没有记录就按 0.5 摊;
  * 缓存命中数 V1.2 从来没记过, 统一留 0 (前端显示 "--", 不编造);
  * 端口级也拿不到的日子, 才退回按卡数据 / 当天汇总, 汇总值同样要过合理性检查,
    明显是天文数字的直接跳过并记日志 —— 宁可缺一天, 也不写假数。

本模块不 import llm_monitor, 由调用方把后端模块传进来 (避免循环导入)。
"""

import json
import os
import sys

CAP_PRED = 3.0e9          # 单日/单端口生成量上限 (超过基本可以断定是异常累加)
CAP_PROMPT = 3.0e10       # 单日/单端口 prompt 上限
CAP_REQ = 3.0e6           # 单日请求次数上限
PORT_TO_GPU = {"5090": 0, "5091": 1, "5092": 2, "5093": 3}

_M = None                 # llm_monitor 模块 (由 import_once 注入)


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if f != f or f < 0:          # NaN / 负数
        return 0.0
    return f


def _row(pred, prompt, req, ratio):
    row = _M._new_row()
    row["pred"] = pred
    row["prompt"] = prompt
    row["req"] = req
    row["peak_pred"] = pred * ratio
    row["peak_prompt"] = prompt * ratio
    row["offpeak_pred"] = pred * (1.0 - ratio)
    row["offpeak_prompt"] = prompt * (1.0 - ratio)
    return row


def _candidates():
    """历史文件查找顺序: 数据目录 → 程序目录。"""
    out = []
    for d in (_M._DATA_DIR, _M.BASE_DIR):
        p = os.path.join(d, "v12_history.json")
        if os.path.isfile(p) and p not in out:
            out.append(p)
    return out


def load_history():
    for path in _candidates():
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            continue
        if isinstance(raw, dict) and isinstance(raw.get("days"), dict):
            return path, raw["days"]
        if isinstance(raw, dict) and raw and all(isinstance(v, dict) for v in raw.values()):
            return path, raw          # 也接受「直接是 date -> day」的老格式
    return None, {}


def _peak_ratio(day):
    """V1.2 当天记录的高峰占比 (比例不受数值膨胀影响, 所以还能用)."""
    pk = _num(day.get("peak_toks"))
    op = _num(day.get("offpeak_toks"))
    if pk + op <= 0:
        return 0.5
    return max(0.0, min(1.0, pk / (pk + op)))


def _from_ports(day, ratio):
    ports, gpus = {}, {}
    for pkey, pt in (day.get("portTotals") or {}).items():
        if not isinstance(pt, dict):
            continue
        port = str(pkey).lstrip("p")
        pred = _num(pt.get("pred"))
        prompt = _num(pt.get("prompt"))
        req = _num(pt.get("req"))
        if pred <= 0 and prompt <= 0 and req <= 0:
            continue
        if pred > CAP_PRED or prompt > CAP_PROMPT or req > CAP_REQ:
            return None               # 端口级也异常, 这一天不导入
        ports[port] = _row(pred, prompt, req, ratio)
        gi = PORT_TO_GPU.get(port)
        if gi is not None:
            gpus[str(gi)] = _row(pred, prompt, req, ratio)
    if not ports:
        return None
    return ports, gpus


def _from_gpus(day, ratio):
    """端口级没有数据时, 才退到按卡数据 (只接受看着正常的)."""
    gpus = {}
    for gkey, gt in (day.get("gpuTotals") or {}).items():
        if not isinstance(gt, dict):
            continue
        pred = _num(gt.get("pred"))
        prompt = _num(gt.get("prompt"))
        req = _num(gt.get("api_reqs"))
        if pred <= 0 and prompt <= 0:
            continue
        if pred > CAP_PRED / 10 or prompt > CAP_PROMPT / 10:
            return None
        gpus[str(gkey).lstrip("g")] = _row(pred, prompt, req, ratio)
    if not gpus:
        return None
    return gpus


def _ports_from_gpus(gpus, existing):
    """按卡数据倒推回端口行, 让「端口合计」和「按卡明细」对得上 (端口号 = 5090 + 卡号)."""
    out = dict(existing or {})
    for gkey, row in gpus.items():
        port = str(5090 + int(gkey))
        prow = out.get(port) or _M._new_row()
        prow["pred"] += row["pred"]
        prow["prompt"] += row["prompt"]
        prow["peak_pred"] += row["peak_pred"]
        prow["peak_prompt"] += row["peak_prompt"]
        prow["offpeak_pred"] += row["offpeak_pred"]
        prow["offpeak_prompt"] += row["offpeak_prompt"]
        if not prow["req"]:
            prow["req"] = row["req"]
        out[port] = prow
    return out


def _from_day(day, ratio):
    pred = _num(day.get("total_toks"))
    prompt = _num(day.get("total_prompt"))
    req = _num(day.get("api_reqs"))
    if pred <= 0 and prompt <= 0:
        return None
    if pred > CAP_PRED / 10 or prompt > CAP_PROMPT / 10:
        return None
    # 收进一个「历史汇总」伪端口, 不硬拆到具体卡上
    return {"legacy": _row(pred, prompt, req, ratio)}, {}


def plan(history_days):
    """把 V1.2 的 46 天翻成 V1.3 账本节点, 同时报告跳过了什么。"""
    days, skipped = {}, []
    for date_key in sorted(history_days):
        day = history_days[date_key]
        if not isinstance(day, dict):
            continue
        ratio = _peak_ratio(day)
        built = _from_ports(day, ratio)
        if built:
            ports, gpus = built
            token_sum = sum(float(r["pred"]) + float(r["prompt"]) for r in ports.values())
            if token_sum <= 0:
                # 端口行只有请求数、没有 token (V1.2 那天按卡记的), 转用按卡数据,
                # 再按「端口号 = 5090 + 卡号」补回端口行
                gpu_only = _from_gpus(day, ratio)
                if gpu_only:
                    gpus = gpu_only
                    ports = _ports_from_gpus(gpus, ports)
        else:
            gpu_only = _from_gpus(day, ratio)
            if gpu_only:
                ports, gpus = _ports_from_gpus(gpu_only, {}), gpu_only
            else:
                ports, gpus = _from_day(day, ratio) or ({}, {})
        if not ports and not gpus:
            skipped.append(date_key)
            continue
        names = {}
        for gkey, gname in (day.get("gpuNames") or {}).items():
            if gname:
                names[str(gkey).lstrip("g")] = str(gname)
        days[date_key] = {
            "ports": ports,
            "gpus": gpus,
            "gpu_names": names,
            "samples": 0,
            "legacy": {"from": "V1.2", "date": date_key},
        }
    return days, skipped


def _merge_today(engine, incoming):
    """今天的量 V1.2 也记过 (从 0 点开始), V1.3 是从面板启动那刻开始的。

    V1.2 记的是「0 点 → 它最后一次采样」, V1.3 记的是「面板启动 → 现在」,
    两段最多重叠几分钟 (V1.2 停止和 V1.3 启动之间的空档), 所以把 V1.2 今天的量
    整份补记进来, 比只补差额更接近真实 —— 差额法会把面板启动前那几小时全丢掉。
    """
    today = _M._bj_key()
    cur = (engine.days.get(today) or {}).get("ports") or {}
    added = 0.0
    with engine.lock:
        day = engine._day(today)
        for port, row in (incoming.get("ports") or {}).items():
            old = cur.get(port) or {}
            dpred = float(row["pred"])
            dprompt = float(row["prompt"])
            dreq = float(row["req"])
            if dpred <= 0 and dprompt <= 0:
                continue
            tgt = day["ports"].setdefault(port, _M._new_row())
            if dpred > 0:
                tgt["pred"] += dpred
                tgt["peak_pred"] += row["peak_pred"]
                tgt["offpeak_pred"] += row["offpeak_pred"]
                added += dpred
            if dprompt > 0:
                tgt["prompt"] += dprompt
                tgt["peak_prompt"] += row["peak_prompt"]
                tgt["offpeak_prompt"] += row["offpeak_prompt"]
            if dreq > 0:
                tgt["req"] += dreq
            gi = PORT_TO_GPU.get(port)
            if gi is not None and dpred > 0:
                grow = day["gpus"].setdefault(str(gi), _M._new_row())
                grow["pred"] += dpred
                grow["prompt"] += max(0.0, dprompt)
                grow["peak_pred"] += row["peak_pred"]
                grow["offpeak_pred"] += row["offpeak_pred"]
                grow["peak_prompt"] += row["peak_prompt"]
                grow["offpeak_prompt"] += row["offpeak_prompt"]
                grow["req"] += max(0.0, dreq)
        for gkey, gname in (incoming.get("gpu_names") or {}).items():
            day["gpu_names"].setdefault(str(gkey), gname)
        if added > 0:
            day["legacy_today"] = {"from": "V1.2", "added_pred": round(added, 1)}
            engine.dirty = True
    return added


def _exe_path():
    """当前进程的真正 EXE 路径.

    Nuitka 单文件版里 sys.executable 可能指向临时解包目录里的副本,
    用 GetModuleFileNameW 拿到的才是用户双击那个 .exe, 顺着它找 V1.2 最稳。
    """
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(2048)
        n = ctypes.windll.kernel32.GetModuleFileNameW(None, buf, 2048)
        if n:
            return buf.value
    except Exception:
        pass
    try:
        return os.path.abspath(sys.executable)
    except Exception:
        return ""


def _find_v12_persist():
    """找 V1.2 的 token_persist.json (它后端每天写的「端口级」当日累计).

    源码运行时在项目目录旁边; EXE 运行时 __file__ 在临时解包目录里,
    所以要顺着 EXE 自己的目录往旁边找。
    """
    cands = []
    env = os.environ.get("GPU_PANEL_V12_DIR")
    if env:
        cands.append(os.path.join(env, "token_persist.json"))
    roots = []
    try:
        # 从真正的 EXE 所在目录往上找 3 层:
        # V1.2 无论和 EXE 同级、在上一级 (dist 的上级) 还是在项目根目录, 都能命中。
        d = os.path.dirname(_exe_path())
        for _ in range(4):
            if d and d not in roots:
                roots.append(d)
            nd = os.path.dirname(d)
            if nd == d:
                break
            d = nd
    except Exception:
        pass
    try:
        roots.append(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    try:
        roots.append(os.getcwd())
    except Exception:
        pass
    for root in roots:
        cands.append(os.path.join(root, "GPU显卡仪表盘V1.2", "token_persist.json"))
        cands.append(os.path.join(root, "token_persist.json"))
        # 同级目录 (root 本身就叫 GPU显卡仪表盘V1.3 时, V1.2 在它旁边)
        parent = os.path.dirname(root)
        if parent:
            cands.append(os.path.join(parent, "GPU显卡仪表盘V1.2", "token_persist.json"))
            cands.append(os.path.join(parent, "token_persist.json"))
    for path in cands:
        try:
            if os.path.isfile(path):
                return path
        except OSError:
            continue
    return None


def reconcile_today(engine, api, log=None):
    """把「V1.2 后端今天记的端口级累计」和 V1.3 自己的今日累计对账, 取较大者.

    两个面板都在按 llama-server 的计数器做增量, 谁观察的时段更长谁更全:
    V1.3 可能中途重启过、漏掉一段, V1.2 可能更早就在看。
    所以只做「向上补齐」(floor), 永远不会把已有的数字改小, 也不会重复累加。
    """
    path = _find_v12_persist()
    if not path:
        return {"status": "skipped", "reason": "找不到 V1.2 的 token_persist.json"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        return {"status": "skipped", "reason": "读取失败: %s" % exc}
    daily = data.get("_daily") or {}
    today = api._bj_key()
    if daily.get("date") != today:
        return {"status": "skipped", "reason": "V1.2 账本不是今天的 (%s)" % daily.get("date")}
    ports = daily.get("ports") or {}
    if not isinstance(ports, dict) or not ports:
        return {"status": "skipped", "reason": "V1.2 今天没有端口数据"}

    raised = {}
    with engine.lock:
        day = engine._day(today)
        for pkey, row in ports.items():
            if not isinstance(row, dict) or not str(pkey).startswith("p"):
                continue
            port = str(pkey)[1:]
            if not port.isdigit():
                continue
            cur = day["ports"].setdefault(port, api._new_row())
            for field in ("pred", "prompt"):
                try:
                    v12_val = float(row.get(field) or 0.0)
                except (TypeError, ValueError):
                    continue
                diff = v12_val - float(cur.get(field) or 0.0)
                if diff <= 1:
                    continue
                peak = api._is_peak_now()
                cur[field] += diff
                cur["peak_" + field if peak else "offpeak_" + field] += diff
                gi = api.PORT_TO_GPU.get(int(port))
                if gi is not None:
                    grow = day["gpus"].setdefault(str(gi), api._new_row())
                    before = grow[field]
                    grow[field] = max(before, cur[field])
                    grow["peak_" + field if peak else "offpeak_" + field] += (grow[field] - before)
                raised.setdefault(port, {})[field] = round(diff, 1)
            try:
                v12_req = float(row.get("req") or 0.0)
            except (TypeError, ValueError):
                v12_req = 0.0
            if v12_req > float(cur.get("req") or 0.0) + 1:
                d = v12_req - float(cur.get("req") or 0.0)
                cur["req"] = v12_req
                gi = api.PORT_TO_GPU.get(int(port))
                if gi is not None:
                    grow = day["gpus"].setdefault(str(gi), api._new_row())
                    grow["req"] = max(float(grow.get("req") or 0.0), v12_req)
                raised.setdefault(port, {})["req"] = round(d, 1)
        if raised:
            engine.dirty = True
            engine.save(force=True)
    if raised and log:
        for port, fields in raised.items():
            log("[对账] 端口 %s 按 V1.2 当日记录补齐: %s" % (port, fields), "36")
    return {"status": "ok", "path": path, "raised": raised}


def import_once(engine, api, force=False):
    """把 V1.2 历史并入账本; 成功一次之后不再重复执行。"""
    global _M
    _M = api
    if os.environ.get("GPU_PANEL_NO_MIGRATE") == "1":
        return {"status": "skipped", "reason": "GPU_PANEL_NO_MIGRATE=1"}
    done = (engine.migrated or {}).get("v12")
    if done and not force:
        return {"status": "skipped", "reason": "已经导入过", "days": done.get("days")}
    path, history = load_history()
    if not history:
        return {"status": "skipped", "reason": "没有找到 v12_history.json"}
    incoming, skipped = plan(history)
    today = _M._bj_key()
    past = {k: v for k, v in incoming.items() if k < today}
    added_today = _merge_today(engine, incoming.get(today) or {})

    with engine.lock:
        new_days = 0
        for key, day in past.items():
            if key in engine.days:
                continue          # V1.3 自己已经记过这一天 (真实观测优先), 不覆盖
            engine.days[key] = day
            new_days += 1
        engine.migrated["v12"] = {
            "time": _M._bj_iso(),
            "source": path,
            "days": new_days,
            "skipped": skipped,
            "today_added": round(added_today, 1),
        }
        engine.dirty = True
        engine.save(force=True)
    return {"status": "ok", "days": new_days, "skipped": skipped,
            "today_added": round(added_today, 1), "source": path}