"""A/B tool-call benchmark on the live gateway (wiink-1, 127.0.0.1:18630), model gemini-auto.
A = current gateway tool prompt/parser (send `tools`, read `tool_calls`).
B = Go-style tool bridge (agent framing, one ```json fence, rule repeated, lenient parse, required-args check),
    sent as plain chat without `tools`, parsed here. No retry in B (measures the first attempt only).
Output: per scenario/variant success counts + latency; failures shown briefly. No key printed."""
import json, os, re, sys, time, urllib.request

K = json.load(open(os.path.expanduser('~/.config/gemini-web2api/config.json')))['api_keys'][0]
RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 3

def chat(body, timeout=180):
    req = urllib.request.Request('http://127.0.0.1:18630/v1/chat/completions', data=json.dumps(body).encode(),
                                 method='POST', headers={'Authorization': f'Bearer {K}', 'Content-Type': 'application/json'})
    t = time.time()
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read()), round(time.time() - t, 1)
    except urllib.error.HTTPError as e:
        return {'http_error': e.code, 'body': e.read()[:200].decode('utf-8', 'replace')}, round(time.time() - t, 1)
    except Exception as e:  # noqa: BLE001
        return {'exc': str(e)[:120]}, round(time.time() - t, 1)

fn = lambda name, desc, props, req: {'type': 'function', 'function': {'name': name, 'description': desc,
      'parameters': {'type': 'object', 'properties': props, 'required': req}}}
WEATHER = fn('get_weather', 'Get current weather for a city', {'city': {'type': 'string'}}, ['city'])
DONE = fn('done', 'Finish with answer and document', {'answer': {'type': 'string'}, 'document': {'type': 'object',
          'properties': {'title': {'type': 'string'}, 'body': {'type': 'string'}}, 'required': ['title', 'body']}},
          ['answer', 'document'])
WRITE = fn('write_file', 'Write a file to disk', {'path': {'type': 'string'}, 'content': {'type': 'string'}}, ['path', 'content'])
FETCH = fn('fetch_url', 'Download a web page', {'url': {'type': 'string'}}, ['url'])
SEARCH = fn('search', 'Search the knowledge base', {'query': {'type': 'string'}}, ['query'])

JSX = 'export const Timer = ({ at }) => <Clock at={at} label="t" />;'
SCEN = {
    'weather': dict(tools=[WEATHER], choice='auto', msgs=[{'role': 'user', 'content': 'What is the weather in Hanoi right now?'}],
                    check=lambda c: c and c[0][0] == 'get_weather' and 'hanoi' in str(c[0][1].get('city', '')).lower()),
    'forced_nested': dict(tools=[DONE], choice={'type': 'function', 'function': {'name': 'done'}},
                          msgs=[{'role': 'user', 'content': 'Call the done tool. Answer "Done." and a document titled Test with a short markdown body.'}],
                          check=lambda c: c and c[0][0] == 'done' and isinstance(c[0][1].get('document'), dict)
                          and {'title', 'body'} <= set(c[0][1]['document']) and 'answer' in c[0][1]),
    'jsx_arg': dict(tools=[WRITE], choice='auto',
                    msgs=[{'role': 'user', 'content': f'Create the file src/Timer.tsx containing exactly this one line:\n{JSX}'}],
                    check=lambda c: c and c[0][0] == 'write_file' and 'at={at}' in c[0][1].get('content', '')
                    and 'label="t"' in c[0][1].get('content', '')),
    'url_arg': dict(tools=[FETCH], choice='auto', msgs=[{'role': 'user', 'content': 'Download https://example.com/docs/api?v=2 for me.'}],
                    check=lambda c: c and c[0][0] == 'fetch_url' and c[0][1].get('url') == 'https://example.com/docs/api?v=2'),
    'after_result': dict(tools=[SEARCH], choice='auto', msgs=[
        {'role': 'user', 'content': 'Who founded the Loreveil guild? Search first.'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call_1', 'type': 'function',
         'function': {'name': 'search', 'arguments': '{"query": "Loreveil guild founder"}'}}]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'name': 'search', 'content': '{"result": "The guild was founded by Aria Venn in year 312."}'}],
        check='text'),
}

# ---------------- variant A: current gateway ----------------
def run_a(s):
    d, secs = chat({'model': 'gemini-auto', 'messages': s['msgs'], 'tools': s['tools'], 'tool_choice': s['choice']})
    if 'choices' not in d:
        return None, '', secs, json.dumps(d)[:120]
    m = d['choices'][0]['message']
    calls = []
    for tc in m.get('tool_calls') or []:
        try:
            calls.append((tc['function']['name'], json.loads(tc['function']['arguments'])))
        except Exception:  # noqa: BLE001
            calls.append((tc['function']['name'], {'_bad_json': tc['function']['arguments'][:80]}))
    return calls, m.get('content') or '', secs, ''

# ---------------- variant B: Go-style bridge ----------------
def history(msgs):
    out = []
    for m in msgs:
        r = m['role']
        if r == 'tool':
            out.append(f"User: [Tool Result for ID {m.get('tool_call_id')}]: {m.get('content')}")
        elif r == 'assistant':
            parts = [m['content']] if m.get('content') else []
            for tc in m.get('tool_calls') or []:
                parts.append(f"[Call Tool: {tc['function']['name']} with ID {tc['id']} and Input: {tc['function']['arguments']}]")
            out.append('Model: ' + '\n'.join(parts))
        else:
            out.append(('System: ' if r == 'system' else 'User: ') + str(m.get('content')))
    return '\n'.join(out)

def bridge_prompt(s):
    b = ['Task: write the next message of a software agent, as JSON only.\n\n',
         "The agent is a program running on the user's own computer. The program, not you, executes the functions listed below and sends their results back. ",
         "Your only job is to read the function list and the conversation, then write the agent's next message as ONE JSON object. You are not asked to run anything yourself.\n\n",
         'Output exactly one of these shapes inside a single ```json code fence, with no text outside the fence:\n',
         '{"tool_calls":[{"name":"<function_name>","arguments":{"<parameter>":<value>}}]}\n',
         '{"content":"<reply text to show the user>"}\n', '\nRules:\n',
         '- Choose "tool_calls" when calling one or more of the functions would help with the latest user message or continue the task; otherwise choose "content".\n',
         '- Use only function names listed below.\n',
         "- arguments must be a JSON object that sets every required parameter of the function's parameters schema.\n",
         '- Escape newlines and double quotes inside JSON strings as \\n and \\".\n',
         '- Earlier calls appear in the conversation as [Call Tool: ...] and their results as [Tool Result for ID ...]; use those results instead of repeating a call.\n']
    if isinstance(s['choice'], dict):
        b.append(f"- You must return exactly one tool call with name: {s['choice']['function']['name']}\n")
    b.append('\nFunctions available to the agent:\n')
    for t in s['tools']:
        f = t['function']
        b.append(f"- name: {f['name']} | description: {f['description']} | parameters: {json.dumps(f['parameters'], separators=(',', ':'))}\n")
    b.append('\nConversation so far:\n' + history(s['msgs']))
    b.append("\n\n(End of conversation.) Write the agent's next message now, as one JSON object in one of the shapes above, inside a single ```json code fence and nothing else.")
    return ''.join(b)

AUTOLINK = re.compile(r'\[(https?://[^\]\s"]+)\]\((https?://[^)\s"]+)\)')
def strip_autolinks(t):
    return AUTOLINK.sub(lambda m: m.group(1) if m.group(1).rstrip('/') == m.group(2).rstrip('/') else m.group(0), t)

def strip_fence(t):
    t = t.strip()
    if not t.startswith('```'):
        return t
    t = re.sub(r'^```(json|JSON)?', '', t).strip()
    i = t.rfind('```')
    return t[:i].strip() if i >= 0 else t

def escape_ctrl(t):
    out, ins, esc = [], False, False
    for i, ch in enumerate(t):
        if not ins:
            ins = ch == '"'; out.append(ch); continue
        if esc:
            esc = False; out.append(ch); continue
        if ch == '\\':
            nxt = t[i + 1] if i + 1 < len(t) else ''
            if nxt in '"\\/bfnrtu' and nxt:
                esc = True; out.append(ch)
            else:
                out.append('\\\\')
        elif ch == '"':
            ins = False; out.append(ch)
        elif ch == '\n':
            out.append('\\n')
        elif ch == '\r':
            out.append('\\r')
        elif ch == '\t':
            out.append('\\t')
        elif ord(ch) < 0x20:
            out.append('\\u%04x' % ord(ch))
        else:
            out.append(ch)
    return ''.join(out)

def first_obj(t):
    s = t.find('{')
    if s < 0:
        return ''
    depth, ins, esc = 0, False, False
    for i in range(s, len(t)):
        ch = t[i]
        if ins:
            if esc: esc = False
            elif ch == '\\': esc = True
            elif ch == '"': ins = False
            continue
        if ch == '"': ins = True
        elif ch == '{': depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return t[s:i + 1]
    return ''

def load_payload(t):
    for cand in (t, escape_ctrl(t)):
        try:
            p = json.loads(cand)
            if isinstance(p, dict) and (p.get('tool_calls') or str(p.get('content') or '').strip()):
                return p
        except Exception:  # noqa: BLE001
            pass
    return None

def parse_bridge(text):
    text = strip_autolinks(text)
    c = strip_fence(text)
    p = load_payload(c)
    if p is None:
        st = c.find('{')
        while st >= 0 and p is None:
            o = first_obj(c[st:])
            if o:
                p = load_payload(o)
            st = c.find('{', st + 1)
    if p is None:
        return ('bad_json' if re.search(r'"tool_calls"\s*:', c) else None), text.strip()
    calls = []
    for tc in p.get('tool_calls') or []:
        f = tc.get('function') if isinstance(tc.get('function'), dict) else tc
        name = (f.get('name') or tc.get('name') or '').strip()
        raw = next((f.get(k) for k in ('arguments', 'args', 'parameters', 'input') if f.get(k) is not None), {})
        if isinstance(raw, str):
            raw = json.loads(escape_ctrl(raw)) if raw.strip() else {}
        calls.append((name, raw))
    return calls, str(p.get('content') or '')

def run_b(s):
    d, secs = chat({'model': 'gemini-auto', 'messages': [{'role': 'user', 'content': bridge_prompt(s)}]})
    if 'choices' not in d:
        return None, '', secs, json.dumps(d)[:120]
    text = d['choices'][0]['message'].get('content') or ''
    try:
        calls, content = parse_bridge(text)
    except Exception as e:  # noqa: BLE001
        return None, '', secs, f'parse {e}'[:120]
    if calls == 'bad_json':
        return None, '', secs, 'bad tool JSON: ' + text[:100].replace('\n', ' ')
    return calls, content, secs, ''

def ok(s, calls, content):
    if s['check'] == 'text':
        return not calls and bool(content.strip()) and 'aria' in content.lower()
    return bool(s['check'](calls or []))

res = {}
for name, s in SCEN.items():
    for variant, runner in (('A', run_a), ('B', run_b)):
        for i in range(RUNS):
            calls, content, secs, err = runner(s)
            good = ok(s, calls, content) if not err else False
            res.setdefault((name, variant), []).append((good, secs))
            if not good:
                detail = err or (f'calls={json.dumps(calls, ensure_ascii=False)[:140]}' if calls else f'text={content[:90]!r}')
                print(f'  FAIL {name} {variant}#{i + 1} {secs}s {detail}', flush=True)
            time.sleep(1)
print('\nRESULT (successes / runs, median latency)')
tot = {'A': 0, 'B': 0}
for name in SCEN:
    row = []
    for v in ('A', 'B'):
        r = res[(name, v)]; n = sum(g for g, _ in r); tot[v] += n
        lat = sorted(s for _, s in r)[len(r) // 2]
        row.append(f'{v} {n}/{len(r)} {lat}s')
    print(f'{name:14} ' + ' | '.join(row))
print('TOTAL', {k: f'{v}/{RUNS * len(SCEN)}' for k, v in tot.items()})
