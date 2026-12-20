#!/usr/bin/env python3
"""Local Git and session footer provider, using JSON-RPC over stdio."""
import json
import os
import subprocess
import sys
import re
import time
import math
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from collections import Counter
from pathlib import Path

URI = 'ui://git-statusline/footer'
STATE_KEY = 'com.openai/codex-statusline-state'
TOOL = {
    'name': 'statusline',
    'title': 'Git statusline',
    'description': 'Display session and Git working tree information.',
    'inputSchema': {'type': 'object', 'properties': {}},
    '_meta': {
        'ui': {'visibility': ['app']},
        'openai/ui': {'entrypoints': [{'type': 'statusline', 'resourceUri': URI}]},
    },
}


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
    try:
        env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
        result = subprocess.run(
            ['git', '--no-optional-locks', 'status', '--porcelain=v2', '-z',
             '--branch', '--show-stash', '--untracked-files=all'],
            cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=0.5, check=True,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        return parse_git(result.stdout.decode('utf-8', errors='replace'))
    except (OSError, subprocess.SubprocessError, ValueError):
        return '', Counter()


# Pastel theme for dark terminals. Edit these RGB values to customize the footer.
PALETTE = {
    'text': '#CDD6F4',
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
    'burn': '#FAB387',        # Peach
    'metadata': '#A6ADC8',
    'usage': '#BAC2DE',
    'separator': '#6C7086',
    'bar-empty': '#585B70',
    'loc-label': '#9399B2',
    'loc-added': '#91B69A',
    'loc-deleted': '#C995A0',
}


def styled(value, color='text'):
    return {'type': 'text', 'props': {'color': PALETTE[color]}, 'children': [str(value)]}


def row(children):
    return {'type': 'row', 'props': {'gap': 1, 'wrap': 'nowrap'}, 'children': children}


def remaining(value):
    return max(0, min(100, round(100 - value)))


# Editable local settings; no network requests are made.
USD_TO_EUR = 0.92
COMPACT_PERCENT = 95  # Approximate threshold relative to the displayed window.
GIT_REFRESH_SECONDS = 5
RATE_SECONDS = 300
CACHE_WARNING_SECONDS = {'5m': 60, '1h': 300}
# GPT-6.2 Sol standard USD per million: uncached, read, write, output.
SOL_RATES = (2.0, 0.10, 2.50, 10.0)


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


def cache_segment(usage, thread):
    now = time.time()
    cache = {}
    for candidate in (
        usage.get('prompt_cache'),
        thread.get('prompt_cache'),
        usage.get('cache'),
        thread.get('cache'),
    ):
        if isinstance(candidate, dict):
            cache = candidate
            break

    total = usage.get('total') or {}
    inputs = total.get('total_input_tokens')
    cached = total.get('cache_read_input_tokens')
    hit = cache.get('hit_ratio')
    if number(hit) and 1 < hit <= 100:
        hit /= 100
    if not (number(hit) and 0 <= hit <= 1):
        if number(inputs) and inputs > 0 and number(cached):
            hit = max(0, min(1, cached / inputs))
        else:
            hit = None

    has_hit = hit is not None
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

    remaining_seconds = expires - now
    minutes, seconds = divmod(math.ceil(remaining_seconds), 60)
    threshold = CACHE_WARNING_SECONDS.get(cache.get('ttl'), CACHE_WARNING_SECONDS['1h'])
    if remaining_seconds <= threshold:
        color = 'warning'
    return styled(f'{label} ({minutes:02d}:{seconds:02d})', color)


def age(seconds):
    minutes = max(0, int(seconds // 60))
    if minutes >= 1440:
        return f'{minutes // 1440}d'
    if minutes >= 60:
        return f'{minutes // 60}h {minutes % 60:02d}m'
    return f'{minutes}m'


def quota_window(account):
    snapshots = account.get('rate_limits') or []
    for snapshot in sorted(snapshots, key=lambda x: x.get('limit_id') != 'codex'):
        for key in ('primary_limit', 'secondary_limit'):
            window = snapshot.get(key) or {}
            if window.get('window_minutes') == 300 and number(window.get('used_percent')):
                return window
    return None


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
            if fence is None: fence = char
            elif fence == char: fence = None
            continue
        if fence: continue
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
    if not populated: return None
    m = next((x for x in populated if x[1] < x[2]), populated[-1])
    return f'{m[0]} {m[1]}/{m[2]}'


def collect_git(cwd):
    branch, counts = git_status(cwd)
    result = {'branch': branch, 'counts': counts}
    if not branch: return result
    # Net tracked changes relative to HEAD; excludes untracked files and binary line counts.
    raw = read_git(cwd, 'diff', '--no-ext-diff', '--no-textconv', '--numstat', 'HEAD', '--')
    if raw is not None:
        adds = deletes = 0
        for line in raw.splitlines():
            fields = line.split('\t', 2)
            if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
                adds += int(fields[0]); deletes += int(fields[1])
        result['diff'] = (adds, deletes)
    ts = read_git(cwd, 'log', '-1', '--format=%ct')
    if ts and ts.strip().isdigit(): result['commit'] = int(ts.strip())
    root = read_git(cwd, 'rev-parse', '--show-toplevel')
    if root: result['milestone'] = milestone(root.strip())
    return result


# Slow filesystem work is kept off the MCP resource-read path.
POOL = ThreadPoolExecutor(max_workers=1)
GIT_CACHE = {}
PENDING = None


def cached_git(cwd):
    global PENDING
    if not cwd: return {}
    now = time.monotonic()
    if PENDING and PENDING[1].done():
        path, future = PENDING
        try: GIT_CACHE[path] = (now, future.result())
        except Exception: GIT_CACHE[path] = (now, {})
        PENDING = None
    stamp, data = GIT_CACHE.get(cwd, (-1e12, {}))
    if PENDING is None and now - stamp >= GIT_REFRESH_SECONDS:
        PENDING = (cwd, POOL.submit(collect_git, cwd))
    return data


# Rolling observations are intentionally in memory, scoped to a thread and model.
HISTORY = {}


def token_snapshot(total):
    keys = ('total_input_tokens', 'cache_read_input_tokens', 'cache_write_input_tokens',
            'other_input_tokens', 'output_tokens')
    if not all(number(total.get(k)) and total[k] >= 0 for k in keys): return None
    return tuple(total[k] for k in keys)


def estimate_delta(prev, cur, context, model):
    if not prev or not cur or model.get('id') != 'gpt-6.2-sol': return None
    delta = [b-a for a,b in zip(prev, cur)]
    if any(n < 0 for n in delta): return None
    _, cached, written, other, output = delta
    inp, read, write, out = SOL_RATES
    # A sample may span multiple requests: displayed context is only a proxy for input size.
    if number(context) and context > 272_000:
        inp *= 2; read *= 2; write *= 2; out *= 1.5
    tier = model.get('service_tier')
    factor = 2 if tier in ('fast', 'priority') else 1
    if tier == 'ultrafast': factor = 3
    return (other*inp + cached*read + written*write + output*out) * factor / 1_000_000


def compact_target(window):
    if not number(window) or window <= 0: return None
    # Optional override for the actual *displayed-token* threshold, if known.
    try:
        override = int(os.environ.get('STATUSLINE_COMPACT_TOKENS', '0'))
    except ValueError:
        override = 0
    return min(window, override) if override > 0 else window * COMPACT_PERCENT / 100


def observe(thread, model, usage, used, window):
    now = time.monotonic()
    key = (thread.get('id'), model.get('id') or model.get('display_name'), model.get('service_tier'))
    history = HISTORY.setdefault(key, {'context': deque(), 'cost': deque(), 'estimate': 0.0,
                                      'previous': None, 'drops': 0, 'estimated': False})
    contexts, costs = history['context'], history['cost']
    active = (thread.get('agent') or {}).get('state') in ('working','thinking','waiting')
    if number(used):
        if contexts and used < contexts[-1][1] - max(10_000, contexts[-1][1] * .20):
            history['drops'] += 1
            contexts.clear()
        elif contexts and used < contexts[-1][1]:
            # Avoid mixing pre- and post-shrink samples in the growth prediction.
            contexts.clear()
        contexts.append((now, used))
        while len(contexts)>1 and contexts[0][0] < now-RATE_SECONDS: contexts.popleft()
    total = token_snapshot(usage.get('total') or {})
    reported = (usage.get('cost') or {}).get('total_cost_usd')
    source = None
    value = None
    if number(reported) and reported >= 0:
        source, value = 'reported', reported
    elif total and model.get('id') == 'gpt-6.2-sol':
        source = 'estimated'
        d = estimate_delta(history['previous'], total, used, model)
        if d is not None: history['estimate'] += d
        elif history['previous'] is not None:
            costs.clear(); history['estimate'] = 0.0
        value = history['estimate']
    history['previous'] = total
    rate = None
    if source:
        if costs and (costs[-1][2] != source or value < costs[-1][1]): costs.clear()
        costs.append((now, value, source))
        while len(costs)>1 and costs[0][0] < now-RATE_SECONDS: costs.popleft()
        elapsed = now-costs[0][0]
        if elapsed >= 30: rate = (value-costs[0][1])/elapsed*60*USD_TO_EUR
    else:
        costs.clear()
    eta = None
    target = compact_target(window)
    if active and target is not None and number(used):
        if used >= target: eta = 'soon'
        elif len(contexts)>1:
            elapsed = now-contexts[0][0]
            growth = used-contexts[0][1]
            if elapsed >= 30 and growth >= 1000:
                eta = '~' + duration((target-used)*elapsed/growth)
    return rate, eta, history['drops']


def joined(groups):
    children = []
    for group in groups:
        if children: children.append(styled('·', 'separator'))
        children.append(group)
    return row(children)


def render(state):
    thread = state.get('thread') or {}
    model = thread.get('model') or {}
    cwd = (thread.get('workspace') or {}).get('cwd')
    usage = thread.get('usage') or {}
    context = usage.get('context') or {}
    name = model.get('display_name') or model.get('id') or 'Session'
    reasoning = model.get('reasoning_level')
    top = [styled(' '.join(filter(None, (name, reasoning))), 'model')]
    if cwd:
        home = str(Path.home())
        display = '~' + cwd[len(home):] if cwd == home or cwd.startswith(home + os.sep) else cwd
        top.append(styled(display, 'path'))
    data = cached_git(cwd)
    if data.get('branch'):
        # Pastel Git colors, with muted line-count colors.
        git = [styled(data['branch'], 'branch')]
        counts = data.get('counts') or {}
        for key, symbol, color in (
            ('ahead', '⇡', 'branch'), ('behind', '⇣', 'branch'),
            ('staged', '+', 'git-change'), ('modified', '!', 'git-change'),
            ('untracked', '?', 'untracked'), ('deleted', '✘', 'danger'),
            ('renamed', '»', 'git-change'), ('conflict', '=', 'danger'),
            ('stash', '$', 'milestone')):
            if counts.get(key): git.append(styled(f'{symbol}{counts[key]}', color))
        if data.get('diff') and any(data['diff']):
            added, deleted = data['diff']
            # Keep file/commit counts distinct from the quieter line-count segment.
            git.extend([styled('│', 'separator'), styled('LoC', 'loc-label'),
                        styled(f'+{added}', 'loc-added'), styled(f'−{deleted}', 'loc-deleted')])
        top.append(row(git))
    if thread.get('name'): top.append(styled(thread['name'], 'thread'))
    if data.get('milestone'): top.append(styled(data['milestone'], 'milestone'))
    if data.get('commit'): top.append(styled(f'Commit {age(time.time()-data["commit"])} ago', 'metadata'))
    bottom = []
    percent, used, window = (context.get(k) for k in ('used_percentage','used_tokens','context_window_size'))
    if not number(used) and number(percent) and number(window): used = percent*window/100
    if not number(percent) and number(used) and number(window) and window>0: percent = used/window*100
    if number(percent):
        percent = max(0, min(100, percent))
        color = 'success' if percent<70 else 'warning' if percent<90 else 'danger'
        filled = round(percent/10)
        bar = [styled('█'*filled, color)] if filled else []
        if filled<10: bar.append(styled('░'*(10-filled), 'bar-empty'))
        # One text element groups the two halves without an extra column between them.
        bottom.append(row([{'type':'text','children':bar}, styled(f'{percent:.0f}%', color)] +
                          ([styled(short(used), 'usage')] if number(used) else [])))
    elif number(used): bottom.append(styled(short(used), 'usage'))
    rate, eta, drops = observe(thread, model, usage, used, window)
    if eta: bottom.append(styled(f'Compact {eta}', 'warning'))
    quota = quota_window(state.get('account') or {})
    if quota:
        left = remaining(quota['used_percent'])
        label = f'5h {left}% left'
        reset = quota.get('resets_at')
        if number(reset) and reset>time.time(): label += f' ↻ {duration(reset-time.time())}'
        bottom.append(styled(label, 'danger' if left<=10 else 'warning' if left<=25 else 'success'))
    cache = cache_segment(usage, thread)
    if cache:
        bottom.append(cache)
    if rate is not None:
        bottom.append(styled(f'Burn ~€{rate:.2f}/min', 'burn'))
    elif number((usage.get('cost') or {}).get('total_cost_usd')) or model.get('id')=='gpt-6.2-sol':
        bottom.append(styled('Burn …', 'metadata'))
    if drops: bottom.append(styled(f'Compact ~×{drops}', 'metadata'))
    return {'type': 'col', 'props': {'gap': 0}, 'children': [joined(top), joined(bottom)] if bottom else [joined(top)]}


def respond(method, params):
    if method == 'initialize':
        return {'protocolVersion': '2025-06-18',
                'capabilities': {'tools': {}, 'resources': {}},
                'serverInfo': {'name': 'git-statusline', 'version': '1.4.0'}}
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return {'tools': [TOOL]}
    if method == 'tools/call' and params.get('name') == TOOL['name']:
        return {'content': [{'type': 'text', 'text': URI}]}
    if method == 'resources/list':
        return {'resources': [{'name': 'footer', 'uri': URI, 'mimeType': 'application/json'}]}
    if method == 'resources/templates/list':
        return {'resourceTemplates': []}
    if method == 'resources/read' and params.get('uri') == URI:
        state = (params.get('_meta') or {}).get(STATE_KEY) or {}
        return {'contents': [{'uri': URI, 'mimeType': 'application/json',
                              'text': json.dumps(render(state), ensure_ascii=False)}]}
    raise KeyError(method)


def main():
    for line in sys.stdin.buffer:
        reply = {'jsonrpc': '2.0', 'id': None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get('method'), str):
                reply['error'] = {'code': -32600, 'message': 'Invalid request'}
            elif 'id' not in request:
                continue
            else:
                reply['id'] = request['id']
                reply['result'] = respond(request['method'], request.get('params') or {})
        except json.JSONDecodeError:
            reply['error'] = {'code': -32700, 'message': 'Parse error'}
        except KeyError:
            reply['error'] = {'code': -32601, 'message': 'Method not found'}
        except (TypeError, ValueError, AttributeError):
            reply['error'] = {'code': -32602, 'message': 'Invalid parameters'}
        print(json.dumps(reply, ensure_ascii=True), flush=True)


if __name__ == '__main__':
    main()
