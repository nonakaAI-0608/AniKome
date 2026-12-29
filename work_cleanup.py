"""work フォルダ内の作業フォルダ（動画ID_ランダム8文字）の整理。

削除してよいのは次の条件をすべて満たすフォルダだけ:
- work フォルダの直下にある実フォルダ（シンボリックリンク・ジャンクションは対象外）
- 名前が tempfile.mkdtemp(prefix=動画ID + '_') の命名規則に一致する（例: so28594298_iwuqn9sz）
"""
import os
import re
import shutil
import stat
import time
from pathlib import Path

# convert() が tempfile.mkdtemp(prefix=video_id + '_') で作る名前。ランダム部は英小文字・数字・_ の8文字。
JOB_NAME_RE = re.compile(r'^(?:sm|nm|so|ax|ca|yo|za|lv)\d+_[a-z0-9_]{8}$')
SUCCESS_MARK = 'ASS保存完了'
FAILURE_MARKS = ('失敗: ', 'キャンセル: ')
DEFAULT_RETENTION_DAYS = 14


def is_job_folder(path, work_root):
    """命名規則・場所・種類を確認し、削除してよい作業フォルダなら True。"""
    path, root = Path(path), Path(work_root)
    if not JOB_NAME_RE.fullmatch(path.name):
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return False
    # Windows のジャンクション等（リパースポイント）は中身が別の場所なので触らない。
    if getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
        return False
    try:
        return path.resolve().parent == root.resolve()
    except OSError:
        return False


def job_status(path):
    """process.log の最後の結果行から 'success' / 'failed' / 'unknown' を返す。"""
    try:
        lines = (Path(path) / 'process.log').read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return 'unknown'
    for line in reversed(lines):
        if line.startswith(SUCCESS_MARK):
            return 'success'
        if line.startswith(FAILURE_MARKS):
            return 'failed'
    return 'unknown'


def last_modified(path):
    """フォルダとその中のファイルのうち最も新しい更新時刻。"""
    newest = os.lstat(path).st_mtime
    for child in Path(path).rglob('*'):
        try:
            newest = max(newest, os.lstat(child).st_mtime)
        except OSError:
            pass
    return newest


def folder_size(path):
    total = 0
    for child in Path(path).rglob('*'):
        try:
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            pass
    return total


def remove_job(path, work_root):
    """命名規則を満たす作業フォルダだけを削除する。削除したら True。"""
    if not is_job_folder(path, work_root):
        return False
    shutil.rmtree(path)
    return True


def plan_cleanup(work_root, days, now=None, include_success=True):
    """削除候補を (理由, パス) のリストで返す。命名規則に合わないものは 'skipped' に入れる。

    - 成功したもの（ログに保存完了）: include_success なら日数に関係なく候補
    - 失敗・キャンセル: 最終更新が days 日以上前のものだけ候補（days が None なら対象外）
    - 判別不能（ログに結果がない）: 消さずに keep に入れる
    """
    root = Path(work_root)
    now = time.time() if now is None else now
    result = {'delete': [], 'keep': [], 'skipped': []}
    if not root.is_dir():
        return result
    for child in sorted(root.iterdir()):
        if not is_job_folder(child, root):
            result['skipped'].append(child)
            continue
        status = job_status(child)
        if include_success and status == 'success':
            result['delete'].append(('success', child))
        elif status == 'unknown':
            # 処理中・異常終了など結果が判別できないものは消さずに報告する。
            result['keep'].append((status, child))
        elif days is not None and now - last_modified(child) >= days * 86400:
            result['delete'].append((status, child))
        else:
            result['keep'].append((status, child))
    return result


def run_cleanup(work_root, days, now=None, include_success=True, log=None):
    """plan_cleanup の候補を削除し、(削除数, 解放バイト数, 失敗メッセージ, 判別不能パス) を返す。"""
    log = log or (lambda message: None)
    plan = plan_cleanup(work_root, days, now, include_success)
    removed, freed, errors = 0, 0, []
    for _reason, path in plan['delete']:
        size = folder_size(path)
        try:
            if remove_job(path, work_root):
                removed += 1
                freed += size
        except OSError as error:
            errors.append(f'{path.name}: {error}')
    for path in plan['skipped']:
        log('作業フォルダの命名規則に合わないため削除しません: ' + str(path))
    unknown = [path for status, path in plan['keep'] if status == 'unknown']
    for path in unknown:
        log('結果を判別できないため残します: ' + str(path))
    return removed, freed, errors, unknown


def format_size(size):
    for unit in ('B', 'KB', 'MB'):
        if size < 1024:
            return f'{size:.0f}{unit}' if unit == 'B' else f'{size:.1f}{unit}'
        size /= 1024
    return f'{size:.1f}GB'
