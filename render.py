#!/usr/bin/env python3
"""把一段 Markdown + LaTeX 文字渲染成 PNG 图片 (给微信里看不了的公式、表格用).

依赖 (Debian): chromium-headless-shell fonts-noto-cjk libjs-katex fonts-katex python3-markdown python3-pil
缺任何一样时 available() 返回 False, 主程序就不启用发图功能.

安全: 传进来的文字是模型写的, 一律当不可信内容处理 —— 先把 < 和 & 转义, 所以它变不成任何 HTML 标签;
页面再用 CSP 禁掉联网和外部图片; 浏览器用干净的环境变量启动, 拿不到服务的密钥.
"""
import html
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading

KATEX_DIR = "/usr/share/javascript/katex"
CHROME = shutil.which("chromium-headless-shell") or shutil.which("chromium") or ""
WIDTH = 430          # 页面宽度 (CSS 像素), 接近手机屏幕
MAX_HEIGHT = 5000    # 最多渲染这么高, 再长的内容会被截掉
SCALE = 2            # 2 倍像素, 手机上看着清楚
TIMEOUT = 60
_lock = threading.Lock()  # 服务器内存小, 一次只渲染一张

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src file: 'unsafe-inline'; style-src file: 'unsafe-inline'; font-src file:; img-src data:">
<link rel="stylesheet" href="file://%(katex)s/katex.min.css">
<style>
html,body{margin:0;background:#fff}
body{width:%(width)dpx;box-sizing:border-box;padding:18px 16px;color:#1a1a1a;
  font:17px/1.65 "Noto Sans CJK SC","Noto Sans SC",sans-serif;overflow-wrap:break-word}
h1,h2,h3,h4{line-height:1.35;margin:.9em 0 .4em}h1{font-size:1.35em}h2{font-size:1.2em}h3,h4{font-size:1.08em}
p{margin:.55em 0}ul,ol{padding-left:1.4em;margin:.5em 0}
table{border-collapse:collapse;margin:.7em 0;font-size:.92em;width:100%%}
th,td{border:1px solid #c9c9c9;padding:5px 7px;text-align:left;vertical-align:top}
th{background:#f1f3f5}
code{font:.9em "DejaVu Sans Mono","Noto Sans Mono CJK SC",monospace;background:#f3f3f3;padding:1px 4px;border-radius:3px}
pre{background:#f6f6f6;padding:10px;border-radius:6px;white-space:pre-wrap;word-break:break-all;font-size:.85em}
pre code{background:none;padding:0}
blockquote{margin:.6em 0;padding-left:.8em;border-left:3px solid #ccc;color:#555}
.katex{font-size:1.08em}.katex-display{margin:.7em 0;overflow:hidden}
#end{height:1px;width:1px;background:#fe01fd}
</style></head><body>
%(body)s
<div id="end"></div>
<script src="file://%(katex)s/katex.min.js"></script>
<script>
document.querySelectorAll("span.wxmath").forEach(function(e){
  try{katex.render(e.textContent,e,{displayMode:e.getAttribute("data-d")==="1",throwOnError:false});}catch(err){}
});
</script></body></html>"""

_MATH = re.compile(r"\$\$.+?\$\$|\\\[.+?\\\]|\\\(.+?\\\)|(?<![\\$\w])\$(?!\s)[^$\n]+?(?<![\s\\])\$(?!\d)", re.S)


def available():
    if not CHROME or not os.path.isfile(os.path.join(KATEX_DIR, "katex.min.js")):
        return False
    try:
        import markdown  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError:
        return False
    return True


def to_html(text):
    """Markdown + LaTeX -> 安全的 HTML 片段. 公式先拿出来, 免得被 Markdown 把下划线、反斜杠改坏."""
    import markdown
    formulas = []

    def stash(m):
        raw = m.group(0)
        if raw.startswith("$$") or raw.startswith("\\["):
            formulas.append((raw[2:-2], 1))
        elif raw.startswith("\\("):
            formulas.append((raw[2:-2], 0))
        else:
            formulas.append((raw[1:-1], 0))
        return f"QXMATH{len(formulas) - 1}XQ"

    def restore(m):
        tex, display = formulas[int(m.group(1))]
        return f'<span class="wxmath" data-d="{display}">{html.escape(tex.strip())}</span>'

    text = _MATH.sub(stash, text)
    text = text.replace("&", "&amp;").replace("<", "&lt;")  # 模型写的任何标签都只会显示成文字
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists", "nl2br"])
    return re.sub(r"QXMATH(\d+)XQ", restore, body)


def render(text):
    """返回 PNG 的字节; 失败抛异常."""
    from PIL import Image
    with _lock, tempfile.TemporaryDirectory(prefix="wxrender-") as tmp:
        page, shot = os.path.join(tmp, "page.html"), os.path.join(tmp, "shot.png")
        with open(page, "w", encoding="utf-8") as f:
            f.write(PAGE % {"katex": KATEX_DIR, "width": WIDTH, "body": to_html(text)})
        cmd = [CHROME, "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
               "--hide-scrollbars", "--no-first-run", "--disable-extensions", "--disable-background-networking",
               "--js-flags=--max-old-space-size=128", f"--user-data-dir={tmp}/profile",
               f"--force-device-scale-factor={SCALE}", f"--window-size={WIDTH},{MAX_HEIGHT}",
               "--virtual-time-budget=5000", f"--screenshot={shot}", "file://" + page]
        env = {"HOME": tmp, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "XDG_CACHE_HOME": tmp, "XDG_CONFIG_HOME": tmp}
        subprocess.run(cmd, env=env, cwd=tmp, timeout=TIMEOUT, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        img = Image.open(shot).convert("RGB")
        # 页面最下面放了一个特殊颜色的小点, 找到它就知道内容到哪儿结束, 把下面的空白裁掉
        px, x = img.load(), SCALE * 16
        end = next((y for y in range(img.height)
                    if abs(px[x, y][0] - 254) + abs(px[x, y][1] - 1) + abs(px[x, y][2] - 253) < 40), None)
        if end is not None:
            img.paste((255, 255, 255), (0, end, SCALE * 30, min(end + SCALE * 3, img.height)))  # 把标记点涂白
            img = img.crop((0, 0, img.width, min(end + SCALE * 14, img.height)))
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()


if __name__ == "__main__":  # 用法: python3 render.py 输入.md 输出.png
    if not available():
        sys.exit("渲染工具没装全")
    with open(sys.argv[1], encoding="utf-8") as f:
        data = render(f.read())
    with open(sys.argv[2], "wb") as f:
        f.write(data)
    print("ok", len(data), "bytes")
