"""Live progress screen: running jobs on top, everything finished below as history, redrawn every second.
Opened by the VS Code extension without taking keyboard focus. You close it; it also ends when asked to, or when
its terminal has stopped taking output for 10 s (nobody reads it any more), so another window can open it.
Scroll with the mouse wheel, the arrow keys, Page Up/Down, Home/End. Python 3.9+.
"""
import atexit
import math
import re
import os
import select
import shutil
import signal
import sys
import termios
import time
import unicodedata
import tty

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import core  # noqa: E402

G, Y, D, B, R0 = '\033[92m', '\033[93m', '\033[2m', '\033[1m', '\033[0m'
CY = '\033[96m'  # an agent's model and effort: its own colour, so it stands out from the grey details
KEYS = {b'\x1b[A': -1, b'\x1bOA': -1, b'\x1b[B': 1, b'\x1bOB': 1, b'k': -1, b'j': 1}
PAGE = {b'\x1b[5~': -1, b'\x1b[6~': 1, b' ': 1}
_tty = None
show_all = False  # 'a' key: list finished agents one by one instead of one folded line


def lock_or_exit():
    """Exactly one view per machine, whatever number of VS Code windows."""
    try:
        pid = int(open(core.VIEW_LOCK).read().strip() or 0)
    except (OSError, ValueError):
        pid = 0
    if pid and pid != os.getpid() and core.pid_alive(pid):
        sys.exit(0)
    fd = os.open(core.VIEW_LOCK, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(core.VIEW_LOCK, 0o600)  # an older lock may still be 644
    with os.fdopen(fd, 'w') as f:
        f.write(str(os.getpid()))


def unlock():
    try:
        if int(open(core.VIEW_LOCK).read().strip() or 0) == os.getpid():
            os.remove(core.VIEW_LOCK)
    except (OSError, ValueError):
        pass


def restore(when=termios.TCSADRAIN):
    if _tty:
        try:
            termios.tcsetattr(sys.stdin.fileno(), when, _tty)
        except termios.error:
            pass
    sys.stdout.write('\033[?25h\033[?1049l')
    sys.stdout.flush()


def quit_(*_):
    # Give the lock back first, then tidy the terminal. A terminal nobody reads any more (its VS Code
    # window was reloaded or closed) blocks that tidy-up for ever, so the process ends after 1 s anyway;
    # otherwise a hung view keeps the one-view lock and no window can show progress again.
    unlock()
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(1)
    try:
        restore(termios.TCSANOW)
    except Exception:
        pass
    os._exit(0)


STUCK_AFTER = 10  # seconds one frame may take to reach the terminal


def stuck_(*_):
    # A frame could not be written for STUCK_AFTER s: nobody reads this terminal any more (its window was
    # reloaded or closed). End now and give the lock back, so the next window can show the view.
    unlock()
    os._exit(0)


def bar(real, w, done, moving=False, shown=None):
    """Real part solid, the estimate on top of it lighter (▓), the rest empty. Nothing moves inside a bar."""
    if done:
        return G + '█' * w + R0
    shown = real if shown is None else shown
    real = min(real, shown)
    f = int(round(real / 100.0 * w))
    e = max(0, int(round(shown / 100.0 * w)) - f)
    rest = w - f - e
    return Y + '█' * f + R0 + D + Y + '▓' * e + R0 + D + '░' * rest + R0


# ---- estimate between real reports -------------------------------------------------------------------------
# A real number comes only from `progress set/done` (or a finished agent). Between two reports the shown value
# eases from the last real value toward a ceiling short of 100 %, and it only advances while there is proof of
# work: a tool call or agent in flight, a `progress run/dl` process alive, or an event in the last IDLE seconds.
# It never goes backwards (a lower real report keeps the shown value), never reaches 100 % before `done`,
# and freezes as soon as the proof stops. Estimated values carry a "~" and a lighter colour.
IDLE = 90          # tool-finished events known: nothing new for 90 s = idle
STUCK = 600        # no tool-finished events (hook not wired): a call with no news for 10 min = treat as stuck
EST = {}           # key -> {'real', 'base', 'a' (active seconds since the last real value), 'shown'}
EST_FILE = os.path.join(core.BASE, 'view-state.json')
_dt = 0.0


def est_load():
    try:
        import json
        with open(EST_FILE) as f:
            EST.update(json.load(f))
    except (OSError, ValueError):
        pass


def est_save(keep):
    try:
        import json
        for k in [k for k in EST if k.split('|', 1)[0] not in keep]:
            del EST[k]
        tmp = EST_FILE + '.tmp'
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
            json.dump(EST, f)
        os.replace(tmp, EST_FILE)
    except (OSError, ValueError):
        pass


def estimate(key, real, advance, tau):
    st = EST.get(key)
    if st is None:
        st = EST[key] = {'real': real, 'base': real, 'a': 0.0, 'shown': real}
    if real != st['real']:
        st['real'], st['base'], st['a'] = real, max(real, st['shown']), 0.0
    if real >= 100:
        st['shown'] = 100.0
        return 100.0
    if advance:
        st['a'] += _dt
    base = st['base']
    ceil = base + 0.85 * (99.0 - base) if base < 99 else base
    v = base + (ceil - base) * (1 - math.exp(-st['a'] / max(tau, 1)))
    st['shown'] = max(st['shown'], v, real)
    return st['shown']


def chase(key, target, cap):
    """The number on screen travels to its target instead of teleporting, at `cap` points per second at most;
    small gaps close in one frame, so the number stops the moment the estimate stops. Used for a step closing far ahead of its last report
    and for the TOTAL when steps are added (that may go down)."""
    st = EST.setdefault(key, {'v': target})
    v = st.get('v', target)
    gap = target - v
    if abs(gap) < 0.0005:
        v = target
    else:
        mv = min(abs(gap), cap * _dt)
        v += mv if gap > 0 else -mv
    st['v'] = v
    return v


def step_tau(j, s, now):
    """How fast to ease: the step's own reported speed, else the average length of this job's finished steps."""
    t0, tr, pct = s.get('t0'), s.get('tr'), s['pct']
    if t0 and tr and pct > 0 and tr - t0 > 5:
        return min(3600, max(30, (100 - pct) / (pct / (tr - t0))))
    ends = sorted(x['t1'] for x in j.get('steps', []) if x.get('t1'))
    if ends:
        b = [j.get('t0', now)] + ends
        return min(1800, max(30, (b[-1] - b[0]) / len(ends)))
    return 180


def activity(j, now):
    """(moving, text): is there proof that work is going on right now, and what it is."""
    if j.get('end'):
        return False, ''
    agents = [a for a in j.get('agents', []) if not a.get('done') and now - a.get('t0', now) < 2 * 3600]
    procs = any(core.pid_alive(p) for p in j.get('pids', []))
    ev = j.get('ev_t') or j.get('updated') or j.get('t0', now)
    quiet = now - ev
    bg = []
    if agents:
        kinds = {}
        for a in agents:
            k = spec(a)
            kinds[k] = kinds.get(k, 0) + 1
        mix = ', '.join(('%d × %s' % (n, k)) if n > 1 else k for k, n in kinds.items() if k)
        bg.append('%d agent%s running%s · %s' % (len(agents), '' if len(agents) == 1 else 's', (' (' + mix + ')') if mix else '',
                                                 fmt(now - min(a.get('t0', now) for a in agents))))
    if procs:
        bg.append('command running')
    jobs_bg = [r for r in j.get('bg', []) if core.bg_open(r, now)]
    if jobs_bg:
        nc = sum(1 for r in jobs_bg if r.get('kind') != 'watch')
        nw = len(jobs_bg) - nc
        bg.append(' · '.join(x for x in (('%d background command%s' % (nc, '' if nc == 1 else 's')) if nc else '',
                                         ('%d watch%s' % (nw, '' if nw == 1 else 'es')) if nw else '') if x) + ' running')
    if j.get('waiting'):
        return bool(agents or procs or jobs_bg), ('waiting for ' + ' · '.join(bg)) if bg else 'nothing running · numbers paused'
    tool = j.get('tool')
    if tool:
        age = now - tool.get('t', now)
        what = ('running: %s · %s' if j.get('post') else 'last action: %s · %s ago') % (tool.get('name', ''), fmt(age))
        if quiet > STUCK and not bg:
            return False, 'no news for %s (%s) · numbers paused, may be stuck' % (fmt(quiet), what)
        return True, ' · '.join([what] + bg)
    if quiet < IDLE or bg:
        return True, ' · '.join(['thinking · last event %s ago' % fmt(quiet)] + bg)
    return False, 'no tool activity for %s · numbers paused' % fmt(quiet)


def mid(name, n):
    """Cut a long name in the middle, so its end (often what tells two rows apart: 'set A', 'set B') stays."""
    if len(name) <= n:
        return name
    tail = max(4, n // 3)
    return name[:n - tail - 1] + '…' + name[-tail:]


def spec(a):
    """'Sonnet · medium' for an agent row; '' for rows written before model and effort were recorded."""
    if not a.get('model'):
        return ''
    e = a.get('effort') or ''
    return '%s · %s' % (a['model'], e if e.endswith('effort') else e + ' effort')


def agent_pct(a):
    if a.get('done'):
        return 100
    ts = a.get('tasks') or []
    return 100.0 * sum(1 for t in ts if t.get('done')) / len(ts) if ts else 0


def task_line(a):
    ts = a.get('tasks') or []
    if not ts:
        return ''
    return 'tasks %d/%d: ' % (sum(1 for t in ts if t.get('done')), len(ts)) + \
        '  '.join(('✔ ' if t.get('done') or a.get('done') else '▸ ') + t['name'] for t in ts)


def pct_txt(real, shown):
    if abs(shown - real) > 0.0005:
        return '%s~%7.3f%%%s' % (D + Y, shown, R0)
    return ' %7.3f%%' % real


def fmt(sec):
    sec = int(max(0, sec))
    if sec >= 3600:
        return '%dh %02dm' % (sec // 3600, sec % 3600 // 60)
    return '%dm %02ds' % (sec // 60, sec % 60) if sec >= 60 else '%ds' % sec


def when(t):
    lt = time.localtime(t)
    return time.strftime('%H:%M', lt) if time.strftime('%d/%m/%Y', lt) == time.strftime('%d/%m/%Y') \
        else time.strftime('%d/%m/%Y %H:%M', lt)


BG_STATE = {'done': 'done', 'failed': 'failed', 'stopped': 'stopped', 'expired': 'time limit reached', 'ended': 'ended'}


def bg_lines(j, cols, W, now):
    """BACKGROUND block: one row per background command or watch, with how long it ran and how it ended.
    Finished rows fold into one line like finished agents (press a to list them)."""
    rows = j.get('bg') or []
    if not rows:
        return []
    out = []
    ended = j.get('end')
    run = [r for r in rows if not r.get('state') and not ended]
    fin = [r for r in rows if r not in run]
    out.append('  %sBACKGROUND%s  %s%d running%s · %d done%s' % (B, R0, Y if run else D, len(run), R0 + D, len(fin), R0))
    fold = len(fin) > 1 and not show_all
    if fold:
        bad = sum(1 for r in fin if r.get('state') in ('failed', 'stopped'))
        out.append('  %s✔%s %s%d background jobs done%s · press a to list them%s' % (
            G, R0, D, len(fin), (' (%d failed or stopped)' % bad) if bad else '', R0))
    nw = max(10, min(40, cols - 50))  # the name column shrinks before anything gets cut
    for n, r in enumerate(rows, 1):
        if fold and r in fin:
            continue
        kind = 'watch' if r.get('kind') == 'watch' else 'command'
        label = kind
        if r.get('agent') or r.get('agent_type'):  # started by an agent: say which one
            who = next((a['name'] for a in j.get('agents', []) if r.get('agent') and a.get('id') == r['agent']), None)
            label += ' · agent ' + mid(who or r.get('agent_type') or 'agent', 16)
        st = r.get('state') or ('not finished' if ended else '')
        took = fmt((r.get('t1') or ended or now) - r.get('t0', now))
        if not st:
            mark = Y + '▸' + R0
            lim = (r.get('timeout') or 0) / 1000.0
            info = 'running · %s' % took + ((' of %s' % fmt(lim)) if kind == 'watch' and lim else '')
        elif st == 'done':
            mark, info = G + '✔' + R0, 'done · %s' % took
        elif st == 'failed':
            mark = Y + '✖' + R0
            info = 'failed' + ((' · exit %s' % r['code']) if r.get('code') is not None else '') + ' · %s' % took
        else:
            mark, info = D + '■' + R0, '%s · %s' % (BG_STATE.get(st, st), took)
        dim = D if st else ''
        out.append('  %s %3s %s%-*s%s  %s%s · %s%s' % (mark, 'B%d.' % n, dim, nw, mid(r.get('name') or kind, nw), R0,
                                                    D, label, info, R0))
        if kind == 'watch' and r.get('last') and not st:
            out.append('       ' + D + 'latest: ' + r['last'][:max(0, cols - 18)] + R0)
    return out


def activity_lines(act, t0, cols, now):
    """What a running agent is doing: its latest action and how long ago it started (agents send no 'finished' event
    for most tools, so it may still run or be done), the one before, how many tool
    calls it made and how long it has been running."""
    if not isinstance(act, dict) or not act.get('n'):
        return []
    last = [x for x in act.get('last') or [] if isinstance(x, dict) and x.get('a')]
    n = act['n']
    tail = '%d tool call%s · running %s' % (n, '' if n == 1 else 's', fmt(now - (t0 or act.get('t0') or now)))
    out = []
    if last:
        out.append('       ' + Y + 'now: ' + R0 + D + ('%s · started %s ago' % (last[-1]['a'], fmt(now - last[-1].get('t', now))))[:max(0, cols - 13)] + R0)
    before = ('before: %s · ' % last[-2]['a']) if len(last) > 1 else ''
    out.append('       ' + D + (before + tail)[:max(0, cols - 8)] + R0)
    return out


def ktok(n):
    """1234 -> '1.2k', 1234567 -> '1.23M'."""
    n = int(n or 0)
    if n < 1000:
        return str(n)
    if n < 999500:
        return ('%.1fk' % (n / 1000.0)).replace('.0k', 'k')
    if n < 999500000:
        return '%.2fM' % (n / 1e6)
    return '%.2fB' % (n / 1e9)


def tokens_line(t):
    """TOKENS line of a job: the total, then what it is made of (cache reads are re-read context, billed cheaper)."""
    total = sum(t)
    if not total:
        return None
    i, o, cw, cr = t
    return '  %sTOKENS%s  %s%s%s  %sout %s · in %s · cache write %s · cache read %s%s' % (
        B, R0, B, ktok(total), R0, D, ktok(o), ktok(i), ktok(cw), ktok(cr), R0)


def agents_head(j, agent_rows, ended, moving, cols, now, tok=None):
    """AGENTS heading plus A0, the main chat: the AI in this chat is an agent too, so it is counted and shown with
    its model and effort like every other agent."""
    mn = j.get('main') if not ended else None
    main_on = bool(mn) and not j.get('waiting')
    if not agent_rows and not mn:
        return []
    run_n = sum(1 for a in agent_rows if not a.get('done')) + (1 if main_on else 0)
    done_n = sum(1 for a in agent_rows if a.get('done'))
    kinds = {}
    if main_on:
        kinds[spec(mn)] = 1
    for a in agent_rows:
        if not a.get('done') and spec(a):
            kinds[spec(a)] = kinds.get(spec(a), 0) + 1
    mix = ', '.join('%d × %s' % (c, k) for k, c in kinds.items())
    out = ['  %sAGENTS%s  %s%d running%s · %d done%s' % (B, R0, Y if run_n else D, run_n, R0 + D, done_n,
                                                       ('   ' + mix) if mix else '') + R0]
    if mn:
        mark = (Y if moving else D) + '▸' + R0 if main_on else D + '·' + R0
        state = ('working' if moving else 'thinking') if main_on else 'waiting for background work'
        mt = sum((tok or {}).get('main') or [])
        out.append('  %s %3s %s%s%s  %s%s · %s%s%s' % (mark, 'A0.', B, 'Main chat', R0, D, state, fmt(now - j.get('t0', now)),
                                                   (' · %s tokens' % ktok(mt)) if mt else '', R0))
        out.append('       ' + CY + spec(mn)[:max(0, cols - 10)] + R0 + D + ' · this chat' + R0)
    return out


def section(j, cols, W, now):
    j = scrub(j)
    out = []
    tok = core.job_tokens(j)
    steps = list(j.get('steps', []))
    plain = len(steps)
    for a in j.get('agents', []):
        info = ' · '.join(x for x in (spec(a), a.get('type') if a.get('type') not in (None, 'general-purpose') else '') if x)
        steps.append({'name': 'agent: ' + a['name'], 'pct': agent_pct(a), 'w': 1,
                      'detail': 'stopped without a report' if a.get('stopped') else '', 'stopped': a.get('stopped'),
                      'spec': info, 'tasks': task_line(a), 'agent': True,
                      'act': (j.get('acts') or {}).get(a.get('aid') or a.get('id') or '') if not a.get('done') else None,
                      't0': a.get('t0'), 'tok': sum(tok['agents'].get(a.get('aid') or a.get('id') or '', [])),
                      'key': 'agent:%s:%s' % (a['name'], a.get('t0'))})
    ended = j.get('end')
    el = (ended or now) - j.get('t0', now)
    moving, doing = activity(j, now)
    # which steps are being worked on (live jobs only): running agents, the steps that are part-way,
    # and, when none is part-way, the first step not done yet (most sessions only call steps + done, never set)
    active = set()
    if not ended:
        part = [i for i, s in enumerate(steps[:plain]) if 0 < s['pct'] < 100]
        first = next((i for i, s in enumerate(steps[:plain]) if s['pct'] < 100), None)
        active.update(part or ([first] if first is not None else []))
        active.update(i for i in range(plain, len(steps)) if steps[i]['pct'] < 100)
        since = max([j.get('t0', now)] + [s.get('t1') or 0 for s in steps[:plain]])
    shown = []
    for i, s in enumerate(steps):
        if ended:
            shown.append(s['pct'])
        else:
            tau = step_tau(j, s, now) if i < plain else 300
            k = '%s|%s' % (j['id'], s.get('key') or s['name'])
            shown.append(estimate(k, s['pct'], moving and i in active, tau))
    if ended:
        out.append('%s✔ %s%s  %sdone in %s · finished %s%s' % (G + B, j['title'], R0, D, fmt(el), when(ended), R0))
    elif j.get('waiting'):
        out.append('%s%s%s  %swaiting for background work · %s%s' % (B, j['title'], R0, D, fmt(el), R0))
    else:
        out.append('%s%s%s  %s%s%s' % (B, j['title'], R0, D, fmt(el), R0))
    tl = tokens_line(tok['all'])
    if tl:
        out.append(tl)
    if steps:
        tw = sum(s.get('w', 1) for s in steps) or 1
        real = sum(s['pct'] * s.get('w', 1) for s in steps) / tw
        total = sum(v * s.get('w', 1) for v, s in zip(shown, steps)) / tw
        if not ended:
            total = chase(j['id'] + '|TOTAL', total, 2.0)
            shown = [chase('%s|%s|d' % (j['id'], s.get('key') or s['name']), v, 5.0) for v, s in zip(shown, steps)]
        left = ''
        # time left only from real reports, and only when no earlier step was skipped (open 0 % steps before
        # a step that has moved make any estimate nonsense)
        skipped = any(s['pct'] == 0 and any(t['pct'] > 0 for t in steps[i + 1:plain]) for i, s in enumerate(steps[:plain]))
        pw = sum(s.get('w', 1) for s in steps[:plain]) or 1
        preal = sum(s['pct'] * s.get('w', 1) for s in steps[:plain]) / pw  # agents report no %: left out of the time left
        if plain and 10 <= preal < 100 and not ended and not skipped:
            left = '   about %s left' % fmt(el / preal * (100 - preal))
        rep = ('   %sreported %.3f%%%s' % (D, real, R0)) if abs(total - real) > 0.0005 else ''
        out.append('  %sTOTAL%s%s  %s%s%s%s%s' % (B, R0, pct_txt(real, total), bar(real, W, total >= 99.9995, moving, total), rep, D, left, R0))
        if doing:
            out.append('  ' + (D if moving else Y) + 'now: ' + doing[:cols - 9] + R0)
        finished = [i for i in range(plain + 1, len(steps) + 1)
                    if steps[i - 1]['pct'] >= 100 and shown[i - 1] >= 99.9995]
        fold = len(finished) > 1 and not show_all
        order = list(range(1, plain + 1))
        if fold:
            order.append(None)  # one line for all finished agents, then the running ones
        order += [i for i in range(plain + 1, len(steps) + 1) if not (fold and i in finished)]
        agent_rows = j.get('agents', [])
        head_done = False
        for i in order:
            if not head_done and agent_rows and (i is None or i > plain):
                head_done = True
                out += agents_head(j, agent_rows, ended, moving, cols, now, tok)
            if i is None:
                nst = sum(1 for k in finished if steps[k - 1].get('stopped'))
                ft = sum(steps[k - 1].get('tok') or 0 for k in finished)
                out.append('  %s✔%s %s%d agents done%s%s · press a to list them%s' % (
                    G, R0, D, len(finished), (' (%d stopped without a report)' % nst) if nst else '',
                    (' · %s tokens' % ktok(ft)) if ft else '', R0))
                continue
            s = steps[i - 1]
            done = s['pct'] >= 100 and shown[i - 1] >= 99.9995
            on = (i - 1) in active
            mark = G + '✔' + R0 if done else ((Y if moving else D) + '▸' + R0 if on or s['pct'] >= 100 else D + '·' + R0)
            nw = max(10, min(30, cols - 22 - W // 2))  # name column shrinks before anything gets cut
            out.append('  %s %3s %-*s %s  %s' % (mark, ('%d.' % i) if i <= plain else ('A%d.' % (i - plain)), nw, mid(s['name'][7:] if s.get('agent') else s['name'], nw), pct_txt(s['pct'], shown[i - 1]),
                                                bar(s['pct'], W // 2, done, on and moving, shown[i - 1])))
            detail = s.get('detail', '')
            if on and not detail and i <= plain:
                detail = 'working · %s' % fmt(now - since)
            if ended and not done:
                detail = 'not finished' + (' · ' + detail.replace('(not finished)', '').strip() if detail.strip(' ()') and 'not finished' not in detail else '')
            spec_txt = s.get('spec') if s.get('agent') else ''
            if s.get('tok'):
                detail = (detail + ' · ' if detail else '') + '%s tokens' % ktok(s['tok'])
            if done and s.get('tok') and not s.get('stopped'):
                out.append('       ' + D + ('%s tokens' % ktok(s['tok']))[:max(0, cols - 10)] + R0)
            if (detail or spec_txt) and (not done or s.get('stopped')):
                room = max(0, cols - 10)
                head = (spec_txt or '')[:room]
                rest = detail[:max(0, room - len(head) - (3 if head and detail else 0))] if detail else ''
                out.append('       ' + (CY + head + R0 if head else '') + (D + (' · ' if head and rest else '') + rest + R0 if rest else ''))
            if s.get('tasks') and not done:
                out.append('       ' + D + s['tasks'][:cols - 10] + R0)
            if s.get('agent') and not done and not ended:
                out += activity_lines(s.get('act'), s.get('t0'), cols, now)
        if not head_done:
            out += agents_head(j, agent_rows, ended, moving, cols, now, tok)
    elif not ended:
        out.append('  %s%d actions%s' % (D, j.get('actions', 0), R0))
        if doing:
            out.append('  ' + (D if moving else Y) + 'now: ' + doing[:cols - 9] + R0)
        out += agents_head(j, j.get('agents', []), ended, moving, cols, now, tok)
    else:
        out.append('  %s%d actions%s' % (D, j.get('actions', 0), R0))
    out += bg_lines(j, cols, W, now)
    for line in j.get('log', [])[-3:]:
        out.append('  ' + D + line[:cols - 4] + R0)
    if j.get('end_msg'):
        out.append('  ' + G + j['end_msg'][:cols - 4] + R0)
    return out


ANSI = re.compile(r'\033\[[0-9;?]*[A-Za-z]')
SGR = re.compile(r'\033\[[0-9;]*m')  # the only escape codes the view puts inside a line: colours


def clip(line, cols):
    """Cut a line to the terminal width, colour codes not counted. A line wider than the terminal wraps onto a
    second row: the bars break up and the screen no longer matches the rows the view counted (scroll stops)."""
    if cols <= 0:
        return ''
    out, n, i = [], 0, 0
    while i < len(line):
        m = SGR.match(line, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        if core.CONTROL.match(line[i]):
            line = line[:i] + ' ' + line[i + 1:]  # last guard: only colour codes are ever sent to the terminal
        cw = 0 if _mark(line[i]) else 2 if unicodedata.east_asian_width(line[i]) in ('W', 'F') else 1
        if n + cw > cols:
            n = cols
            break
        out.append(line[i])
        n += cw
        i += 1
    return ''.join(out) + (R0 if n >= cols else '')


# ---- Arabic: terminals draw one letter per cell, left to right, with no joining. So the view joins the letters
# itself (Arabic Presentation Forms) and turns each Arabic stretch around, keeping numbers inside it readable.
def _forms():
    counts = [1, 2, 2, 2, 2, 4, 2, 4, 2, 4, 4, 4, 4, 4, 2, 2, 2, 2, 4, 4, 4, 4, 4, 4, 4, 4,
              4, 4, 4, 4, 4, 4, 4, 2, 2, 4]
    letters = [chr(c) for c in range(0x0621, 0x063B)] + [chr(c) for c in range(0x0641, 0x064B)]
    out, at = {}, 0xFE80
    for ch, n in zip(letters, counts):
        out[ch] = tuple(chr(at + k) for k in range(n))
        at += n
    return out


FORMS = _forms()  # letter -> (alone, end[, start, middle])
MIRROR = dict(zip('()[]{}<>«»', ')(][}{><»«'))


def is_arabic(c):
    return '؀' <= c <= 'ۿ' or 'ݐ' <= c <= 'ݿ' or 'ﭐ' <= c <= '﷿' or 'ﹰ' <= c <= '﻿'


def _mark(c):
    return unicodedata.category(c) == 'Mn'


def _joins_next(c):  # the letter connects to the one after it
    return c == 'ـ' or len(FORMS.get(c, ())) == 4


def _joins_prev(c):
    return c == 'ـ' or len(FORMS.get(c, ())) >= 2


def shape(t):
    if not any('ء' <= c <= 'ي' for c in t):
        return t
    out = list(t)
    for i, c in enumerate(t):
        f = FORMS.get(c)
        if not f or len(f) == 1:
            continue
        p = i - 1
        while p >= 0 and _mark(t[p]):
            p -= 1
        n = i + 1
        while n < len(t) and _mark(t[n]):
            n += 1
        prev = p >= 0 and _joins_next(t[p])
        nxt = n < len(t) and len(f) == 4 and _joins_prev(t[n])
        out[i] = f[3] if prev and nxt else f[1] if prev else f[2] if nxt else f[0]
    return ''.join(out)


def _flip(run):
    """One Arabic stretch, turned around for a left-to-right screen: letters (with their marks) reversed,
    numbers like 7.157% or 12:30 kept as they read, brackets mirrored."""
    toks, i = [], 0
    while i < len(run):
        c = run[i]
        if c.isdigit():
            j = i + 1
            while j < len(run) and (run[j].isdigit() or (run[j] in '.,:/%' and j + 1 < len(run) and run[j + 1].isdigit())
                                    or (run[j] == '%' and run[j - 1].isdigit())):
                j += 1
            toks.append(run[i:j])
        else:
            j = i + 1
            while j < len(run) and _mark(run[j]):
                j += 1
            toks.append(MIRROR.get(c, c) + run[i + 1:j])
        i = j
    return ''.join(reversed(toks))


def _visual(t):
    if not any(is_arabic(c) for c in t):
        return t
    t = shape(t)
    out, i, n = [], 0, len(t)
    while i < n:
        if not is_arabic(t[i]):
            out.append(t[i])
            i += 1
            continue
        j, end = i, i + 1
        # a stretch ends at a Latin letter or at a column gap (two spaces); numbers inside it belong to it
        while j < n and not (t[j].isalpha() and not is_arabic(t[j])) and t[j:j + 2] != '  ':
            if is_arabic(t[j]) or t[j].isdigit() or t[j] == '…' or (t[j] == '%' and t[j - 1].isdigit()):
                end = j + 1
            j += 1
        out.append(_flip(t[i:end]))
        i = end
    return ''.join(out)


def visual(line):
    """A finished screen line with its Arabic shown the way it reads. Colour codes stay where they are, and the
    line keeps its width: one cell in, one cell out."""
    if not any(is_arabic(c) for c in line):
        return line
    parts, last = [], 0
    for m in ANSI.finditer(line):
        parts.append(_visual(line[last:m.start()]))
        parts.append(m.group())
        last = m.end()
    parts.append(_visual(line[last:]))
    return ''.join(parts)


def scrub(o):
    """Every text a job file holds, with terminal control characters turned into spaces. Job files may come from
    older versions or other programs, so nothing in them can reach the screen as a control code: only the view's
    own colour codes do."""
    if isinstance(o, str):
        return core.CONTROL.sub(' ', o)
    if isinstance(o, list):
        return [scrub(x) for x in o]
    if isinstance(o, dict):
        return {k: scrub(v) for k, v in o.items()}
    return o


def safe_section(j, cols, W, now):
    """One odd job file must never kill the view (a dead view = an empty Progress tab until the next task)."""
    try:
        return section(j, cols, W, now)
    except Exception as e:
        return ['%s%s  (cannot show this job: %s)%s' % (D, str(j.get('title') or j.get('id'))[:60], type(e).__name__, R0)]


def code_stamp():
    here = os.path.dirname(os.path.realpath(__file__))
    try:
        return tuple(os.stat(os.path.join(here, n)).st_mtime for n in ('view.py', 'core.py'))
    except OSError:
        return None


def read_keys(timeout):
    """Wait up to `timeout` for keys; return the scroll change in lines (pages as None-tagged)."""
    if not _tty:
        time.sleep(timeout)
        return 0, 0, None
    r, _, _ = select.select([sys.stdin], [], [], timeout)
    if not r:
        return 0, 0, None
    data = os.read(sys.stdin.fileno(), 256)
    lines = pages = 0
    jump = None
    i = 0
    while i < len(data):
        for seq, n in list(KEYS.items()) + [(k, None) for k in PAGE] + [(b'\x1b[H', 'top'), (b'\x1b[1~', 'top'), (b'g', 'top'),
                                                                          (b'\x1b[F', 'end'), (b'\x1b[4~', 'end'), (b'G', 'end'), (b'a', 'all')]:
            if data[i:i + len(seq)] == seq:
                if seq in KEYS:
                    lines += KEYS[seq]
                elif seq in PAGE:
                    pages += PAGE[seq]
                else:
                    jump = n
                i += len(seq)
                break
        else:
            i += 1
    return lines, pages, jump


def main():
    global _tty, _dt, show_all
    lock_or_exit()
    atexit.register(unlock)
    for sg in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sg, quit_)
    if sys.stdin.isatty():
        _tty = termios.tcgetattr(sys.stdin.fileno())
        tty.setcbreak(sys.stdin.fileno())
        a = termios.tcgetattr(sys.stdin.fileno())
        a[0] &= ~termios.IXON  # Ctrl-S must not freeze the output (that would look like a terminal nobody reads)
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, a)
    signal.signal(signal.SIGALRM, stuck_)
    signal.alarm(STUCK_AFTER)
    sys.stdout.write('\033[?1049h\033[?25l\033[2J')
    sys.stdout.flush()
    signal.alarm(0)
    atexit.register(restore)
    offset, last, next_draw = 0, None, 0.0
    last_key = 0.0
    stamp = code_stamp()
    est_load()
    prev, saved = time.time(), 0.0
    while True:
        now = time.time()
        _dt, prev = min(3.0, max(0.0, now - prev)), now
        if stamp and code_stamp() not in (None, stamp):
            # view.py or core.py was updated: restart in place (same process id, same terminal, no focus change)
            if _tty:
                try:
                    termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _tty)
                except termios.error:
                    pass
            sys.stdout.flush()
            os.execv(sys.executable, [sys.executable, '-I', os.path.realpath(__file__)])
        try:
            with core.Lock():
                core.prune()
            jobs = core.all_jobs()
        except Exception:
            jobs = []
        sz = shutil.get_terminal_size((100, 30))
        cols, rows = sz.columns, sz.lines
        W = max(20, min(50, cols - 40))
        # running jobs first, then jobs waiting on background work; newest first in each
        live = sorted((j for j in jobs if not j.get('end')),
                      key=lambda j: (bool(j.get('waiting')), -j.get('t0', 0)))
        done = sorted((j for j in jobs if j.get('end')), key=lambda j: -j['end'])
        lines = []
        day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
        today = [j for j in jobs if j.get('t0', 0) >= day0]
        tday = sum(sum(core.job_tokens(j)['all']) for j in today)
        if tday:
            lines += [D + 'Tokens today: ' + R0 + B + ktok(tday) + R0 + D + ' in %d job%s' % (len(today), '' if len(today) == 1 else 's') + R0, '']
        for j in live:
            lines += safe_section(j, cols, W, now) + ['']
        if not live:
            lines += [D + 'Waiting for the next job…' + R0, '']
        if done:
            lines += [D + '── Earlier (%d) ' % len(done) + '─' * max(0, cols - 16) + R0, '']
            for j in done:
                lines += safe_section(j, cols, W, now) + ['']
        if live and now - last_key > 10:
            offset = 0  # nobody is scrolling: show the running job, not old history
        body = max(1, rows - 2)
        offset = max(0, min(offset, len(lines) - body))
        shown = [visual(clip(l, cols - 1)) for l in lines[offset:offset + body]]
        if now - saved > 5:
            est_save({j['id'] for j in live})
            saved = now
        hint = 'scroll: wheel / ↑ ↓ / PgUp PgDn / Home End' if len(lines) > body else ''
        if any(re.search(r'~ *[0-9]', l) for l in shown):
            hint = '~ = estimate between reports, moves only while work runs' + ('  ·  ' + hint if hint else '')
        if show_all:
            hint = 'a = fold finished agents and background jobs again' + ('  ·  ' + hint if hint else '')
        if offset:
            hint = 'line %d of %d · Home = back to the top' % (offset + 1, len(lines))
        txt = '\033[H' + ''.join(l + '\033[K\n' for l in shown) + '\033[J' + \
              '\033[%d;1H' % rows + D + hint[:cols - 1] + R0 + '\033[K'
        if txt != last:
            signal.alarm(STUCK_AFTER)
            sys.stdout.write(txt)
            sys.stdout.flush()
            signal.alarm(0)
            last = txt
        wait = max(0.05, 1 - (time.time() % 1) + 0.02)
        dl, dp, jump = read_keys(wait)
        if dl or dp or jump:
            last_key = time.time()
        if jump == 'all':
            show_all = not show_all
        elif jump == 'top':
            offset = 0
        elif jump == 'end':
            offset = len(lines)
        offset += dl + dp * max(1, body - 2)


if __name__ == '__main__':
    main()
