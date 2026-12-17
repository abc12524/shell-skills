# skill: polymarket
# description: Polymarket 预测市场数据：搜索/热门/市场/事件/价格/盘口/历史/成交
# status: enable
# note: 只读公开 API，无需密钥，需联网；国内直连 gamma-api 可能被阻断。价格即概率(0-1)；history 用 conditionId，price/book 用 clobTokenIds；不支持下单。
# usage:
#   arguments.action  = search | trending | market | event | price | book | history | trades
#   search:  arguments.query = 关键词（必填）
#   trending: arguments.limit = 1-100，默认 10
#   market:  arguments.slug = 市场 slug（必填，可从 search/trending 结果取）
#   event:   arguments.slug = 事件 slug（必填）
#   price:   arguments.token_id = clobTokenId（必填，字符串）
#   book:    arguments.token_id = clobTokenId（必填）
#   history: arguments.condition_id = 市场 conditionId（必填；也可改传 token_id）
#            arguments.token_id = clobTokenId（可选，替代 condition_id，直连 CLOB）
#            arguments.interval = 1m|5m|15m|1h|6h|1d|1w|all|max，默认 all
#            arguments.fidelity = 采样粒度(分钟)，默认 50
#            注：CLOB prices-history 现只认 token id，只给 conditionId 时自动反查 token 重试
#   trades:  arguments.limit = 1-500，默认 10；arguments.market = 可选 conditionId
#   返回: result.text 为原始脚本渲染文本；另有结构化字段（events/market/book/points...）
#   示例: {"action": "search", "query": "bitcoin"}
#   示例: {"action": "trending", "limit": 3}
#   示例: {"action": "market", "slug": "will-bitcoin-hit-100k-by-december-31"}
#   示例: {"action": "history", "condition_id": "0xabc...", "interval": "1d", "fidelity": 60}
"""Polymarket skill（由原 CLI 脚本 scripts/polymarket.py 按 script-skill 规范封装）。

做法：
  * polymarket.py 原样复制到本目录，不改一行；本文件 importlib 按路径加载它；
  * 原脚本四处 print + sys.exit 的错误处理方式不适用于 skill，故：
      - 用 contextlib.redirect_stdout 捕获 cmd_* 的输出文本 → result.text；
      - 用自实现的 _fetch 替换 pm._get（原版出错即 sys.exit），统一抛 PMError；
      - 借用 pm 的 _parse_json_field 解析双重编码字段，从同一份响应构造结构化数据，
        不重复请求、不重写渲染逻辑；
  * import 期零副作用（不发请求、不写文件、不跑 CLI 主流程）。
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

try:  # android-agent / kelivo-agent：技能目录部署了 _envelope.py
    from _envelope import ok, error
except ImportError:  # shell-tool：使用 core.tools.envelope
    from core.tools.envelope import ok, error

TIMEOUT = 20
_HERE = os.path.dirname(os.path.abspath(__file__))
# 原生脚本随本 skill 一起分发；部分部署会把辅助模块改名为 _polymarket.py，故两种都认。
MODULE_CANDIDATES = ("_polymarket.py", "polymarket.py")
MODULE_PATH = next(
    (os.path.join(_HERE, n) for n in MODULE_CANDIDATES if os.path.exists(os.path.join(_HERE, n))),
    os.path.join(_HERE, MODULE_CANDIDATES[0]),
)

ACTIONS = ("search", "trending", "market", "event", "price", "book", "history", "trades")
INTERVALS = ("1m", "5m", "15m", "1h", "6h", "1d", "1w", "all", "max")

TRENDING_RANGE = (1, 100)
TRADES_RANGE = (1, 500)
FIDELITY_RANGE = (1, 10000)
SEARCH_EVENTS = 10     # 与原脚本 cmd_search 的打印上限一致
SEARCH_MARKETS = 5     # 与原脚本一致
TREND_MARKETS = 3      # 与原脚本一致
BOOK_DEPTH = 10        # 与原脚本一致
HISTORY_POINTS = 200   # 结构化返回的曲线点数上限（text 不受限）

_LOCAL = threading.local()


class PMError(Exception):
    """可控错误：message 面向用户，code 为稳定短标识（bad_request / network_error / not_found）。"""

    def __init__(self, message, code="bad_request"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 模块加载

def _load_module():
    """按文件路径加载同目录的 polymarket.py（避免依赖 sys.path 顺序/同名冲突）。"""
    spec = importlib.util.spec_from_file_location("polymarket_cli", MODULE_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - 文件缺失时的兜底
        raise PMError(f"找不到原生脚本: {MODULE_PATH}", "io_error")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pm = _load_module()


# ---------------------------------------------------------------- 网络层

def _fetch(url):
    """GET JSON。任何网络/协议失败统一抛 PMError(network_error)，替换原生 sys.exit 行为。"""
    req = urllib.request.Request(url, headers={"User-Agent": "hermes-agent/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):
            detail = e.read().decode("utf-8", "replace")[:200]
        raise PMError(f"HTTP {e.code} {e.reason} {detail}".strip(), "network_error")
    except urllib.error.URLError as e:
        raise PMError(f"连接 Polymarket 失败: {e.reason}", "network_error")
    except (TimeoutError, OSError) as e:
        raise PMError(f"请求异常: {e}", "network_error")

    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        raise PMError(f"响应不是合法 JSON（前 120 字）: {raw[:120]}", "network_error")


def _capture_get(url):
    """替换 pm._get：请求 + 记录响应（供本文件构造结构化数据）。"""
    data = _fetch(url)
    _LOCAL.payloads.append(data)
    return data


# ---------------------------------------------------------------- 工具

def _num(val):
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _pct(val):
    num = _num(val)
    return None if num is None else round(num * 100, 1)


def _parse_field(val):
    """复用原脚本对 outcomePrices / outcomes / clobTokenIds 双重编码的解析。"""
    return pm._parse_json_field(val)


def _market_summary(m):
    """把 Gamma 的一个 market 压成结构化 dict（渲染仍由原脚本负责）。"""
    outcomes = _parse_field(m.get("outcomes", "[]"))
    prices = _parse_field(m.get("outcomePrices", "[]"))
    tokens = _parse_field(m.get("clobTokenIds", "[]"))
    if not isinstance(outcomes, list):
        outcomes = []
    if not isinstance(prices, list):
        prices = []
    if not isinstance(tokens, list):
        tokens = []

    legs = []
    for i, name in enumerate(outcomes):
        price = _num(prices[i]) if i < len(prices) else None
        legs.append({
            "name": name,
            "price": price,
            "pct": _pct(prices[i]) if i < len(prices) else None,
            "tokenId": tokens[i] if i < len(tokens) else None,
        })

    return {
        "question": m.get("question"),
        "slug": m.get("slug"),
        "conditionId": m.get("conditionId"),
        "closed": bool(m.get("closed")),
        "active": bool(m.get("active", True)),
        "volume": _num(m.get("volume")),
        "liquidity": _num(m.get("liquidity")),
        "endDate": m.get("endDate"),
        "outcomes": legs,
        "clobTokenIds": [t for t in tokens if isinstance(t, str)],
    }


def _event_summary(evt, max_markets):
    markets = evt.get("markets") or []
    if not isinstance(markets, list):
        markets = []
    trimmed = markets[:max_markets] if max_markets else markets
    return {
        "title": evt.get("title"),
        "slug": evt.get("slug"),
        "volume": _num(evt.get("volume")),
        "liquidity": _num(evt.get("liquidity")),
        "closed": bool(evt.get("closed")),
        "endDate": evt.get("endDate"),
        "marketCount": len(markets),
        "markets": [_market_summary(m) for m in trimmed if isinstance(m, dict)],
    }


def _str_arg(a, key):
    val = a.get(key)
    if val is None:
        raise PMError(f"缺少必填参数 {key}", "bad_request")
    if not isinstance(val, str):
        val = str(val)
    val = val.strip()
    if not val:
        raise PMError(f"参数 {key} 不能为空", "bad_request")
    return val


def _int_arg(a, key, default, bounds):
    val = a.get(key, default)
    if val is None or val == "":
        val = default
    if isinstance(val, bool):
        raise PMError(f"参数 {key} 必须是整数", "bad_request")
    if isinstance(val, float):
        if not val.is_integer():
            raise PMError(f"参数 {key} 必须是整数", "bad_request")
        val = int(val)
    if isinstance(val, str):
        try:
            val = int(val.strip())
        except ValueError:
            raise PMError(f"参数 {key} 必须是整数，收到 {val!r}", "bad_request")
    if not isinstance(val, int):
        raise PMError(f"参数 {key} 必须是整数，收到 {type(val).__name__}", "bad_request")
    low, high = bounds
    if not low <= val <= high:
        raise PMError(f"参数 {key} 取值范围 {low}-{high}，收到 {val}", "bad_request")
    return val


def _run_cmd(fn, *args):
    """执行原脚本 cmd_*（它只 print），返回 (文本, 本次所有响应 payload)。"""
    _LOCAL.payloads = []
    pm._get = _capture_get
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            fn(*args)
    except PMError:
        raise
    except SystemExit as e:  # 原生脚本里残留的退出路径
        raise PMError(f"脚本异常退出（code={e.code}）", "network_error")
    except Exception as e:  # 解析/字段缺失等非预期异常，不伪装成网络错
        raise PMError(f"{type(e).__name__}: {e}", "bad_response")
    return buf.getvalue().strip(), _LOCAL.payloads


def _payload(payloads, index):
    return payloads[index] if len(payloads) > index else None


# ---------------------------------------------------------------- 各 action

def _do_search(a):
    query = _str_arg(a, "query")
    text, payloads = _run_cmd(pm.cmd_search, query)
    data = _payload(payloads, 0) or {}
    events = data.get("events") or []
    total = (data.get("pagination") or {}).get("totalResults", len(events))
    return {
        "query": query,
        "total": total,
        "events": [_event_summary(e, SEARCH_MARKETS) for e in events[:SEARCH_EVENTS] if isinstance(e, dict)],
        "eventsTruncated": max(0, len(events) - SEARCH_EVENTS),
    }, text


def _do_trending(a):
    limit = _int_arg(a, "limit", 10, TRENDING_RANGE)
    text, payloads = _run_cmd(pm.cmd_trending, limit)
    events = _payload(payloads, 0) or []
    if not isinstance(events, list):
        raise PMError("events 接口返回了非列表结构", "bad_response")
    return {
        "limit": limit,
        "events": [_event_summary(e, TREND_MARKETS) for e in events if isinstance(e, dict)],
    }, text


def _do_market(a):
    slug = _str_arg(a, "slug")
    text, payloads = _run_cmd(pm.cmd_market, slug)
    markets = _payload(payloads, 0) or []
    if not isinstance(markets, list) or not markets:
        raise PMError(f"没有找到 slug 为 {slug} 的市场", "not_found")
    return {"slug": slug, "market": _market_summary(markets[0])}, text


def _do_event(a):
    slug = _str_arg(a, "slug")
    text, payloads = _run_cmd(pm.cmd_event, slug)
    events = _payload(payloads, 0) or []
    if not isinstance(events, list) or not events:
        raise PMError(f"没有找到 slug 为 {slug} 的事件", "not_found")
    return {"slug": slug, "event": _event_summary(events[0], None)}, text


def _do_price(a):
    token_id = _str_arg(a, "token_id")
    text, payloads = _run_cmd(pm.cmd_price, token_id)
    buy = _payload(payloads, 0) or {}
    mid = _payload(payloads, 1) or {}
    spread = _payload(payloads, 2) or {}
    return {
        "tokenId": token_id,
        "buy": _num(buy.get("price")),
        "buyPct": _pct(buy.get("price")),
        "midpoint": _num(mid.get("mid")),
        "midpointPct": _pct(mid.get("mid")),
        "spread": _num(spread.get("spread")),
    }, text


def _do_book(a):
    token_id = _str_arg(a, "token_id")
    text, payloads = _run_cmd(pm.cmd_book, token_id)
    book = _payload(payloads, 0) or {}
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    if not isinstance(bids, list) or not isinstance(asks, list):
        raise PMError("book 接口返回了非预期结构", "bad_response")

    def _level(rows):
        out = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            price = _num(r.get("price"))
            size = _num(r.get("size"))
            if price is None or size is None:
                continue
            out.append({"price": price, "pct": _pct(price), "size": size})
        return out

    sorted_bids = sorted(_level(bids), key=lambda x: x["price"], reverse=True)
    sorted_asks = sorted(_level(asks), key=lambda x: x["price"])
    best_bid = sorted_bids[0]["price"] if sorted_bids else None
    best_ask = sorted_asks[0]["price"] if sorted_asks else None
    return {
        "tokenId": token_id,
        "lastTradePrice": _num(book.get("last_trade_price")),
        "lastTradePct": _pct(book.get("last_trade_price")),
        "tickSize": _num(book.get("tick_size")),
        "bestBid": best_bid,
        "bestAsk": best_ask,
        "midpoint": round((best_bid + best_ask) / 2, 4) if best_bid is not None and best_ask is not None else None,
        "bidCount": len(bids),
        "askCount": len(asks),
        "bids": sorted_bids[:BOOK_DEPTH],
        "asks": sorted_asks[:BOOK_DEPTH],
    }, text


def _resolve_token_id(condition_id):
    """用 Gamma 按 conditionId 反查 clobTokenId（CLOB prices-history 现在要 token id）。"""
    url = f"{pm.GAMMA}/markets?condition_ids={urllib.parse.quote(condition_id)}"
    data = _fetch(url)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        tokens = _parse_field(data[0].get("clobTokenIds"))
        if isinstance(tokens, list) and tokens and isinstance(tokens[0], str):
            return tokens[0]
    return None


def _do_history(a):
    condition_id = a.get("condition_id")
    condition_id = str(condition_id).strip() if condition_id is not None else ""
    token_id = a.get("token_id")
    token_id = str(token_id).strip() if token_id is not None else ""
    if not condition_id and not token_id:
        raise PMError("缺少必填参数 condition_id（或 token_id）", "bad_request")

    interval = a.get("interval", "all") or "all"
    if not isinstance(interval, str):
        interval = str(interval)
    interval = interval.strip().lower()
    if interval not in INTERVALS:
        raise PMError(f"参数 interval 必须是 {'/'.join(INTERVALS)}，收到 {interval!r}", "bad_request")
    fidelity = _int_arg(a, "fidelity", 50, FIDELITY_RANGE)

    price_market = token_id or (condition_id if not condition_id.startswith("0x") else "")
    text, payloads = _run_cmd(pm.cmd_history, token_id or condition_id, interval, fidelity)
    data = _payload(payloads, 0) or {}
    history = data.get("history") if isinstance(data, dict) else None
    history = history if isinstance(history, list) else []

    resolved = None
    # CLOB 的 prices-history 现在只认 token id：conditionId 查不到就反查一次 token id 重试。
    if not history and condition_id.startswith("0x") and not token_id:
        resolved = _resolve_token_id(condition_id)
        if resolved:
            text, payloads = _run_cmd(pm.cmd_history, resolved, interval, fidelity)
            data = _payload(payloads, 0) or {}
            history = data.get("history") if isinstance(data, dict) else []
            history = history if isinstance(history, list) else []
            price_market = resolved

    points = []
    for pt in history:
        if not isinstance(pt, dict):
            continue
        ts = _num(pt.get("t"))
        price = _num(pt.get("p"))
        if ts is None:
            continue
        points.append({
            "t": int(ts),
            "time": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "price": price,
            "pct": _pct(price) if price is not None else None,
        })

    trimmed = points[-HISTORY_POINTS:]
    return {
        "conditionId": condition_id or None,
        "tokenId": token_id or None,
        "priceMarket": price_market or None,
        "resolvedViaToken": bool(resolved),
        "interval": interval,
        "fidelity": fidelity,
        "count": len(points),
        "truncated": len(trimmed) < len(points),
        "first": points[0]["time"] if points else None,
        "last": points[-1]["time"] if points else None,
        "latestPrice": points[-1]["price"] if points else None,
        "points": trimmed,
    }, text


def _do_trades(a):
    limit = _int_arg(a, "limit", 10, TRADES_RANGE)
    market = a.get("market")
    if market is not None:
        market = _str_arg(a, "market") if str(market).strip() else None
    text, payloads = _run_cmd(pm.cmd_trades, limit, market)
    data = _payload(payloads, 0)
    if data is None:
        raise PMError("trades 接口未返回数据", "bad_response")
    if not isinstance(data, list):
        raise PMError("trades 接口返回了非列表结构", "bad_response")

    trades = []
    for t in data:
        if not isinstance(t, dict):
            continue
        trades.append({
            "side": t.get("side"),
            "outcome": t.get("outcome"),
            "price": _num(t.get("price")),
            "pricePct": _pct(t.get("price")),
            "size": _num(t.get("size")),
            "title": t.get("title"),
            "slug": t.get("slug"),
            "timestamp": t.get("timestamp"),
            "conditionId": t.get("conditionId"),
        })
    return {"limit": limit, "market": market, "count": len(trades), "trades": trades}, text


HANDLERS = {
    "search": _do_search,
    "trending": _do_trending,
    "market": _do_market,
    "event": _do_event,
    "price": _do_price,
    "book": _do_book,
    "history": _do_history,
    "trades": _do_trades,
}


# ---------------------------------------------------------------- 入口

def run(arguments):
    """skill 唯一入口：arguments -> 信封 JSON 字符串。"""
    if not isinstance(arguments, dict):
        return error("arguments 必须是对象", code="bad_request")

    action = arguments.get("action")
    if action is None:
        return error(f"缺少 action，可选: {', '.join(ACTIONS)}", code="bad_request")
    if not isinstance(action, str):
        return error("action 必须是字符串", code="bad_request")
    action = action.strip().lower()
    handler = HANDLERS.get(action)
    if handler is None:
        return error(f"未知 action {action!r}，可选: {', '.join(ACTIONS)}", code="bad_request")

    try:
        structured, text = handler(arguments)
    except PMError as e:
        return error(str(e), code=e.code)

    result = {"action": action, "text": text}
    result.update(structured)
    return ok(result)


def parse_args():
    """本地调试用 CLI（skill 执行不经过这里）。"""
    import argparse

    p = argparse.ArgumentParser(
        description="Polymarket 预测市场数据（调试用，skill 走 run()）",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    p.add_argument("action", choices=list(ACTIONS))
    p.add_argument("--query", help="search: 关键词")
    p.add_argument("--limit", type=int, help="trending/trades: 条数")
    p.add_argument("--slug", help="market/event: slug")
    p.add_argument("--token-id", dest="token_id", help="price/book: clobTokenId")
    p.add_argument("--condition-id", dest="condition_id", help="history: conditionId；trades: 可选过滤")
    p.add_argument("--interval", default="all", help="history: 时间区间")
    p.add_argument("--fidelity", type=int, default=50, help="history: 采样粒度（分钟）")
    return p.parse_args()


def main():
    args = parse_args()
    payload = {"action": args.action}
    for key, val in (
        ("query", args.query),
        ("limit", args.limit),
        ("slug", args.slug),
        ("token_id", args.token_id),
        ("condition_id", args.condition_id),
    ):
        if val is not None:
            payload[key] = val
    if args.action == "history":
        payload["interval"] = args.interval
        payload["fidelity"] = args.fidelity
    if args.action == "trades" and args.condition_id:
        payload["market"] = args.condition_id

    env = json.loads(run(payload))
    if env.get("status") != "ok":
        print(f"[错误:{env.get('code')}] {env.get('error')}", file=sys.stderr)
        return 1
    print((env.get("result") or {}).get("text", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
