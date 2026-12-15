"""Validate the current drama's reusable assets and publish its offline catalogue."""
import argparse
import csv
import hashlib
from html import escape
import io
import json
from pathlib import Path
import sys
import wave
from urllib.parse import quote

from series_copy import CopyBook, unique


def require(test, note):
    if not test:
        raise ValueError(note)


def read(path):
    return json.loads(path.read_text('utf-8-sig'), object_pairs_hook=unique)


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def check(path):
    folder = path.resolve().parent
    data = read(path)
    copy_path = (folder / data['文案表']).resolve()
    if folder.name == '资产库':
        require(copy_path == folder.parent / '全剧文案.json', '资产库应引用同一项目下的全剧文案.json')
    else:
        require(folder.name == data['作品ID'], '旧版库目录与作品 ID 不一致')
    book = CopyBook.load(copy_path)
    require(data['作品ID'] == book.data['作品ID'], '文案和资产作品 ID 不一致')
    require(data['文案版本'] == book.data['版本'] and data['剧名'] == book.names['T'], '需同步文案版本与本剧名')
    require(data['原剧名'] == book.data['条目']['T']['原名'], '原片归属不一致')
    for key in ['文案页', '原片依据']:
        if data.get(key):
            require((folder / data[key]).is_file(), f'{key} 路径失效')
    actors, items = data['角色'], data['资产']
    seen = {}
    for aid, item in items.items():
        kind, rel = item['类型'], Path(item['文件'])
        actual = (folder / rel).resolve()
        require(not rel.is_absolute() and actual.is_relative_to(folder) and actual.is_file(), f'{aid} 库内文件不存在')
        digest = sha(actual)
        require(item['版本'] and item['SHA256'] == digest, f'{aid} 文件内容与版本不符')
        require(digest not in seen, f'{aid} 与 {seen.get(digest)} 内容相同，应共用一个 ID')
        seen[digest] = aid
        for alias in item.get('同版入口', []):
            shared = (folder / alias).resolve()
            require(shared.is_relative_to(folder) and shared.is_file() and sha(shared) == digest, f'{aid} 跨集文件失配')
        require(set(item['角色']) <= actors.keys() and set(item.get('关联', [])) <= items.keys(), f'{aid} 关联缺失')
        require(all(int(e) in item['集'] for e in item.get('镜号', {})), f'{aid} 镜号不属于本集')
        if kind in ('人物', '声线'):
            require(len(item['角色']) == 1, f'{aid} 必须归属一个角色')
            actor = actors[item['角色'][0]]
            require(aid in actor['造型' if kind == '人物' else '声线'], f'{aid} 角色缺少反向引用')
        if kind == '声线':
            t0, t1 = item['原片秒']
            require(len(item['集']) == 1 and 0 <= t0 < t1 and item['来源'], f'{aid} 缺少取声出处')
            require(item['用途'] in ('主参考', '听辨参考', '情绪参考'), f'{aid} 声线用途不明')
            with wave.open(str(actual), 'rb') as f:
                duration = f.getnframes() / f.getframerate()
                require(f.getnchannels() == 1 and abs(duration-item['时长秒']) < .01 and duration > 0, f'{aid} 声道或时长错误')
    for cid, actor in actors.items():
        entry = book.data['条目'].get(cid)
        if entry:
            require(actor['姓名'] == entry['定名'], f'{cid} 角色定名不符')
        for field, kind in [('造型', '人物'), ('声线', '声线')]:
            for aid in actor[field]:
                require(items[aid]['角色'] == [cid] and items[aid]['类型'] == kind, f'{cid} 关联到错误的{kind}')
        for v in actor['声线']:
            if items[v]['用途'] == '主参考':
                require(actor.get('主声线') or actor.get('分阶段'), f'{cid} 未指定主声线')
        main = actor['主声线']
        if main:
            require(main in actor['声线'] and items[main]['用途'] == '主参考', f'{cid} 主声线归属或用途错误')
    for nid, node in data['节点'].items():
        require(node['集'] in data['集数'], f'{nid} 不在制作范围')
        require(len(set(node['参考图'])) == len(node['参考图']), f'{nid} 重复绑定参考图')
        for aid in node['参考图']:
            require(items[aid]['类型'] in ('人物','场景','道具','状态') and node['集'] in items[aid]['集'], f'{nid} 图片引用错误 {aid}')
        speaking = node['发声镜号']
        require(speaking.keys() == node['建议主声线'].keys() and speaking.keys() <= actors.keys(), f'{nid} 发声角色不符')
        start, end = node['镜号范围']
        for cid, nums in speaking.items():
            require(nums and all(start <= s <= end for s in nums), f'{nid} 发声镜号越界')
            proposed = node['建议主声线'][cid]
            if proposed:
                require(proposed in actors[cid]['声线'] and items[proposed]['用途']=='主参考', f'{nid} 主参考错配')
        for aid in node['实际声线绑定']:
            sample = items[aid]
            require(sample['类型'] == '声线' and sample['角色'][0] in speaking and sample['用途'] != '听辨参考', f'{nid} 错误的声音绑定 {aid}')
    return data


def previous_titles(data, current, original):
    """Only accept adopted names from the rename log, never abandoned proposals."""
    history = (entry.get(key) for entry in data.get('改名记录', [])
               for key in ('原名', '定名'))
    return '、'.join(dict.fromkeys(n for n in history if n and n not in (current, original)))


def title_table(workspace, records):
    """Use one set of rows for the two views of the local catalogue."""
    csv_path = workspace / '剧名映射表.csv'
    header = ('现用剧名', '原剧名', '项目类型', '作品ID', '曾用剧名', '项目目录', '原片位置')
    if csv_path.exists():
        with csv_path.open('r', encoding='utf-8-sig', newline='') as previous:
            require(next(csv.reader(previous), []) == list(header), '已有自定义剧名映射表，请保留原表')
    buf = io.StringIO(newline='')
    writer = csv.writer(buf)
    writer.writerow(header)
    rows = []
    for current, original, kind, sid, former, project, sources, search in sorted(
            records, key=lambda r: (r[2] != '短剧', r[0] == r[1], r[0])):
        relative = project.relative_to(workspace).as_posix() + '/'
        source_links, source_paths = [], []
        for label, path in sources.items():
            if not path:
                continue
            loc = Path(path)
            if not loc.is_absolute():
                loc = project / loc
            local = loc.is_relative_to(workspace)
            location = loc.relative_to(workspace).as_posix() if local else str(loc)
            source_paths.append(location)
            if loc.exists():
                href = quote(location, safe='/') if local else loc.as_uri()
                source_links.append(f'<a href="{escape(href)}">{escape(label)}</a>')
        fields = (current, original, kind, sid, former, relative, ' | '.join(source_paths))
        writer.writerow("'" + x if x.lstrip().startswith(('=', '+', '-', '@')) else x for x in fields)
        also = f'<small>曾用名　{escape(former)}</small>' if former else ''
        rows.append(f'<tr data-search="{escape(search)}"><th scope="row"><a href="{quote(relative)}">'
                    f'{escape(current)}</a>{also}</th><td>{escape(original or "待核实")}</td>'
                    f'<td>{escape(kind)}</td><td><code>{escape(sid) or "—"}</code></td>'
                    f'<td>{"　".join(source_links) or "—"}</td></tr>')
    csv_path.write_bytes(buf.getvalue().encode('utf-8-sig'))
    return ''.join(rows)


def project_index(workspace):
    """Write an offline directory from project files. Never import production data into the skill."""
    workspace = Path(workspace).resolve()
    dest = workspace / '项目目录.html'
    marker = '<!-- film-shot-continuity:projects -->'
    if dest.exists() and marker not in dest.read_text('utf-8-sig')[:160]:
        raise ValueError(f'{dest} 已有其他内容，请保留自定义目录')
    def url(p):
        return quote(p.relative_to(workspace).as_posix(), safe='/') + ('/' if p.is_dir() else '')

    def anchor(p, label):
        return f'<a href="{url(p)}">{escape(label)}</a>'

    groups = {'短剧': [], '场景项目': []}
    mappings, ids = [], set()
    for project in sorted(workspace.iterdir()):
        if project.name.startswith('.') or not project.is_dir() or project.is_symlink():
            continue
        book, library = project / '全剧文案.json', project / '资产库'
        actions, pictures, keywords = [], [], ''
        if book.is_file():
            group = '短剧'
            copy = read(book)
            names = copy['条目']['T']
            title, original, sid = names['定名'], names['原名'], str(copy['作品ID'])
            require(title and original and sid and sid not in ids, f'{book} 剧名缺失或作品 ID 重复')
            ids.add(sid)
            former = previous_titles(copy, title, original)
            kind = '短剧'
            manifest = library / '资产索引.json'
            data = read(manifest) if manifest.is_file() else {}
            if data:
                require(str(data['作品ID']) == sid and data['原剧名'] == original, f'{book} 与资产库片源不一致')
            sources = {'原片目录': data.get('片源') or copy.get('来源', '')}
            final = project / '交付'
            movies = sorted(final.glob('*.mp4'))
            episodes = [p for p in movies if '连播' not in p.name]
            combined = [p for p in movies if '连播' in p.name]
            checks = sorted((project / '制作').glob('*/逐镜检查.html'))
            description = ' · '.join(p.parent.name for p in checks) or copy['作品ID']
            if final.is_dir():
                actions.append(anchor(final, '交付文件'))
            demo = final / 'DEMO高清交付'
            if (demo / '1.mp4').is_file():
                actions.append(anchor(demo, 'DEMO 高清交付'))
            for movie in combined + episodes:
                actions.append(anchor(movie, movie.stem.removeprefix(title).lstrip('· -')))
            if data and (library / '资产库.html').is_file():
                actions.append(anchor(library / '资产库.html', '资产库'))
                pictures = [library / v['文件'] for v in data['资产'].values() if v['类型'] == '状态']
            actions.append(anchor(book, '全剧文案'))
            actions.extend(anchor(p, p.parent.name + '检查') for p in checks)
        else:
            group, title = '场景项目', project.name
            scenes = []
            standalone = (project / 'index.html').is_file()
            if standalone and '-' in project.name:
                title = project.name.rsplit('-', 1)[0]
            for scene in ([project] if standalone else sorted(project.iterdir())):
                if not scene.is_dir() or scene.name.startswith('.'):
                    continue
                choices = [scene / 'index.html', scene / '逐镜对照.html', scene / '逐镜检查.html',
                           *sorted(scene.glob('*/整场逐镜检查.html'))]
                entry = next((p for p in choices if p.is_file()), None)
                if not entry:
                    continue
                scene_name = scene.name.removeprefix(title + '-') if standalone else scene.name
                scenes.append(scene_name)
                actions.append(anchor(entry, scene_name))
                for pattern in ('*/整场视频对比.html', '*/视频节点.html', '表演定稿成片/index.html',
                                '*镜对齐核查.html', '静态参考图.html', '*生成合辑.mp4'):
                    for p in sorted(scene.glob(pattern)):
                        label = p.parent.name if p.stem == 'index' else p.stem.removeprefix(title + '-')
                        actions.append(anchor(p, label))
                for pattern in ('参考图/*', '静态参考图/*', '*/*场景*.png'):
                    pictures.extend(sorted(scene.glob(pattern)))
            if not scenes:
                continue
            description = ' · '.join(scenes)
            source_record = project / '片源信息.json'
            info = read(source_record) if source_record.is_file() else {}
            title = info.get('现用剧名', title)
            original, sid = info.get('原剧名', ''), str(info.get('作品ID', ''))
            former = previous_titles(info, title, original)
            kind = '场景改编' if original and original != title else '场景选段'
            sources = info.get('原片', {})
        keywords = ' '.join((title, original, former, kind, sid, description))
        mappings.append((title, original, kind, sid, former, project, sources, keywords))
        if original and title != original:
            description = f'原作《{original}》　·　{description}'
        cover = next((p for p in pictures if p.suffix.lower() in ('.jpg','.jpeg','.webp','.png') and p.is_file()), None)
        image = f'<img src="{url(cover)}" alt="" loading="lazy">' if cover else ''
        groups[group].append(f'<article data-search="{escape(keywords)}">{image}<div><header><h3>{escape(title)}</h3>'
                             f'{anchor(project,"打开目录 ↗")}</header><p>{escape(description)}</p>'
                             f'<nav>{"".join(actions)}</nav></div></article>')
    sections = ''.join(f'<section><h2>{label}<span>{len(rows):02}</span></h2><div class="grid">{"".join(rows)}</div></section>'
                       for label, rows in groups.items() if rows)
    archive = ' '.join(anchor(p, p.stem) for p in sorted(workspace.glob('*.zip')))
    page = (Path(__file__).resolve().parents[1] / 'assets' / 'projects.html').read_text('utf-8')
    table = title_table(workspace, mappings)
    dest.write_text(page.replace('@@SECTIONS@@', sections).replace('@@ARCHIVES@@', archive)
                    .replace('@@TITLE_ROWS@@', table), encoding='utf-8')


def publish(path, data):
    path = path.resolve()
    template = (Path(__file__).resolve().parents[1] / 'assets' / 'library.html').read_text('utf-8')
    payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
    grouped = path.parent.name == '资产库'
    home = '../../项目目录.html' if grouped else '../目录.html'
    page = template.replace('@@TITLE@@',escape(data['剧名'])).replace('@@HOME@@',home).replace('@@DATA@@',payload)
    path.with_name('资产库.html').write_text(page,encoding='utf-8')
    if grouped:
        project_index(path.parents[2])
        return
    directory = path.parent.parent
    links = []
    for file in sorted(directory.glob('*/资产索引.json')):
        if file.parent != path.parent and not file.with_name('资产库.html').exists():
            continue
        series = data if file.parent == path.parent else read(file)
        sid = escape(file.parent.name)
        links.append(f'<a href="{sid}/资产库.html"><b>{escape(series["剧名"])}</b><span>原作《{escape(series["原剧名"])}》　·　{sid}</span>'
                     f'<span>{len(series["角色"])} 个角色　/　{len(series["资产"])} 份资产</span></a>')
    index = """<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>剧集资产库</title><style>body{font:16px/1.65 "Microsoft YaHei",sans-serif;max-width:740px;margin:8vh auto;background:#f5f4ef;color:#16383a;padding:16px}
a{display:block;background:white;border:1px solid #d5dcd6;padding:24px;border-radius:14px;text-decoration:none;color:inherit;margin:12px 0}a:hover{border-color:#32685d}
b{font:700 26px/1.6 SimSun,serif}span{display:block;color:#4b6862}input{border:1px solid #d5dcd6;border-radius:8px;width:100%;box-sizing:border-box;padding:12px;font:inherit}
[hidden]{display:none}</style><h1>剧集资产库</h1><input type="search" placeholder="检索剧名、原名或作品编号" aria-label="检索剧集"
 oninput="for(const a of document.links)a.hidden=!a.textContent.toLowerCase().includes(this.value.trim().toLowerCase())">"""
    (directory / '目录.html').write_text(index + ''.join(links)+'</html>',encoding='utf-8')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check','publish','index'])
    parser.add_argument('manifest',type=Path,help='check / publish 指定资产索引.json，index 指定工作区目录')
    args = parser.parse_args()
    path = args.manifest.resolve()
    if args.action == 'index':
        require(path.is_dir(), '请指定工作区目录')
        project_index(path)
        print(path / '项目目录.html')
        sys.exit(0)
    require(path.name == '资产索引.json', '请指定该作品的资产索引.json')
    data = check(path)
    if args.action == 'publish':
        publish(path,data)
    print(f"《{data['剧名']}》 · {len(data['角色'])} 个角色 · {len(data['资产'])} 份资产 · {len(data['节点'])} 个节点 · {args.action} OK")
