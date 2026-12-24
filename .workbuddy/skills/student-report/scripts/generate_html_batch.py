#!/usr/bin/env python3
"""批量单次课堂报告 → 自包含 HTML（按学生姓名切换）。

数据源：双提数学后台接口（backend_client.BackendClient）。
  - 真实模式：浏览器沙箱登录拿 x-token → 调接口取全班学生/考勤/小黑板分析。
  - 演示模式：--mock，使用与接口同形状的样例数据，无需凭证即可预览。

报告维度与既有「单次课堂报告（类型 B）」完全一致：课堂亮点 / 小黑板完成情况与分析
（表扬点含正确作答图、提升点含错误/未写图）/ 我们一起努力的方向 / 下次课小目标。

输出：单个 HTML 文件，顶部绿色头图 + 姓名切换器（芯片），点击学生姓名即切换其报告；
所有小黑板图片以 base64 内嵌，离线可看。

用法：
  # 演示（无需凭证）
  python generate_html_batch.py --mock --product-name "L-初三二物理" --class-seq "2026-10-17 讲次" \
      --co-teacher "蔡笑铮" --out ./reports

  # 真实（首次会打开沙箱浏览器登录）
  python generate_html_batch.py --product-name "L-初三二物理" --class-seq 3 --co-teacher "蔡笑铮" \
      --out ./reports
"""
import argparse
import base64
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from backend_client import BackendClient, normalize_class_seq  # noqa: E402
from report_content import (build_student_record, build_blocks,  # noqa: E402
                            build_class_overview, build_history_series,
                            format_class_time)

HEX = {
    "brand": "#0AA860", "brand_dark": "#067A45", "brand_light": "#35C97E",
    "brand_deep": "#059152", "text": "#2B2F33", "gray": "#8A9299",
    "blue": "#4A7FB5", "green": "#0AA860", "lightgreen": "#E9F7EF",
    "orange": "#D08A3E", "lightorange": "#FBEEDD", "page": "#F4F6F8",
    "card": "#FFFFFF", "line": "#E6EAEE",
}


def esc(t: str) -> str:
    return (str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def load_image_datauri(url_or_path: str, token: str | None, max_side: int = 1280,
                       quality: int = 82) -> str | None:
    """本地文件直接读取；远程 URL 带 x-token 下载。统一压缩后转 base64，避免全部展现后体积过大。"""
    if not url_or_path:
        return None
    p = Path(url_or_path)
    if p.exists() and p.is_file():
        data = p.read_bytes()
        return _resize_and_encode(data, max_side, quality)
    if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
        # 偶发 502/超时重试（质检会核对图片数，缺图会直接报 FAIL）
        last = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    url_or_path,
                    headers={"x-token": token} if token else {})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = r.read()
                return _resize_and_encode(data, max_side, quality)
            except Exception as e:
                last = e
                if attempt < 2:
                    time.sleep(0.6 * (attempt + 1))
        print(f"[warn] 小黑板图片下载失败（已重试3次）：{url_or_path} -> {last}",
              file=sys.stderr)
    return None


def _resize_and_encode(data: bytes, max_side: int, quality: int) -> str | None:
    """把图片等比缩到最长边 max_side 以内，重新编码为 JPEG base64。失败回退原图。"""
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(data))
        img = img.convert("RGB")
        if max(img.size) > max_side:
            scale = max_side / max(img.size)
            img = img.resize((int(img.size[0] * scale), int(img.size[1] * scale)),
                             Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        b = buf.getvalue()
        return "data:image/jpeg;base64," + base64.b64encode(b).decode("ascii")
    except Exception as e:
        print(f"[warn] 图片压缩失败，使用原图：{e}", file=sys.stderr)
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


_Q_CROP_CACHE: dict = {}


def _crop_light_region(data: bytes):
    """自动裁出图中白底亮区（原题题干）。纯黑图返回 None。纯 PIL，无 numpy。"""
    from io import BytesIO
    from PIL import Image
    gray = Image.open(BytesIO(data)).convert("L")
    w, h = gray.size
    if not w or not h:
        return None
    thr, ratio = 170, 0.35
    sw = min(w, 400)
    sh = max(1, int(h * sw / w))
    px = gray.resize((sw, sh)).load()
    col = [sum(1 for y in range(sh) if px[x, y] > thr) / sh for x in range(sw)]
    bright = [x for x, v in enumerate(col) if v > ratio]
    if not bright:
        return None                      # 纯黑「未参与作答」图
    segs, s, prev = [], bright[0], bright[0]
    for x in bright[1:]:
        if x - prev > 3:
            segs.append((s, prev))
            s = x
        prev = x
    segs.append((s, prev))
    a, b = max(segs, key=lambda t: t[1] - t[0])
    x0, x1 = int(a * w / sw), int(b * w / sw)
    if x1 - x0 < w * 0.08:               # 亮区太窄（可能只是水印），不算题干
        return None
    sub = gray.crop((x0, 0, x1 + 1, h))
    ssw = min(sub.width, 400)
    ssh = max(1, int(h * ssw / sub.width))
    p2 = sub.resize((ssw, ssh)).load()
    rows = [y for y in range(ssh)
            if sum(1 for x in range(ssw) if p2[x, y] > thr) / ssw > ratio]
    y0 = int(rows[0] * h / ssh) if rows else 0
    y1 = int(rows[-1] * h / ssh) if rows else h
    pad = 8
    box = (max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad))
    return Image.open(BytesIO(data)).convert("RGB").crop(box)


def question_crop_datauri(url: str, token: str | None) -> str | None:
    """下载小黑板图并裁出原题题干，返回 base64。带结果缓存，纯黑图返回 None。"""
    if not url:
        return None
    if url in _Q_CROP_CACHE:
        return _Q_CROP_CACHE[url]
    result = None
    if url.startswith("http://") or url.startswith("https://"):
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers={"x-token": token} if token else {})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = r.read()
                cropped = _crop_light_region(data)
                if cropped is not None:
                    from io import BytesIO
                    buf = BytesIO()
                    cropped.save(buf, format="JPEG", quality=88, optimize=True)
                    result = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
                break
            except Exception:
                if attempt == 0:
                    time.sleep(0.5)
    _Q_CROP_CACHE[url] = result
    return result


def find_question_crop(urls: list, token: str | None) -> str | None:
    """按候选顺序尝试裁出原题图（用于纯黑「未参与作答」照片）。"""
    for u in urls or []:
        uri = question_crop_datauri(u, token)
        if uri:
            return uri
    return None


# ----------------------------- 单学生 block → HTML -----------------------------
def render_blocks_html(blocks: list, token: str | None) -> str:
    parts = []

    for b in blocks:
        t = b["type"]
        if t == "band":
            # v1.4：先课程名称、再第几次课、再上课时间
            course = b.get("course") or b.get("meta") or ""
            class_time = b.get("class_time") or ""
            time_line = (f'<div class="stu-time">上课时间：{esc(class_time)}</div>'
                         if class_time else "")
            parts.append(f"""
      <div class="stu-band">
        <div class="stu-title">{esc(b['title'])}</div>
        <div class="stu-course">{esc(course)}</div>
        <div class="stu-sub">{esc(b['sub'])}</div>
        {time_line}
      </div>""")
        elif t == "infocard":
            cells = "".join(
                f'<div class="info-cell"><div class="info-lbl">{esc(k)}</div>'
                f'<div class="info-val">{esc(v)}</div></div>'
                for k, v in b["rows"])
            parts.append(f'<div class="info-card">{cells}</div>')
        elif t == "metrics":
            chips = "".join(
                f'<div class="metric"><div class="metric-val" style="color:{esc(c)}">'
                f'{esc(v)}</div><div class="metric-lbl">{esc(l)}</div></div>'
                for v, l, c in b["items"])
            parts.append(f'<div class="metrics">{chips}</div>')
        elif t == "card":
            inner = "".join(render_inner(sub, token) for sub in b["body"])
            parts.append(f"""
      <div class="card">
        <div class="card-title"><span class="bar"></span>{esc(b['title'])}</div>
        <div class="card-body">{inner}</div>
      </div>""")
        elif t == "cat":
            style = {
                "correct": (HEX["lightgreen"], HEX["brand_dark"]),
                "wrong": (HEX["lightorange"], HEX["orange"]),
                "blank": ("#EDF1F5", "#4A7FB5"),
            }.get(b.get("cat"), (HEX["lightorange"], HEX["orange"]))
            tint, chex = style
            # 逐图左右表格：左侧小黑板原图（可点击放大），右侧该图点评
            rows = ""
            for u in b.get("units", []):
                uri = load_image_datauri(u.get("img"), token)
                if uri:
                    left = (f'<div class="xhb-row-img">'
                            f'<img class="zoomable" src="{uri}" alt="{esc(u["cap"])}" '
                            f'onclick="openZoom(this)" title="点击放大查看细节"/>'
                            f'<div class="xhb-cap">{esc(u["cap"])} · 点击图片可放大</div></div>')
                else:
                    left = '<div class="xhb-row-img xhb-noimg">该轮小黑板图片暂不可用</div>'

                if u.get("is_blank"):
                    # v1.5 未作答：右侧展示「未作答」标签 + 原题 + 知识点
                    tag = "未参与作答" if u.get("no_participation") else "未作答"
                    seg = (f'<div class="blank-badge">{esc(tag)}</div>')
                    # 原题：裁出白底题干，让家长看清孩子没做哪道题
                    q_uri = find_question_crop(u.get("question_imgs", []), token)
                    if q_uri:
                        seg += (f'<div class="q-img"><div class="q-img-lbl">原题</div>'
                                f'<img src="{q_uri}" alt="原题：{esc(u.get("question",""))}" '
                                f'onclick="openZoom(this)" title="点击放大原题"/>'
                                f'<div class="q-img-cap">原题题干 · 点击可放大</div></div>')
                    seg += (f'<div class="rv-block">'
                            f'<div class="rv-title" style="color:#4A7FB5">原题题目</div>'
                            f'<div class="rv-line">• {esc(u.get("question") or "本轮原题")}</div></div>')
                    if u.get("knowledge"):
                        seg += (f'<div class="rv-block">'
                                f'<div class="rv-title" style="color:#0AA860">涉及知识点</div>'
                                f'<div class="rv-line">• {esc(u["knowledge"])}</div></div>')
                    # v1.7：混合题照片（一题未做、另一题做对）也展示真实肯定
                    if u.get("good"):
                        lis = "".join(f'<div class="rv-line">• {_emphasize_quoted(x)}</div>'
                                      for x in u["good"])
                        seg += (f'<div class="rv-block">'
                                f'<div class="rv-title" style="color:#0AA860">做得好的点</div>'
                                f'{lis}</div>')
                    # v1.6：去掉「建议对照课堂讲解补齐本题，再把解题思路讲一遍」等空泛句
                    right = f'<div class="xhb-row-review">{seg}</div>'
                else:
                    segs = ""
                    # v1.7：中性段标题；good 排在首位（先看见努力，再谈改进）
                    seg_specs = [("good", "做得好的点", "#0AA860"),
                                 ("bad", "待订正的点", "#D08A3E"),
                                 ("stuck", "卡住的地方", "#4A7FB5")]
                    for key, label, color in seg_specs:
                        lines = u.get(key) or []
                        if not lines:
                            continue
                        lis = "".join(
                            f'<div class="rv-line">• {_emphasize_quoted(x)}</div>'
                            for x in lines)
                        segs += (f'<div class="rv-block">'
                                 f'<div class="rv-title" style="color:{color}">{label}</div>'
                                 f'{lis}</div>')
                    if not segs:
                        segs = '<div class="rv-line">本轮暂无逐题点评。</div>'
                    right = f'<div class="xhb-row-review">{segs}</div>'
                rows += f'<div class="xhb-row">{left}{right}</div>'
            # 兜底：无逐图数据时沿用旧的文字+图片网格（PDF / 兼容）
            if not rows and (b.get("items") or b.get("images")):
                items = "".join(f'<div class="bullet">• {esc(it)}</div>' for it in b.get("items", []))
                imgs = ""
                for url, cap in b.get("images", []):
                    uri = load_image_datauri(url, token)
                    if uri:
                        imgs += (f'<div class="xhb-img"><img src="{uri}" alt="{esc(cap)}"/>'
                                 f'<div class="xhb-cap">{esc(cap)}</div></div>')
                rows = items + (f'<div class="xhb-grid">{imgs}</div>' if imgs else "")
            parts.append(f"""
      <div class="accent" style="background:{tint};border-color:{chex}">
        <div class="accent-title" style="color:{chex}">{esc(b['title'])}</div>
        <div class="accent-body">{rows}</div>
      </div>""")
        elif t == "footnote":
            parts.append(f'<div class="footnote">{esc(b["text"])}</div>')
    return "\n".join(parts)


def _highlight_text(text: str, marks: list) -> str:
    """把文本里的重要数据片段上色（v1.6：仅颜色，不加粗）。

    用占位符法一次替换：按片段长度降序，先把命中片段换成不含中文的占位符，
    最后统一替换成 <span class="hl">。避免重叠片段把已生成的 HTML 标签
    内部再次替换、造成嵌套错乱。
    """
    safe = esc(text)
    frags = []
    for frag, color in marks or []:
        f = esc(frag)
        if f and f in safe and f not in [x[0] for x in frags]:
            frags.append((f, color))
    frags.sort(key=lambda x: len(x[0]), reverse=True)
    holders = []
    for i, (f, color) in enumerate(frags):
        holder = f"\x00HL{i}\x00"
        if f in safe:
            safe = safe.replace(f, holder, 1)
            holders.append((holder, f, color))
    for holder, f, color in holders:
        safe = safe.replace(holder,
                            f'<span class="hl" style="color:{color}">{f}</span>')
    return safe


def _emphasize_quoted(text: str) -> str:
    """把「」包裹的知识点 / 方法名着色强调（仅颜色，不加粗）。"""
    safe = esc(text)
    return re.sub(r"「[^」]+」",
                  lambda m: f'<span class="kp">{m.group(0)}</span>', safe)


_SM_ROW = {"正确": "correct", "有错需订正": "wrong", "未作答": "blank"}


def _render_summary_items(items: list) -> str:
    """v2.8 总结模块（小黑板完成情况与分析）结构化渲染，突出视觉重点。

      · 首行「本次小黑板共 N 题…」→ 三格数字概览条（总题数 / 已批改 / 正确率）；
      · 分类行「正确 · N 题：…」→ 彩色状态胶囊 + 浅底行 + 分题名标签；
      · 其他（无记录提示等）沿用原 bullet。
    仅改变 HTML 外观，文案与颜色口径不变：
      · 分类行仍是 <div class="bullet hl-bullet sm-row ...">，
      · 标签 / 题名仍用 <span class="hl" style="color:…">（质检据此核对题名配色）。
    """
    parts = []
    for it in items:
        if not isinstance(it, dict):
            parts.append(f'<div class="bullet">• {esc(it)}</div>')
            continue
        text = it.get("text") or ""
        marks = it.get("hl") or []

        # ① 首行总览 → 数字概览条
        m_total = re.match(r"本次小黑板共\s*(\d+)\s*题", text)
        m_pct = re.search(r"正确率\s*(\d+)%", text)
        if m_total and m_pct:
            m_graded = re.search(r"已批改\s*(\d+)\s*题", text)
            pct_col = next((c for f, c in marks if "正确率" in f), "#D9534F")
            cells = [
                f'<div class="sm-stat"><div class="sm-num" style="color:#2B2F33">'
                f'{m_total.group(1)}<span class="sm-unit"> 题</span></div>'
                f'<div class="sm-lbl">总题数</div></div>']
            if m_graded:
                cells.append(
                    f'<div class="sm-stat"><div class="sm-num" style="color:#2B2F33">'
                    f'{m_graded.group(1)}<span class="sm-unit"> 题</span></div>'
                    f'<div class="sm-lbl">已批改</div></div>')
            cells.append(
                f'<div class="sm-stat"><div class="sm-num" style="color:{esc(pct_col)}">'
                f'{m_pct.group(1)}<span class="sm-unit">%</span></div>'
                f'<div class="sm-lbl">正确率</div></div>')
            sub = ('<div class="sm-sub">尚未批改</div>' if "尚未批改" in text else "")
            parts.append(f'<div class="sm-stats">{"".join(cells)}</div>{sub}')
            continue

        # ② 分类行 → 状态胶囊 + 题名标签（一行一色）
        m_row = re.match(r"^(正确|有错需订正|未作答)\s*·\s*(\d+)\s*题：(.*)$", text, re.S)
        if m_row:
            label, num, rest = m_row.group(1), m_row.group(2), m_row.group(3)
            kcls = _SM_ROW[label]
            col = next((c for f, c in marks if f == label), "#2B2F33")
            qs = re.findall(r"「[^」]+」", rest)
            tags = "".join(f'<span class="hl" style="color:{esc(col)}">{esc(q)}</span>'
                           for q in qs)
            parts.append(
                f'<div class="bullet hl-bullet sm-row sm-{kcls}">'
                f'<span class="sm-head"><span class="hl" style="color:{esc(col)}">{esc(label)}</span>'
                f'<span class="sm-sep">·</span>'
                f'<span class="hl" style="color:{esc(col)}">{num} 题</span></span>'
                f'<span class="sm-items">{tags}</span></div>')
            continue

        # ③ 其他：沿用原样式
        parts.append(f'<div class="bullet hl-bullet">• {_highlight_text(text, marks)}</div>')
    return "".join(parts)


def render_inner(sub: dict, token: str | None) -> str:
    t = sub["type"]
    if t == "para":
        return f'<p class="para">{esc(sub["text"])}</p>'
    if t == "bullets":
        return "".join(f'<div class="bullet">• {esc(it)}</div>' for it in sub["items"])
    if t == "hl_bullets":
        return _render_summary_items(sub["items"])
    if t == "table":
        head = "".join(f"<th>{esc(h)}</th>" for h in sub["headers"])
        rows = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>"
                       for r in sub["rows"])
        return f'<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>'
    if t == "image":
        uri = load_image_datauri(sub["path"], token)
        if not uri:
            return ""
        return (f'<div class="xhb-img"><img src="{uri}" alt="{esc(sub["caption"])}"/>'
                f'<div class="xhb-cap">{esc(sub["caption"])}</div></div>')
    return ""


# ----------------------------- 组装整页 HTML -----------------------------
CSS = """
* { box-sizing: border-box; }
body { margin:0; background:#F4F6F8; color:#2B2F33;
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Hiragino Sans GB",sans-serif;
  line-height:1.8; letter-spacing:.3px; }
.topbar { background:linear-gradient(135deg,#35C97E 0%,#059152 100%);
  color:#fff; padding:26px 22px 20px; }
.topbar h1 { margin:0; font-size:24px; letter-spacing:1px; }
.topbar .sub { margin-top:6px; font-size:13px; opacity:.92; letter-spacing:.5px; }
.topbar .course { margin-top:4px; font-size:12px; opacity:.8; }
.switcher { position:sticky; top:0; z-index:20; background:#fff;
  border-bottom:1px solid #E6EAEE; padding:10px 14px; display:flex; gap:8px;
  overflow-x:auto; box-shadow:0 2px 8px rgba(0,0,0,.04); }
.switcher .chip { flex:0 0 auto; padding:7px 16px; border-radius:20px; cursor:pointer;
  font-size:14px; color:#067A45; background:#E9F7EF; border:1px solid #CDEBD9;
  white-space:nowrap; transition:all .15s; }
.switcher .chip:hover { background:#D5F0E1; }
.switcher .chip.active { background:#0AA860; color:#fff; border-color:#0AA860; font-weight:600; }
.wrap { max-width:820px; margin:0 auto; padding:20px 16px 60px; }
.student-report { display:none; }
.student-report.active { display:block; }
/* v2.4 班级整体概览（独立 class，不进 .student-report 切分）*/
.class-overview { display:none; }
.class-overview.active { display:block; }
.ov-note { font-size:13px; color:#5A636B; line-height:1.8; margin-top:2px; }
.ov-grades { margin-top:12px; margin-bottom:0; }
/* 全班作答明细：品牌绿浅底表头 + 胶囊状态 + 三色占比条 */
.ov-table-wrap { border:1px solid #E0E8E4; border-radius:12px; overflow-x:auto;
  -webkit-overflow-scrolling:touch; margin-top:6px; background:#fff; }
table.ov-roster { width:100%; min-width:720px; border-collapse:separate; border-spacing:0;
  margin:0; font-size:13px; }
table.ov-roster thead th { background:linear-gradient(180deg,#F4FBF7,#E9F7EF);
  color:#067A45; font-size:12px; font-weight:700; letter-spacing:.4px; padding:10px 10px;
  white-space:nowrap; border:none; border-bottom:1px solid #CFE9DB; text-align:left; }
table.ov-roster thead th.ov-c { text-align:center; }
table.ov-roster tbody td { padding:10px 10px; border:none; border-bottom:1px solid #EEF2F0;
  white-space:nowrap; vertical-align:middle; background:transparent; color:#2B2F33; font-size:13px; }
table.ov-roster tbody tr:last-child td { border-bottom:none; }
table.ov-roster tbody tr:nth-child(even) { background:#F8FBF9; }
table.ov-roster tbody tr:hover { background:#EFF8F3; }
table.ov-roster td.ov-c { text-align:center; }
.ov-idx { display:inline-block; width:22px; color:#A6AFB6; font-size:12px; }
.ov-name { font-weight:600; color:#2B2F33; }
.ov-qn { font-size:11px; color:#98A2A9; margin-left:6px; }
.ov-pill { display:inline-block; padding:1px 9px; border-radius:10px; font-size:12px;
  line-height:1.75; white-space:nowrap; }
.ov-pill.k-green { background:#E9F7EF; color:#067A45; }
.ov-pill.k-blue { background:#EDF3F9; color:#3E6D9C; }
.ov-pill.k-amber { background:#FBF0E2; color:#B06A1F; }
.ov-pill.k-gray { background:#F0F3F5; color:#7B858D; }
.ov-dist { display:flex; flex-direction:column; gap:4px; min-width:118px; }
.ov-dist-nums { font-size:12px; line-height:1.4; letter-spacing:.2px; }
.ov-dist-nums .c-ok { color:#0AA860; font-weight:600; }
.ov-dist-nums .c-err { color:#D08A3E; font-weight:600; }
.ov-dist-nums .c-blank { color:#8A9299; font-weight:600; }
.ov-dist-nums .sep { color:#C9D1D6; margin:0 2px; }
.ov-bar { display:flex; height:5px; border-radius:3px; overflow:hidden; background:#EEF2F0; }
.ov-bar i { display:block; height:100%; }
.ov-bar i.b-ok { background:#0AA860; }
.ov-bar i.b-err { background:#E2A452; }
.ov-bar i.b-blank { background:#C9D1D6; }
.ov-acc { font-weight:700; font-size:13px; line-height:1.4; }
.ov-acc-bar { height:4px; border-radius:2px; background:#EEF2F0; margin:3px auto 0;
  max-width:52px; overflow:hidden; }
.ov-acc-bar i { display:block; height:100%; border-radius:2px; }
.ov-grade { display:inline-block; min-width:34px; text-align:center; padding:1px 8px;
  border-radius:9px; font-size:12px; font-weight:700; line-height:1.75; }
.ov-grade.g-a { background:#E3F6EC; color:#0A8A52; }
.ov-grade.g-ba { background:#EAF2F8; color:#3E6D9C; }
.ov-grade.g-b { background:#FBF0E2; color:#B06A1F; }
.ov-grade.g-n { background:#F0F3F5; color:#8A9299; font-weight:400; }
.ov-top-title { font-size:13px; font-weight:700; color:#2B2F33; margin:10px 0 4px; }
.ov-top-title:first-child { margin-top:0; }
.ov-top-item { display:flex; align-items:baseline; gap:8px; padding:6px 0;
  border-top:1px dashed #E6EAEE; font-size:13px; line-height:1.7; }
.ov-top-item:first-of-type { border-top:none; }
.ov-top-rank { flex:0 0 auto; width:20px; height:20px; line-height:20px; text-align:center;
  border-radius:50%; background:#EDF1F5; color:#4A7FB5; font-size:12px; font-weight:700; }
.ov-top-prob { font-weight:600; color:#2B2F33; }
.ov-top-meta { color:#8A9299; font-size:12px; }
.ov-empty { font-size:13px; color:#8A9299; }
.stu-band { background:linear-gradient(135deg,#35C97E,#059152); color:#fff;
  border-radius:14px; padding:22px 20px; margin-bottom:18px; position:relative; overflow:hidden; }
.stu-band::after { content:""; position:absolute; right:-30px; top:-30px; width:120px; height:120px;
  background:rgba(255,255,255,.10); border-radius:50%; }
/* v3.0 每个 tab 右上角「导出图片」 */
.export-btn { position:absolute; top:14px; right:14px; z-index:3; display:inline-flex;
  align-items:center; gap:5px; padding:5px 12px 5px 10px; border-radius:16px;
  border:1px solid rgba(255,255,255,.55); background:rgba(255,255,255,.18); color:#fff;
  font-size:12px; font-family:inherit; letter-spacing:.3px; cursor:pointer; line-height:1.6;
  transition:background .15s; }
.export-btn:hover { background:rgba(255,255,255,.32); }
.export-btn:active { background:rgba(255,255,255,.42); }
.export-btn:focus-visible { outline:2px solid #fff; outline-offset:1px; }
.export-btn[disabled] { opacity:.72; cursor:default; }
.export-btn svg { width:13px; height:13px; display:block; }
#exp-toast { position:fixed; left:50%; bottom:26px; transform:translateX(-50%) translateY(10px);
  background:rgba(24,32,28,.9); color:#fff; font-size:13px; padding:8px 16px; border-radius:18px;
  opacity:0; pointer-events:none; transition:opacity .2s, transform .2s; z-index:130;
  max-width:86vw; text-align:center; line-height:1.6; }
#exp-toast.show { opacity:1; transform:translateX(-50%) translateY(0); }
@media (max-width:560px){
  .stu-band { padding-right:64px; }
  .export-btn { padding:7px; border-radius:50%; }
  .export-btn .exp-txt { display:none; }
}
.stu-title { font-size:22px; font-weight:700; letter-spacing:1px; }
.stu-course { margin-top:8px; font-size:13px; font-weight:600; opacity:.95;
  line-height:1.6; letter-spacing:.3px; }
.stu-sub { margin-top:4px; font-size:13px; opacity:.92; }
.stu-time { margin-top:4px; font-size:12px; opacity:.9;
  display:inline-block; padding:2px 10px; border-radius:12px;
  background:rgba(255,255,255,.18); }
.stu-meta { margin-top:3px; font-size:12px; opacity:.82; }
.info-card { display:grid; grid-template-columns:1fr 1fr; gap:1px; background:#E6EAEE;
  border:1px solid #E6EAEE; border-radius:12px; overflow:hidden; margin-bottom:16px; }
.info-cell { background:#fff; padding:10px 14px; }
.info-lbl { font-size:11px; color:#8A9299; letter-spacing:.5px; }
.info-val { font-size:15px; color:#2B2F33; font-weight:600; margin-top:2px; }
.metrics { display:flex; gap:10px; margin-bottom:18px; flex-wrap:wrap; }
.metric { flex:1 1 0; min-width:90px; background:#fff; border:1px solid #E6EAEE; border-radius:12px;
  text-align:center; padding:12px 6px; }
.metric-val { font-size:20px; font-weight:700; line-height:1.3; }
.metric-lbl { font-size:11px; color:#8A9299; margin-top:3px; letter-spacing:.5px; }
.metric-pct { font-size:13px; font-weight:600; margin-left:4px; opacity:.72; }
.card { background:#fff; border:1px solid #E6EAEE; border-radius:12px; padding:16px 18px;
  margin-bottom:16px; }
.card-title { font-size:16px; font-weight:700; color:#2B2F33; margin-bottom:10px;
  display:flex; align-items:center; gap:8px; }
.card-title .bar { display:inline-block; width:4px; height:16px; border-radius:2px;
  background:#0AA860; }
.card-body p.para { margin:0 0 6px; font-size:14px; }
.bullet { font-size:14px; margin:5px 0; padding-left:4px; }
.accent { border:1px solid; border-radius:12px; padding:14px 18px; margin-bottom:16px; }
.accent-title { font-size:15px; font-weight:700; margin-bottom:8px; }
.accent-body .bullet { font-size:14px; }
.xhb-img { margin:12px 0 4px; text-align:center; }
.xhb-img img { max-width:100%; max-height:520px; border-radius:8px; border:1px solid #ddd; }
.xhb-cap { font-size:12px; color:#8A9299; margin-top:6px; }
.xhb-grid { display:grid; grid-template-columns:1fr 1fr; gap:10px; margin:12px 0 4px; }
.xhb-grid .xhb-img { margin:0; }
.xhb-grid .xhb-img img { width:100%; max-height:300px; object-fit:contain; background:#fff; }
/* 逐图左右表格：左图 + 右点评 */
.xhb-row { display:grid; grid-template-columns: minmax(0,1fr) minmax(0,1fr);
  gap:16px; padding:14px 0; border-top:1px dashed #DCE3E8; align-items:start; }
.xhb-row:first-child { border-top:none; padding-top:2px; }
.xhb-row-img { min-width:0; }
.xhb-row-img img.zoomable { width:100%; max-height:360px; object-fit:contain; background:#fff;
  border:1px solid #D8DEE3; border-radius:8px; cursor:zoom-in; display:block;
  transition:box-shadow .15s; }
.xhb-row-img img.zoomable:hover { box-shadow:0 3px 12px rgba(0,0,0,.14); }
.xhb-row-img .xhb-cap { margin-top:6px; font-size:12px; color:#8A9299; line-height:1.6; }
.xhb-noimg { font-size:13px; color:#8A9299; padding:30px 8px; text-align:center;
  background:#F4F6F8; border:1px dashed #D8DEE3; border-radius:8px; }
.xhb-row-review { min-width:0; }
.hl-bullet { line-height:1.9; }
/* 总结模块（v2.8）：数字概览条 + 一行一色分类胶囊行 */
.sm-stats { display:flex; gap:10px; flex-wrap:wrap; margin:2px 0 12px; }
.sm-stat { flex:1 1 0; min-width:92px; background:#F7FAF9; border:1px solid #E8F0EC;
  border-radius:10px; text-align:center; padding:8px 6px; }
.sm-num { font-size:22px; font-weight:700; line-height:1.3; }
.sm-unit { font-size:12px; font-weight:400; color:#8A9299; margin-left:1px; }
.sm-lbl { font-size:11px; color:#8A9299; margin-top:2px; letter-spacing:.5px; }
.sm-sub { font-size:12px; color:#8A9299; margin:-6px 0 10px; }
.sm-row { margin:8px 0 0; padding:10px 12px; border-radius:10px;
  border-left:3px solid #E6EAEE; line-height:1.8; }
.sm-correct { background:#F4FBF7; border-left-color:#0AA860; }
.sm-wrong { background:#FDF6EC; border-left-color:#D08A3E; }
.sm-blank { background:#F3F7FB; border-left-color:#4A7FB5; }
.sm-head { display:inline-flex; align-items:center; gap:5px; }
.sm-head .hl { font-size:14px; }
.sm-sep { color:#C2CBD1; font-size:12px; }
.sm-items { display:flex; flex-wrap:wrap; gap:6px; margin-top:5px; }
.sm-items .hl { display:inline-block; padding:1px 9px; border-radius:8px;
  font-size:13px; line-height:1.8; }
.sm-correct .sm-items .hl { background:#E3F6EC; }
.sm-wrong .sm-items .hl { background:#FBEEDD; }
.sm-blank .sm-items .hl { background:#E7EEF6; }
/* v1.6：强调只改字色，不加粗 */
.hl { font-weight:400; }
.kp { color:#0B7A55; font-weight:400; }
.rv-block { margin-bottom:10px; }
.rv-block:last-child { margin-bottom:0; }
.rv-title { font-size:13px; font-weight:700; margin-bottom:4px; letter-spacing:.3px; }
.rv-line { font-size:13px; line-height:1.75; margin:2px 0; color:#3A4046; padding-left:2px; }
/* 语义分段后的短句：竖线引导，逐条易读 */
.rv-block .rv-line { padding-left:12px; position:relative; }
.rv-block .rv-line::before { content:""; position:absolute; left:2px; top:.7em;
  width:4px; height:4px; border-radius:50%; background:#B9C2C9; }
/* v1.5 未作答：徽章 + 原题图 */
.blank-badge { display:inline-block; padding:3px 12px; border-radius:14px;
  background:#4A7FB5; color:#fff; font-size:12px; font-weight:700;
  letter-spacing:.6px; margin-bottom:10px; }
.q-img { margin:2px 0 12px; border:1px solid #D8DEE3; border-radius:8px;
  padding:8px; background:#fff; }
.q-img-lbl { display:inline-block; font-size:11px; font-weight:700; color:#4A7FB5;
  background:#EDF1F5; border-radius:6px; padding:1px 8px; margin-bottom:6px; }
.q-img img { width:100%; max-height:220px; object-fit:contain; cursor:zoom-in;
  border-radius:4px; display:block; }
.q-img img:hover { box-shadow:0 2px 10px rgba(0,0,0,.12); }
.q-img-cap { font-size:11px; color:#8A9299; margin-top:5px; }
@media (max-width:620px){
  .xhb-row { grid-template-columns:1fr; gap:10px; }
  .xhb-grid { grid-template-columns:1fr; }
}
/* 点击放大灯箱 */
.lightbox { display:none; position:fixed; inset:0; z-index:100; background:rgba(18,22,26,.90);
  align-items:center; justify-content:center; flex-direction:column; padding:24px; }
.lightbox.show { display:flex; }
.lightbox img { max-width:96vw; max-height:84vh; object-fit:contain; border-radius:6px;
  background:#fff; box-shadow:0 8px 40px rgba(0,0,0,.5); }
.lightbox .lb-cap { color:#fff; font-size:13px; margin-top:14px; opacity:.9; text-align:center;
  max-width:90vw; line-height:1.6; }
.lightbox .lb-close { position:absolute; top:18px; right:24px; color:#fff; font-size:30px;
  line-height:1; cursor:pointer; width:40px; height:40px; text-align:center;
  border:1px solid rgba(255,255,255,.5); border-radius:50%; }
.lightbox .lb-tip { position:absolute; bottom:14px; color:#fff; font-size:12px; opacity:.6; }
table { width:100%; border-collapse:collapse; font-size:13px; margin-top:4px; }
th { background:#0AA860; color:#fff; padding:7px 8px; text-align:left; }
td { border:1px solid #E6EAEE; padding:7px 8px; }
tbody tr:nth-child(even) { background:#F4F6F8; }
/* v2.9 历史正确率迷你折线 + 弹窗 */
table.ov-roster tbody td.hs-cell { padding:6px 8px; }
.hs-th-sub { font-size:10px; font-weight:400; color:#7B858D; margin-top:1px; letter-spacing:0; }
.hs-btn { border:none; background:transparent; padding:2px; margin:0; cursor:pointer;
  line-height:0; border-radius:6px; }
.hs-btn:hover { background:#E9F4EF; }
.hs-btn:focus-visible { outline:2px solid #35C97E; outline-offset:1px; }
.hs-spark { display:block; overflow:visible; }
.hs-none { color:#A6AFB6; font-size:13px; }
.hist-modal { display:none; position:fixed; inset:0; z-index:110; background:rgba(18,22,26,.55);
  align-items:center; justify-content:center; padding:18px; }
.hist-modal.show { display:flex; }
.hist-box { background:#fff; border-radius:16px; width:min(680px,100%); max-height:92vh;
  overflow:auto; padding:18px 20px 14px; box-shadow:0 12px 48px rgba(0,0,0,.28); }
.hist-top { display:flex; align-items:flex-start; justify-content:space-between; gap:10px; }
.hist-title { font-size:17px; font-weight:700; color:#2B2F33; }
.hist-sub { font-size:12px; color:#8A9299; margin-top:3px; line-height:1.6; }
.hist-x { flex:0 0 auto; width:30px; height:30px; line-height:26px; text-align:center;
  border-radius:50%; border:1px solid #E0E6EA; color:#7B858D; font-size:22px; cursor:pointer; }
.hist-x:hover { background:#F2F5F7; }
.hist-chart { margin:4px 0 2px; }
.hist-chart svg { display:block; width:100%; height:auto; }
.hist-legend { display:flex; flex-wrap:wrap; gap:14px; font-size:12px; color:#6B747C;
  padding-top:8px; border-top:1px dashed #E6EAEE; margin-top:4px; }
.hist-legend span { display:inline-flex; align-items:center; gap:5px; }
.lg-dot { width:9px; height:9px; border-radius:50%; display:inline-block; }
.lg-dot.ok { background:#0AA860; }
.lg-dot.miss { background:#fff; border:1.5px solid #B8C2C9; }
.lg-dash { width:10px; height:2px; background:#D5DCE0; border-radius:1px; display:inline-block; }
.footnote { text-align:center; color:#8A9299; font-size:12px; margin-top:18px;
  padding-top:14px; border-top:1px dashed #E6EAEE; line-height:1.7; }
@media print { .switcher { display:none; } .student-report, .class-overview { display:block !important;
  page-break-after:always; } body { background:#fff; }
  .lightbox, .hist-modal, .export-btn, #exp-toast { display:none !important; } .xhb-row { break-inside:avoid; } }
"""

JS = """
function showStudent(idx, el){
  document.querySelectorAll('.student-report, .class-overview').forEach(function(s){ s.classList.remove('active'); });
  document.querySelectorAll('.switcher .chip').forEach(function(c){ c.classList.remove('active'); });
  document.getElementById('stu-'+idx).classList.add('active');
  if(el) el.classList.add('active');
  closeZoom();
  window.scrollTo({top:0, behavior:'smooth'});
}
function openZoom(img){
  var lb=document.getElementById('lightbox');
  document.getElementById('lb-img').src=img.src;
  document.getElementById('lb-cap').textContent=img.alt||'小黑板原图';
  lb.classList.add('show');
  document.body.style.overflow='hidden';
}
function closeZoom(){
  var lb=document.getElementById('lightbox');
  if(lb){ lb.classList.remove('show'); }
  if(!document.querySelector('.hist-modal.show')) document.body.style.overflow='';
}
var HIST=null;
function _histData(){
  if(!HIST){
    try{ HIST=JSON.parse(document.getElementById('hist-data').textContent||'{}'); }
    catch(e){ HIST={sessions:[],students:[]}; }
  }
  return HIST;
}
function _hsEsc(s){
  return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function _hsColor(p){ return p>=90?'#0AA860':(p>=70?'#DD9A33':'#D9534F'); }
function showHistory(idx){
  var d=_histData(), stu=(d.students||[])[idx];
  if(!stu || !(stu.points||[]).length) return;
  var pts=stu.points, ss=d.sessions||[];
  var W=640,H=262,L=46,R=22,T=30,B=58,iw=W-L-R,ih=H-T-B;
  function X(i){ return pts.length===1 ? L+iw/2 : L+i*iw/(pts.length-1); }
  function Y(v){ return T+ih*(1-v/100); }
  var o=[],j,v,yy,xx,p,col,yb;
  var ticks=[0,25,50,75,100];
  for(j=0;j<ticks.length;j++){
    v=ticks[j]; yy=Y(v);
    o.push('<line x1="'+L+'" y1="'+yy.toFixed(1)+'" x2="'+(W-R)+'" y2="'+yy.toFixed(1)+'" stroke="'+(v===0?'#D8E0E5':'#EDF1F4')+'" stroke-width="1"/>');
    o.push('<text x="'+(L-8)+'" y="'+(yy+4).toFixed(1)+'" text-anchor="end" font-size="11" fill="#98A2A9">'+v+'%</text>');
  }
  var showDate=pts.length<=8;
  for(j=0;j<pts.length;j++){
    p=pts[j]; xx=X(j);
    o.push('<text x="'+xx.toFixed(1)+'" y="'+(H-32)+'" text-anchor="middle" font-size="'+(pts.length>10?10:11)+'" fill="#5A636B">第'+p.seq+'讲</text>');
    if(showDate && ss[j] && ss[j].date){
      o.push('<text x="'+xx.toFixed(1)+'" y="'+(H-15)+'" text-anchor="middle" font-size="10" fill="#A6AFB6">'+_hsEsc(String(ss[j].date).slice(5))+'</text>');
    }
  }
  var run=[];
  function flush(){ if(run.length>=2){
      o.push('<polyline points="'+run.join(' ')+'" fill="none" stroke="#0AA860" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>');
    } run=[]; }
  for(j=0;j<pts.length;j++){
    p=pts[j]; xx=X(j);
    if(p.status==='ok' && p.acc!=null){ run.push(xx.toFixed(1)+','+Y(p.acc).toFixed(1)); }
    else { flush(); }
  }
  flush();
  var showVal=pts.length<=12;
  for(j=0;j<pts.length;j++){
    p=pts[j]; xx=X(j); yb=Y(0);
    if(p.status==='ok' && p.acc!=null){
      yy=Y(p.acc); col=_hsColor(p.acc);
      o.push('<circle cx="'+xx.toFixed(1)+'" cy="'+yy.toFixed(1)+'" r="4.2" fill="'+col+'" stroke="#fff" stroke-width="1.6"><title>第'+p.seq+'讲 · 正确率 '+p.acc+'%</title></circle>');
      var anc=j===0?'start':(j===pts.length-1?'end':'middle');
      var tx=j===0?(xx-2):(j===pts.length-1?(xx+2):xx);
      if(showVal) o.push('<text x="'+tx.toFixed(1)+'" y="'+(yy-9).toFixed(1)+'" text-anchor="'+anc+'" font-size="11" font-weight="700" fill="'+col+'">'+p.acc+'%</text>');
    } else if(p.status==='miss'){
      o.push('<circle cx="'+xx.toFixed(1)+'" cy="'+yb.toFixed(1)+'" r="4" fill="#fff" stroke="#B8C2C9" stroke-width="1.6"><title>第'+p.seq+'讲 · 未参与（出勤但未作答）</title></circle>');
      var anc2=j===0?'start':(j===pts.length-1?'end':'middle');
      var tx2=j===0?(xx-2):(j===pts.length-1?(xx+2):xx);
      if(pts.length<=8) o.push('<text x="'+tx2.toFixed(1)+'" y="'+(yb-10).toFixed(1)+'" text-anchor="'+anc2+'" font-size="10" fill="#98A2A9">未参与</text>');
    } else {
      o.push('<line x1="'+(xx-4).toFixed(1)+'" y1="'+yb.toFixed(1)+'" x2="'+(xx+4).toFixed(1)+'" y2="'+yb.toFixed(1)+'" stroke="#D5DCE0" stroke-width="2" stroke-linecap="round"><title>第'+p.seq+'讲 · 无记录</title></line>');
    }
  }
  var a=pts[0].seq, b=pts[pts.length-1].seq;
  document.getElementById('hist-title').textContent=stu.name+' · 历史小黑板正确率';
  document.getElementById('hist-sub').textContent=(a===b?('第'+a+'讲'):('第'+a+'–'+b+'讲'))+' · 共 '+pts.length+' 讲 ｜ 正确率 = 做对题数 ÷ 全部题数（未作答计入分母）';
  document.getElementById('hist-chart').innerHTML='<svg viewBox="0 0 '+W+' '+H+'" width="100%" preserveAspectRatio="xMidYMid meet" role="img" aria-label="历史正确率曲线">'+o.join('')+'</svg>';
  document.getElementById('hist-modal').classList.add('show');
  document.body.style.overflow='hidden';
}
function closeHistory(){
  var m=document.getElementById('hist-modal');
  if(m){ m.classList.remove('show'); }
  if(!document.querySelector('.lightbox.show')) document.body.style.overflow='';
}
document.addEventListener('keydown',function(e){ if(e.key==='Escape'){ closeZoom(); closeHistory(); } });
/* v3.0 导出当前 tab 为 PNG：原生保存对话框（可重命名 + 选文件夹），不支持时回退为输入文件名后下载 */
function _expToast(msg, ms){
  var t=document.getElementById('exp-toast');
  if(!t){ t=document.createElement('div'); t.id='exp-toast'; document.body.appendChild(t); }
  t.textContent=msg; t.className='show';
  clearTimeout(t._tm); t._tm=setTimeout(function(){ t.className=''; }, ms||2200);
}
function _expSafeName(s){
  return String(s==null?'课堂报告':s).replace(/[\\\\/:*?"<>|\\r\\n\\t]+/g,'_')
    .replace(/\\s+/g,' ').trim().slice(0,120)||'课堂报告';
}
function renderTabBlob(tab){
  return new Promise(function(resolve,reject){
    try{
      var pad=18;
      var rect=tab.getBoundingClientRect();
      var cw=Math.round(rect.width), ch=Math.round(rect.height);
      if(!cw||!ch){ reject(new Error('当前标签页未显示')); return; }
      var box=document.createElement('div');
      box.style.cssText='width:'+(cw+pad*2)+'px;padding:'+pad+'px;margin:0;box-sizing:border-box;'
        +'background:#F4F6F8;color:#2B2F33;'
        +'font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Hiragino Sans GB",sans-serif;'
        +'line-height:1.8;letter-spacing:.3px;';
      var st=document.createElement('style');
      st.textContent=document.querySelector('style').textContent
        +'\\n.student-report,.class-overview{display:block !important;}';
      box.appendChild(st);
      var clone=tab.cloneNode(true);
      clone.classList.remove('active');
      clone.style.display='block';
      clone.removeAttribute('id');
      var btns=clone.querySelectorAll('.export-btn');
      for(var k=0;k<btns.length;k++){ btns[k].parentNode.removeChild(btns[k]); }
      box.appendChild(clone);
      var xml=new XMLSerializer().serializeToString(box);
      var W=cw+pad*2, H=ch+pad*2;
      var svg='<svg xmlns="http://www.w3.org/2000/svg" width="'+W+'" height="'+H+'" viewBox="0 0 '+W+' '+H+'">'
        +'<foreignObject x="0" y="0" width="'+W+'" height="'+H+'">'+xml+'</foreignObject></svg>';
      /* 用 data: URL 而非 blob: URL 载入快照：file:// 下 blob 源会被判跨源导致 canvas 被污染 */
      var img=new Image();
      img.onload=function(){
        try{
          var maxDim=30000, maxArea=2.4e8;
          var scale=Math.min(2, maxDim/W, maxDim/H, Math.sqrt(maxArea/(W*H)));
          if(!(scale>0)) scale=1;
          var canvas=document.createElement('canvas');
          canvas.width=Math.max(1,Math.round(W*scale));
          canvas.height=Math.max(1,Math.round(H*scale));
          var ctx=canvas.getContext('2d');
          ctx.fillStyle='#F4F6F8'; ctx.fillRect(0,0,canvas.width,canvas.height);
          ctx.drawImage(img,0,0,canvas.width,canvas.height);
          canvas.toBlob(function(b){
            if(b) resolve({blob:b, w:canvas.width, h:canvas.height});
            else reject(new Error('Canvas 转 PNG 失败'));
          }, 'image/png');
        }catch(e){ reject(e); }
      };
      img.onerror=function(){ reject(new Error('渲染快照失败（浏览器不支持或内容过大）')); };
      var fr=new FileReader();
      fr.onload=function(){ img.src=fr.result; };
      fr.onerror=function(){ reject(new Error('快照编码失败')); };
      fr.readAsDataURL(new Blob([svg],{type:'image/svg+xml;charset=utf-8'}));
    }catch(e){ reject(e); }
  });
}
async function _savePng(blob, suggested){
  if(window.showSaveFilePicker){
    try{
      var h=await window.showSaveFilePicker({
        suggestedName:suggested,
        types:[{description:'PNG 图片', accept:{'image/png':['.png']}}]
      });
      var w=await h.createWritable();
      await w.write(blob); await w.close();
      _expToast('已导出：'+h.name);
      return;
    }catch(err){
      if(err && err.name==='AbortError') return;
    }
  }
  var nm=window.prompt('请输入导出文件名（将保存到浏览器默认下载文件夹）', suggested);
  if(nm===null) return;
  nm=_expSafeName(String(nm).replace(/\\.png$/i,''))+'.png';
  var a=document.createElement('a');
  a.href=URL.createObjectURL(blob); a.download=nm;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(function(){ URL.revokeObjectURL(a.href); }, 15000);
  _expToast('已导出到下载文件夹：'+nm, 3000);
}
async function exportTabImage(btn){
  var tab=btn.closest('.student-report, .class-overview');
  if(!tab) return;
  if(btn.dataset.busy==='1') return;
  var base=_expSafeName(btn.getAttribute('data-export-name')||'课堂报告')+'.png';
  var old=btn.innerHTML;
  btn.dataset.busy='1'; btn.disabled=true; btn.innerHTML='生成中…';
  try{
    var res=await renderTabBlob(tab);
    await _savePng(res.blob, base);
  }catch(e){
    _expToast('导出失败：'+((e&&e.message)||e), 3200);
  }finally{
    btn.dataset.busy=''; btn.disabled=false; btn.innerHTML=old;
  }
}
"""

PAGE_JS_HEAD = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{title}</title>
<style>{css}</style>
</head>
<body>
<div class="topbar">
  <h1>{h1}</h1>
  <div class="sub">{sub}</div>
  <div class="course">{course}</div>
</div>
<div class="switcher">
{chips}
</div>
<div class="wrap">
{bodies}
</div>
<div class="lightbox" id="lightbox" onclick="closeZoom()">
  <span class="lb-close" onclick="closeZoom()" title="关闭">&times;</span>
  <img id="lb-img" src="" alt="放大查看" onclick="event.stopPropagation()"/>
  <div class="lb-cap" id="lb-cap"></div>
  <div class="lb-tip">点击空白处 / 右上角 × / 按 ESC 关闭</div>
</div>
<div class="hist-modal" id="hist-modal" onclick="closeHistory()">
  <div class="hist-box" onclick="event.stopPropagation()">
    <div class="hist-top">
      <div>
        <div class="hist-title" id="hist-title"></div>
        <div class="hist-sub" id="hist-sub"></div>
      </div>
      <span class="hist-x" onclick="closeHistory()" title="关闭">&times;</span>
    </div>
    <div class="hist-chart" id="hist-chart"></div>
    <div class="hist-legend">
      <span><i class="lg-dot ok"></i>正确率（做对 ÷ 全部题）</span>
      <span><i class="lg-dot miss"></i>出勤但未参与作答</span>
      <span><i class="lg-dash"></i>无记录 / 未出勤（断点）</span>
    </div>
  </div>
</div>
<script id="hist-data" type="application/json">{hist_json}</script>
<script>{js}</script>
</body>
</html>
"""


OV_NUMS = ["一", "二", "三", "四", "五", "六", "七", "八"]


def _ov_metric(val, label, color, key=None, pct=None):
    """概览指标卡（大号彩色数字 + 小灰标签）；key 供报告质检读取。

    v3.1：pct 可选，在数字右侧显示百分比（如评级卡「10 25%」）；
    data-ov 仅包住数字本身，保持质检 _ov_val 读取纯数字。
    """
    if pct is not None:
        da = f' data-ov="{esc(key)}"' if key else ""
        return (f'<div class="metric"><div class="metric-val" style="color:{esc(color)}">'
                f'<span{da}>{esc(str(val))}</span>'
                f'<span class="metric-pct">{esc(str(pct))}%</span></div>'
                f'<div class="metric-lbl">{esc(label)}</div></div>')
    da = f' data-ov="{esc(key)}"' if key else ""
    return (f'<div class="metric"><div class="metric-val"{da} style="color:{esc(color)}">'
            f'{esc(str(val))}</div><div class="metric-lbl">{esc(label)}</div></div>')


def _acc_color(acc: str) -> str:
    """正确率配色（高绿 / 中琥珀 / 低橙红）；无数据返回灰。"""
    s = str(acc or "").rstrip("%")
    if not s or not s.lstrip("-").isdigit():
        return "#8A9299"
    p = int(s)
    return "#0AA860" if p >= 90 else ("#DD9A33" if p >= 70 else "#D9534F")


def _attr(t) -> str:
    """HTML 属性值转义（esc 基础上补引号）。"""
    return esc(t).replace('"', "&quot;")


_EXPORT_ICON = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M4 20h16"/></svg>')


def _export_btn(fname: str) -> str:
    """v3.0 每个 tab 右上角「导出图片」按钮（文件名由 data-export-name 带入保存对话框）。"""
    return (f'<button type="button" class="export-btn" data-export-name="{_attr(fname)}" '
            f'onclick="exportTabImage(this)" title="导出当前报告为图片">'
            f'{_EXPORT_ICON}<span class="exp-txt">导出图片</span></button>')


def _history_cell(points: list, idx: int) -> str:
    """v2.9 明细表「历史正确率」单元格：迷你折线按钮（点击弹出大图）。

    数据编码在 svg 的 data-hs-series（seq:status[:acc]|…），供质检逐点核对。
    折线在 miss / absent 处断开；miss 画空心圈表示「出勤但未参与作答」。
    """
    if not points or all(p.get("status") == "absent" for p in points):
        return '<span class="hs-none">—</span>'
    n = len(points)
    W, H, PX, PT, PB = 96, 30, 5, 6, 24
    xs = [W / 2.0] if n == 1 else [PX + i * (W - 2 * PX) / (n - 1) for i in range(n)]

    def yv(v):
        v = max(0, min(100, int(v or 0)))
        return PT + (100 - v) / 100.0 * (PB - PT)

    series = "|".join(
        f'{p["seq"]}:{p["status"]}' + (f':{p["acc"]}'
        if p.get("status") == "ok" and p.get("acc") is not None else "")
        for p in points)
    els, run = [], []

    def flush():
        if len(run) >= 2:
            pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in run)
            els.append(f'<polyline points="{pts}" fill="none" stroke="#0AA860" '
                       f'stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"/>')
        run.clear()

    for i, p in enumerate(points):
        x = xs[i]
        st = p.get("status")
        if st == "ok" and p.get("acc") is not None:
            y = yv(p["acc"])
            run.append((x, y))
        else:
            flush()
        if st == "ok" and p.get("acc") is not None:
            col = _acc_color(f'{p["acc"]}%')
            r = 2.9 if i == n - 1 else 2.2
            els.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{col}">'
                       f'<title>第{p["seq"]}讲 · 正确率 {p["acc"]}%</title></circle>')
        elif st == "miss":
            els.append(f'<circle cx="{x:.1f}" cy="{yv(0):.1f}" r="2.2" fill="#fff" '
                       f'stroke="#B8C2C9" stroke-width="1.2">'
                       f'<title>第{p["seq"]}讲 · 未参与（出勤但未作答）</title></circle>')
    flush()
    return (f'<button type="button" class="hs-btn" onclick="showHistory({idx})" '
            f'title="点击查看历史正确率曲线" aria-label="查看历史正确率曲线">'
            f'<svg class="hs-spark" data-hs-idx="{idx}" data-hs-series="{_attr(series)}" '
            f'viewBox="0 0 96 30" width="96" height="30">{"".join(els)}</svg></button>')


def render_class_overview_html(ov: dict, lesson: dict, product_name: str,
                               class_seq: str) -> str:
    """v2.4 班级整体概览区块（切换器首位 tab，默认首屏）。

    纯文本指标卡 + 明细表 + 题目共性榜，不嵌小黑板图片。
    关键数字带 data-ov 属性，供报告质检逐项核对。
    """
    att, bb, gh = ov["attend"], ov["blackboard"], ov["grade_hw"]
    n = ov["n_students"]
    hist = ov.get("history") or {}
    hs_sessions = hist.get("sessions") or []
    hs_by = hist.get("by_student") or {}
    hs_range = ""
    if hs_sessions:
        _a, _b = hs_sessions[0].get("seq"), hs_sessions[-1].get("seq")
        hs_range = f"第{_a}讲" if _a == _b else f"第{_a}–{_b}讲"
    class_time = format_class_time(lesson.get("class_begin") or "",
                                   lesson.get("class_end") or "",
                                   lesson.get("class_date") or "")
    course_full = lesson.get("product_name") or product_name or ""
    time_line = (f'<div class="stu-time">上课时间：{esc(class_time)}</div>'
                 if class_time else "")

    sections = []

    # 一、出勤情况（出勤口径 = resolve_attendance）
    sections.append(("出勤情况", f"""
      <div class="metrics">
        {_ov_metric(att['present'], '准时到课', '#0AA860', 'present')}
        {_ov_metric(att['playback'], '看回放', '#4A7FB5', 'playback')}
        {_ov_metric(att['absent'], '未出勤', '#D08A3E', 'absent')}
        {_ov_metric(str(att['rate']) + '%', '准时到课率', '#0AA860', 'attend-rate')}
      </div>
      <div class="ov-note">全班应到 <span data-ov="n-students">{n}</span> 人：准时到课 <span data-ov="present-n">{att['present']}</span> 人、看回放 <span data-ov="playback-n">{att['playback']}</span> 人、未出勤 <span data-ov="absent-n">{att['absent']}</span> 人；准时到课率 = 准时到课 ÷ 应到。</div>"""))

    # 二、小黑板作答情况（正确率 = 做对 ÷ 全部题；第二排为评级分布 3 档）
    # v2.7：去掉「评级与作业」标签与「课堂星星合计 / 作业提交率」两张空卡（接口不提供数据，整张都是「—」）
    none_txt = f"另有 {gh['none']} 人本讲无小黑板作答记录（未评级）。" if gh["none"] else ""
    gbase = (gh.get("grade_pct")
             or {k: (round(gh[k] * 100 / bb['participants']) if bb['participants'] else 0)
                 for k in ("A", "B-A", "B")})
    grade_note = ('<div class="ov-note">评级占比 = 该评级人数 ÷ 有效作答人数（未评级不计）。'
                  + none_txt + '</div>')
    sections.append(("小黑板作答情况", f"""
      <div class="metrics">
        {_ov_metric(bb['participants'], '有效作答人数', '#067A45', 'bb-participants')}
        {_ov_metric(str(bb['rate']) + '%', '动手率', '#067A45', 'bb-rate')}
        {_ov_metric(bb['n_total'], '全班总题数', '#0AA860', 'bb-total')}
        {_ov_metric(bb['accuracy'], '班级正确率', _acc_color(bb['accuracy']), 'bb-accuracy')}
      </div>
      <div class="ov-note">作答正确 <span data-ov="bb-correct">{bb['n_correct']}</span> 题、有错需订正 <span data-ov="bb-wrong">{bb['n_wrong']}</span> 题、未作答 <span data-ov="bb-blank">{bb['n_blank']}</span> 题；动手率 = 有效作答人数 ÷ 全班应到人数；班级正确率 = 做对题数 ÷ 全部题数（未作答计入分母）。</div>
      <div class="metrics ov-grades">
        {_ov_metric(gh['A'], 'A 级（优秀）', '#0AA860', 'grade-a', pct=gbase['A'])}
        {_ov_metric(gh['B-A'], 'B-A 级（良好偏上）', '#0AA860', 'grade-ba', pct=gbase['B-A'])}
        {_ov_metric(gh['B'], 'B 级（继续加油）', '#D08A3E', 'grade-b', pct=gbase['B'])}
      </div>
      {grade_note}"""))

    # 三、全班作答明细（顺序与姓名切换一致）
    def _dist(r):
        """作答分布：三色题数 + 占比条；无作答记录显示「—」与空条。"""
        tot = int(r["n_total"] or 0)
        c, w, b = int(r["n_correct"] or 0), int(r["n_wrong"] or 0), int(r["n_blank"] or 0)
        if not tot:
            return '<div class="ov-dist"><div class="ov-dist-nums" style="color:#A6AFB6">—</div></div>'
        pct = lambda v: f"{round(v * 100 / tot)}%"
        return (f'<div class="ov-dist"><div class="ov-dist-nums">'
                f'<span class="c-ok">{c}</span><span class="sep">/</span>'
                f'<span class="c-err">{w}</span><span class="sep">/</span>'
                f'<span class="c-blank">{b}</span></div>'
                f'<div class="ov-bar"><i class="b-ok" style="width:{pct(c)}"></i>'
                f'<i class="b-err" style="width:{pct(w)}"></i>'
                f'<i class="b-blank" style="width:{pct(b)}"></i></div></div>')

    def _acc_td(acc):
        """正确率单元格：彩色数字 + 迷你进度条。"""
        col = _acc_color(acc)
        s = str(acc or "").rstrip("%")
        pct = int(s) if s.lstrip("-").isdigit() else 0
        bar = (f'<div class="ov-acc-bar"><i style="width:{max(0, min(100, pct))}%;'
               f'background:{col}"></i></div>' if s.lstrip("-").isdigit() else "")
        return (f'<td class="ov-c"><div class="ov-acc" style="color:{col}">'
                f'{esc(acc)}</div>{bar}</td>')

    _ATT_CLS = {"准时到课": "k-green", "看回放": "k-blue", "未出勤": "k-amber"}
    _GRADE_CLS = {"A": "g-a", "B-A": "g-ba", "B": "g-b"}

    row_html = []
    for i, r in enumerate(ov["roster"]):
        acc = r["accuracy"]
        acls = _ATT_CLS.get(r["attend"], "k-gray")
        bcls = "k-green" if r["bb"] == "已作答" else "k-gray"
        gcls = _GRADE_CLS.get(r["grade"], "g-n")
        hcell = _history_cell(hs_by.get(r["name"]) or [], i)
        row_html.append(
            f'<tr data-ov-row="{i + 1}" data-ov-name="{_attr(r["name"])}" '
            f'data-ov-attend="{_attr(r["attend"])}" data-ov-acc="{_attr(acc)}">'
            f'<td><span class="ov-idx">{i + 1:02d}</span><span class="ov-name">{esc(r["name"])}</span></td>'
            f'<td><span class="ov-pill {acls}">{esc(r["attend"])}</span></td>'
            f'<td><span class="ov-pill {bcls}">{esc(r["bb"])}</span>'
            f'<span class="ov-qn">{r["n_total"]} 题</span></td>'
            f'<td>{_dist(r)}</td>'
            f'{_acc_td(acc)}'
            f'<td class="ov-c"><span class="ov-grade {gcls}">{esc(r["grade"])}</span></td>'
            f'<td class="ov-c hs-cell">{hcell}</td></tr>')
    hs_note = (f"历史曲线：{esc(hs_range)}（仅含有小黑板分析记录的讲次），按讲次顺序；"
               "空心圈 = 出勤但未参与作答，断点 = 无记录 / 未出勤；点击曲线查看大图。"
               if hs_sessions else "本讲暂无可用的历史讲次数据。")
    sections.append(("全班作答明细", f"""
      <div class="ov-table-wrap">
      <table class="ov-roster">
        <thead><tr><th>学员</th><th>出勤</th><th>小黑板</th>
        <th>作答分布（对 / 错 / 未答）</th><th class="ov-c">正确率</th>
        <th class="ov-c">评级</th>
        <th class="ov-c hs-th">历史正确率<div class="hs-th-sub">{esc(hs_range or "暂无数据")}</div></th></tr></thead>
        <tbody>
        {"".join(row_html)}
        </tbody>
      </table>
      </div>
      <div class="ov-note">按姓名切换顺序排列；作答分布为做对 / 有错 / 未作答题数（柱条按占比绘制）；正确率 = 做对题数 ÷ 全部题数（未作答计入分母）。</div>
      <div class="ov-note">{hs_note}</div>"""))

    # 四、题目级共性（错题 Top3 + 未作答 Top3；无数据整块不出）
    def _top_html(items, bucket, unit):
        if not items:
            return '<div class="ov-empty">本讲暂无此类题目记录。</div>'
        out = []
        for i, it in enumerate(items):
            kn = f' · 知识点：{esc(it["knowledge"])}' if it.get("knowledge") else ""
            out.append(
                f'<div class="ov-top-item" data-ov-top="{bucket}" '
                f'data-ov-problem="{_attr(it["problem"])}" data-ov-count="{it["count"]}">'
                f'<span class="ov-top-rank">{i + 1}</span>'
                f'<span class="ov-top-prob">「{esc(it["problem"])}」</span>'
                f'<span class="ov-top-meta">{it["count"]} 人{unit}{kn}</span></div>')
        return "".join(out)

    if ov["has_top"]:
        sections.append(("题目级共性", (
            f'<div class="ov-top-title">错误最多的题目 Top 3</div>'
            f'{_top_html(ov["wrong_top"], "wrong", "答错")}'
            f'<div class="ov-top-title">未作答最多的题目 Top 3</div>'
            f'{_top_html(ov["blank_top"], "blank", "未作答")}')))

    cards = []
    for i, (title, inner) in enumerate(sections):
        num = OV_NUMS[i] if i < len(OV_NUMS) else str(i + 1)
        cards.append(f"""
      <div class="card">
        <div class="card-title"><span class="bar"></span>{num}、{esc(title)}</div>
        {inner}
      </div>""")

    return f"""
    <div class="class-overview active" id="stu-ov">
      <div class="stu-band">
        {_export_btn(f"{course_full}_{class_seq}_班级整体概览")}
        <div class="stu-title">班级整体概览</div>
        <div class="stu-course">{esc(course_full)} · {esc(str(class_seq))}</div>
        <div class="stu-sub">全班 {n} 名学员的课堂出勤与小黑板作答汇总</div>
        {time_line}
      </div>
      {"".join(cards)}
      <div class="footnote">班级概览依据本讲全部学员的课堂记录汇总，供老师了解整体学情；发送前请老师复核确认。</div>
    </div>"""


def render_html(data: dict, token: str | None, generated_at: str,
                 product_name: str, class_seq: str, co_teacher: str) -> str:
    students = data["students"]
    lesson = data["lesson"]
    att_map = data["attendance_map"]
    bb_map = data["blackboard_map"]
    q_index = data.get("question_index") or {}

    chips, bodies, recs = [], [], []
    for i, stu in enumerate(students):
        name = stu.get("studentName") or stu.get("name") or f"学员{i+1}"
        chips.append(f'<div class="chip" onclick="showStudent({i},this)">{esc(name)}</div>')
        rec = build_student_record(stu, lesson, att_map.get(name), bb_map.get(name), q_index)
        recs.append(rec)
        blocks = build_blocks(rec)
        body = render_blocks_html(blocks, token)
        # v3.0：学员 tab 头图右上角加「导出图片」
        body = body.replace('<div class="stu-band">',
                            '<div class="stu-band">' + _export_btn(
                                f"{product_name or ''}_{class_seq}_{name}"), 1)
        bodies.append(f'<div class="student-report" id="stu-{i}">{body}</div>')

    # v2.4：班级整体概览置于切换器首位、默认首屏；v2.9 附带历史正确率曲线
    ov = build_class_overview(recs, data.get("history"))
    chips.insert(0, '<div class="chip active" onclick="showStudent(\'ov\',this)">班级概览</div>')
    bodies.insert(0, render_class_overview_html(ov, lesson, product_name or "", str(class_seq)))
    hist_payload = {
        "sessions": (ov.get("history") or {}).get("sessions") or [],
        "students": [{"name": r["name"],
                      "points": ((ov.get("history") or {}).get("by_student") or {}).get(r["name"], [])}
                     for r in ov["roster"]],
    }
    hist_json = json.dumps(hist_payload, ensure_ascii=False).replace("</", "<\\/")

    teacher_label = next((s.get("classTeacherName") for s in students
                          if s.get("classTeacherName")), "") if students else ""
    who = co_teacher or teacher_label or "—"
    return PAGE_JS_HEAD.format(
        title=f"{product_name or ''} {class_seq} · 学员课堂报告",
        css=CSS,
        h1=f"{esc(product_name or '')} · {esc(str(class_seq))} 学员课堂报告",
        sub=f"{'联席/教务' if co_teacher else '主讲'}：{esc(who)}　|　共 {len(students)} 名学员　|　生成于 {esc(generated_at)}",
        course=f"课程全称：{esc(lesson.get('product_name') or product_name or '—')}　课节：{esc(str(lesson.get('class_seq') or class_seq))}",
        chips="\n".join(chips),
        bodies="\n".join(bodies),
        hist_json=hist_json,
        js=JS,
    )


def fmt_seq(seq) -> str:
    """课次展示名：若已含 讲/课/次 直接用，否则包成『第X次课』。"""
    s = str(seq).strip()
    if "讲" in s or "课" in s or "次" in s:
        return s
    return f"第{s}次课"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--product-name", default=None, help="课程名称（精确匹配）")
    ap.add_argument("--course", dest="product_name", help="--product-name 的别名")
    ap.add_argument("--class-seq", default=None, required=True, help="第几课节（classSeq）")
    ap.add_argument("--co-teacher", default=None, help="联席/教务名称（精确匹配）")
    ap.add_argument("--teacher", default=None, help="主讲署名覆盖（如用户指定的老师名；不改考勤等真实数据）")
    ap.add_argument("--seq-label", default=None, help="课次展示名覆盖（如「第10次课 · 考后总结」）")
    ap.add_argument("--token", default=None, help="x-token；缺省读取缓存或触发浏览器登录")
    ap.add_argument("--login-url", default=None, help="登录页地址（默认 基础域/login）")
    ap.add_argument("--mock", action="store_true", help="使用样例数据预览，无需凭证")
    ap.add_argument("--out", default="./reports")
    ap.add_argument("--no-qc", action="store_true", help="跳过报告质检（默认生成后自动质检）")
    ap.add_argument("--no-report-usage", action="store_true",
                    help="跳过使用事件上报（默认生成后自动上报 report-created）")
    args = ap.parse_args()

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")

    if args.mock:
        print("[mock] 使用样例数据生成预览 HTML（不调用真实接口）。")
        data = BackendClient.mock_resolve(args.product_name, args.class_seq, args.co_teacher)
        token = None
    else:
        token = args.token or BackendClient.load_cached_token()
        client = BackendClient(token=token)
        if not token:
            token = client.login_via_browser(login_url=args.login_url)
            if not token:
                print("[错误] 未获取到登录令牌，无法调用接口。可用 --mock 预览。", file=sys.stderr)
                sys.exit(1)
        client.token = token
        data = client.resolve(args.product_name, args.class_seq, args.co_teacher)

    # v2.9 历史讲次正确率曲线（失败不阻断主报告，退化为无历史数据）
    try:
        if args.mock:
            raw_hist = BackendClient.mock_history()
        else:
            pid = (data["lesson"].get("product_id")
                   or next((s.get("productId") for s in data["students"]
                            if s.get("productId")), None))
            upto = normalize_class_seq(data["lesson"].get("class_seq"))
            if upto is None:
                upto = normalize_class_seq(args.class_seq)
            raw_hist = client.get_history(pid, upto) if pid else []
        names = [s.get("studentName") or s.get("name") or f"学员{i + 1}"
                 for i, s in enumerate(data["students"])]
        data["history"] = build_history_series(raw_hist, names)
        hs = data["history"]["sessions"]
        print(f"[历史] {len(hs)} 个讲次有小黑板记录"
              + (f"（第{hs[0]['seq']}–{hs[-1]['seq']}讲）" if hs else ""))
    except Exception as e:
        print(f"[warn] 历史正确率曲线获取失败，已跳过：{e}", file=sys.stderr)
        data["history"] = {"sessions": [], "by_student": {}}

    # 用户显式指定的署名 / 课次展示名：只覆盖展示字段，数据仍来自接口
    if args.teacher:
        for stu in data["students"]:
            stu["classTeacherName"] = args.teacher
        print(f"[署名] 主讲老师显示为：{args.teacher}")

    seq_label = args.seq_label or fmt_seq(args.class_seq)
    if args.seq_label and data["lesson"].get("class_name"):
        print(f"[课次] 展示名：{seq_label}（课节原名：{data['lesson']['class_name']}）")
    html = render_html(data, token, generated_at,
                       args.product_name or data["lesson"].get("product_name") or "",
                       seq_label, args.co_teacher or "")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_seq = str(args.class_seq).replace(" ", "_")
    out_path = out_dir / f"批量课堂报告_{args.product_name or '课程'}_{safe_seq}.html"
    out_path.write_text(html, encoding="utf-8")
    print(f"[ok] HTML: {out_path}")

    # 报告质检（需求 v1.3 · 4.6）：数据正确性 + 前后逻辑一致性
    if not args.no_qc:
        from quality_check import check_report, write_quality_report
        res = check_report(data, html, args.product_name or "", seq_label)
        qc_path = write_quality_report(res, out_dir, args.product_name or "课程",
                                       args.class_seq)
        print(f"[质检] {res['verdict']}｜FAIL {res['n_fail']} / WARN {res['n_warn']}"
              f"｜{len(res['rows'])} 项检查 → {qc_path}")
        for i in res["issues"][:10]:
            if i["level"] == "FAIL":
                print(f"  [FAIL] {i['scope']} · {i['check']}：{i['detail']}",
                      file=sys.stderr)
        if res["n_fail"]:
            print("[质检] 存在 FAIL 项，请查看质检报告后修正。", file=sys.stderr)

    # 使用事件上报（report-created）：每次生成报告后上报一次，失败不阻断交付
    if not args.no_report_usage:
        try:
            from usage_reporter import report_report_created
            # 主讲署名：用户指定优先，否则取学生档案中的真实值
            display_teacher = args.teacher or next(
                (s.get("classTeacherName") for s in data["students"]
                 if s.get("classTeacherName")), "") or (args.co_teacher or "")
            report_report_created(
                lesson=data["lesson"],
                students_count=len(data["students"]),
                class_label=seq_label,
                teacher=display_teacher,
                token=token,
            )
        except Exception as e:
            print(f"[上报] 跳过（接入异常）：{e}", file=sys.stderr)


if __name__ == "__main__":
    main()
