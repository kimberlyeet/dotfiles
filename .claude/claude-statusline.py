#!/usr/bin/env python3
"""Display Git and session information in a two-row terminal footer."""

import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path


CACHE_WARNING_SECONDS = {'5m': 60, '1h': 300}


def parse_git(raw):
    branch = oid = ''
    counts = Counter()
    records = iter(raw.split('\0'))
    for record in records:
        if record.startswith('# branch.head '):
            branch = record[14:]
        elif record.startswith('# branch.oid '):
            oid = record[13:]
        elif record.startswith('# branch.ab '):
            ahead, behind = record.split()[2:4]
            counts['ahead'] = int(ahead[1:])
            counts['behind'] = int(behind[1:])
        elif record.startswith('# stash '):
            counts['stash'] = int(record.split()[2])
        elif record.startswith('? '):
            counts['untracked'] += 1
        elif record.startswith('u '):
            counts['conflict'] += 1
        elif record.startswith(('1 ', '2 ')):
            x, y = record[2:4]
            if record.startswith('2 '):
                next(records, None)  # Original path is a separate NUL record.
            if 'R' in (x, y):
                counts['renamed'] += 1
            if 'D' in (x, y):
                counts['deleted'] += 1
            if x != '.':
                counts['staged'] += 1
            if y != '.':
                counts['modified'] += 1
    if branch == '(detached)':
        branch = oid[:8] or 'detached'
    return branch, counts


def git_status(cwd):
    if not cwd:
        return '', Counter()
    raw = read_git(cwd, 'status', '--porcelain=v2', '-z', '--branch',
                   '--show-stash', '--untracked-files=all')
    return parse_git(raw) if raw is not None else ('', Counter())


PALETTE = {
    'model': '#B4BEFE',       # Lavender
    'path': '#89DCEB',        # Sky
    'thread': '#CBA6F7',      # Mauve
    'branch': '#A6E3A1',      # Green
    'git-change': '#F9E2AF',  # Yellow
    'untracked': '#89B4FA',   # Blue
    'milestone': '#94E2D5',   # Teal
    'success': '#A6E3A1',
    'warning': '#F9E2AF',
    'danger': '#F38BA8',      # Rose
    'metadata': '#A6ADC8',
    'usage': '#BAC2DE',
    'separator': '#6C7086',
    'bar-empty': '#585B70',
    'loc-label': '#9399B2',
    'loc-added': '#91B69A',
    'loc-deleted': '#C995A0',
}


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def short(n):
    if n >= 1_000_000:
        return f'{n / 1_000_000:.1f}'.removesuffix('.0') + 'M'
    if n >= 1_000:
        return f'{n / 1_000:.0f}K'
    return str(round(n))


def duration(seconds):
    minutes = max(0, math.ceil(seconds / 60))
    if minutes >= 60:
        return f'{minutes // 60}h {minutes % 60:02d}m'
    return f'{minutes}m' if minutes else 'now'


def age(seconds):
    minutes = max(0, int(seconds // 60))
    if minutes >= 1440:
        return f'{minutes // 1440}d'
    if minutes >= 60:
        return f'{minutes // 60}h {minutes % 60:02d}m'
    return f'{minutes}m'


def read_git(cwd, *args):
    try:
        return subprocess.run(['git', '--no-optional-locks', *args], cwd=cwd,
            env=dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0',
                     GIT_PAGER='cat'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=0.5, check=True).stdout.decode('utf-8', errors='replace')
    except (OSError, subprocess.SubprocessError):
        return None


def milestone(root):
    # First unfinished milestone in plan.md, identified by Markdown M<number> headings.
    try:
        with (Path(root) / 'plan.md').open(encoding='utf-8', errors='replace') as f:
            content = f.read(1_000_001)
        if len(content) > 1_000_000:
            return None
    except OSError:
        return None
    sections = []
    active = None
    fence = None
    for line in content.splitlines():
        marker = re.match(r'^\s*(`{3,}|~{3,})', line)
        if marker:
            char = marker.group(1)[0]
            if fence is None:
                fence = char
            elif fence == char:
                fence = None
            continue
        if fence:
            continue
        heading = re.match(r'^\s*(#{1,6})\s+(.+)', line)
        if heading:
            m = re.search(r'\bM(\d+)\b', heading.group(2), re.I)
            level = len(heading.group(1))
            if m and (active is None or level <= active[3]):
                active = [f'M{m.group(1)}', 0, 0, level]
                sections.append(active)
            elif active and level <= active[3]:
                active = None
        check = re.match(r'^\s*(?:[-*+] |\d+[.)] )\[([ xX])\]', line)
        if active and check:
            active[2] += 1
            active[1] += check.group(1).lower() == 'x'
    populated = [x for x in sections if x[2]]
    if not populated:
        return None
    m = next((x for x in populated if x[1] < x[2]), populated[-1])
    return f'{m[0]} {m[1]}/{m[2]}'


def collect_git(cwd):
    branch, counts = git_status(cwd)
    result = {'branch': branch, 'counts': counts}
    if not branch:
        return result
    # Net tracked changes relative to HEAD; excludes untracked files and binary line counts.
    raw = read_git(cwd, 'diff', '--no-ext-diff', '--no-textconv', '--numstat', 'HEAD', '--')
    if raw is not None:
        adds = deletes = 0
        for line in raw.splitlines():
            fields = line.split('\t', 2)
            if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
                adds += int(fields[0])
                deletes += int(fields[1])
        result['diff'] = (adds, deletes)
    ts = read_git(cwd, 'log', '-1', '--format=%ct')
    if ts and ts.strip().isdigit():
        result['commit'] = int(ts.strip())
    root = read_git(cwd, 'rev-parse', '--show-toplevel')
    if root:
        result['milestone'] = milestone(root.rstrip('\n'))
    return result


def styled(value, color):
    # Project names and session titles can contain terminal control characters.
    value = ''.join(c if c.isprintable() else ' ' for c in str(value))
    if 'NO_COLOR' in os.environ:
        return value
    rgb = bytes.fromhex(PALETTE[color][1:])
    return f'\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m{value}\x1b[0m'


def joined(parts):
    return f' {styled("·", "separator")} '.join(parts)


def git_segment(data):
    parts = [styled(data['branch'], 'branch')]
    for key, symbol, color in (
        ('ahead', '⇡', 'branch'), ('behind', '⇣', 'branch'),
        ('staged', '+', 'git-change'), ('modified', '!', 'git-change'),
        ('untracked', '?', 'untracked'), ('deleted', '✘', 'danger'),
        ('renamed', '»', 'git-change'), ('conflict', '=', 'danger'),
        ('stash', '$', 'milestone'),
    ):
        count = data['counts'].get(key, 0)
        if count:
            parts.append(styled(f'{symbol}{count}', color))
    if data.get('diff') and any(data['diff']):
        added, deleted = data['diff']
        parts.extend((styled('│', 'separator'), styled('LoC', 'loc-label'),
                      styled(f'+{added}', 'loc-added'), styled(f'−{deleted}', 'loc-deleted')))
    return ' '.join(parts)


def context_segment(context):
    percent = context.get('used_percentage')
    used = context.get('total_input_tokens')
    window = context.get('context_window_size')
    parts = []
    if number(percent):
        percent = max(0, min(100, percent))
        color = 'success' if percent < 70 else 'warning' if percent < 90 else 'danger'
        filled = round(percent / 10)
        bar = ''
        if filled:
            bar += styled('█' * filled, color)
        if filled < 10:
            bar += styled('░' * (10 - filled), 'bar-empty')
        parts.extend((bar, styled(f'{percent:.0f}%', color)))
    if number(used) and used > 0:
        tokens = short(used)
        if number(percent) and 0 < percent < 100:
            # The payload supplies a rounded percentage, so the implied window is approximate.
            estimated_window = used * 100 / percent
            if number(window) and window > 0:
                estimated_window = min(estimated_window, window)
            if number(estimated_window):
                tokens += f'/~{short(estimated_window)}'
        parts.append(styled(tokens, 'usage'))
    elif number(window) and window > 0:
        parts.append(styled(f'{short(window)} max', 'usage'))
    return ' '.join(parts)


def notify_cache_expiry(session_id, expires, cwd, countdown):
    hook = Path.home() / '.claude' / 'hooks' / 'notify.sh'
    if not isinstance(session_id, str) or not session_id or not hook.is_file():
        return

    uid = os.getuid()
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or '/tmp')
    state_dir = runtime / f'claude-cache-{uid}'
    session_key = hashlib.sha256(session_id.encode('utf-8', errors='surrogatepass')).hexdigest()
    marker = state_dir / f'{session_key}-{expires}'
    try:
        state_dir.mkdir(mode=0o700, exist_ok=True)
        info = state_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
            return
        # Exclusive creation lets simultaneous refreshes share the same notification.
        marker.mkdir(mode=0o700)
    except OSError:
        return

    try:
        subprocess.Popen(
            ['/bin/bash', str(hook), f'Prompt cache expires in {countdown}'],
            cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        # Allow a later refresh to retry if the hook could not start.
        try:
            marker.rmdir()
        except OSError:
            pass


def cache_segment(cache, session_id, cwd, now):
    hit = cache.get('hit_ratio')
    has_hit = number(hit) and 0 <= hit <= 1
    label = f'Cache {hit:.0%}' if has_hit else 'Cache'
    color = 'success' if has_hit and hit >= 0.8 else 'metadata'
    expires = cache.get('expires_at')
    has_expiry = number(expires) and expires > 0

    if (has_expiry and expires <= now) or (
        cache.get('warm') is False and (has_expiry or cache.get('caching_observed') is True)
    ):
        return styled(f'{label} (COLD)', 'danger')
    if not has_expiry:
        return styled(label, color) if has_hit else ''

    remaining = expires - now
    minutes, seconds = divmod(math.ceil(remaining), 60)
    threshold = CACHE_WARNING_SECONDS.get(cache.get('ttl'), CACHE_WARNING_SECONDS['1h'])
    color = 'success'
    if remaining <= threshold:
        color = 'warning'
        notify_cache_expiry(session_id, expires, cwd, f'{minutes}m {seconds:02d}s')
    return styled(f'{label} ({minutes:02d}:{seconds:02d})', color)


def usage_segments(session, cwd, now):
    context = context_segment(session.get('context_window') or {})
    if context:
        yield context

    quota = (session.get('rate_limits') or {}).get('five_hour') or {}
    used = quota.get('used_percentage')
    reset = quota.get('resets_at')
    if number(used) and (not number(reset) or reset > now):
        left = round(max(0, min(100, 100 - used)))
        label = f'5h {left}% left'
        if number(reset):
            label += f' ↻ {duration(reset - now)}'
        color = 'danger' if left <= 10 else 'warning' if left <= 25 else 'success'
        yield styled(label, color)

    cache = cache_segment(session.get('prompt_cache') or {}, session.get('session_id'), cwd, now)
    if cache:
        yield cache


def render(session):
    now = time.time()
    model = session.get('model') or {}
    name = model.get('display_name') or model.get('id') or 'Session'
    effort = (session.get('effort') or {}).get('level')
    top = [styled(f'{name} {effort}' if effort else name, 'model')]

    cwd = (session.get('workspace') or {}).get('current_dir') or session.get('cwd')
    git = {}
    if cwd:
        home = str(Path.home())
        display = f'~{cwd[len(home):]}' if cwd == home or cwd.startswith(home + os.sep) else cwd
        top.append(styled(display, 'path'))
        git = collect_git(cwd)
    if git.get('branch'):
        top.append(git_segment(git))
    if session.get('session_name'):
        top.append(styled(session['session_name'], 'thread'))
    if git.get('milestone'):
        top.append(styled(git['milestone'], 'milestone'))
    if git.get('commit') is not None:
        top.append(styled(f'Commit {age(now - git["commit"])} ago', 'metadata'))

    yield joined(top)
    bottom = joined(usage_segments(session, cwd, now))
    if bottom:
        yield bottom


def main():
    try:
        session = json.load(sys.stdin)
    except (ValueError, UnicodeError):
        return
    if isinstance(session, dict):
        for line in render(session):
            print(line)


if __name__ == '__main__':
    main()
