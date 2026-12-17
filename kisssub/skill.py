# skill: kisssub
# description: kiss-sub（爱恋动漫）RSS 搜索：关键词 / 字幕组 → 种子地址与详情页，可按简繁 / 关键词过滤
# status: enable
# usage:
#   arguments.keyword = 必填，空格 / 加号分隔表示 AND
#   arguments.group = 字幕组 / 发布组（ANi、LoliHouse、桜都…），按 AND 追加
#   arguments.lang / filter / exclude = chs|cht 语言、标题必含词、标题排除词
#   arguments.limit = 返回条数，默认 50；站点 KISSSUB_BASE（env 或 config.json）
#   示例: {"keyword":"战士久留美","group":"LoliHouse","lang":"chs"}
"""kiss-sub RSS 搜索：只负责「关键词 → 种子地址」，下载交给 qbittorrent 的 sources。

RSS 地址 ``{base}/rss-<关键词>.xml``，关键词用 ``+`` 连接表示 AND；``<enclosure url>``
是 .torrent 地址，``<link>`` 是详情页。站内搜索对标题做 AND 匹配，字幕组名（标题里的
``[ANi]`` / ``[LoliHouse]`` 等）同样可搜，所以 ``group`` 是追加到关键词里的变量。

``lang`` / ``filter`` / ``exclude`` 是抓回 RSS 后在本地按标题过滤：``lang=chs`` 保留带
「简 / 簡 / CHS / GB」标记的条目（``简繁内封`` 也算；``1.2GB`` 这类体积不算），``filter``
要求标题全含，``exclude`` 要求一个都不含。返回 ``keyword / group / feed_url / filters /
total / count / truncated / feed_total / items[]``，``total`` 是过滤后命中数，``feed_total``
仅在过滤掉过条目时出现。每条含 ``title / episode / date / group / category / torrent / page``；
集数兼容 ``- 13``、``[13]``、``S01E13`` 与 ``[01-13]`` 合集。缺 keyword 时回 usage。
"""
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

try:  # android-agent / kelivo-agent
    from _envelope import ok, error
except ImportError:  # shell-tool
    from core.tools.envelope import ok, error

SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BASE = "https://www.kisssub.org"
DEFAULT_LIMIT = 50
TIMEOUT = 40
RETRIES = 2
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
USAGE = {
    "skill": "kisssub",
    "arguments": {
        "keyword": "必填，空格 / 加号分隔表示 AND",
        "group": "字幕组 / 发布组关键词（ANi、LoliHouse、桜都…），按 AND 追加",
        "lang": "字幕语言过滤：chs（简）/ cht（繁），按标题标记判断",
        "filter": "标题必须包含的词（数组或空格分隔，AND）",
        "exclude": "标题不能包含的词（数组）",
        "limit": "返回条数，默认 50",
    },
    "examples": [
        {"keyword": "战士久留美", "group": "LoliHouse", "lang": "chs"},
        {"keyword": "战士久留美", "filter": ["1080p", "HEVC"]},
    ],
}

# 同义参数名在入口归一化（不进 usage）
_ALIASES = {
    "keyword": ("keyword", "q", "kw", "name"),
    "group": ("group", "fansub", "sub", "team"),
    "lang": ("lang", "language", "subtitle"),
    "filter": ("filter", "must", "include"),
    "exclude": ("exclude", "not", "ban"),
    "limit": ("limit", "count", "num"),
}

# 语言过滤：简体标题写作「简 / 簡 / CHS」，繁体写作「繁 / CHT / BIG5」
_LANG_ALIASES = {
    "chs": "chs", "sc": "chs", "simp": "chs", "simplified": "chs",
    "简": "chs", "简体": "chs", "简中": "chs",
    "cht": "cht", "tc": "cht", "trad": "cht", "traditional": "cht",
    "繁": "cht", "繁体": "cht", "繁中": "cht",
}
_LANG_MARKS = {
    # GB 加边界，避免把文件体积 [1.2GB] / [12.5GB] 当成简体标记
    "chs": re.compile(r"简|簡|CHS|(?<![0-9A-Za-z.])GB(?![A-Za-z0-9])", re.I),
    "cht": re.compile(r"繁|CHT|BIG5", re.I),
}


class KissError(Exception):
    """面向用户的失败：code 为稳定短标识。"""

    def __init__(self, message, code="kisssub_error"):
        super().__init__(message)
        self.message = message
        self.code = code


# ---------------- 参数 / 配置 ----------------

def _args(a):
    """键名统一小写去空白，丢弃空值；后续取值只扫一遍。"""
    out = {}
    for key, value in (a or {}).items():
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        out[str(key).strip().lower()] = value
    return out


def _pick(a, name):
    """按别名取第一个出现的值（a 需已归一化）。"""
    for key in _ALIASES.get(name, (name,)):
        if key in a:
            return a[key]
    return None


def _config():
    """同目录 config.json（可选）；写坏了要报出来。"""
    try:
        with open(os.path.join(SKILL_DIR, "config.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise KissError("读取 config.json 失败：%s" % exc, code="bad_config")
    return data if isinstance(data, dict) else {}


def _base():
    """站点地址：环境变量 > config.json > 默认值。"""
    base = str(os.environ.get("KISSSUB_BASE") or "").strip()
    if not base:
        base = str(_config().get("KISSSUB_BASE") or "").strip()
    return (base or DEFAULT_BASE).rstrip("/")


def _as_bool(value, default=False):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _terms(text):
    """按空格 / 加号 / 逗号切词，丢弃空串。"""
    return [t for t in re.split(r"[\s,+]+", text or "") if t]


def _group(a):
    """字幕组关键词：group 优先；ani=true 视为 group=ani（旧写法兼容）。"""
    raw = _pick(a, "group")
    if raw is None:
        return "ani" if _as_bool(_pick(a, "ani"), False) else ""
    if isinstance(raw, bool):
        return "ani" if raw else ""
    if isinstance(raw, (list, tuple)):
        return " ".join(str(x) for x in raw if x)
    return str(raw).strip()


def _words(value):
    """数组或空格 / 逗号分隔的字符串 → 词列表（标题过滤用）。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw = [str(v) for v in value if v]
    else:
        raw = [str(value)]
    words = []
    for item in raw:
        words.extend(_terms(item))
    return words


def _filters(a):
    """标题过滤：lang（chs/cht）+ filter（全含）+ exclude（任一含则弃）。"""
    raw_lang = _pick(a, "lang")
    lang = ""
    if raw_lang not in (None, ""):
        key = str(raw_lang).strip().lower()
        lang = _LANG_ALIASES.get(key, "")
        if not lang:
            raise KissError("lang 只支持 chs / cht（简 / 繁），收到 %r" % (raw_lang,),
                            "invalid_argument")
    return lang, _words(_pick(a, "filter")), _words(_pick(a, "exclude"))


def _match(row, lang, must, ban):
    """标题过滤：must 全含、ban 一个都不能含、lang 标记命中。"""
    title = row["title"]
    lower = title.lower()
    if must and any(word.lower() not in lower for word in must):
        return False
    if ban and any(word.lower() in lower for word in ban):
        return False
    if lang and not _LANG_MARKS[lang].search(title):
        return False
    return True


def _limit(a):
    raw = _pick(a, "limit")
    if raw is None:
        return DEFAULT_LIMIT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise KissError("limit 必须是整数，收到 %r" % (raw,), "invalid_argument")
    if value <= 0:
        raise KissError("limit 必须 > 0", "invalid_argument")
    return value


# ---------------- RSS 搜索 ----------------

def _feed_url(keyword, group=""):
    terms = _terms(keyword)
    if not terms:
        raise KissError("keyword 不能为空", "invalid_argument")
    for term in _terms(group):  # 字幕组作为变量追加（AND）
        if term.lower() not in [t.lower() for t in terms]:
            terms.append(term)
    encoded = "+".join(urllib.parse.quote(t, safe="") for t in terms)
    return "%s/rss-%s.xml" % (_base(), encoded)


def _fetch(url, retries=RETRIES):
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            last = KissError("抓取 RSS 失败 HTTP %s：%s" % (exc.code, url), "http_error")
            if exc.code < 500:  # 4xx 重试无意义
                raise last
        except urllib.error.URLError as exc:
            last = KissError("无法连接 kiss-sub：%s" % (exc.reason,), "connect_failed")
        except OSError as exc:
            last = KissError("读取 RSS 出错：%s" % (exc,), "io_error")
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise last or KissError("抓取 RSS 失败：%s" % url, "http_error")


def _clean(text):
    """解 HTML 实体 + 去标签 + 压缩空白（站点标题存在双重转义）。"""
    text = html.unescape(html.unescape(text or ""))
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


# 集数：合集 [01-13] 优先，其次 S01E08 / "- 13 [.." / 独立的 "[13]"（限 3 位，避开 [1080p]）
_RANGE_RE = re.compile(r"\[(\d{1,3})\s*[-~～]\s*(\d{1,3})[^\]]*\]")
_EPISODE_RE = (
    re.compile(r"[sS]\d{1,2}[\s._-]?[eE](\d{1,3})\b"),
    re.compile(r"[-‐–]\s*(\d{1,4}(?:\.\d+)?)(?=\s*(?:[\[\(（]|v|话|集|$))"),
    re.compile(r"\[(\d{1,3}(?:\.\d+)?)\](?!\s*[pP])"),
)


def _episode(title):
    found = _RANGE_RE.search(title)
    if found:
        return "%s-%s" % found.groups()
    for pattern in _EPISODE_RE:
        found = pattern.search(title)
        if found:
            return found.group(1)
    return ""


def _date(raw):
    try:
        return parsedate_to_datetime(raw).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return raw


def _parse(xml_text):
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise KissError("RSS 解析失败（可能被拦截或返回非 XML）：%s" % (exc,), "parse_error")
    rows = []
    for item in root.iter("item"):
        title = _clean(item.findtext("title"))
        if not title:
            continue
        row = {"title": title, "episode": _episode(title), "date": "",
               "group": "", "category": "", "torrent": "", "page": ""}
        for child in item:  # 逐子节点取值，兼容 dc:creator 等带命名空间的标签
            tag = child.tag.rsplit("}", 1)[-1].lower()
            text = (child.text or "").strip()
            if tag == "enclosure":
                row["torrent"] = child.attrib.get("url", "").strip()
            elif tag == "link" and text:
                row["page"] = text
            elif tag == "pubdate" and text:
                row["date"] = _date(text)
            elif tag in ("author", "creator") and text:
                row["group"] = _clean(text)
            elif tag in ("category", "subject") and text and not row["category"]:
                row["category"] = _clean(text)
        rows.append(row)
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows


def search(a):
    a = _args(a)
    keyword = str(_pick(a, "keyword") or "").strip()
    if not keyword:
        return None  # 无关键词无从搜索：由入口回 usage
    group = _group(a)
    lang, must, ban = _filters(a)
    url = _feed_url(keyword, group)
    limit = _limit(a)
    feed_rows = _parse(_fetch(url))
    rows = [r for r in feed_rows if _match(r, lang, must, ban)]

    data = {"keyword": keyword}
    if group:
        data["group"] = group
    data["feed_url"] = url
    applied = {}
    if lang:
        applied["lang"] = lang
    if must:
        applied["filter"] = must
    if ban:
        applied["exclude"] = ban
    if applied:
        data["filters"] = applied
        if len(feed_rows) != len(rows):
            data["feed_total"] = len(feed_rows)
    data.update({
        "total": len(rows),
        "count": min(limit, len(rows)),
        "truncated": len(rows) > limit,
        "items": rows[:limit],
    })
    return data


def run(arguments):
    a = arguments if isinstance(arguments, dict) else {}
    try:
        data = search(a)
        return ok(data if data is not None else {"usage": USAGE})
    except KissError as exc:
        return error(exc.message, code=exc.code)
    except Exception as exc:  # noqa: BLE001 - 统一转成可自纠的错误信封
        return error("内部错误：%s: %s" % (type(exc).__name__, exc), code="internal")


if __name__ == "__main__":  # 本地调试：python skill.py '{"keyword":"相恋"}'
    import sys

    print(run(json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}))
