#!/usr/bin/env python3
"""余额 / 可用性体检（只读，0 费用，绝不建单）。

## 为什么要有这个脚本

2026-12-05 出过一次事故：同事为了“查余额”，发了一个
`POST /v1/videos {"model":"Seedance-2.0-pro","duration":999}` 的探针——
它撞的是 **Seedance 通道**，给出的 ¥762.72 是那个账户的钱，与 minimax 无关；
更糟的是同一个人在 flat 计费的渠道上再探一次时，999 秒被服务端回落成 4 秒
**真的建了单，扣了 ¥3.50**。

所以本脚本立三条硬规矩：

1. **只发 GET**。不 POST /v1/videos，任何参数都不发。没有建单可能，就没有扣费可能。
2. **只认 minimax 系**。所有判断都围绕 `--model`（默认 common.FIXED_MODEL），
   绝不拿别的通道的报错数字来推断 minimax 的余额。
3. **区分“余额不足”和“上游业务错误”**。402+quota_error 才是钱的问题；
   400/502 里出现“来源都不支持 N 秒”“模型未在任何渠道中配置”之类，是别的毛病，
   换成钱不够去充值只会白花钱。

## 用法

    # 1) 看这款模型现在能不能用、多少钱、平台认不认
    python scripts/balance_check.py --sku KF96467710

    # 2) 项目里最近一条任务的真实状态（能查到 200 = 账户没被余额门槛拦住）
    python scripts/balance_check.py --sku KF96467710 --last-task

    # 3) 把别人发来的报错原文丢进来，让它判到底是不是余额问题
    python scripts/balance_check.py --classify err.json
    python scripts/balance_check.py --classify err.txt

结果同时写 `<项目>/_check/<款号>/balance/<时间戳>.json`（或 --out 指定）。
控制台刻意只用 ASCII，中文细节在 json 里——Windows 中文终端打不出 UTF-8。

退出码：0 = minimax 没毛病（含“这条报错其实是别家的账”）；2 = 真余额不足 / 密钥被拒，
需要充值或换 key；1 = 别的毛病（模型名错、模型下架、判不出来）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

API = "https://apis.aimaxhug.cloud"
MODELS_PATH = "/v1/videos/models"

# 判定结论（写进 json，也映射成控制台的一行英文）
VERDICT = {
    "OK": "account is fine: query went through, balance gate not triggered",
    "REAL_QUOTA_BLOCK": "REAL balance problem on the minimax account: top up, nothing else",
    "OTHER_CHANNEL_QUOTA": "quota error from ANOTHER channel - proves nothing about minimax",
    "UPSTREAM_BUSINESS_ERROR": "upstream business error (duration/channel/model), NOT a balance issue",
    "MODEL_NOT_CONFIGURED": "model name is wrong / not bound to any channel - fix the model string",
    "MODEL_UNAVAILABLE": "this minimax model is not in the platform catalog right now",
    "AUTH_ERROR": "API key rejected (401) - wrong key, not a balance issue",
    "ACCESS_DENIED": "403 denied - not balance (balance is 402); needs the raw message to tell key scope vs channel vs request",
    "NETWORK_BLOCKED": "403/502 served as HTML = proxy/WAF blocked it, not the platform API",
    "UNKNOWN": "cannot classify - paste the FULL raw response, not a summary",
}

MINIMAX_MARK = re.compile(r"minimax", re.I)
QUOTA_MARK = re.compile(r"余额不足|quota_error|insufficient|balance", re.I)
CHANNEL_MARK = re.compile(r"来源都不支持|渠道|channel|不支持\s*\d+\s*秒|unsupported", re.I)
MODEL_MARK = re.compile(r"模型.{0,20}(未在任何渠道|没有配置|未配置|不存在|无效)"
                        r"|未在任何渠道|not configured|unpublished|model not found", re.I)
AUTH_MARK = re.compile(r"API\s*Key\s*无效|无效.{0,6}[Kk]ey|invalid.{0,10}key|unauthorized"
                       r"|鉴权失败|密钥无效", re.I)

# 非 minimax 的已知厂商/模型名（小写）。报文里出现任何一个，这条 402 就不能算 minimax 的账。
OTHER_VENDORS = ("seedance", "doubao", "omni", "veo", "grok", "muse", "kling", "runway", "sora")
_MODEL_IN_TEXT = (
    re.compile(r'["\']?model["\']?\s*[:=]\s*["\']?([A-Za-z0-9._\-]+)', re.I),
    re.compile(r"本次模型\s*([A-Za-z0-9._\-]+)"),
    re.compile(r"模型\s*([A-Za-z0-9._\-]+)"),
    re.compile(r"\b((?:Seedance|seedance|minimax|omni|veo|grok|muse)[A-Za-z0-9._\-]*)"),
)


def model_from_text(text: str) -> str | None:
    """报文里没有顶层 model 时，从正文把模型名抠出来。

    必须做这一步：同事那份 402 的 model 只出现在中文句子里
    （`本次模型 Seedance-2.0-pro 所需 ¥899.10`），顶层没有 model 键。
    不抠出来的话，一条 Seedance 的余额报错就会被当成 minimax 没钱。
    """
    for pat in _MODEL_IN_TEXT:
        m = pat.search(text or "")
        if m:
            name = m.group(1).strip(".,;:'\"")
            if len(name) >= 4:
                return name
    return None


# ---------------------------------------------------------------- HTTP（只读）
def _client(timeout: int = 30):
    import httpx
    return httpx.Client(trust_env=True, timeout=timeout, follow_redirects=True)


def get_json(path: str, key: str) -> tuple[int, dict | list | None, str]:
    """只允许 GET。返回 (http, parsed, raw_snippet)。"""
    if not path.startswith("/"):
        raise SystemExit(f"内部错误：只允许相对 GET 路径，收到 {path!r}")
    url = API + path
    headers = {"Authorization": f"Bearer {key}"}
    try:
        with _client() as c:
            r = c.get(url, headers=headers)
            raw = r.text
            try:
                body = r.json()
            except ValueError:
                body = None
            return r.status_code, body, raw[:600]
    except Exception as exc:  # noqa: BLE001
        return 0, None, f"transport error: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- 分类
def classify(http: int | None, body, raw: str = "", model: str | None = None) -> tuple[str, str]:
    """把一个响应/报错判成 8 种结论之一，返回 (code, 中文说明)。"""
    text = raw or ""
    if isinstance(body, (dict, list)):
        text = json.dumps(body, ensure_ascii=False)
    blob = text

    used_model = model
    if isinstance(body, dict):
        used_model = used_model or body.get("model")
        err = body.get("error")
        if isinstance(err, dict):
            used_model = used_model or err.get("model")
            blob = json.dumps(err, ensure_ascii=False) + " " + text
        for k in ("message", "msg", "detail"):
            if body.get(k):
                blob += " " + str(body[k])

    # 顶层没 model 就从正文抠（同事那份 Seedance 402 就属于这种）
    if not used_model:
        used_model = model_from_text(blob)
    # 正文里点名了别的厂商，也算“不是 minimax 的账”
    other_vendor = next((v for v in OTHER_VENDORS
                         if re.search(rf"\b{v}", blob, re.I)), None)
    is_minimax = bool(used_model and MINIMAX_MARK.search(str(used_model)))
    if not is_minimax and MINIMAX_MARK.search(blob) and not other_vendor:
        is_minimax = True

    if http == 401 or AUTH_MARK.search(blob):
        return "AUTH_ERROR", "API Key 被拒（401）。这是密钥问题，不是余额。"
    if re.search(r"<!DOCTYPE|<html|<title|Access Denied|Bad Gateway", blob, re.I):
        return ("NETWORK_BLOCKED",
                "报文是 HTML 拦截页（不是平台 JSON）。这是公司代理 / 防火墙 / WAF 把请求挡了，"
                "跟余额、密钥、模型都无关。换手机热点试，或让 IT 放行 "
                "POST https://apis.aimaxhug.cloud 与 https://base-api.aimaxhug.com。")
    if http == 403:
        # 403 绝不是余额：余额不足平台给的是 402。403 是「拒绝访问」，得看 message 才能定位。
        if AUTH_MARK.search(blob):
            return "AUTH_ERROR", "403 且报文提到 key 无效：密钥问题，不是余额。"
        return ("ACCESS_DENIED",
                "403 与余额无关（余额不足是 402）。403 = 拒绝访问，可能是："
                "① 这把密钥没有该模型/该接口的权限；"
                "② 渠道未对当前账号授权；"
                "③ 请求体触发风控/参数被拒。"
                "必须看原始报文里的 message 才能定，别按「渠道整体故障」处理。")
    if http == 402 or QUOTA_MARK.search(blob):
        # 402 也分是谁的钱：报文里的模型不是 minimax，就不能拿来判 minimax
        if not is_minimax and (used_model or other_vendor):
            who = used_model or other_vendor
            return ("OTHER_CHANNEL_QUOTA",
                    f"这是 **{who}** 这个通道的余额报错，与 minimax 无关。"
                    f"不能拿它的数字判断 minimax 还剩多少。")
        if is_minimax:
            return ("REAL_QUOTA_BLOCK",
                    "minimax 通道确实报了余额不足（402 / quota_error）。充值即可，换密钥无用。")
        return ("OTHER_CHANNEL_QUOTA",
                "这条 402 里没出现 minimax，无法证明是 minimax 的余额；"
                "按别的通道处理，别据此给 minimax 充值。")
    if MODEL_MARK.search(blob):
        return ("MODEL_NOT_CONFIGURED",
                "模型名不对或没绑渠道。检查 model 字符串，不要改去别的模型。")
    if CHANNEL_MARK.search(blob) or http in (400, 422, 502):
        return ("UPSTREAM_BUSINESS_ERROR",
                "上游业务错误（时长/参数/渠道）。不是余额问题，充值解决不了。")
    if http and 200 <= http < 300:
        return "OK", "请求成功。账户可用，余额门槛没有触发。"
    return "UNKNOWN", "判不出来。请把完整原始报文（不是转述）贴出来。"


# ---------------------------------------------------------------- 模型清单
def check_model(key: str, model: str) -> dict:
    http, body, raw = get_json(MODELS_PATH, key)
    out = {"http": http, "model": model, "present": False}
    if http != 200 or not isinstance(body, dict):
        out["error"] = raw
        out["classify"] = classify(http, body, raw)[0]
        return out

    item = body.get(model)
    out["catalog_models"] = sorted(body.keys())
    out["minimax_models"] = [k for k in body if MINIMAX_MARK.search(k)]
    if not item:
        out["classify"] = "MODEL_UNAVAILABLE"
        return out

    out["present"] = True
    ch = item.get("default_channel")
    detail = (item.get("channel_details") or {}).get(ch, {})
    im = detail.get("internal_model") or {}
    out.update({
        "channel": ch,
        "channel_name": detail.get("name"),
        "billing_mode": im.get("billing_mode"),
        "price_per_second_cny": im.get("price_per_second_cny"),
        "supported_durations": im.get("supported_durations"),
        "supported_ratios": im.get("supported_ratios"),
        "max_images": im.get("max_images"),
        "max_reference_audios": im.get("max_reference_audios"),
        "classify": "OK",
    })
    price = im.get("price_per_second_cny")
    if price:
        out["cost_10s_cny"] = round(float(price) * 10, 4)
    return out


# ---------------------------------------------------------------- 最近任务
def latest_task_id(root: Path, sku: str) -> str | None:
    """从任务记录里找最近一条有 task_id 的（只读，用于 GET 探活）。"""
    d = root / ".minimax_bridge" / "tasks" / sku
    best: tuple[float, str] | None = None
    if d.is_dir():
        for p in d.glob("*.json"):
            try:
                rec = json.loads(p.read_text(encoding="utf-8-sig"))
            except ValueError:
                continue
            tid = rec.get("task_id")
            if isinstance(tid, str) and tid.startswith("task_"):
                ts = p.stat().st_mtime
                if best is None or ts > best[0]:
                    best = (ts, tid)
    return best[1] if best else None


def check_last_task(key: str, model: str, task_id: str) -> dict:
    http, body, raw = get_json(f"/v1/videos/{model}/{task_id}", key)
    code, msg = classify(http, body, raw, model=model)
    return {"task_id": task_id, "query_path": f"/v1/videos/{model}/{task_id}",
            "http": http, "status": (body or {}).get("status") if isinstance(body, dict) else None,
            "classify": code, "message": msg, "raw": raw}


# ---------------------------------------------------------------- 报错判读
def classify_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    body = None
    http = None
    try:
        body = json.loads(text)
    except ValueError:
        m = re.search(r"HTTP[/\s]*(\d{3})|\b(4\d{2}|5\d{2})\b", text)
        if m:
            http = int(m.group(1) or m.group(2))
    code, msg = classify(http, body, text)
    model = None
    if isinstance(body, dict):
        model = body.get("model")
        if not model and isinstance(body.get("error"), dict):
            model = body["error"].get("model")
    return {"file": str(path), "http": http, "model_in_payload": model,
            "classify": code, "message": msg}


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description="余额 / 可用性体检（只读，0 费用）")
    ap.add_argument("--sku", help="款号（决定报告落点与最近任务）")
    ap.add_argument("--project")
    ap.add_argument("--model", default=common.FIXED_MODEL,
                    help=f"固定为 {common.FIXED_MODEL}；本参数仅为显式确认，可填但只接受固定值")
    ap.add_argument("--last-task", action="store_true", help="额外查本项目最近一条任务（只读）")
    ap.add_argument("--classify", metavar="FILE", help="判读一个报错文件（json 或原文 txt）")
    ap.add_argument("--out", help="输出目录（默认 <项目>/_check/<款号>/balance）")
    ap.add_argument("--json", action="store_true", help="只打印 json")
    args = ap.parse_args()

    print("READ-ONLY: this script never POSTs /v1/videos (no task, no charge).")

    # 模型硬锁：连查余额都不许换成别的模型
    if args.model != common.FIXED_MODEL:
        raise SystemExit(f"[model lock] --model must be {common.FIXED_MODEL}, got {args.model!r}.\n"
                         f"  this project uses minimax only; no fallback, no other vendor.")

    # 纯判读模式不需要项目和 key
    if args.classify:
        res = classify_file(Path(args.classify))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=1))
        else:
            print(f"VERDICT: {res['classify']}")
            print(f"  {VERDICT[res['classify']]}")
            print(f"  detail: {res['message']}")
            if res.get("model_in_payload"):
                print(f"  model in payload: {res['model_in_payload']}")
        # 0 = minimax 没毛病（含“这条报错其实是别家的账”）；2 = 真余额不足；1 = 别的毛病
        if res["classify"] in {"OK", "OTHER_CHANNEL_QUOTA"}:
            return 0
        if res["classify"] in {"REAL_QUOTA_BLOCK", "AUTH_ERROR"}:
            return 2
        return 1

    root = common.find_project(args.project)
    key = common.api_key(root)

    report: dict = {
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sku": args.sku,
        "fixed_model": common.FIXED_MODEL,
        "post_sent": False,
        "model": check_model(key, common.FIXED_MODEL),
    }
    if args.last_task:
        if not args.sku:
            raise SystemExit("--last-task 需要 --sku")
        tid = latest_task_id(root, args.sku)
        report["last_task"] = (check_last_task(key, common.FIXED_MODEL, tid) if tid
                               else {"task_id": None, "classify": "UNKNOWN",
                                     "message": "本项目该款没有带 task_id 的记录"})

    if not args.json:
        m = report["model"]
        print(f"\nmodel catalog  HTTP {m.get('http')}")
        if m.get("present"):
            print(f"  {common.FIXED_MODEL}  channel={m.get('channel')} ({m.get('channel_name')})")
            print(f"  billing={m.get('billing_mode')}  CNY {m.get('price_per_second_cny')}/s  "
                  f"10s = CNY {m.get('cost_10s_cny')}")
            print(f"  durations={m.get('supported_durations')}")
            print(f"  ratios={m.get('supported_ratios')}  max_images={m.get('max_images')}")
            print(f"  VERDICT: OK  (model is online in the platform catalog)")
        else:
            print(f"  VERDICT: {m.get('classify')}  {VERDICT.get(m.get('classify', 'UNKNOWN'))}")
            if m.get("minimax_models"):
                print(f"  minimax models still online: {m['minimax_models']}")

        lt = report.get("last_task")
        if lt:
            print(f"\nlast task      {lt.get('task_id')}")
            print(f"  GET {lt.get('query_path')}  HTTP {lt.get('http')}  status={lt.get('status')}")
            print(f"  VERDICT: {lt.get('classify')}")
            print(f"    {VERDICT.get(lt.get('classify', 'UNKNOWN'))}")
            print(f"    {lt.get('message')}")
            print("  note: a 200 here means the balance gate did NOT block you; if you saw a 402")
            print("        earlier it was either transient or from another channel's model.")

        print("\nhow to read this:")
        print("  - balance itself has NO public read endpoint (/v1/aimax/balance is admin-only, 401).")
        print("  - the only safe signals are: (a) this model catalog GET, (b) a query GET on an")
        print("    existing task. A 402 on THOSE is a real minimax balance block.")
        print("  - the duration=999 probe is BANNED: it blames the wrong channel and can create")
        print("    a real task on flat-billing channels (cost 3.50 CNY on 2026-12-05).")

    out_dir = Path(args.out) if args.out else (
        root / "_check" / (args.sku or "shared") / "balance")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_p = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    out_p.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(f"\nreport: {out_p}")

    codes = {report["model"].get("classify", "UNKNOWN")}
    if report.get("last_task"):
        codes.add(report["last_task"].get("classify", "UNKNOWN"))
    if codes & {"REAL_QUOTA_BLOCK", "AUTH_ERROR"}:
        return 2
    if codes & {"MODEL_NOT_CONFIGURED", "MODEL_UNAVAILABLE", "UNKNOWN", "ACCESS_DENIED",
                "UPSTREAM_BUSINESS_ERROR", "NETWORK_BLOCKED"}:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
