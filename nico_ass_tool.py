import json
from process_runner import Cancelled, check_cancel, stream_process
from work_cleanup import DEFAULT_RETENTION_DAYS, format_size, remove_job, run_cleanup
from comment_pipeline import download_comments, json_to_xml, video_index, match_video, publish, VIDEO_EXTENSIONS, CONFIRMED_KINDS, normalize_title
import os
import re
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import html
import xml.etree.ElementTree as ET
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
except ImportError:
    TkinterDnD = None
    DND_FILES = None
import urllib.parse
import urllib.request
from pathlib import Path
import tkinter as tk
import soft_theme
from tkinter import filedialog, messagebox, ttk

# EXE版では、設定と作業フォルダを EXE と同じ場所に置く。
APP = Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent
CONFIG = APP / 'settings.json'
WORK = APP / 'work'
API = 'https://snapshot.search.nicovideo.jp/api/v2/snapshot/video/contents/search'
THUMB_API = 'https://ext.nicovideo.jp/api/getthumbinfo/'
DANIME_CHANNEL_ID = '2632720'
HEADERS = {'User-Agent': 'AniKome/1.0 (desktop application)'}
ID_RE = re.compile(r'^(?:sm|nm|so|ax|ca|yo|za|lv)\d+$', re.I)


# ファイル名の中の動画ID。so・nm は英単語との取り違えを避けるため4桁以上に限る。
NAME_ID_RE = re.compile(r'(?<![A-Za-z0-9])(?:sm\d+|(?:nm|so)\d{4,})(?![A-Za-z0-9])', re.I)


def search_page(word, start=0, limit=50, targets='title,description,tags', genre=None, ids=()):
    """検索1回分。(動画の一覧, 条件に合う総数) を返す。"""
    params = {'q': word, 'targets': targets, 'fields': 'contentId,title,description,viewCounter,commentCounter,channelId', '_sort': '-viewCounter', '_offset': start, '_limit': limit, '_context': 'nico-ass-tool'}
    if genre:
        params['filters[genre.keyword][0]'] = genre
    params.update({f'filters[contentId][{i}]': vid for i, vid in enumerate(ids)})
    req = urllib.request.Request(API + '?' + urllib.parse.urlencode(params), headers=HEADERS)
    with urllib.request.urlopen(req, timeout=25) as response:
        data = json.load(response)
    meta = data.get('meta', {})
    if meta.get('status') != 200:
        raise RuntimeError(str(data.get('meta', '検索に失敗しました')))
    rows = data.get('data', [])
    return rows, int(meta.get('totalCount') or len(rows))


def search_video(word, start=0):
    return search_page(word, start)[0]


def is_official(row):
    return str(row.get('contentId', '')).lower().startswith('so')


def search_official(word, max_pages=20, pause=0.2):
    """公式動画を再生数の順位に関係なく集める。(一覧, 通常検索で確認した件数, 全部見終えたか) を返す。

    検索は再生数順なので、上位50件だけを見ると再生数の少ない話が抜ける。
    公式動画だけに絞る条件はAPIにないため、タイトルの一致を最後まで読んで選び出す。
    """
    first = search_video(word)
    found = {row.get('contentId'): row for row in first}
    complete, hit = True, False
    for targets in ('title', 'title,description,tags'):
        genre = None
        rows, total = search_page(word, 0, 100, targets)
        if total > 1000:  # 多すぎるときはジャンル「アニメ」に絞る
            genre = 'アニメ'
            rows, total = search_page(word, 0, 100, targets, genre)
        page = 1
        while True:
            for row in rows:
                if is_official(row):
                    hit = True
                    found.setdefault(row.get('contentId'), row)
            if not rows or page * 100 >= total or page >= max_pages:
                complete = not rows or page * 100 >= total
                break
            time.sleep(pause)
            rows, total = search_page(word, page * 100, 100, targets, genre)
            page += 1
        if hit:
            break  # タイトルで見つからないときだけ、説明文とタグも調べる
    return list(found.values()), len(first), complete


def find_video_id(name):
    """拡張子を除いたファイル名から (動画ID, 末尾にあるか, 位置) を読み取る（なければ None）。

    題名そのものに sm〜 が入っていることがあるため、最後にあるIDを使う。
    """
    matches = list(NAME_ID_RE.finditer(name))
    if not matches:
        return None
    match = matches[-1]
    return match.group(0).lower(), not name[match.end():].strip(' 　_])】）'), match.span()


def scan_videos(paths, cancel=None):
    """動画とフォルダ（中も含む）を調べ、(IDのある動画, IDのない動画, ASS保存済みの数) を返す。"""
    files = []
    for path in map(Path, paths):
        for file in sorted(path.rglob('*')) if path.is_dir() else [path]:
            check_cancel(cancel)
            if file.suffix.lower() in VIDEO_EXTENSIONS and file.is_file():
                files.append(file)
    found, unnamed, done = [], [], 0
    for file in files:
        hit = find_video_id(file.stem)
        if not hit:
            unnamed.append(file)
        elif file.with_suffix('.ass').exists():
            done += 1
        else:
            found.append((file, hit[0], hit[1]))
    return found, unnamed, done


def thumb_info(vid):
    """検索に出ない動画1本の情報。削除済みなら None、確認できなければ題名のない行を返す。"""
    try:
        req = urllib.request.Request(THUMB_API + vid, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=25) as response:
            root = ET.fromstring(response.read())
    except (OSError, ET.ParseError):
        return {'contentId': vid}
    if root.get('status') == 'ok':
        def value(key):
            return root.findtext('thumb/' + key) or ''
        return {'contentId': vid, 'title': value('title'), 'viewCounter': int(value('view_counter') or 0),
                'commentCounter': int(value('comment_num') or 0)}
    return None if root.findtext('error/code') in ('DELETED', 'NOT_FOUND') else {'contentId': vid}


def lookup_ids(ids, cancel=None, progress=None, pause=0.2):
    """動画IDをまとめて調べ、{動画ID: 検索結果の行（削除済みは None）} を返す。"""
    ids = list(dict.fromkeys(ids))
    result = {}
    for start in range(0, len(ids), 100):
        check_cancel(cancel)
        if start:
            time.sleep(pause)
        for row in search_page('', 0, 100, 'title', ids=ids[start:start + 100])[0]:
            result[row['contentId'].lower()] = row
        if progress:
            progress(min(start + 100, len(ids)), len(ids))
    missing = [vid for vid in ids if vid not in result]
    for number, vid in enumerate(missing, 1):
        check_cancel(cancel)
        time.sleep(pause)
        if progress:
            progress(len(ids) - len(missing) + number, len(ids))
        result[vid] = thumb_info(vid)
    return result


def search_word(text):
    """検索の特別な記号（先頭の - は除外、" は語句指定）として働く文字を外す。"""
    words = (word.lstrip('-') for word in text.replace('"', ' ').split())
    return ' '.join(word for word in words if word)


def video_search_word(path):
    """動画のファイル名から検索語を作る。末尾か先頭に付いた動画IDは、囲む括弧ごと外す。"""
    text = Path(path).stem
    hit = find_video_id(text)
    if hit:
        head, tail = text[:hit[2][0]], text[hit[2][1]:]
        leading = not head.strip(' 　_[(【（') and (not tail or tail[0] in ' 　_-])】）')
        if hit[1] or leading:
            text = head.rstrip(' 　_[(【（') + ' ' + tail.lstrip(' 　_])】）')
    return search_word(text.strip(' 　_-'))


def folder_search_word(folder):
    """フォルダ名から検索語を作る。「[ゆ]ゆるキャン△」の先頭の [] は無視する。"""
    name = Path(folder).name
    return search_word(re.sub(r'^(?:\s*\[[^\]]*\])+\s*', '', name) or name)


def search_with_danime(word, start=0, max_extra_pages=20):
    """Collect ordinary results plus channel matches beyond the first page."""
    first = search_video(word, start)
    matches = []
    seen = {row.get('contentId') for row in first}
    scanned = len(first)
    for page in range(1, max_extra_pages + 1):
        if len(first) < 50:
            break
        rows = search_video(word, start + page * 50)
        scanned += len(rows)
        for row in rows:
            if str(row.get('channelId', '')).removeprefix('ch') == DANIME_CHANNEL_ID and row.get('contentId') not in seen:
                matches.append(row)
                seen.add(row.get('contentId'))
        if len(rows) < 50 or len(matches) >= 50:
            break
    return first + matches, scanned


def extract_id(value):
    value = value.strip()
    if ID_RE.fullmatch(value):
        return value
    parsed = urllib.parse.urlparse(value)
    if parsed.hostname not in ('www.nicovideo.jp', 'nicovideo.jp'):
        raise ValueError('ニコニコ動画の動画URLか動画IDを入力してください')
    match = re.search(r'/watch/((?:sm|nm|so|ax|ca|yo|za)\d+)', parsed.path, re.I)
    if not match:
        raise ValueError('動画IDをURLから読み取れませんでした')
    return match.group(1)


def snapshot(folder, extension):
    return {str(p.resolve()): (p.stat().st_mtime_ns, p.stat().st_size) for p in folder.rglob('*' + extension) if p.is_file()}


def changed(folder, extension, before):
    files = [p for p in folder.rglob('*' + extension) if p.is_file() and before.get(str(p.resolve())) != (p.stat().st_mtime_ns, p.stat().st_size)]
    return sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True)


def run(command, cwd, log, cancel=None):
    log('実行: ' + ' '.join(map(str, command)))
    stream_process(command, cwd, log, cancel, timeout=600, encoding='cp932')


def prepare_video_xml(source, destination, max_comments=0):
    # NicoConvAss の「ニコニコ動画コメント vpos→date変換」と同じ目的を
    # 変換前に確定させる。通常動画では投稿日時ではなく再生位置を使う。
    tree = ET.parse(source)
    root = tree.getroot()
    chats = [node for node in root.iter() if node.tag.rsplit('}', 1)[-1] == 'chat']
    if not chats:
        raise ValueError(f'コメントが0件です: {source}\nXMLの先頭要素: <{root.tag}>。さきゅばすの取得ログと、このXMLの内容を確認してください。')
    if max_comments:
        # 新しい投稿から指定件数を残す。元 XML は変更しない。
        selected = {id(chat) for chat in sorted(chats, key=lambda c: int(c.get('date', '0') or '0'), reverse=True)[:max_comments]}
        dropped = {id(chat) for chat in chats if id(chat) not in selected}
        # 旧版は root.remove() を1件ずつ呼んでいたため、root直下に無い chat を減らそうとすると
        # ValueError になった。同じ挙動を保ったまま、子要素は1回でまとめて組み替える。
        if not dropped <= {id(child) for child in root}:
            raise ValueError('list.remove(x): x not in list')
        if dropped:
            root[:] = [child for child in root if id(child) not in dropped]
        chats = [chat for chat in chats if id(chat) in selected]
    for no, chat in enumerate(chats, 1):
        vpos = int(chat.get('vpos', '0'))
        chat.set('date', str(1700000000 + max(0, vpos) // 100))
        chat.set('no', chat.get('no') or str(no))
        chat.set('mail', chat.get('mail') or '')
    chats.sort(key=lambda c: int(c.get('vpos', '0')))
    # chat がすべて root 直下にあるときだけ、chat 以外の子要素を元の順で先頭に残し、
    # その後ろに再生位置順（同じ vpos は元の順）の chat を並べる。
    # 旧版の「1件ずつ remove → append」と同じ結果を、コメント数に比例する時間で作る。
    children = list(root)
    child_ids = {id(child) for child in children}
    chat_ids = {id(chat) for chat in chats}
    if chat_ids <= child_ids:
        root[:] = [child for child in children if id(child) not in chat_ids] + chats
    tree.write(destination, encoding='utf-8', xml_declaration=True)


def adjust_ass(path, resolution, semi):
    """Apply output settings to styles and dialogue override tags."""
    width, height = (1920, 1080) if resolution == '1080p' else (1280, 720)
    raw = path.read_bytes()
    try:
        content = raw.decode('utf-8-sig')
        encoding = 'utf-8-sig'
    except UnicodeDecodeError:
        content = raw.decode('cp932')
        encoding = 'cp932'
    old_w = re.search(r'(?im)^PlayResX:\s*(\d+)', content)
    old_h = re.search(r'(?im)^PlayResY:\s*(\d+)', content)
    if not old_w or not old_h or not int(old_w.group(1)) or not int(old_h.group(1)):
        raise ValueError('ASS に有効な PlayResX / PlayResY がありません')
    sx, sy = width / int(old_w.group(1)), height / int(old_h.group(1))
    scale = (sx + sy) / 2
    alpha = '64' if semi else '00'
    content = re.sub(r'(?im)^PlayResX:\s*\d+', 'PlayResX: ' + str(width), content)
    content = re.sub(r'(?im)^PlayResY:\s*\d+', 'PlayResY: ' + str(height), content)

    def number(value, ratio):
        result = float(value) * ratio
        return str(round(result, 2)).rstrip('0').rstrip('.') if '.' in str(round(result, 2)) else str(round(result))

    def color(value):
        return re.sub(r'(?i)^&H[0-9a-f]{2}', '&H' + alpha, value.strip())

    def override(block):
        body = block[1:-1]
        if sx != 1 or sy != 1:
            # Coordinates of pos, move and org are absolute PlayRes coordinates.
            def coords(match):
                tag, values = match.group(1), match.group(2).split(',')
                for j in range(min(len(values), 4 if tag.lower() == 'move' else 2)):
                    values[j] = number(values[j].strip(), sx if j % 2 == 0 else sy)
                return '\\' + tag + '(' + ','.join(values) + ')'
            body = re.sub(r'\\(pos|move|org)\(([-\d., ]+)\)', coords, body, flags=re.I)
            def numeric(match):
                return match.group(1) + number(match.group(2), scale)
            body = re.sub(r'(\\(?:fs|bord|shad|blur|be))(-?\d+(?:\.\d+)?)', numeric, body, flags=re.I)
        body = re.sub(r'\\(?:alpha|[1-4]a)&H[0-9a-f]{2}&', '', body, flags=re.I)
        return '{' + body + '\\alpha&H' + alpha + '&}'

    lines = content.splitlines(keepends=True)
    section = ''
    style_format = []
    event_format = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith('['):
            section = stripped.lower()
        elif stripped.startswith('Format:'):
            fields = [field.strip().lower() for field in stripped[7:].split(',')]
            if section in ('[v4+ styles]', '[v4 styles]'):
                style_format = fields
            elif section == '[events]':
                event_format = fields
        elif section in ('[v4+ styles]', '[v4 styles]') and stripped.startswith('Style:'):
            fields = line[6:].rstrip('\r\n').split(',')
            for j, field in enumerate(style_format[:len(fields)]):
                if field in ('primarycolour', 'secondarycolour', 'outlinecolour', 'backcolour'):
                    fields[j] = color(fields[j])
                elif field in ('fontsize', 'outline', 'shadow', 'spacing', 'marginl', 'marginr') and scale != 1:
                    if re.fullmatch(r'\s*-?\d+(?:\.\d+)?\s*', fields[j]):
                        fields[j] = number(fields[j].strip(), sx if field in ('marginl', 'marginr') else scale)
                elif field == 'marginv' and sy != 1:
                    if re.fullmatch(r'\s*-?\d+(?:\.\d+)?\s*', fields[j]):
                        fields[j] = number(fields[j].strip(), sy)
            lines[i] = 'Style:' + ','.join(fields) + ('\r\n' if line.endswith('\r\n') else '\n')
        elif section == '[events]' and (stripped.startswith('Dialogue:') or stripped.startswith('Comment:')) and 'text' in event_format:
            prefix, payload = line.split(':', 1)
            fields = payload.rstrip('\r\n').split(',', len(event_format) - 1)
            if len(fields) == len(event_format):
                j = event_format.index('text')
                text = re.sub(r'\{[^{}]*\}', lambda match: override(match.group(0)), fields[j])
                # New override at start also covers lines with no existing tags.
                fields[j] = '{\\alpha&H' + alpha + '&}' + text
                lines[i] = prefix + ':' + ','.join(fields) + ('\r\n' if line.endswith('\r\n') else '\n')
    path.write_bytes(''.join(lines).encode(encoding))


def convert(video_id, title, settings, log, target_video, cancel=None, progress=None):
    progress = progress or (lambda text: None)
    check_cancel(cancel)
    video = Path(target_video).resolve()
    root = Path(settings['destination']).expanduser().resolve()
    if not video.is_relative_to(root):
        raise ValueError('保存・参照フォルダ内の動画を選んでください。')
    if not video.is_file():
        raise FileNotFoundError('参照する動画がありません: ' + str(video))
    target = video.with_suffix('.ass')
    if target.exists():
        raise FileExistsError('同名ASSがあるためスキップ: ' + str(target))
    converter = Path(settings['nicoconvass']).expanduser().resolve()
    if not converter.is_file() or converter.suffix.lower() != '.exe':
        raise ValueError('NicoConvAss.exeを指定してください。')
    WORK.mkdir(exist_ok=True)
    job = Path(tempfile.mkdtemp(prefix=video_id + '_', dir=WORK))
    def job_log(message):
        with (job / 'process.log').open('a', encoding='utf-8') as stream:
            stream.write(message + '\n')
        log(message)
    try:
        source = download_comments(video_id, settings, job, job_log, cancel, progress)
        check_cancel(cancel)
        xml = job / (video_id + '.xml')
        progress('JSON → XML 変換中')
        count = json_to_xml(source, xml, cancel, progress)
        job_log(f'XML変換完了: {count:,}件')
        prepared = job / (job.name + '_ass.xml')
        check_cancel(cancel)
        progress('ASS用の再生時刻を準備中')
        prepare_video_xml(xml, prepared, 0)
        before = snapshot(converter.parent, '.ass')
        check_cancel(cancel)
        progress('NicoConvAssでASSに変換中')
        run([str(converter), str(prepared)], converter.parent, job_log, cancel)
        check_cancel(cancel)
        candidates = list(job.glob('*.ass')) + changed(converter.parent, '.ass', before)
        candidates = list({p.resolve(): p for p in candidates if prepared.stem in p.stem}.values())
        if len(candidates) != 1:
            raise RuntimeError('今回のASS出力を一意に検出できません。NicoConvAssの出力先を実行ファイルのフォルダまたは入力XMLのフォルダに設定してください。')
        if not candidates[0].stat().st_size:
            raise ValueError('出力されたASSが空です。')
        staged = job / 'adjusted.ass'
        shutil.copy2(candidates[0], staged)
        progress('ASSの解像度・透明度を適用中')
        adjust_ass(staged, settings['resolution'], settings['semi'])
        check_cancel(cancel)
        progress('動画名でASSを保存中')
        publish(staged, target)
        # Delete only this job's XML after successful ASS publication.
        for temporary_xml in job.glob('*.xml'):
            temporary_xml.unlink(missing_ok=True)
        job_log('ASS保存完了・作業用XML削除: ' + str(target))
        # 成功した動画の作業フォルダ（JSON・ログ・途中ASS）は不要なので削除する。
        try:
            if remove_job(job, WORK):
                log('作業フォルダを削除: ' + job.name)
        except OSError as error:
            log(f'作業フォルダを削除できませんでした（次回起動時に再試行）: {job} — {error}')
        progress('保存完了')
        return target
    except Cancelled:
        job_log('キャンセル: ' + str(job))
        raise
    except Exception as error:
        job_log('失敗: ' + str(error))
        log('途中ファイル・ログ: ' + str(job))
        raise


def pick_matches(items, results, comments):
    """検索結果全体の照合から、確認画面に出す行を選ぶ。手元に動画がない行は出さない。

    同じ動画に複数の候補があるときは、作品名の一致 → フォルダ名の一致 → コメント数の順で1つにする
    （公式と支店の重複など）。確実な一致がない動画の推定は、選べるようにすべて残す。
    """
    groups = {}
    for i, (path, kind, _) in enumerate(results):
        if path:
            groups.setdefault(path, []).append(i)
    keep = []
    for indexes in groups.values():
        sure = [i for i in indexes if results[i][1] in CONFIRMED_KINDS]
        if sure:
            keep.append(max(sure, key=lambda i: (results[i][1] == 'exact', comments.get(items[i][0], 0))))
        else:
            keep.extend(indexes)
    keep.sort()
    return [items[i] for i in keep], [results[i] for i in keep]


def settings_ready(config):
    """設定欄にある場所（取得・変換ツール）がすべて指定済みで実在するか（起動時に設定欄をたたんでよいか）。"""
    def path(key):
        return Path(str(config.get(key) or '?').strip()).expanduser()
    try:
        converter = path('nicoconvass')
        return (path('nndownload').exists() and converter.is_file() and converter.suffix.lower() == '.exe')
    except (OSError, ValueError, RuntimeError):
        return False


class App(TkinterDnD.Tk if TkinterDnD else tk.Tk):
    def __init__(self):
        super().__init__()
        soft_theme.apply(self)
        self.title('アニコメ v5 — ニコニコのコメントをASSで保存')
        self.geometry(f'{min(1180, self.winfo_screenwidth() - 40)}x{min(920, self.winfo_screenheight() - 100)}')
        self.rows = {}
        self.offset = 0
        self.busy = False
        self.cancel_event = threading.Event()
        try:
            config = json.loads(CONFIG.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            config = {}
        if config.get('video_folder'):
            config['destination'] = config['video_folder']
        frame = ttk.Frame(self, padding=(24, 18, 24, 14))
        frame.pack(fill='both', expand=True)
        soft_theme.header(frame, 'アニコメ', 'ニコニコのコメントをASS字幕に変換し、手元の動画と同じ名前で保存します。').pack(fill='x', pady=(0, 14))
        self.fold = fold = soft_theme.Fold(frame, '設定', opened=not settings_ready(config))
        fold.pack(fill='x', pady=(0, 6))
        settings = ttk.Frame(fold.body)
        settings.pack(fill='x')
        self.paths = {}
        for index, (key, label, default, kind) in enumerate((
            ('nndownload', 'nndownload.py', '', 'file'),
            ('nicoconvass', 'NicoConvAss.exe', '', 'file'),
        )):
            ttk.Label(settings, text=label).grid(row=index, column=0, sticky='w', padx=4, pady=4)
            var = tk.StringVar(value=config.get(key, default))
            self.paths[key] = var
            ttk.Entry(settings, textvariable=var).grid(row=index, column=1, sticky='ew', padx=4)
            ttk.Button(settings, text='参照', command=lambda v=var, k=kind: self.pick(v, k)).grid(row=index, column=2, padx=4)
        settings.columnconfigure(1, weight=1)
        self.only_so = tk.BooleanVar(value=config.get('only_so', False))
        self.include_danime = tk.BooleanVar(value=config.get('include_danime', False))
        self.max_comments = tk.StringVar(value=str(config.get('download_limit', '2000')))
        self.resolution = tk.StringVar(value=config.get('resolution', '1080p'))
        self.semi = tk.BooleanVar(value=config.get('semi', False))
        output = ttk.Frame(fold.body)
        output.pack(fill='x', pady=(6, 0))
        ttk.Label(output, text='字幕の解像度').pack(side='left', padx=(4, 6))
        ttk.Radiobutton(output, text='720p', value='720p', variable=self.resolution).pack(side='left', padx=(4, 10))
        ttk.Radiobutton(output, text='1080p', value='1080p', variable=self.resolution).pack(side='left')
        ttk.Checkbutton(output, text='コメントを半透明にする', variable=self.semi).pack(side='left', padx=(18, 0))
        limits = ttk.Frame(fold.body)
        limits.pack(fill='x', pady=(5, 0))
        ttk.Label(output, text='取得するコメント数').pack(side='left', padx=(18, 6))
        ttk.Entry(output, textvariable=self.max_comments, width=8).pack(side='left')
        ttk.Label(output, text='スレッドごと。0 ならすべて', style='Muted.TLabel').pack(side='left', padx=8)
        self.retention_days = tk.StringVar(value=str(config.get('work_retention_days', DEFAULT_RETENTION_DAYS)))
        self.auto_cleanup = tk.BooleanVar(value=config.get('work_auto_cleanup', True))
        ttk.Label(limits, text='失敗したときの作業フォルダを残す日数').pack(side='left', padx=(4, 0))
        ttk.Spinbox(limits, from_=0, to=3650, textvariable=self.retention_days, width=6).pack(side='left', padx=5)
        ttk.Checkbutton(limits, text='古いものは起動時に自動で削除する', variable=self.auto_cleanup).pack(side='left')
        ttk.Button(limits, text='今すぐ整理', style='Quiet.TButton', command=self.cleanup_manual).pack(side='left', padx=(8, 0))
        folder_row = ttk.Frame(frame)
        folder_row.pack(fill='x', pady=(10, 0))
        ttk.Label(folder_row, text='動画のフォルダ（ASSの保存先）').pack(side='left', padx=(2, 8))
        self.paths['destination'] = folder = tk.StringVar(value=config.get('destination', str(Path.home() / 'Downloads')))
        # 狭いときに入力欄だけが縮むよう、ボタンを先に配置する。
        ttk.Button(folder_row, text='フォルダ名で検索', command=self.search_folder).pack(side='right')
        ttk.Button(folder_row, text='参照', command=lambda: self.pick(folder, 'directory')).pack(side='right', padx=4)
        self.folder_entry = ttk.Entry(folder_row, textvariable=folder)
        self.folder_entry.pack(side='left', fill='x', expand=True)
        self.search_rows = []
        self.official_done = False
        self.video = None
        self.auto_id = ''
        self.links = {}  # 一覧の行 → (手元の動画, 照合結果)。IDで検索したときだけ使う
        if DND_FILES:
            for widget in [self.folder_entry, *settings.grid_slaves(column=1)]:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind('<<Drop>>', self.on_drop)
            self.drop_target_register(DND_FILES)
            self.dnd_bind('<<Drop>>', self.on_drop)
        qrow = ttk.Frame(frame)
        qrow.pack(fill='x', pady=(12, 5))
        self.query = tk.StringVar()
        entry = ttk.Entry(qrow, textvariable=self.query)
        entry.pack(side='left', fill='x', expand=True)
        entry.bind('<Return>', lambda _: self.search(False))
        ttk.Button(qrow, text='検索', style='Accent.TButton', command=lambda: self.search(False)).pack(side='left', padx=4)
        ttk.Button(qrow, text='次の50件', command=lambda: self.search(True)).pack(side='left')
        source = ttk.Frame(frame)
        source.pack(fill='x', pady=(0, 6))
        ttk.Button(source, text='動画を選ぶ', command=self.pick_video).pack(side='left', padx=(0, 4))
        self.name_button = ttk.Button(source, text='ファイル名で検索', command=self.search_filename, state='disabled')
        self.name_button.pack(side='left')
        ttk.Button(source, text='フォルダのIDで一括検索', command=self.search_folder_ids).pack(side='left', padx=(12, 0))
        self.video_text = tk.StringVar(value='動画ファイルはここへドロップしても読み込めます')
        ttk.Label(source, textvariable=self.video_text, style='Muted.TLabel').pack(side='left', fill='x', expand=True, padx=(10, 0))
        options = ttk.Frame(frame)
        options.pack(fill='x', pady=(0, 2))
        ttk.Checkbutton(options, text='公式チャンネルの動画だけ', variable=self.only_so, command=self.toggle_official).pack(side='left')
        ttk.Checkbutton(options, text='dアニメストア ニコニコ支店も含める', variable=self.include_danime, command=self.refresh_search).pack(side='left', padx=(12, 0))
        self.auto_search = tk.BooleanVar(value=config.get('auto_search', True))
        ttk.Checkbutton(options, text='読み込んだらすぐ検索', variable=self.auto_search).pack(side='right')
        # 下の操作欄とログを先に配置し、ウィンドウが低いときは一覧だけが縮むようにする。
        bottom = ttk.Frame(frame)
        bottom.pack(side='bottom', fill='x')
        self.tree = ttk.Treeview(frame, columns=('id', 'title', 'views', 'comments'), show='headings', selectmode='extended', height=8)
        for col, name, width in [('id','動画ID',115),('title','タイトル',510),('views','再生',90),('comments','コメント',90)]:
            self.tree.heading(col, text=name, anchor='e' if col in ('views', 'comments') else 'w')
            self.tree.column(col, width=width, anchor='e' if col in ('views', 'comments') else 'w')
        self.tree.pack(fill='both', expand=True, pady=6)
        self.tree.bind('<Double-1>', self.save_selected)
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.update_save_button())
        actions = ttk.Frame(bottom)
        actions.pack(fill='x', pady=(4, 4))
        ttk.Label(actions, text='URL・動画ID', style='Muted.TLabel').pack(side='left')
        self.direct = tk.StringVar()
        ttk.Entry(actions, textvariable=self.direct, width=34).pack(side='left', padx=8)
        ttk.Button(actions, text='この動画を保存', command=self.save_direct).pack(side='left')
        self.save_button = ttk.Button(actions, style='Accent.TButton', command=self.save_selected)
        self.save_button.pack(side='right')
        self.update_save_button()
        self.cancel_button = ttk.Button(actions, text='キャンセル', command=self.cancel, state='disabled')
        self.cancel_button.pack(side='right', padx=8)
        self.progress_text = tk.StringVar(value='')
        ttk.Label(bottom, textvariable=self.progress_text, wraplength=1000).pack(anchor='w')
        self.status = tk.StringVar(value='準備完了')
        ttk.Label(bottom, textvariable=self.status, style='Status.TLabel').pack(anchor='w', pady=(6,0))
        self.logbox = tk.Text(bottom, height=6, state='disabled', wrap='word')
        self.logbox.pack(fill='x')
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.minsize(min(900, self.winfo_screenwidth() - 40), min(740, self.winfo_screenheight() - 100))
        if self.auto_cleanup.get():
            self.after(300, lambda: self.cleanup_work(manual=False))

    def open_settings(self):
        """設定の入力に問題があるとき、たたんだままで見えないことがないよう開く。"""
        if not self.fold.opened:
            self.fold.flip()

    def retention(self):
        try:
            days = int(self.retention_days.get())
        except ValueError:
            raise ValueError('作業フォルダを残す日数は0以上の整数で指定してください。')
        if days < 0:
            raise ValueError('作業フォルダを残す日数は0以上の整数で指定してください。')
        return days

    def cleanup_manual(self):
        if self.busy:
            messagebox.showinfo('処理中', '処理が完了してから実行してください。')
            return
        try:
            days = self.retention()
        except ValueError as error:
            self.open_settings()
            messagebox.showerror('残す日数', str(error))
            return
        if not messagebox.askyesno('古い作業フォルダを削除',
                                   f'work内の作業フォルダのうち、成功したもの・{days}日以上前の失敗/キャンセル分を削除します。\n'
                                   '命名規則（動画ID_ランダム8文字）に合うフォルダだけが対象です。よろしいですか？'):
            return
        self.cleanup_work(manual=True)

    def cleanup_work(self, manual):
        try:
            days = self.retention()
        except ValueError as error:
            self.log('作業フォルダの自動削除をスキップ: ' + str(error))
            return
        def action():
            removed, freed, errors, unknown = run_cleanup(WORK, days, log=self.log)
            summary = f'作業フォルダ削除: {removed}件（{format_size(freed)}）'
            if errors:
                summary += f' / 削除できず {len(errors)}件'
            if unknown:
                summary += f' / 結果不明で残したもの {len(unknown)}件'
            if removed or errors or unknown or manual:
                self.log(summary)
                for message in errors:
                    self.log('削除できませんでした: ' + message)
            self.after(0, lambda: self.status.set(summary))
            if manual:
                self.after(0, lambda: messagebox.showinfo('古い作業フォルダを削除', summary))
        self.work(action)

    def load_video(self, path):
        """動画を読み込み、ファイル名に動画IDがあれば入力欄へ入れる。"""
        self.video = Path(path)
        self.video_text.set('読み込んだ動画: ' + self.video.name)
        self.name_button.configure(state='normal')
        hit = find_video_id(self.video.stem)
        vid = hit and hit[0]
        if vid:
            self.direct.set(vid)
            message = f'ファイル名の動画ID {vid} を入力しました' + ('' if hit[1] else '（末尾のIDではないので確認してください）')
        else:
            if self.auto_id and self.direct.get() == self.auto_id:
                self.direct.set('')  # 前に読み込んだ動画のIDを残さない
            message = 'ファイル名に動画IDはありません。「ファイル名で検索」で探せます'
        self.auto_id = vid or ''
        if self.only_so.get():
            message += '（一般の動画は「公式チャンネルの動画だけ」をオフにしてください）'
        self.status.set(message)

    def pick_video(self):
        result = filedialog.askopenfilename(title='動画を選択', filetypes=[('動画', ' '.join('*' + e for e in sorted(VIDEO_EXTENSIONS)))])
        if result:
            self.load_video(result)
            self.auto_run(videos=[self.video])

    def load_folder(self, path):
        self.paths['destination'].set(str(path))
        if self.video:  # 前に読み込んだ動画へ保存してしまわないよう外す
            if self.auto_id and self.direct.get() == self.auto_id:
                self.direct.set('')
            self.video, self.auto_id = None, ''
            self.name_button.configure(state='disabled')
            self.video_text.set('')

    def auto_run(self, folder=None, videos=()):
        """読み込んだ直後の自動検索。IDがあればID、なければ名前で検索する。"""
        if not self.auto_search.get():
            return
        if self.busy:
            self.status.set('処理中のため自動検索しませんでした')
        elif len(videos) > 1 or (videos and find_video_id(videos[0].stem)):
            self.search_ids(videos)
        elif videos:
            self.search_filename()
        elif self.only_so.get() or self.include_danime.get():
            self.search_folder()
        else:
            self.search_ids([folder])

    def search_for(self, word, empty):
        if self.busy:
            return
        if not word:
            self.status.set(empty)
            return
        self.query.set(word)
        self.search(False)

    def search_filename(self):
        if self.video:
            self.search_for(video_search_word(self.video), 'ファイル名が動画IDだけのため検索できません。「この動画を保存」を使ってください')

    def search_folder(self):
        folder = self.paths['destination'].get().strip()
        self.search_for(folder_search_word(folder) if folder else '', '動画のフォルダを指定してください')

    def on_drop(self, event):
        videos, folder = [], None
        for name in self.tk.splitlist(event.data):
            path = Path(name)
            if path.is_dir():
                folder = path
                self.load_folder(path)
            elif path.name.lower() == 'nndownload.py':
                self.paths['nndownload'].set(str(path))
            elif path.name.lower() == 'nicoconvass.exe':
                self.paths['nicoconvass'].set(str(path))
            elif path.suffix.lower() in VIDEO_EXTENSIONS:
                videos.append(path)
        if videos:
            self.load_video(videos[0])
            if len(videos) > 1 and not self.auto_search.get():
                self.log(f'動画は1本ずつ読み込みます。{videos[0].name} だけを読み込みました。')
            self.auto_run(videos=videos)
        elif folder:
            self.auto_run(folder=folder)
        return 'break'

    def toggle_official(self):
        self.apply_filter()
        # 通常の検索結果には公式動画の一部しかないので、絞り込むときに集め直す。
        if self.only_so.get() and self.search_rows and not self.official_done:
            self.refresh_search()

    def update_save_button(self):
        self.save_button.configure(text='選択した動画の字幕を保存' if self.tree.selection() else '一致した動画の字幕を保存')

    def apply_filter(self):
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.links.clear()
        if self.search_rows and '_result' in self.search_rows[0]:
            self.show_linked()
            return
        displayed_ids = set()
        ordered = sorted(self.search_rows, key=lambda row: int(re.sub(r'\D', '', row.get('contentId', '')) or 0)) if self.only_so.get() else self.search_rows
        for row in ordered:
            vid = row.get('contentId', '')
            if not vid or vid in displayed_ids or (self.only_so.get() and not vid.lower().startswith('so')):
                continue
            if not self.include_danime.get() and str(row.get('channelId', '')).removeprefix('ch') == DANIME_CHANNEL_ID:
                continue
            title = row.get('title', '')
            item = self.tree.insert('', 'end', values=(vid, title, row.get('viewCounter', 0), row.get('commentCounter', 0)))
            self.rows[item] = (vid, title)
            displayed_ids.add(vid)
        self.update_save_button()
        self.status.set(f'{len(self.rows)} 件表示（取得済み {len(self.search_rows)} 件）')

    def show_linked(self):
        """IDで検索した結果。手元の動画が決まっているので、チャンネルでの絞り込みはしない。"""
        for row in self.search_rows:
            item = self.tree.insert('', 'end', values=(row['contentId'], row['title'], row.get('viewCounter', ''), row.get('commentCounter', '')))
            self.rows[item] = (row['contentId'], row['title'])
            self.links[item] = row['_result']
        self.update_save_button()

    def search_ids(self, paths):
        """動画（フォルダなら中の動画すべて）の名前にあるIDを調べ、動画と結び付けて一覧に出す。"""
        if self.busy:
            self.status.set('処理中のため検索しませんでした')
            return
        self.status.set('動画IDを読み取り中…')
        def progress(count, total):
            self.after(0, lambda: self.status.set(f'動画IDで検索中… {count}/{total} 件'))
        def action():
            found, unnamed, done = scan_videos(paths, self.cancel_event)
            info = lookup_ids([vid for _, vid, _ in found], self.cancel_event, progress)
            rows, gone = [], 0
            for path, vid, sure in found:
                row = info[vid]
                if row is None:
                    gone += 1
                    result = (None, None, '削除・非公開')
                else:
                    result = (path, 'id', '') if sure else (path, 'name_id', '末尾以外のID')
                title = '（削除・非公開）' + path.name if row is None else row.get('title') or path.name
                rows.append({**(row or {}), 'contentId': vid, 'title': title, '_path': path, '_result': result})
            summary = f'動画ID {len(rows)} 件を表示' if rows else '保存する動画IDはありません'
            for count, text in ((gone, '削除・非公開'), (done, 'ASS保存済みで省略'), (len(unnamed), 'IDなしで省略')):
                if count:
                    summary += f' / {text} {count} 件'
            def show():
                self.query.set('')
                self.offset = 0
                self.official_done = False
                self.search_rows[:] = rows
                self.apply_filter()
                self.status.set(summary)
            for path in unnamed[:50]:
                self.log('動画IDなし: ' + path.name)
            self.after(0, show)
        self.work(action, cancellable=True)

    def search_folder_ids(self):
        folder = self.paths['destination'].get().strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showerror('フォルダ', '動画のフォルダ（ASSの保存先）を指定してください。')
            return
        self.search_ids([folder])

    def refresh_search(self):
        if self.only_so.get() and self.official_done:
            self.apply_filter()  # 支店の動画も取得済みなので、表示を切り替えるだけでよい
        elif self.query.get().strip():
            self.search(False)
        else:
            self.apply_filter()

    def pick(self, var, kind):
        result = filedialog.askdirectory() if kind == 'directory' else filedialog.askopenfilename(filetypes=[('実行ファイル', '*.py *.exe'), ('すべて', '*.*')])
        if result and var is self.paths['destination'] and Path(result).is_dir():
            self.load_folder(result)
            self.auto_run(folder=result)
        elif result:
            var.set(result)

    def log(self, message):
        def update():
            self.logbox.configure(state='normal')
            self.logbox.insert('end', message + '\n')
            if int(self.logbox.index('end-1c').split('.')[0]) > 2500:
                self.logbox.delete('1.0', '500.0')
            self.logbox.see('end')
            self.logbox.configure(state='disabled')
        self.after(0, update)

    def cancel(self):
        self.cancel_event.set()
        self.cancel_button.configure(state='disabled')
        self.status.set('キャンセル処理中…')

    def work(self, action, cancellable=False):
        if self.busy: return
        self.busy = True
        self.cancel_event.clear()
        self.cancel_button.configure(state='normal' if cancellable else 'disabled')
        def finish():
            self.busy = False
            self.cancel_button.configure(state='disabled')
        def wrapper():
            try: action()
            except Cancelled:
                self.after(0, lambda: self.status.set('キャンセルしました'))
            except Exception as ex:
                self.after(0, lambda e=str(ex): messagebox.showerror('処理に失敗しました', e))
                self.after(0, lambda e=str(ex): self.status.set('失敗: ' + e))
            finally: self.after(0, finish)
        threading.Thread(target=wrapper, daemon=True).start()

    def search(self, more):
        if self.busy: return
        word = self.query.get().strip()
        if not word: return
        if not more: self.offset = 0
        offset = self.offset
        include_danime = self.include_danime.get()
        official = self.only_so.get() and not more
        self.status.set('検索中…')
        def action():
            complete = True
            if official:
                rows, scanned, complete = search_official(word)
            elif include_danime:
                rows, scanned = search_with_danime(word, offset)
                rows.sort(key=lambda row: int(row.get('viewCounter') or 0), reverse=True)
            else:
                rows = search_video(word, offset)
                scanned = len(rows)
            def show():
                if not more:
                    self.search_rows.clear()
                    self.official_done = official
                self.search_rows.extend(rows)
                self.apply_filter()
                self.offset = offset + scanned
                if not complete:
                    self.status.set(f'{len(self.rows)} 件表示（該当が多すぎて途中まで。検索語を詳しくしてください）')
                elif official:
                    self.status.set(f'公式動画 {len(self.rows)} 件を表示')
                else:
                    self.status.set(f'{len(self.rows)} 件表示（検索 {scanned} 件を確認）')
            self.after(0, show)
        self.work(action)

    def save_selected(self, _event=None):
        if _event is not None and self.tree.identify_region(_event.x, _event.y) != 'cell':
            return
        if _event is not None:
            row = self.tree.identify_row(_event.y)
            if row: self.tree.selection_set(row)
        selection = self.tree.selection()
        if selection:
            self.save_many([self.rows[item] for item in selection], links=[self.links[item] for item in selection if item in self.links])
        elif _event is None:
            self.save_matching()

    def save_matching(self):
        """何も選択していないとき: 検索結果のうち、手元の動画と一致したものだけを保存対象にする。"""
        items = list(self.rows.values())
        if not items:
            messagebox.showinfo('検索結果なし', '先に検索してください。')
            return
        if self.links:
            pairs = [(self.rows[item], result) for item, result in self.links.items() if result[0]]
            if pairs:
                self.save_many([item for item, _ in pairs], links=[result for _, result in pairs])
            else:
                messagebox.showinfo('対象なし', '一覧の動画はすべて削除・非公開です。')
            return
        if self.video and not self.only_so.get():
            wanted = normalize_title(video_search_word(self.video))
            same = [item for item in items if normalize_title(search_word(item[1])) == wanted]
            if len(same) != 1:
                messagebox.showinfo('動画を選択', '読み込んだ動画と同じ名前の検索結果が'
                                    + (f'{len(same)}件あります' if same else 'ありません') + '。一覧から1つ選んでください。')
                return
            self.save_many(same)
            return
        self.save_many(items, matching=True)

    def save_direct(self):
        try: vid = extract_id(self.direct.get())
        except ValueError as ex:
            messagebox.showerror('動画ID', str(ex)); return
        self.save_many([(vid, vid)])

    def save_many(self, items, matching=False, links=None):
        if self.busy:
            return
        settings = {key: var.get() for key, var in self.paths.items()}
        try:
            count = int(self.max_comments.get())
            if count < 0 or count > 1000000:
                raise ValueError
        except ValueError:
            self.open_settings()
            messagebox.showerror('取得するコメント数', '0～1000000 の整数を入力してください。')
            return
        settings['max_comments'] = count
        settings.update(resolution=self.resolution.get(), semi=self.semi.get())
        if links:
            folders = {str(path.parent) for path, _, _ in links if path}
            if len(folders) == 1:
                settings['destination'] = folders.pop()
            settings['linked'] = True
            self.preview(items, links, settings)
            return
        if self.only_so.get():
            items = [(vid, title) for vid, title in items if vid.lower().startswith('so')]
        if not items:
            messagebox.showinfo('対象なし', '「公式チャンネルの動画だけ」がオンのため、so 以外の動画は保存しません。\n一般の動画を保存するときはオフにしてください。')
            return
        # 一般の動画は話数で照合できないので、読み込んだ動画をそのまま保存先にする。
        video = self.video if not self.only_so.get() and len(items) == 1 else None
        if video:
            if not video.is_file():
                messagebox.showerror('動画', '読み込んだ動画が見つかりません: ' + str(video))
                return
            settings['destination'] = str(video.parent)
            self.preview(items, [(video, 'loaded', '')], settings)
            return
        folder = settings['destination'].strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showerror('フォルダ', '動画のフォルダ（ASSの保存先）を指定してください。')
            return
        self.status.set('動画フォルダを照合中…')
        comments = {row.get('contentId'): int(row.get('commentCounter') or 0) for row in self.search_rows}
        def scan():
            index = video_index(folder, self.cancel_event)
            results = [match_video(title, index) for _, title in items]
            check_cancel(self.cancel_event)
            shown, found = pick_matches(items, results, comments) if matching else (items, results)
            if not shown:
                self.after(0, lambda: self.status.set('フォルダの動画と一致する検索結果はありません'))
                self.after(0, lambda: messagebox.showinfo('一致なし', 'フォルダの動画と一致する検索結果がありません。\n一覧から選んで保存すると、動画を手動で指定できます。'))
                return
            self.after(0, lambda: self.preview(shown, found, settings))
        self.work(scan, cancellable=True)

    def preview(self, items, results, settings):
        matches = [path for path, _, _ in results]
        kinds = [kind for _, kind, _ in results]
        notes = [note for _, _, note in results]
        window = tk.Toplevel(self)
        window.title('動画との対応を確認')
        window.geometry(f'{min(1100, self.winfo_screenwidth() - 40)}x560')
        window.minsize(700, 360)
        window.transient(self)
        window.grab_set()
        ttk.Label(window, text='未一致・候補が複数ある行はスキップします。行をダブルクリックすると動画を指定できます。\n'
                               '「推定・要確認」の行は対応を確かめてから「推定を承認」を押すと保存対象になります。').pack(anchor='w', padx=12, pady=8)
        buttons = ttk.Frame(window, padding=12)
        buttons.pack(side='bottom', fill='x')
        table = ttk.Treeview(window, columns=('title', 'target', 'status'), show='headings', selectmode='extended')
        for key, title, width in [('title', 'ニコニコのタイトル', 330), ('target', '保存するASS（参照動画と同じ場所）', 470), ('status', '状態', 230)]:
            table.heading(key, text=title, anchor='w')
            table.column(key, width=width)
        scrollbar = ttk.Scrollbar(window, orient='horizontal', command=table.xview)
        scrollbar.pack(side='bottom', fill='x', padx=12)
        table.pack(fill='both', expand=True, padx=12)
        table.configure(xscrollcommand=scrollbar.set)
        def refresh():
            selected = table.selection()
            table.delete(*table.get_children())
            targets = [str(p.with_suffix('.ass')).casefold() if p else None for p in matches]
            for i, ((vid, title), path) in enumerate(zip(items, matches)):
                status = '未一致・スキップ' + (f'（{notes[i]}）' if notes[i] else '')
                if path:
                    status = '保存対象' + {'folder': '（フォルダ名で一致）', 'loaded': '（読み込んだ動画）', 'id': '（動画IDで一致）'}.get(kinds[i], '')
                    if kinds[i] not in CONFIRMED_KINDS:
                        status = f'推定・要確認（{notes[i]}）'
                    elif path.with_suffix('.ass').exists():
                        status = '既存・スキップ'
                    elif targets.count(targets[i]) > 1:
                        status = '重複・要指定'
                table.insert('', 'end', iid=str(i), values=(title, str(path.with_suffix('.ass')) if path else '', status))
            for iid in selected:
                if table.exists(iid): table.selection_add(iid)
        def choose(event=None):
            if event is not None and table.identify_region(event.x, event.y) != 'cell': return
            selected = table.selection()
            if len(selected) != 1: return
            result = filedialog.askopenfilename(parent=window, title='対応する動画を選択', initialdir=settings['destination'], filetypes=[('動画', ' '.join('*'+e for e in sorted(VIDEO_EXTENSIONS)))])
            if result:
                if not settings.get('linked') and not Path(result).resolve().is_relative_to(Path(settings['destination']).expanduser().resolve()):
                    messagebox.showerror('参照フォルダ', '指定した保存・参照フォルダ内の動画を選んでください。', parent=window)
                    return
                matches[int(selected[0])] = Path(result)
                kinds[int(selected[0])] = 'manual'
                refresh()
        def clear():
            for iid in table.selection():
                matches[int(iid)] = None
                kinds[int(iid)] = None
                notes[int(iid)] = '手動でスキップ'
            refresh()
        def approve():
            for iid in table.selection():
                if matches[int(iid)]: kinds[int(iid)] = 'manual'
            refresh()
        def start():
            jobs = [(vid, title, matches[i]) for i, (vid, title) in enumerate(items) if table.set(str(i), 'status').startswith('保存対象')]
            if not jobs:
                messagebox.showinfo('対象なし', '保存対象がありません。対応する動画を指定してください。', parent=window)
                return
            window.destroy()
            self.execute_items(jobs, settings)
        table.bind('<Double-1>', choose)
        ttk.Button(buttons, text='動画を指定', command=choose).pack(side='left')
        ttk.Button(buttons, text='推定を承認', command=approve).pack(side='left', padx=(6, 0))
        ttk.Button(buttons, text='選択行をスキップ', command=clear).pack(side='left', padx=6)
        ttk.Button(buttons, text='保存対象を一括実行', style='Accent.TButton', command=start).pack(side='right')
        refresh()
        self.status.set('対応する動画を確認してください')

    def execute_items(self, items, settings):
        if self.busy: return
        WORK.mkdir(exist_ok=True)
        self.status.set(f'{len(items)} 件の保存を開始')
        def action():
            successes, errors = [], []
            cancelled = False
            for index, (vid, title, video) in enumerate(items, 1):
                if self.cancel_event.is_set():
                    cancelled = True
                    break
                self.after(0, lambda n=index, v=vid: self.status.set(f'{n}/{len(items)}: {v} を処理中'))
                try:
                    prefix = f'{index}/{len(items)}: {Path(video).name} [{vid}]'
                    def progress(text, label=prefix):
                        self.after(0, lambda value=label + '\n' + text: self.progress_text.set(value))
                    # IDで結び付けた動画は、それぞれのある場所へ保存する。
                    job = {**settings, 'destination': str(Path(video).parent)} if settings.get('linked') else settings
                    target = convert(vid, title, job, self.log, video, self.cancel_event, progress)
                    successes.append(target)
                    self.log('保存完了: ' + str(target))
                except Cancelled:
                    cancelled = True
                    self.log('キャンセルしました。残りの動画は処理しません。')
                    break
                except Exception as ex:
                    errors.append(f'{vid}: {ex}')
                    self.log('失敗: ' + errors[-1])
            summary = f'保存完了 {len(successes)} 件 / 失敗 {len(errors)} 件' + (' / キャンセル' if cancelled else '')
            self.after(0, lambda: self.status.set(summary))
            self.after(0, lambda: messagebox.showinfo('一括保存結果', summary + ('\n' + '\n'.join(errors[:8]) if errors else '')))
        self.work(action, cancellable=True)

    def close(self):
        if self.busy:
            messagebox.showinfo('処理中', '処理が完了してから閉じてください。')
            return
        CONFIG.write_text(json.dumps({**{key: var.get() for key,var in self.paths.items()}, 'only_so': self.only_so.get(), 'include_danime': self.include_danime.get(), 'auto_search': self.auto_search.get(), 'download_limit': self.max_comments.get(), 'resolution': self.resolution.get(), 'semi': self.semi.get(), 'work_retention_days': self.retention_days.get(), 'work_auto_cleanup': self.auto_cleanup.get()}, ensure_ascii=False, indent=2), encoding='utf-8')
        self.destroy()


if __name__ == '__main__':
    App().mainloop()
