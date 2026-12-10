# -*- coding: utf-8 -*-
"""把 android-source-analysis 目录下所有 .md 转换为同名 .html。

设计说明：
- Markdown 原文以 JS 字符串内嵌进 HTML，客户端用 marked.js 渲染，
  ```mermaid 代码块自动转成 <div class="mermaid"> 并交给 mermaid.js 渲染。
- 无网络时降级为原文 <pre> 展示，保证文件永远可读。
用法：python build_html.py [根目录]
"""
import os
import re
import sys
import json
import glob

# 只匹配 Markdown 链接目标里的相对 .md 路径，保留锚点与查询串；外链与纯锚点不处理
_MD_LINK = re.compile(r'\]\(\s*(?![a-zA-Z][a-zA-Z0-9+.-]*:)([^)\s#?]*?)\.md((?:[#?][^)\s]*)?)\s*\)',
                      re.IGNORECASE)


def rewrite_links(md):
    """把 Markdown 相对 .md 链接改写为 .html，跳过代码围栏内的内容。

    目的：生成的 HTML 页面之间互相跳转时打开的是网页，而不是下载 .md 源文件。
    """
    out = []
    in_fence = False
    for line in md.split('\n'):
        stripped = line.lstrip()
        if stripped.startswith('```') or stripped.startswith('~~~'):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        out.append(_MD_LINK.sub(lambda m: '](' + m.group(1) + '.html' + (m.group(2) or '') + ')', line))
    return '\n'.join(out)

TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__ — Android 源码分析</title>
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/mermaid/dist/mermaid.min.js"></script>
<style>
  :root {
    --bg: #fafbfc; --card: #ffffff; --ink: #1f2328; --muted: #57606a;
    --line: #d0d7de; --accent: #0969da; --code-bg: #f6f8fa; --code-ink: #24292f;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--ink);
    font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    line-height: 1.75; padding: 32px 16px;
  }
  .wrap { max-width: 1100px; margin: 0 auto; }
  .breadcrumb {
    background: var(--card); border: 1px solid var(--line); border-radius: 8px;
    padding: 9px 14px; margin: 0 0 18px 0; font-size: 14px; color: var(--muted);
  }
  .breadcrumb a { color: var(--accent); text-decoration: none; margin: 0 4px; }
  .breadcrumb a:hover { text-decoration: underline; }
  .breadcrumb:empty { display: none; }
  .breadcrumb .sep { color: var(--line); margin: 0 2px; }
  .breadcrumb .back { float: right; font-weight: 600; }
  h1 { font-size: 28px; border-bottom: 3px solid var(--accent); padding-bottom: 10px; }
  h2 { font-size: 21px; margin-top: 38px; padding-left: 10px; border-left: 5px solid var(--accent); }
  h3 { font-size: 17px; color: var(--accent); margin-top: 26px; }
  h4 { font-size: 15px; margin-top: 20px; }
  blockquote {
    margin: 16px 0; padding: 10px 16px; background: #eef6ff;
    border-left: 4px solid var(--accent); color: var(--muted); border-radius: 6px;
  }
  pre {
    background: var(--code-bg); color: var(--code-ink); border: 1px solid var(--line);
    border-radius: 8px; padding: 14px 16px; overflow-x: auto; font-size: 13.5px; line-height: 1.55;
    font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  }
  code { font-family: "SFMono-Regular", Consolas, monospace; }
  :not(pre) > code { background: #eef1f4; padding: 1px 5px; border-radius: 4px; font-size: 92%; }
  table { border-collapse: collapse; width: 100%; margin: 14px 0; font-size: 14.5px; }
  th, td { border: 1px solid var(--line); padding: 8px 10px; text-align: left; vertical-align: top; }
  th { background: #eef1f4; }
  tr:nth-child(even) td { background: #fafbfc; }
  .mermaid { background: #fff; border: 1px solid var(--line); border-radius: 8px; padding: 16px; margin: 18px 0; overflow-x: auto; }
  hr { border: 0; border-top: 1px solid var(--line); margin: 32px 0; }
  #toc { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 14px 20px; margin: 22px 0; }
  #toc b { display: block; margin-bottom: 6px; color: var(--muted); font-size: 13px; letter-spacing: 1px; }
  #toc a { color: var(--accent); text-decoration: none; display: inline-block; margin: 3px 14px 3px 0; font-size: 14px; }
  #toc a:hover { text-decoration: underline; }
  .footer { margin-top: 44px; color: var(--muted); font-size: 13px; text-align: center; }
</style>
</head>
<body>
<div class="wrap">
<div id="breadcrumb" class="breadcrumb">__BREADCRUMB__</div>
<div id="content"></div>
<div class="footer">源码基线 Android 13 / TP1A · 所有行号均来自真实源码 · 由 android-source-analyzer 生成</div>
</div>
<script>
var MD = __MD_JSON__;
(function () {
  var box = document.getElementById('content');
  if (typeof marked === 'undefined') {
    var pre = document.createElement('pre');
    pre.textContent = MD;
    box.appendChild(pre);
    return;
  }
  marked.setOptions({ gfm: true, breaks: false });
  box.innerHTML = marked.parse(MD);

  // 相对 .md 链接重写为 .html：网页里点击必须跳转页面，而不是下载 Markdown 源文件
  box.querySelectorAll('a[href]').forEach(function (a) {
    var raw = a.getAttribute('href');
    if (!raw || raw.charAt(0) === '#' || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw)) { return; }
    var m = raw.match(/^([^?#]*)\.md([?#].*)?$/i);
    if (m) { a.setAttribute('href', m[1] + '.html' + (m[2] || '')); }
  });

  // 代码块中的 mermaid 转成 mermaid 容器
  box.querySelectorAll('pre > code.language-mermaid').forEach(function (el) {
    var d = document.createElement('div');
    d.className = 'mermaid';
    d.textContent = el.textContent;
    el.parentElement.replaceWith(d);
  });

  // 生成目录
  var hs = box.querySelectorAll('h2');
  if (hs.length > 1) {
    var toc = document.createElement('div');
    toc.id = 'toc';
    var html = '<b>目录</b>';
    hs.forEach(function (h, i) {
      h.id = 'sec' + i;
      html += '<a href="#sec' + i + '">' + h.textContent + '</a>';
    });
    toc.innerHTML = html;
    var h1 = box.querySelector('h1');
    if (h1 && h1.nextSibling) { box.insertBefore(toc, h1.nextSibling); } else { box.insertBefore(toc, box.firstChild); }
  }

  if (typeof mermaid !== 'undefined') {
    mermaid.initialize({ startOnLoad: false, theme: 'default', securityLevel: 'loose' });
    if (mermaid.run) { mermaid.run(); } else { mermaid.init(undefined, document.querySelectorAll('.mermaid')); }
  }
})();
</script>
</body>
</html>
"""


TOP_NAMES = {
    'ams': 'AMS', 'wms': 'WMS', 'ims': 'IMS', 'sf': 'SurfaceFlinger',
    'hwc': 'HWC', 'camera': 'Camera', 'pkm': 'PKMS', 'cross_module': '跨模块',
}
SECTION_NAMES = {'demos': 'Demo 索引', 'reading': '源码陪读'}


def _rel(from_dir, to_path):
    return os.path.relpath(to_path, from_dir).replace(os.sep, '/')


def breadcrumb_html(md_path, root):
    """生成面包屑：总目录 → 体系 → 分节 → 返回上一层。"""
    rel = os.path.relpath(md_path, root)
    parts = rel.split(os.sep)
    if len(parts) < 2:
        return ''
    out_dir = os.path.dirname(md_path)
    top = parts[0]
    top_name = TOP_NAMES.get(top, top)
    root_readme = os.path.join(root, 'README.html')
    system_readme = os.path.join(root, top, 'README.html')
    has_system = os.path.exists(os.path.join(root, top, 'README.md'))
    is_system_readme = len(parts) == 2 and parts[1] == 'README.md'

    links = ['<a href="%s">总目录</a>' % _rel(out_dir, root_readme)]
    if has_system and not is_system_readme:
        links.append('<a href="%s">%s</a>' % (_rel(out_dir, system_readme), top_name))

    # 找体系下最深一层的 README（如 camera/demos/README.md）
    section_dir = None
    cur = os.path.dirname(md_path)
    system_dir = os.path.join(root, top)
    while os.path.abspath(cur) != os.path.abspath(system_dir):
        if os.path.exists(os.path.join(cur, 'README.md')):
            section_dir = cur
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    is_section_readme = section_dir is not None and os.path.abspath(out_dir) == os.path.abspath(section_dir)
    if section_dir and not is_section_readme:
        section_readme = os.path.join(section_dir, 'README.html')
        section_name = SECTION_NAMES.get(os.path.basename(section_dir), '本节目录')
        links.append('<a href="%s">%s</a>' % (_rel(out_dir, section_readme), section_name))

    if is_system_readme:
        back = root_readme
    elif is_section_readme:
        back = system_readme if has_system else root_readme
    elif section_dir:
        back = os.path.join(section_dir, 'README.html')
    elif has_system:
        back = system_readme
    else:
        back = root_readme

    bar = ' <span class="sep">›</span> '.join(links)
    bar += '<a class="back" href="%s">← 返回上一层</a>' % _rel(out_dir, back)
    return bar


def build_one(md_path, root):
    with open(md_path, 'r', encoding='utf-8') as f:
        md = f.read()
    md = rewrite_links(md)
    title = os.path.splitext(os.path.basename(md_path))[0]
    for line in md.splitlines():
        if line.startswith('# '):
            title = line[2:].strip()
            break
    payload = json.dumps(md).replace('</', '<\\/')
    html = (TEMPLATE.replace('__TITLE__', title)
            .replace('__MD_JSON__', payload)
            .replace('__BREADCRUMB__', breadcrumb_html(md_path, root)))
    out = os.path.splitext(md_path)[0] + '.html'
    with open(out, 'w', encoding='utf-8', newline='\n') as f:
        f.write(html)
    return out


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__))
    mds = sorted(glob.glob(os.path.join(root, '**', '*.md'), recursive=True))
    mds = [m for m in mds if not os.path.basename(m).startswith('_')]
    for m in mds:
        out = build_one(m, root)
        print('OK  ' + os.path.relpath(out, root))
    print('total %d' % len(mds))


if __name__ == '__main__':
    main()
