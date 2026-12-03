#!/usr/bin/env python3
"""wxbot: 微信公众号(测试号) <-> Claude API 的最小桥接, 只用标准库.

流程: 微信把你发的消息 POST 过来 -> 立刻应答 "success" (躲开 5 秒时限)
     -> 后台线程调 Claude -> 用客服消息接口把回答推回微信.

全部配置走环境变量 (见 wxbot.env.example), 程序里不写任何密钥.
"""
import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse


def env(name, default=""):
    return os.environ.get(name, default).strip()


WX_TOKEN = env("WX_TOKEN")
WX_APPID = env("WX_APPID")
WX_APPSECRET = env("WX_APPSECRET")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
MODEL = env("MODEL", "claude-fable-5-2")
MAX_TOKENS = int(env("MAX_TOKENS", "8000"))  # 输出上限的下限; 实际值按思考强度放大 (见 EFFORT_TOKENS)
# 思考和正文共用输出上限, 思考越深要留得越多, 否则思考把额度用光就没有正文了
EFFORT_TOKENS = {"": 128000, "low": 128000, "medium": 128000, "high": 128000, "xhigh": 128000, "max": 128000}  # 128K 是这几个模型的输出上限
DEFAULT_EFFORT = env("EFFORT", "medium")  # 设为空 = 用模型自己的默认思考强度
DEFAULT_SEARCH = env("SEARCH", "on").lower() in ("on", "1", "true", "yes")
SEARCH_MAX_USES = int(env("SEARCH_MAX_USES", "0"))  # 每条回答最多搜几次; 0 = 不限
MAX_FRIENDS = int(env("MAX_FRIENDS", "10"))  # 最多批准几位朋友
FRIEND_DAILY_LIMIT = int(env("FRIEND_DAILY_LIMIT", "0"))  # 每位朋友每天最多几条; 0 = 不限
FRIEND_CAN_SWITCH = env("FRIEND_CAN_SWITCH", "on").lower() in ("on", "1", "true", "yes")  # 朋友能否自己切换模型/思考/搜索
JOIN_MODE = env("JOIN_MODE", "open")  # open=扫码即用, approve=逐个批准, code=口令
FRIEND_MODEL = env("FRIEND_MODEL")  # 朋友用的模型; 留空 = 和默认模型相同
FRIEND_NOTICE = "回答由 AI 生成, 可能出错, 健康、法律、财务类问题请以专业人士意见为准。"
MAX_TURNS = int(env("MAX_TURNS", "0"))  # 最多保留多少轮对话; 0 = 不按轮数限制
HISTORY_TOKENS = int(env("HISTORY_TOKENS", "100000"))  # 对话历史大约保留多少 token (估算值)
CACHE_TTL = env("CACHE_TTL", "1h")  # 提示缓存保留多久: 1h 或 5m
OWNER_OPENID = env("OWNER_OPENID")  # 留空则第一个发消息的人成为主人
BIND = env("BIND", "127.0.0.1")
PORT = int(env("PORT", "8080"))
URL_PATH = env("URL_PATH", "/wx")
DATA_DIR = env("DATA_DIR", "/var/lib/wxbot")
ANTHROPIC_BASE = env("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
WX_API_BASE = env("WX_API_BASE", "https://api.weixin.qq.com")
SYSTEM_PROMPT = env(
    "SYSTEM_PROMPT",
    "你在微信聊天窗口里回答用户, 像平时用微信和朋友聊天那样写。"
    "微信不显示任何排版格式, 所以只写纯文字, 不要用 Markdown, 不要出现 #、*、**、>、反引号、表格线、代码围栏这类符号, "
    "不要用标题、加粗和项目符号; 要列举时用\"第一、第二\"或\"1. 2. 3.\"这样的普通写法。"
    "把内容分成几个自然段, 段与段之间空一行; 每一段会作为一条单独的微信消息发出, "
    "所以段数越少越好, 能用一段说完就只用一段, 一段确实说不完才用两段, 两段不够才用三段, 以此类推, 每段也不要太长。"
    "用词要自然, 像真人平时说话那样, 不要书面腔和套话, 不用\"首先、其次、综上所述、值得注意的是\"这类词。"
    "不要用冒号, 中文的和英文的都不要; 想引出下文时换个说法, 或者直接另起一句。"
    "回答要简洁, 能一两句说清就不要展开, 除非用户明确要求详细。默认用中文。",
)

# 发图片: 模型把公式、表格放进 <图片>...</图片>, 程序渲染成图片发出去. 渲染工具没装全时自动关闭.
try:
    import render as _render
except Exception:  # 没有 render.py 或它的依赖
    _render = None
SEND_IMAGES = (env("SEND_IMAGES", "on").lower() in ("on", "1", "true", "yes")
               and _render is not None and _render.available())
MAX_MESSAGES = int(env("MAX_MESSAGES", "5"))  # 一条回答尽量拆成不超过几条微信消息 (微信对连续下发的条数有限制)
MAX_ANSWER_IMAGES = int(env("MAX_ANSWER_IMAGES", "6"))  # 一条回答最多渲染几张图, 多出来的按文字发
IMAGE_TAG = re.compile(r"<图片>(.*?)</图片>", re.S)
IMAGE_PROMPT = (
    "\n\n有一个例外: 数学公式、多列表格这类用纯文本表达不清的内容, 把那一部分写在 <图片> 和 </图片> 之间, "
    "标签里面用 Markdown 和 LaTeX 来写 (行内公式用 $...$, 单独成行的公式用 $$...$$, 表格用 Markdown 表格), "
    "系统会把每一段渲染成一张图片发给用户。标签外面仍然只写纯文本。"
    "每张图片要能单独看懂, 需要的话在标签里写上小标题和简短说明; 内容简单、纯文本能说清的时候不要用图片。"
)

WX_CHUNK_BYTES = 1800  # 客服文本消息上限约 2048 字节, 留余量
RESET_WORDS = {"/new", "/reset", "新对话", "重置"}
MODEL_ALIASES = {
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-2",
}
EFFORT_ALIASES = {"low": "low", "低": "low", "medium": "medium", "中": "medium",
                  "high": "high", "高": "high", "xhigh": "xhigh", "extra": "xhigh",
                  "超高": "xhigh", "max": "max", "最高": "max"}
ON_WORDS = {"on", "开", "开启", "1"}
OFF_WORDS = {"off", "关", "关闭", "0"}
OWNER_ONLY = ("/friends", "/朋友", "/allow", "/deny", "/remove", "/join", "/code", "/口令", "/usage", "/用量")
FRIEND_HELP = (
    "直接发文字提问即可。底部菜单可以切换, 也可以发指令:\n"
    "/model sonnet|opus|haiku|fable  切换模型\n"
    "/think low|medium|high|xhigh|max  思考强度\n"
    "/search on|off  联网搜索\n"
    "/status  查看当前设置\n"
    "/new  开始新对话"
)


def _btn(name, command):
    return {"type": "click", "name": name, "key": "CMD:" + command}


# 聊天窗口最下面一行的菜单; 点一下等于发一条指令
MENU = {"button": [
    {"name": "模型", "sub_button": [
        _btn("Fable", "/model fable"), _btn("Opus", "/model opus"),
        _btn("Sonnet", "/model sonnet"), _btn("Haiku", "/model haiku")]},
    {"name": "思考", "sub_button": [
        _btn("低", "/think low"), _btn("中", "/think medium"), _btn("高", "/think high"),
        _btn("超高", "/think xhigh"), _btn("最高 (很费额度)", "/think max")]},
    {"name": "更多", "sub_button": [
        _btn("搜索 开", "/search on"), _btn("搜索 关", "/search off"),
        _btn("新对话", "/new"), _btn("当前设置", "/status"),
        _btn("朋友名单", "/friends")]},
]}
HELP_TEXT = (
    "底部菜单可以直接切换, 也可以发指令:\n"
    "/model sonnet|opus|haiku|fable  切换模型\n"
    "/think low|medium|high|xhigh|max  思考强度\n"
    "/search on|off  联网搜索\n"
    "/status  查看当前设置\n"
    "/new  开始新对话\n"
    "/usage  每个人的用量和估算花费\n"
    "/friends  朋友名单和待批准的申请\n"
    "/join open|approve|code 口令  朋友的加入方式\n"
    "/allow 代码, /deny 代码, /remove 代码  批准、拒绝、移除朋友"
)

_lock = threading.Lock()  # 保护 history / owner / seen
_pending_images = {}  # openid -> [{"url":..., "media_id":...}], 等下一条文字一起发给 Claude
MAX_PENDING_IMAGES = 10
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_user_locks = {}  # 每个用户串行处理, 避免两条消息的回答交错
_seen = {}  # MsgId -> 时间, 用来丢弃微信的重试
_token = {"value": "", "expires": 0.0}
_token_lock = threading.Lock()


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


# ---------- 持久化 ----------

def _path(name):
    return os.path.join(DATA_DIR, name)


def load_json(name, default):
    try:
        with open(_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(name, data):
    tmp = _path(name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _path(name))


def get_owner():
    return OWNER_OPENID or load_json("owner.json", {}).get("openid", "")


def claim_owner(openid):
    """没有主人时, 第一个发消息的人成为主人. 返回当前主人."""
    with _lock:
        owner = get_owner()
        if not owner:
            save_json("owner.json", {"openid": openid, "claimed_at": int(time.time())})
            log("owner claimed:", openid)
            owner = openid
        return owner


def get_settings(openid):
    saved = load_json("settings.json", {}).get(openid, {})
    base_model = FRIEND_MODEL if (FRIEND_MODEL and openid != get_owner()) else MODEL
    return {
        "model": saved.get("model") or base_model,
        "effort": saved.get("effort", DEFAULT_EFFORT) or "",
        "search": saved.get("search", DEFAULT_SEARCH),
    }


def update_settings(openid, **changes):
    with _lock:
        data = load_json("settings.json", {})
        data.setdefault(openid, {}).update(changes)
        save_json("settings.json", data)


def status_text(openid):
    st = get_settings(openid)
    return (f"模型: {st['model']}\n"
            f"思考强度: {st['effort'] or '默认'}\n"
            f"联网搜索: {'开' if st['search'] else '关'}")


def friend_code(openid):
    return openid[-4:].lower()


def load_friends():
    data = load_json("friends.json", {})
    data.setdefault("allowed", {})
    data.setdefault("pending", {})
    return data


def is_friend(openid):
    return openid in load_friends()["allowed"]


def friend_settings():
    return {"model": FRIEND_MODEL or MODEL, "effort": DEFAULT_EFFORT or "", "search": DEFAULT_SEARCH}


def friends_text():
    data = load_friends()
    lines = [f"朋友 ({len(data['allowed'])}/{MAX_FRIENDS}):"]
    lines += [f"  {friend_code(o)}  {v.get('note', '')}" for o, v in data["allowed"].items()] or ["  (无)"]
    lines.append("待批准:")
    lines += [f"  {friend_code(o)}  {v.get('note', '')}" for o, v in data["pending"].items()] or ["  (无)"]
    lines.append("发 /allow 代码 批准, /deny 代码 拒绝, /remove 代码 移除")
    lines.append("加入方式: " + mode_text(data) + " (发 /join 修改)")
    return "\n".join(lines)


def find_by_code(group, code):
    return [o for o in group if friend_code(o) == code.lower()]


def limit_text(prefix):
    return f"{prefix}每天最多 {FRIEND_DAILY_LIMIT} 条" if FRIEND_DAILY_LIMIT > 0 else ""


def join_mode(data):
    mode = data.get("mode") or JOIN_MODE
    if mode == "code" and not data.get("passcode"):
        mode = "approve"
    return mode if mode in ("open", "approve", "code") else "open"


def mode_text(data):
    mode = join_mode(data)
    if mode == "open":
        return f"扫码即用 (最多 {MAX_FRIENDS} 位{limit_text(', 每人')})"
    if mode == "code":
        return f"口令 {data.get('passcode')}"
    return "逐个批准"


def owner_friend_command(cmd, arg, arg_full=""):
    """/friends /allow /deny /remove; 返回回复文字, 不是这类指令返回 None."""
    if cmd in ("/friends", "/朋友"):
        return friends_text()
    if cmd in ("/usage", "/用量", "用量"):
        return usage_reply(get_owner())
    if cmd in ("/join", "/code", "/口令"):
        words = arg_full.split()
        if cmd != "/join":  # 旧写法: /code 口令, /code off
            words = ["open"] if arg in OFF_WORDS else (["code", arg_full] if arg_full else [])
        with _lock:
            data = load_friends()
            if not words:
                return "加入方式: " + mode_text(data) + "\n可改为: /join open (扫码即用), /join approve (逐个批准), /join code 口令"
            mode = words[0].lower()
            if mode == "code":
                if len(words) < 2 or len(words[1]) < 4:
                    return "口令至少 4 位, 例如 /join code abcd1234"
                data["passcode"] = words[1].lower()
            elif mode not in ("open", "approve"):
                return "可选: /join open, /join approve, /join code 口令"
            data["mode"] = mode
            save_json("friends.json", data)
            return "加入方式已改为: " + mode_text(data)
    if cmd not in ("/allow", "/deny", "/remove"):
        return None
    if not arg:
        return "后面要带代码, 例如 /allow ab12。发 /friends 看代码。"
    notify = None
    with _lock:
        data = load_friends()
        group = data["allowed"] if cmd == "/remove" else data["pending"]
        hits = find_by_code(group, arg)
        if len(hits) != 1:
            return "没找到这个代码。发 /friends 看名单。" if not hits else "有重名代码, 请让对方重新申请。"
        target = hits[0]
        info = group.pop(target)
        if cmd == "/allow":
            if len(data["allowed"]) >= MAX_FRIENDS:
                group[target] = info
                return f"朋友名额已满 ({MAX_FRIENDS} 位), 先 /remove 一位。"
            data["allowed"][target] = info
            notify = (target, "主人已批准, 现在可以直接发消息了。发 /new 开始新对话。\n" + FRIEND_NOTICE)
            reply = f"已批准 {arg} ({info.get('note', '')})"
        elif cmd == "/deny":
            reply = f"已拒绝 {arg}"
        else:
            reply = f"已移除 {arg}"
            history = load_json("history.json", {})
            if history.pop(target, None) is not None:
                save_json("history.json", history)
            settings = load_json("settings.json", {})
            if settings.pop(target, None) is not None:
                save_json("settings.json", settings)
        save_json("friends.json", data)
    if notify:
        threading.Thread(target=send_text, args=notify, daemon=True).start()
    return reply


# ---------- 用量统计 ----------

# 每百万 token 的美元价格: (输入, 输出, 缓存读取). 只用于估算, 实际以 Claude Console 账单为准.
PRICES = {
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
SEARCH_PRICE = 0.01  # 每次联网搜索的估算价格 (美元)
USAGE_KEEP_DAYS = 90
USAGE_KEYS = ("in", "cr", "cw5", "cw1", "out", "search")


def add_usage(total, usage):
    """把一次 API 返回的 usage 累加进 total."""
    cw = usage.get("cache_creation_input_tokens") or 0
    detail = usage.get("cache_creation") or {}
    cw1 = detail.get("ephemeral_1h_input_tokens")
    if cw1 is None:  # 没给明细时按当前配置的档位算
        cw1 = cw if CACHE_TTL == "1h" else 0
    add = {"in": usage.get("input_tokens") or 0, "cr": usage.get("cache_read_input_tokens") or 0,
           "cw1": cw1, "cw5": max(cw - cw1, 0), "out": usage.get("output_tokens") or 0,
           "search": (usage.get("server_tool_use") or {}).get("web_search_requests") or 0}
    for k, v in add.items():
        total[k] = total.get(k, 0) + v


def record_usage(openid, model, used):
    if not used:
        return
    today = time.strftime("%Y-%m-%d")
    with _lock:
        data = load_json("tokens.json", {})
        row = data.setdefault(today, {}).setdefault(openid, {}).setdefault(model, {})
        for k in USAGE_KEYS:
            row[k] = row.get(k, 0) + used.get(k, 0)
        row["n"] = row.get("n", 0) + 1
        for day in sorted(data)[:-USAGE_KEEP_DAYS]:
            del data[day]
        save_json("tokens.json", data)


def usage_cost(model, row):
    """估算花费 (美元); 不认识的模型返回 None."""
    price = PRICES.get(model)
    if not price:
        return None
    p_in, p_out, p_read = price
    return (row.get("in", 0) * p_in + row.get("cw5", 0) * p_in * 1.25 + row.get("cw1", 0) * p_in * 2
            + row.get("cr", 0) * p_read + row.get("out", 0) * p_out) / 1e6 + row.get("search", 0) * SEARCH_PRICE


def _fmt_k(n):
    return f"{n / 1000:.0f}K" if n >= 10000 else (f"{n / 1000:.1f}K" if n >= 1000 else str(n))


def usage_text():
    data = load_json("tokens.json", {})
    if not data:
        return "还没有用量记录 (从这次升级之后开始统计)。"
    owner, friends = get_owner(), load_friends()["allowed"]
    today = time.strftime("%Y-%m-%d")
    week = time.strftime("%Y-%m-%d", time.localtime(time.time() - 6 * 86400))
    spans = [("今天", lambda d: d == today), ("近7天", lambda d: d >= week), ("累计", lambda d: True)]
    people = {}  # openid -> [每个时间段的 {n, cost, unknown, tokens...}]
    for day, users in data.items():
        for openid, models in users.items():
            stats = people.setdefault(openid, [dict.fromkeys(USAGE_KEYS + ("n",), 0) | {"cost": 0.0} for _ in spans])
            for model, row in models.items():
                cost = usage_cost(model, row)
                for i, (_, match) in enumerate(spans):
                    if match(day):
                        for k in USAGE_KEYS + ("n",):
                            stats[i][k] += row.get(k, 0)
                        stats[i]["cost"] += cost or 0.0

    def name(openid):
        if openid == owner:
            return "主人"
        note = (friends.get(openid) or {}).get("note", "")
        return friend_code(openid) + (f" ({note[:12]})" if note else "" if openid in friends else " (已移除)")

    lines = [f"用量 (自 {min(data)} 起, 估算):"]
    total = [dict(n=0, cost=0.0) for _ in spans]
    for openid, stats in sorted(people.items(), key=lambda kv: -kv[1][2]["cost"]):
        lines.append(name(openid) + ":")
        lines.append("  " + " | ".join(f"{label} {st['n']}条 ${st['cost']:.2f}" for (label, _), st in zip(spans, stats)))
        t = stats[2]
        lines.append(f"  累计 token: 输入 {_fmt_k(t['in'])}, 缓存读 {_fmt_k(t['cr'])}, "
                     f"缓存写 {_fmt_k(t['cw5'] + t['cw1'])}, 输出 {_fmt_k(t['out'])}, 搜索 {t['search']}次")
        for i, st in enumerate(stats):
            total[i]["n"] += st["n"]
            total[i]["cost"] += st["cost"]
    lines.append("合计: " + " | ".join(f"{label} {t['n']}条 ${t['cost']:.2f}" for (label, _), t in zip(spans, total)))
    lines.append("金额按公开价格估算, 输出含思考; 实际以 Claude Console 账单为准。")
    return "\n".join(lines)


def usage_reply(openid):
    text = usage_text()
    if len(text.encode("utf-8")) <= WX_CHUNK_BYTES:
        return text
    threading.Thread(target=send_text, args=(openid, text), daemon=True).start()  # 太长, 走主动推送分条发
    return "用量比较长, 分几条发给你。"


def friend_quota_ok(openid):
    """朋友每天的条数上限; 返回 True 表示还能用, 并记一次."""
    if FRIEND_DAILY_LIMIT <= 0:
        return True
    today = time.strftime("%Y-%m-%d")
    with _lock:
        usage = load_json("usage.json", {})
        day = usage.get(today, {})
        if day.get(openid, 0) >= FRIEND_DAILY_LIMIT:
            return False
        day[openid] = day.get(openid, 0) + 1
        save_json("usage.json", {today: day})  # 只留当天
        return True


_wrong_tries = {}  # openid -> (日期, 次数), 防止有人反复猜口令


def stranger_reply(openid, content):
    """陌生人: 有口令就验口令, 没有就登记申请等主人批准."""
    owner = get_owner()
    code = friend_code(openid)
    notify = None
    with _lock:
        data = load_friends()
        mode = join_mode(data)
        passcode = data.get("passcode") if mode == "code" else None
        if mode == "open":
            if len(data["allowed"]) >= MAX_FRIENDS:
                return "这是私人助手, 名额已满, 请联系主人。"
            data["pending"].pop(openid, None)
            data["allowed"][openid] = {"note": content[:100], "since": int(time.time())}
            save_json("friends.json", data)
            log("friend joined by qr:", code)
            notify = f"有人扫码加入了 (代码 {code}), 第一句话: {content[:100]}\n不认识的话发 /remove {code}"
            reply = None  # 直接当朋友处理这条消息
        elif passcode:
            today = time.strftime("%Y-%m-%d")
            day, tries = _wrong_tries.get(openid, (today, 0))
            if day != today:
                tries = 0
            if tries >= 5:
                return "口令错误次数太多, 明天再试。"
            if content.strip().lower() != passcode.lower():
                _wrong_tries[openid] = (today, tries + 1)
                return "这是私人助手。请发送主人给你的口令。"
            if len(data["allowed"]) >= MAX_FRIENDS:
                return "口令正确, 但名额已满, 请联系主人。"
            data["pending"].pop(openid, None)
            data["allowed"][openid] = {"note": "口令加入", "since": int(time.time())}
            save_json("friends.json", data)
            log("friend joined by passcode:", code)
            notify = f"有人用口令加入了 (代码 {code})。不认识的话发 /remove {code}, 并用 /code 换个口令。"
            reply = "口令正确, 现在可以直接发消息了。发 /new 开始新对话。\n" + FRIEND_NOTICE
        else:
            if openid in data["pending"]:
                return "已经通知主人了, 批准后就能用。"
            if len(data["pending"]) >= 10 or len(data["allowed"]) >= MAX_FRIENDS:
                return "这是私人助手, 目前不接受新的申请。"
            data["pending"][openid] = {"note": content[:100], "since": int(time.time())}
            save_json("friends.json", data)
            log("friend request:", code)
            notify = f"有人申请使用 (代码 {code}), 留言: {content[:100]}\n发 /allow {code} 批准, /deny {code} 拒绝"
            reply = "这是私人助手。已通知主人, 批准后就能用了。"
    if owner and notify:
        threading.Thread(target=send_text, args=(owner, notify), daemon=True).start()
    return reply


def handle_command(openid, content, is_owner=True):
    """处理 / 开头的指令; 返回回复文字, 不是指令则返回 None."""
    parts = content.split()
    cmd, arg = parts[0].lower(), (parts[1].lower() if len(parts) > 1 else "")
    if is_owner:
        reply = owner_friend_command(cmd, arg, " ".join(parts[1:]))
        if reply is not None:
            return reply
    if cmd in ("/help", "帮助", "/帮助"):
        if not is_owner:
            return FRIEND_HELP + "\n\n" + status_text(openid) + "\n\n" + FRIEND_NOTICE
        return HELP_TEXT + "\n\n" + status_text(openid)
    if cmd in ("/status", "状态", "/状态"):
        return status_text(openid)
    if cmd in ("/model", "/模型"):
        if not arg:
            return f"当前模型: {get_settings(openid)['model']}\n可选: " + ", ".join(MODEL_ALIASES)
        model = MODEL_ALIASES.get(arg) or (arg if arg.startswith("claude-") else "")
        if not model:
            return "不认识这个模型。可选: " + ", ".join(MODEL_ALIASES)
        update_settings(openid, model=model)
        return f"已切换到 {model}\n\n" + status_text(openid)
    if cmd in ("/think", "/思考"):
        if not arg:
            return f"当前思考强度: {get_settings(openid)['effort'] or '默认'}\n可选: low, medium, high, xhigh, max, default"
        if arg in ("default", "默认"):
            update_settings(openid, effort="")
            return "思考强度已恢复默认\n\n" + status_text(openid)
        effort = EFFORT_ALIASES.get(arg)
        if not effort:
            return "可选: low, medium, high, xhigh, max, default"
        update_settings(openid, effort=effort)
        return f"思考强度已设为 {effort}\n\n" + status_text(openid)
    if cmd in ("/search", "/搜索"):
        if arg in ON_WORDS:
            update_settings(openid, search=True)
            return "联网搜索已开启\n\n" + status_text(openid)
        if arg in OFF_WORDS:
            update_settings(openid, search=False)
            return "联网搜索已关闭\n\n" + status_text(openid)
        return f"联网搜索当前: {'开' if get_settings(openid)['search'] else '关'}\n用 /search on 或 /search off 切换"
    if cmd.startswith("/") and cmd[1:].isalpha() and len(parts) <= 2:
        return "不认识这个指令。发 /help 看全部指令。"
    return None  # 其余的 (比如 "/usr/bin 是什么") 当普通消息处理


# ---------- HTTP 小工具 ----------

def http_json(url, payload=None, headers=None, timeout=30):
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("content-type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------- 微信侧 ----------

def check_signature(query):
    sig = query.get("signature", [""])[0]
    ts = query.get("timestamp", [""])[0]
    nonce = query.get("nonce", [""])[0]
    if not (WX_TOKEN and sig and ts and nonce):
        return False
    raw = "".join(sorted([WX_TOKEN, ts, nonce])).encode("utf-8")
    return hashlib.sha1(raw).hexdigest() == sig


def access_token(force=False):
    with _token_lock:
        if not force and _token["value"] and time.time() < _token["expires"]:
            return _token["value"]
        qs = urlencode({"grant_type": "client_credential", "appid": WX_APPID, "secret": WX_APPSECRET})
        res = http_json(f"{WX_API_BASE}/cgi-bin/token?{qs}")
        if "access_token" not in res:
            raise RuntimeError(f"取 access_token 失败: {res.get('errcode')} {res.get('errmsg')}")
        _token["value"] = res["access_token"]
        _token["expires"] = time.time() + int(res.get("expires_in", 7200)) - 300
        return _token["value"]


def wx_post(path, payload):
    """调用微信接口; token 失效时刷新后重试一次."""
    for attempt in (0, 1):
        tok = access_token(force=attempt == 1)
        res = http_json(f"{WX_API_BASE}{path}?access_token={tok}", payload)
        if res.get("errcode") in (40001, 40014, 42001) and attempt == 0:
            continue
        return res
    return res


def split_text(text, limit=WX_CHUNK_BYTES):
    """按字节上限切分, 尽量在换行处断开."""
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line.encode("utf-8")) > limit:  # 单行超长, 硬切
            room = limit - len(cur.encode("utf-8"))
            piece = line.encode("utf-8")[:room].decode("utf-8", "ignore")
            if not piece:
                chunks.append(cur)
                cur = ""
                continue
            chunks.append(cur + piece)
            cur, line = "", line[len(piece):]
        if len((cur + line).encode("utf-8")) > limit:
            chunks.append(cur)
            cur = line
        else:
            cur += line
    if cur.strip():
        chunks.append(cur)
    return [c.strip("\n") for c in chunks if c.strip()]


def send_text(openid, text):
    for chunk in split_text(text) or ["(空回答)"]:
        res = wx_post("/cgi-bin/message/custom/send",
                      {"touser": openid, "msgtype": "text", "text": {"content": chunk}})
        if res.get("errcode", 0) != 0:
            log("send failed:", res.get("errcode"), res.get("errmsg"))
            return False
    return True


def wx_upload_image(data):
    """把一张 PNG 传成微信的临时素材, 返回 media_id; 失败抛异常."""
    boundary = "----wxbot" + hashlib.sha1(data).hexdigest()[:16]
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="media"; filename="image.png"\r\n'
            "Content-Type: image/png\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    res = {}
    for attempt in (0, 1):
        tok = access_token(force=attempt == 1)
        req = urllib.request.Request(
            f"{WX_API_BASE}/cgi-bin/media/upload?access_token={tok}&type=image", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if res.get("errcode") in (40001, 40014, 42001) and attempt == 0:
            continue
        break
    if not res.get("media_id"):
        raise RuntimeError(f"上传图片失败: {res.get('errcode')} {res.get('errmsg')}")
    return res["media_id"]


def send_image(openid, data):
    res = wx_post("/cgi-bin/message/custom/send",
                  {"touser": openid, "msgtype": "image", "image": {"media_id": wx_upload_image(data)}})
    if res.get("errcode", 0) != 0:
        raise RuntimeError(f"发图片失败: {res.get('errcode')} {res.get('errmsg')}")


def plain_text(text):
    """去掉漏网的 Markdown 符号 (微信里显示不出格式, 只会看到一堆符号)."""
    text = text.replace("<图片>", "").replace("</图片>", "")
    text = re.sub(r"^```.*$", "", text, flags=re.M)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    return text.strip()


def plan_messages(answer, sources):
    """把回答排成要发的消息序列 [("text", 文字) | ("image", 图片源码)]: 一个自然段一条消息,
    段数太多时把相邻的短段合并, 让总条数不超过 MAX_MESSAGES (除非内容长到必须多发)."""
    items = []
    parts = IMAGE_TAG.split(answer) if SEND_IMAGES else [answer]
    for i, part in enumerate(parts):
        if i % 2 == 1:
            if part.strip():
                items.append(("image", part.strip()))
            continue
        for para in re.split(r"\n\s*\n", plain_text(part)):
            if para.strip():
                items.append(("text", para.strip()))
    if sources:
        items.append(("text", "来源:\n" + "\n".join(sources)))

    def size(t):
        return len(t.encode("utf-8"))

    while len(items) > MAX_MESSAGES:
        pairs = [(size(items[k][1]) + size(items[k + 1][1]), k) for k in range(len(items) - 1)
                 if items[k][0] == items[k + 1][0] == "text"]
        pairs = [x for x in pairs if x[0] + 2 <= WX_CHUNK_BYTES]
        if not pairs:
            break
        _, k = min(pairs)
        items[k:k + 2] = [("text", items[k][1] + "\n\n" + items[k + 1][1])]
    return items


def send_answer(openid, answer, sources):
    """把回答发出去: 一段一条消息, <图片> 段渲染成图片; 渲染或发送失败就把那段按文字发."""
    images, ok = 0, True
    for kind, content in plan_messages(answer, sources) or [("text", "(空回答)")]:
        if kind == "image":
            try:
                if images >= MAX_ANSWER_IMAGES:
                    raise RuntimeError("图片太多")
                started = time.time()
                data = _render.render(content)
                send_image(openid, data)
                images += 1
                log("image sent:", len(data), "bytes,", round(time.time() - started, 1), "s")
                continue
            except Exception as e:
                log("image failed, sent as text:", repr(e)[:200])
        ok = send_text(openid, content) and ok
    return ok


def send_typing(openid):
    try:
        wx_post("/cgi-bin/message/custom/typing", {"touser": openid, "command": "Typing"})
    except Exception:  # 输入状态只是点缀, 失败无所谓
        pass


def passive_reply(msg, text):
    """5 秒内的被动回复 (XML), 不花 API 的钱."""
    return (
        "<xml>"
        f"<ToUserName><![CDATA[{msg['FromUserName']}]]></ToUserName>"
        f"<FromUserName><![CDATA[{msg['ToUserName']}]]></FromUserName>"
        f"<CreateTime>{int(time.time())}</CreateTime>"
        "<MsgType><![CDATA[text]]></MsgType>"
        f"<Content><![CDATA[{text}]]></Content>"
        "</xml>"
    )


# ---------- 图片 ----------

def image_dir():
    d = _path("images")
    os.makedirs(d, exist_ok=True)
    return d


def sniff_media_type(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def http_bytes(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "wxbot"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(MAX_IMAGE_BYTES + 1)


def fetch_image(item):
    """下载一张微信图片, 存到磁盘; 返回 {"type": "image_file", ...} 或 None."""
    data = b""
    sources = []
    if item.get("url"):
        sources.append(item["url"])
    if item.get("media_id"):
        try:
            sources.append(f"{WX_API_BASE}/cgi-bin/media/get?access_token={access_token()}&media_id={item['media_id']}")
        except Exception as e:
            log("image token error:", repr(e))
    for src in sources:
        try:
            data = http_bytes(src)
        except Exception as e:
            log("image download error:", repr(e))
            continue
        if sniff_media_type(data) and len(data) <= MAX_IMAGE_BYTES:
            break
        data = b""
    if not data:
        return None
    name = hashlib.sha1(data).hexdigest()[:20]
    with open(os.path.join(image_dir(), name), "wb") as f:
        f.write(data)
    return {"type": "image_file", "file": name, "media_type": sniff_media_type(data)}


def to_api_messages(messages):
    """把历史里的 image_file 引用换成 API 要的 base64 图片块; 文件丢了就换成一句说明."""
    out = []
    for m in messages:
        if isinstance(m["content"], str):
            out.append(m)
            continue
        blocks = []
        for b in m["content"]:
            if b.get("type") != "image_file":
                blocks.append(b)
                continue
            try:
                with open(os.path.join(image_dir(), b["file"]), "rb") as f:
                    data = base64.b64encode(f.read()).decode("ascii")
                blocks.append({"type": "image", "source": {
                    "type": "base64", "media_type": b["media_type"], "data": data}})
            except OSError:
                blocks.append({"type": "text", "text": "(这里原本有一张图片, 已过期)"})
        out.append({"role": m["role"], "content": blocks})
    return out


def estimate_tokens(messages):
    """粗略估算一段历史占多少 token: 中日韩文字约 1.5/字, 其他约 0.3/字符, 图片按 2500 一张."""
    total = 0.0
    for m in messages:
        blocks = [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]
        for b in blocks:
            if b.get("type") == "text":
                total += sum(1.5 if ord(c) >= 0x2E80 else 0.3 for c in b.get("text", ""))
            else:
                total += 2500
    return int(total)


def trim_history(msgs):
    """历史超过上限时一次性裁到上限的六成 (而不是每条裁一点), 这样裁完后提示缓存还能连续命中."""
    if MAX_TURNS > 0:
        msgs = msgs[-MAX_TURNS * 2:]
    if HISTORY_TOKENS > 0 and estimate_tokens(msgs) > HISTORY_TOKENS:
        before = len(msgs)
        while len(msgs) > 2 and estimate_tokens(msgs) > HISTORY_TOKENS * 0.6:
            msgs = msgs[2:]
        log("history trimmed:", before, "->", len(msgs), "messages")
    while msgs and msgs[0]["role"] != "user":  # 截断后必须从 user 开始
        msgs.pop(0)
    return msgs


def cleanup_images(history):
    """删掉不再被任何对话引用的图片文件."""
    used = {b["file"] for msgs in history.values() for m in msgs
            if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "image_file"}
    try:
        for name in os.listdir(image_dir()):
            if name not in used:
                os.remove(os.path.join(image_dir(), name))
    except OSError:
        pass


# ---------- Claude 侧 ----------

class TruncatedEmpty(Exception):
    """输出上限全被思考用光, 一个字的正文都没写出来."""


def ask_claude(messages, settings, usage_out=None):
    max_tokens = max(MAX_TOKENS, EFFORT_TOKENS.get(settings["effort"], 128000))
    body = {"model": settings["model"], "max_tokens": max_tokens,
            "system": SYSTEM_PROMPT + (IMAGE_PROMPT if SEND_IMAGES else ""), "messages": to_api_messages(messages),
            # 提示缓存: 每次都要重发的对话历史, 在保留期内再发时按很低的折扣计费
            "cache_control": {"type": "ephemeral", "ttl": "1h"} if CACHE_TTL == "1h" else {"type": "ephemeral"}}
    if settings["effort"]:
        body["output_config"] = {"effort": settings["effort"]}
    if settings["search"]:
        tool = {"type": "web_search_20250305", "name": "web_search"}
        if SEARCH_MAX_USES > 0:
            tool["max_uses"] = SEARCH_MAX_USES
        body["tools"] = [tool]
    headers = {"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"}
    texts, sources, res = [], [], {}
    for _ in range(20):  # 搜索时服务端可能分几段返回 (pause_turn), 接着要就行
        res = http_json(f"{ANTHROPIC_BASE}/v1/messages", body, headers=headers, timeout=1800)
        for block in res.get("content", []):
            if block.get("type") != "text":
                continue
            texts.append(block.get("text", ""))
            for cite in block.get("citations") or []:
                url = cite.get("url")
                if url and url not in sources:
                    sources.append(url)
        usage = res.get("usage", {})
        if usage_out is not None:
            add_usage(usage_out, usage)
        log("claude ok:", settings["model"], "in", usage.get("input_tokens"),
            "cache_read", usage.get("cache_read_input_tokens"),
            "cache_write", usage.get("cache_creation_input_tokens"),
            "out", usage.get("output_tokens"), "stop", res.get("stop_reason"))
        if res.get("stop_reason") != "pause_turn":
            break
        body["messages"] = body["messages"] + [{"role": "assistant", "content": res["content"]}]
    answer = "".join(texts).strip()
    if res.get("stop_reason") == "max_tokens":
        if not answer:
            raise TruncatedEmpty()
        answer += "\n\n(回答太长被截断了, 发\"继续\"我接着写)"
    return answer.strip(), sources


def api_error_text(e):
    """把 API 的报错整理成一句能看懂的话."""
    raw = e.read().decode("utf-8", "replace")
    log("claude http error:", e.code, raw[:300])
    try:
        detail = json.loads(raw).get("error", {}).get("message", "")
    except ValueError:
        detail = ""
    hints = {401: "API key 不对或已失效", 429: "请求太频繁或额度用完了",
             529: "Claude 服务繁忙, 稍后再试"}
    if e.code == 400 and "credit" in detail.lower():
        return "调用 Claude 出错: API 额度不足 (本月赠送额度可能已用完或过期)。"
    hint = hints.get(e.code) or detail[:120] or "未知错误"
    return f"调用 Claude 出错 (HTTP {e.code}): {hint}"


def ask_and_record(openid, msgs, settings):
    """调 Claude 并把这次的用量记到这个人名下 (出错或被截断也照记, 因为钱已经花了)."""
    used = {}
    try:
        return ask_claude(msgs, settings, used)
    finally:
        record_usage(openid, settings["model"], used)


def handle_text(openid, content, settings=None):
    lock = _user_locks.setdefault(openid, threading.Lock())
    with lock:
        with _lock:
            history = load_json("history.json", {})
            msgs = history.get(openid, [])
        with _lock:
            pending = _pending_images.pop(openid, [])
        blocks, failed = [], 0
        for item in pending:
            block = fetch_image(item)
            if block:
                blocks.append(block)
            else:
                failed += 1
        if failed:
            send_text(openid, f"有 {failed} 张图片没下载成功, 先按能看到的回答。")
        if blocks:
            log("images attached:", len(blocks))
            msgs.append({"role": "user", "content": blocks + [{"type": "text", "text": content}]})
        else:
            msgs.append({"role": "user", "content": content})
        msgs = trim_history(msgs)
        send_typing(openid)
        try:
            answer, sources = ask_and_record(openid, msgs, settings or get_settings(openid))
        except urllib.error.HTTPError as e:
            send_text(openid, api_error_text(e))
            return
        except TruncatedEmpty:
            log("truncated before any text")
            send_text(openid, "这次思考把输出上限用光了, 没来得及写正文。请再发一次, 或把思考强度调低一档。")
            return
        except Exception as e:  # 超时、断网等
            log("claude error:", repr(e))
            send_text(openid, "调用 Claude 出错 (网络或超时)。稍后再试。")
            return
        if not answer:
            answer = "(Claude 没有返回文字)"
        msgs.append({"role": "assistant", "content": answer})
        with _lock:
            history = load_json("history.json", {})
            history[openid] = msgs
            save_json("history.json", history)
            cleanup_images(history)
        send_answer(openid, answer, sources)


def is_duplicate(msg_id):
    now = time.time()
    with _lock:
        for k in [k for k, t in _seen.items() if now - t > 120]:
            del _seen[k]
        if msg_id in _seen:
            return True
        _seen[msg_id] = now
        return False


def reset_history(openid):
    with _lock:
        _pending_images.pop(openid, None)
        history = load_json("history.json", {})
        history.pop(openid, None)
        save_json("history.json", history)
        cleanup_images(history)


def run_command(openid, content):
    """指令和菜单点击共用; 返回回复文字, 不是指令则返回 None."""
    if content.lower() in RESET_WORDS:
        reset_history(openid)
        return "好, 已开始新对话。"
    return handle_command(openid, content)


def stranger_hint():
    mode = join_mode(load_friends())
    if mode == "open":
        return (f"你好, 这是一个私人 AI 助手, 直接发文字提问即可。底部菜单可以切换模型、思考强度和搜索{limit_text(', ')}。\n"
                + FRIEND_NOTICE)
    if mode == "code":
        return "你好, 这是一个私人 AI 助手。请发送主人给你的口令。"
    return "你好, 这是一个私人 AI 助手。发一句话说明你是谁, 主人批准后就能用。"


def forget_user(openid):
    """对方取消关注: 腾出名额, 清掉他的对话."""
    with _lock:
        data = load_friends()
        if data["allowed"].pop(openid, None) is not None or data["pending"].pop(openid, None) is not None:
            save_json("friends.json", data)
            log("friend left:", friend_code(openid))
        history = load_json("history.json", {})
        if history.pop(openid, None) is not None:
            save_json("history.json", history)
        settings = load_json("settings.json", {})
        if settings.pop(openid, None) is not None:
            save_json("settings.json", settings)


def friend_command(openid, content):
    """朋友的指令; 返回回复文字, 不是指令返回 None."""
    low = content.lower()
    if low in RESET_WORDS:
        reset_history(openid)
        return "好, 已开始新对话。"
    cmd = low.split()[0]
    if cmd in OWNER_ONLY:
        return "这个只有主人能用。"
    if FRIEND_CAN_SWITCH:
        return handle_command(openid, content, is_owner=False)
    if cmd in ("/help", "帮助", "/status", "状态"):
        return f"直接发文字提问即可。发 /new 开始新对话{limit_text(', ')}。\n" + FRIEND_NOTICE
    if cmd.startswith("/") and cmd[1:].isalpha() and len(low.split()) <= 2:
        return "只有主人能切换设置。你可以发 /new 开始新对话。"
    return None


def non_text_reply(openid, msg):
    """主人或朋友发来的非文字消息."""
    mtype = msg.get("MsgType", "")
    if mtype == "image":
        with _lock:
            items = _pending_images.setdefault(openid, [])
            items.append({"url": msg.get("PicUrl", ""), "media_id": msg.get("MediaId", "")})
            del items[:-MAX_PENDING_IMAGES]
            n = len(items)
        return f"收到图片 (共 {n} 张)。发文字说明想问什么, 我会结合图片回答。"
    if mtype == "voice":
        return "语音我听不了。在输入框按住说话后选\"转文字\"再发送就行。"
    return "目前只支持文字和图片。"


def dispatch(msg):
    """返回要立刻回给微信的响应体 (字符串)."""
    openid = msg.get("FromUserName", "")
    mtype = msg.get("MsgType", "")
    is_click = mtype == "event" and (msg.get("Event") or "").lower() == "click"
    if mtype == "event" and not is_click:
        if (msg.get("Event") or "").lower() == "subscribe":
            if openid == get_owner():
                return passive_reply(msg, "已连接。直接发文字就行, 底部菜单可以切换模型、思考强度和搜索。")
            return passive_reply(msg, stranger_hint())
        if (msg.get("Event") or "").lower() == "unsubscribe" and openid != get_owner():
            forget_user(openid)
        return "success"
    if not is_click:
        msg_id = msg.get("MsgId") or f"{openid}:{msg.get('CreateTime')}"
        if is_duplicate(msg_id):
            return "success"
    if is_click:
        key = msg.get("EventKey") or ""
        content = key[4:] if key.startswith("CMD:") else ""
        if not content:
            return "success"
    elif mtype == "text":
        content = (msg.get("Content") or "").strip()
        if not content:
            return "success"
    elif mtype == "voice" and (msg.get("Recognition") or "").strip():
        content = msg["Recognition"].strip()  # 微信附带了语音识别结果
    else:
        content = None  # 图片、语音等

    owner = claim_owner(openid)
    if openid == owner:
        if content is None:
            return passive_reply(msg, non_text_reply(openid, msg))
        reply = run_command(openid, content)
        if reply is not None:
            return passive_reply(msg, reply)
        log("message from owner, chars:", len(content))
        threading.Thread(target=handle_text, args=(openid, content), daemon=True).start()
        return "success"

    if is_friend(openid):
        if content is None:
            return passive_reply(msg, non_text_reply(openid, msg))
        reply = friend_command(openid, content)
        if reply is not None:
            return passive_reply(msg, reply)
        if not friend_quota_ok(openid):
            return passive_reply(msg, f"今天的 {FRIEND_DAILY_LIMIT} 条已经用完了, 明天再来。")
        log("message from friend", friend_code(openid), "chars:", len(content))
        threading.Thread(target=handle_text, args=(openid, content), daemon=True).start()
        return "success"

    log("stranger:", friend_code(openid))
    if content is None or is_click:
        return passive_reply(msg, stranger_hint())
    reply = stranger_reply(openid, content)
    if reply is not None:
        return passive_reply(msg, reply)
    # 扫码即用: 刚加入, 这条消息直接回答
    if not friend_quota_ok(openid):
        return passive_reply(msg, f"今天的 {FRIEND_DAILY_LIMIT} 条已经用完了, 明天再来。")
    threading.Thread(target=handle_text, args=(openid, content), daemon=True).start()
    return "success"


class Handler(BaseHTTPRequestHandler):
    server_version = "wxbot"
    sys_version = ""

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _route(self):
        url = urlparse(self.path)
        if url.path != URL_PATH:
            self._send(404, "not found")
            return None
        query = parse_qs(url.query)
        if not check_signature(query):
            log("rejected: bad signature", self.command)
            self._send(403, "bad signature")
            return None
        return query

    def do_GET(self):  # 微信后台"提交"接口配置时的验证
        query = self._route()
        if query is not None:
            self._send(200, query.get("echostr", [""])[0])

    def do_POST(self):
        query = self._route()
        if query is None:
            return
        length = min(int(self.headers.get("Content-Length") or 0), 1 << 20)
        try:
            root = ET.fromstring(self.rfile.read(length))
            msg = {child.tag: (child.text or "") for child in root}
            body = dispatch(msg)
        except Exception as e:
            log("handler error:", repr(e))
            body = "success"  # 无论如何都应答, 免得微信提示"服务出现故障"
        ctype = "application/xml; charset=utf-8" if body.startswith("<xml>") else "text/plain; charset=utf-8"
        self._send(200, body, ctype)

    def log_message(self, fmt, *args):  # 关掉默认访问日志 (里面带签名参数)
        pass


def setup_menu():
    try:
        res = wx_post("/cgi-bin/menu/create", MENU)
        log("menu:", "ok" if res.get("errcode", 0) == 0 else f"failed {res.get('errcode')} {res.get('errmsg')}")
    except Exception as e:
        log("menu error:", repr(e))


def main():
    missing = [k for k, v in {
        "WX_TOKEN": WX_TOKEN, "WX_APPID": WX_APPID,
        "WX_APPSECRET": WX_APPSECRET, "ANTHROPIC_API_KEY": ANTHROPIC_API_KEY,
    }.items() if not v]
    if missing:
        log("缺少配置:", ", ".join(missing), "(仍会启动, 但对应功能不可用)")
    os.makedirs(DATA_DIR, exist_ok=True)
    if WX_APPID and WX_APPSECRET:
        threading.Thread(target=setup_menu, daemon=True).start()
    log(f"listening on {BIND}:{PORT}{URL_PATH}, model={MODEL}")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
