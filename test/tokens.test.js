// Tokens: what each job, the main chat and every agent spent, read from Claude Code's transcripts.
// Run: node test/tokens.test.js
'use strict';
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');

const SRC = path.join(__dirname, '..', 'python');
let pass = 0, fail = 0;
const ok = (name, cond, extra = '') => { if (cond) { pass++; console.log(`PASS ${name}`); } else { fail++; console.log(`FAIL ${name} ${extra}`); } };
const PY = ['/opt/homebrew/bin/python3', '/usr/local/bin/python3', '/usr/bin/python3'].find((p) => fs.existsSync(p)) || 'python3';

// Runs hook.main() for each call; a call {append: [file, text]} writes to a transcript instead. Renders every job.
const DRIVER = String.raw`
import json, os, re, sys, time
sys.path.insert(0, sys.argv[1])
import core, hook, view
steps = json.loads(sys.stdin.read())
for d in steps['calls']:
    if 'append' in d:
        with open(d['append'][0], 'a') as f:
            f.write(d['append'][1])
        continue
    hook.main(d)
strip = lambda l: re.sub(r'\x1b\[[0-9;]*m', '', l)
jobs = core.all_jobs()
out = {'jobs': jobs, 'tok': [core.job_tokens(j) for j in jobs],
       'render': [[strip(view.visual(view.clip(l, 119))) for l in view.section(j, 120, 50, time.time())] for j in jobs],
       'k': [view.ktok(n) for n in (0, 999, 1000, 1260, 999499, 999500, 1234567, 2500000000)]}
print(json.dumps(out))
`;

function fresh() {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'pt-tok-'));
  const sid = 'sess-' + Math.random().toString(36).slice(2);
  const tr = path.join(home, 'proj', sid + '.jsonl');
  fs.mkdirSync(path.join(home, 'proj', sid, 'subagents'), { recursive: true });
  fs.writeFileSync(tr, '');
  return { home, sid, tr, agent: (id) => path.join(home, 'proj', sid, 'subagents', `agent-${id}.jsonl`) };
}
function run(t, calls) {
  const r = spawnSync(PY, ['-I', '-c', DRIVER, SRC], {
    input: JSON.stringify({ calls: calls.map((c) => (c.append ? c : { session_id: t.sid, transcript_path: t.tr, ...c })) }),
    encoding: 'utf8', env: { ...process.env, PROGRESS_HOME: t.home, CLAUDE_CONFIG_DIR: path.join(t.home, 'cfg') } });
  try { return JSON.parse(r.stdout); } catch { console.log(r.stderr); return { jobs: [], tok: [], render: [] }; }
}
// one answer = one line per content block, all with the same id and usage
const answer = (id, u, blocks = 1, extra = {}) => Array.from({ length: blocks }, () => JSON.stringify({
  type: 'assistant', ...extra, message: { id, model: 'claude-opus-5-5', role: 'assistant', content: [{ type: 'text', text: 'usage' }],
    usage: { input_tokens: u[0], output_tokens: u[1], cache_creation_input_tokens: u[2], cache_read_input_tokens: u[3] } } }) + '\n').join('');
const user = (text) => JSON.stringify({ type: 'user', message: { role: 'user', content: text } }) + '\n';
const prompt = (p) => ({ hook_event_name: 'UserPromptSubmit', prompt: p });
const pre = (tool, input, extra = {}) => ({ hook_event_name: 'PreToolUse', tool_name: tool, tool_input: input, tool_use_id: 'tu' + Math.random(), ...extra });
const stop = { hook_event_name: 'Stop' };
const add = (a, b) => a.map((x, i) => x + b[i]);

// 1. main chat: only this prompt's answers, each answer once, agent lines in the main file skipped
{
  const t = fresh();
  const r = run(t, [
    { append: [t.tr, answer('old', [5, 500, 5000, 50000])] },                         // before the prompt: not this job
    prompt('Fix the thing'),
    { append: [t.tr, user('hi') + answer('m1', [2, 100, 1000, 10000], 3)] },         // 3 lines, one answer
    pre('Read', { file_path: '/x/a.js' }),
    { append: [t.tr, answer('m2', [1, 50, 200, 11000]) + answer('side', [9, 9, 9, 9], 1, { isSidechain: true })] },
    { hook_event_name: 'PostToolUse', tool_name: 'Read', tool_input: {}, tool_response: {} },
    { append: [t.tr, answer('m3', [1, 20, 0, 11200])] },
    stop,
  ]);
  const tk = r.tok[0] || {};
  ok('main: answers before the prompt are not counted, each answer once, agent lines skipped',
    JSON.stringify(tk.main) === JSON.stringify([4, 170, 1200, 32200]), JSON.stringify(tk));
  const text = (r.render[0] || []).join('\n');
  ok('the job shows a TOKENS line with the total and its parts',
    /TOKENS {2}33\.6k {2}out 170 · in 4 · cache write 1\.2k · cache read 32\.2k/.test(text), text);
}

// 2. an agent: its own transcript, shown on its row; the job total is main + agents; a half-written line waits
{
  const t = fresh();
  fs.writeFileSync(path.join(path.dirname(t.agent('a1')), 'agent-a1.meta.json'), JSON.stringify({ agentType: 'general-purpose', description: 'Check the server' }));
  const A = (e) => ({ agent_id: 'a1', agent_type: 'general-purpose', ...e });
  const half = answer('g2', [3, 300, 3000, 30000]);
  const r = run(t, [
    prompt('Check it'),
    { append: [t.tr, answer('m1', [1, 10, 100, 1000])] },
    pre('Agent', { description: 'Check the server', subagent_type: 'general-purpose' }),
    { append: [t.agent('a1'), answer('g1', [2, 200, 2000, 20000], 2) + half.slice(0, 40)] },
    A(pre('Read', { file_path: '/x/b.js' })),
    { append: [t.agent('a1'), half.slice(40)] },
    { hook_event_name: 'SubagentStop', agent_id: 'a1', agent_type: 'general-purpose', agent_transcript_path: t.agent('a1') },
    stop,
  ]);
  const tk = r.tok[0] || {};
  ok('agent: counted from its own file, the half-written line once it is complete',
    JSON.stringify(tk.agents && tk.agents.a1) === JSON.stringify([5, 500, 5000, 50000]), JSON.stringify(tk));
  ok('job total = main chat + agents', JSON.stringify(tk.all) === JSON.stringify(add([1, 10, 100, 1000], [5, 500, 5000, 50000])), JSON.stringify(tk));
  const text = (r.render[0] || []).join('\n');
  ok('the finished agent row shows its tokens', /55\.5k tokens/.test(text), text);
}

// 3. a message to an agent in a later job goes on from where the first job stopped (never counted twice)
{
  const t = fresh();
  const r = run(t, [
    prompt('One'),
    pre('Agent', { description: 'Helper', subagent_type: 'general-purpose' }),
    { append: [t.agent('a9'), answer('h1', [1, 100, 0, 0])] },
    { hook_event_name: 'SubagentStop', agent_id: 'a9', agent_type: 'general-purpose', agent_transcript_path: t.agent('a9') },
    stop,
    prompt('Two'),
    pre('SendMessage', { to: 'a9', summary: 'more' }),
    { append: [t.agent('a9'), answer('h2', [1, 40, 0, 0])] },
    { hook_event_name: 'SubagentStop', agent_id: 'a9', agent_type: 'general-purpose', agent_transcript_path: t.agent('a9') },
    stop,
  ]);
  const a = r.tok.map((x) => x.agents && x.agents.a9);
  ok('agent messaged again: second job counts only the new answer', a.length === 2 &&
    JSON.stringify(a[0]) === JSON.stringify([1, 100, 0, 0]) && JSON.stringify(a[1]) === JSON.stringify([1, 40, 0, 0]), JSON.stringify(a));
}

// 4. number format, and broken job files never break the view
{
  const t = fresh();
  const r = run(t, [prompt('x'), pre('Read', { file_path: '/a' })]);
  ok('token numbers read short', JSON.stringify(r.k) === JSON.stringify(['0', '999', '1k', '1.3k', '999.5k', '1.00M', '1.23M', '2.50B']), JSON.stringify(r.k));
  const jf = path.join(t.home, 'jobs', r.jobs[0].id + '.json');
  const j = JSON.parse(fs.readFileSync(jf, 'utf8'));
  j.tok = { main: { sum: 'x', u: null }, agents: { b: 5 } };
  fs.writeFileSync(jf, JSON.stringify(j));
  const r2 = run(t, []);
  ok('a broken tok record counts as zero and still renders', JSON.stringify(r2.tok[0].all) === '[0,0,0,0]' && r2.render[0].length > 0, JSON.stringify(r2.tok));
}

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
