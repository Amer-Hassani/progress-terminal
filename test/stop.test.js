// A view whose terminal nobody reads any more (its VS Code window was reloaded or closed) must still stop
// when asked, and give the one-view lock back. Run: node test/stop.test.js
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');

let pass = 0, fail = 0;
const ok = (name, cond, extra = '') => { if (cond) { pass++; console.log(`PASS ${name}`); } else { fail++; console.log(`FAIL ${name} ${extra}`); } };
const PY = ['/opt/homebrew/bin/python3', '/usr/local/bin/python3', '/usr/bin/python3'].find((p) => fs.existsSync(p)) || 'python3';

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'pt-stop-'));
const SRC = path.join(__dirname, '..', 'python');
for (const n of ['view.py', 'core.py']) fs.copyFileSync(path.join(SRC, n), path.join(home, n));
fs.mkdirSync(path.join(home, 'jobs'));
// plenty of history, so every frame is far bigger than what a terminal buffers
const now = Date.now() / 1000;
for (let i = 0; i < 60; i++) {
  fs.writeFileSync(path.join(home, 'jobs', `j${i}.json`), JSON.stringify({
    id: `j${i}`, title: 'job ' + i + ' ' + 'x'.repeat(150), t0: now - 600 - i, end: now - 60 - i,
    steps: Array.from({ length: 6 }, (_, k) => ({ name: 'step ' + k + ' ' + 'y'.repeat(120), pct: 100, done: true })),
  }));
}

// Start view.py on a pseudo-terminal, never read it (like a terminal whose window is gone), then SIGTERM it.
const DRIVER = String.raw`
import os, pty, sys, time, signal, fcntl, termios, struct
home = sys.argv[1]
m, s = pty.openpty()
fcntl.ioctl(s, termios.TIOCSWINSZ, struct.pack('HHHH', 300, 400, 0, 0))
pid = os.fork()
if pid == 0:
    os.setsid()
    fcntl.ioctl(s, termios.TIOCSCTTY, 0)
    for fd in (0, 1, 2):
        os.dup2(s, fd)
    os.execv(sys.executable, [sys.executable, '-I', os.path.join(home, 'view.py')])
os.close(s)
lock = os.path.join(home, 'view.lock')
t0 = time.time()
while not os.path.exists(lock) and time.time() - t0 < 5:
    time.sleep(0.05)
time.sleep(2.5)  # it draws, fills the unread terminal and blocks
t1 = time.time()
if sys.argv[2] == 'term':
    os.kill(pid, signal.SIGTERM)
gone = False
while time.time() - t1 < float(sys.argv[3]):
    if os.waitpid(pid, os.WNOHANG)[0]:
        gone = True
        break
    time.sleep(0.05)
took = time.time() - t1
if not gone:
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
print('gone=%s took=%.2f lock=%s' % (gone, took, os.path.exists(lock)))
`;
const run = (mode, wait) => {
  const r = spawnSync(PY, ['-I', '-c', DRIVER, home, mode, String(wait)], { env: { PROGRESS_HOME: home, PATH: process.env.PATH }, encoding: 'utf8', timeout: 40000 });
  const out = (r.stdout || '').trim();
  return [out.match(/gone=(\w+) took=([\d.]+) lock=(\w+)/), out + (r.stderr || '')];
};
let [m, out] = run('term', 4);
ok('a view stuck on an unread terminal stops within 2 s of SIGTERM', m && m[1] === 'True' && parseFloat(m[2]) < 2, out);
ok('and gives the one-view lock back', m && m[3] === 'False', out);
[m, out] = run('none', 15);
ok('with no signal at all, a view stuck on an unread terminal ends itself within ~12 s', m && m[1] === 'True' && parseFloat(m[2]) < 12, out);
ok('and gives the one-view lock back', m && m[3] === 'False', out);

console.log(`--- ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
