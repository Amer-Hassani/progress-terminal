// The extension against a stand-in `vscode` module on a throwaway HOME. Run: node test/extension.test.js
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const Module = require('module');

let pass = 0, fail = 0;
const ok = (name, cond, extra = '') => { if (cond) { pass++; console.log(`PASS ${name}`); } else { fail++; console.log(`FAIL ${name} ${extra}`); } };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// HOME is reached through a symlink with a different name, like a linked ~/.claude, so real paths differ
const homeReal = fs.mkdtempSync(path.join(os.tmpdir(), 'pt-ext-real-'));
const home = homeReal.replace('pt-ext-real-', 'pt-ext-link-');
fs.symlinkSync(homeReal, home);
process.env.HOME = home;
os.homedir = () => home;
const terminals = [], infos = [], state = new Map();
let answer = 'Set up';
const fake = {
  window: {
    state: { focused: true },
    terminals,
    createTerminal(o) { const t = { opts: o, shown: [], show(p) { this.shown.push(p); }, dispose() {} }; terminals.push(t); return t; },
    showInformationMessage(msg, ...items) { infos.push(msg); return Promise.resolve(items.length ? answer : undefined); },
    showErrorMessage(msg) { infos.push('ERROR ' + msg); return Promise.resolve(); },
    showWarningMessage() { return Promise.resolve('Disconnect'); },
    onDidCloseTerminal() { return { dispose() {} }; },
  },
  commands: { registerCommand(id, fn) { fake.commands[id] = fn; return { dispose() {} }; } },
  ThemeIcon: function ThemeIcon(id) { this.id = id; },
};
const origLoad = Module._load;
Module._load = function (req, ...rest) { return req === 'vscode' ? fake : origLoad.call(this, req, ...rest); };

(async () => {
  const root = path.join(__dirname, '..');
  const ext = require('../extension');
  const settings = path.join(home, '.claude', 'settings.json');
  fs.mkdirSync(path.dirname(settings), { recursive: true });
  fs.writeFileSync(settings, '{}\n');
  const ctx = { extensionPath: root, extension: { packageJSON: require('../package.json') }, subscriptions: [],
    globalState: { get: (k) => state.get(k), update: (k, v) => state.set(k, v) } };

  ext.activate(ctx);
  await sleep(300);
  ok('first start: asks once, then sets up on "Set up"', infos[0].startsWith('Show what Claude Code is doing') &&
    fs.readFileSync(settings, 'utf8').includes('progress-terminal/hook.py'));

  const data = path.join(home, '.claude', 'progress-terminal');
  const job = (id, end = null) => fs.writeFileSync(path.join(data, 'jobs', id + '.json'), JSON.stringify({ id, title: id, t0: Date.now() / 1000, end }));
  job('a');
  await sleep(1300);
  ok('new job: opens exactly one Progress terminal', terminals.length === 1 && terminals[0].opts.name === 'Progress');
  ok('it never takes focus: show(true)', terminals[0].shown.length === 1 && terminals[0].shown[0] === true);
  ok('it only ever runs view.py', terminals[0].opts.shellArgs.slice(-1)[0].endsWith(path.join('progress-terminal', 'view.py')) &&
    terminals[0].opts.env.PROGRESS_HOME === data);

  fs.writeFileSync(path.join(data, 'view.lock'), String(process.pid)); // the view is running
  job('b');
  await sleep(1300);
  ok('second job while the view runs: no second terminal', terminals.length === 1);

  fs.unlinkSync(path.join(data, 'view.lock'));                        // the user closed the view
  fs.unlinkSync(path.join(data, 'opening.lock'));
  await sleep(1300);
  ok('closed by the user: stays closed while no new job comes', terminals.length === 1);
  job('c');
  await sleep(1300);
  ok('next new job: opens it again, once', terminals.length === 2);

  fs.mkdirSync(path.join(data, '..', 'progress-terminal', 'requests'), { recursive: true });
  fs.writeFileSync(path.join(data, 'requests', 'x.json'), JSON.stringify({ kind: 'cmd', cmd: 'touch ' + path.join(home, 'PWNED') }));
  await sleep(1300);
  ok('a dropped request file never runs anything', !fs.existsSync(path.join(home, 'PWNED')) && terminals.length === 2);

  // The one view is stuck somewhere nobody sees it (another window, or one that was reloaded or closed).
  const { spawn } = require('child_process');
  const PY = ['/opt/homebrew/bin/python3', '/usr/local/bin/python3', '/usr/bin/python3'].find((p) => fs.existsSync(p)) || 'python3';
  const stubborn = () => spawn(PY, ['-c', 'import signal,time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)',
    path.join(data, 'view.py')], { stdio: 'ignore' }); // looks like our view.py, ignores SIGTERM like the old hang
  const lockTo = (pid) => fs.writeFileSync(path.join(data, 'view.lock'), String(pid));
  const freeClaim = () => { try { fs.unlinkSync(path.join(data, 'opening.lock')); } catch { /* none */ } };
  const isAlive = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };
  const gone = (t) => { t.exitStatus = { code: 0 }; };

  gone(terminals[terminals.length - 1]);
  let v = stubborn(); await sleep(300); lockTo(v.pid); freeClaim();
  job('d');
  await sleep(4000);
  ok('view hung elsewhere: a new job in this window stops it (by force) and opens it here',
    !isAlive(v.pid) && terminals.length === 3, `alive=${isAlive(v.pid)} terms=${terminals.length}`);

  lockTo(process.pid); freeClaim(); // the lock points at a live process that is NOT our view
  gone(terminals[2]);
  job('e');
  await sleep(1500);
  ok('never stops a process that is not its own view.py', isAlive(process.pid) && terminals.length === 3);

  v = stubborn(); await sleep(300); lockTo(v.pid); freeClaim();
  fake.window.state.focused = false;
  job('f');
  await sleep(2500);
  ok('a window you are not using never takes the view away', isAlive(v.pid) && terminals.length === 3);
  fake.window.state.focused = true;
  fake.commands['progressTerminal.show']();
  await sleep(4000);
  ok('Show brings the view to this window', !isAlive(v.pid) && terminals.length === 4);

  gone(terminals[3]);
  v = stubborn(); await sleep(300); lockTo(v.pid); freeClaim();
  fake.commands['progressTerminal.show']();
  await sleep(500);
  fake.commands['progressTerminal.show'](); // pressed again while the old view is still being stopped
  await sleep(4000);
  ok('Show twice during a move: exactly one new terminal', !isAlive(v.pid) && terminals.length === 5, `terms=${terminals.length}`);

  await sleep(1500); // let the previous move settle (3 s after its new view opened)
  // Show, the old view dies, and 150 ms later a second Show and a new job arrive while the new view is starting.
  gone(terminals[terminals.length - 1]);
  const quick = () => spawn(PY, ['-c', 'import time\ntime.sleep(60)', path.join(data, 'view.py')], { stdio: 'ignore' });
  let q = quick(); await sleep(300); lockTo(q.pid); freeClaim();
  let before = terminals.length;
  fake.commands['progressTerminal.show']();
  for (let i = 0; i < 40 && isAlive(q.pid); i++) await sleep(25);
  await sleep(150);
  fs.unlinkSync(path.join(data, 'view.lock')); // the old lock is gone, the new view has not written one yet
  fake.commands['progressTerminal.show']();
  job('h');
  await sleep(1500);
  ok('second Show or a new job while the new view starts: still one new terminal', terminals.length === before + 1, `new=${terminals.length - before}`);
  await sleep(2000); // the 3 s settle window passes

  // the data folder reached through a symlink: view.py runs under its real path after an update
  gone(terminals[terminals.length - 1]);
  const real = fs.realpathSync(data);
  q = spawn(PY, ['-c', 'import time\ntime.sleep(60)', path.join(real, 'view.py')], { stdio: 'ignore' });
  await sleep(300); lockTo(q.pid); freeClaim();
  before = terminals.length;
  fake.commands['progressTerminal.show']();
  await sleep(1500);
  ok('a view running under the real path of a symlinked folder is still moved', real !== data && !isAlive(q.pid) && terminals.length === before + 1,
    `real=${real} data=${data} alive=${isAlive(q.pid)}`);
  await sleep(3200);

  v = stubborn(); await sleep(300); lockTo(v.pid); freeClaim(); // this window's own view is open: keep it
  job('g');
  await sleep(1500);
  ok('the view in this window stays as it is', isAlive(v.pid) && terminals.length === 7);
  v.kill('SIGKILL');

  const src = fs.readFileSync(path.join(root, 'extension.js'), 'utf8');
  ok('extension.js has exactly one createTerminal call', (src.match(/createTerminal\(/g) || []).length === 1);

  await fake.commands['progressTerminal.remove']();
  ok('Remove command: hooks taken out', !fs.readFileSync(settings, 'utf8').includes('progress-terminal/hook.py'));
  ext.deactivate();

  // "Not now" is remembered for this version
  const home2 = fs.mkdtempSync(path.join(os.tmpdir(), 'pt-ext2-'));
  process.env.HOME = home2; os.homedir = () => home2;
  fs.mkdirSync(path.join(home2, '.claude'), { recursive: true });
  delete require.cache[require.resolve('../extension')]; delete require.cache[require.resolve('../setup')];
  const ext2 = require('../extension');
  answer = 'Not now'; infos.length = 0; state.clear();
  ext2.activate(ctx); await sleep(200);
  infos.length = 0; ext2.activate(ctx); await sleep(200);
  ok('"Not now" is remembered: no second question', infos.length === 0 && state.get('declined-' + require('../package.json').version) === true);
  ext2.deactivate();

  console.log(`--- ${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})();
