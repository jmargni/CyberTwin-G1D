#!/usr/bin/env python3
"""G1-D prompt agent: own MCP client + a local LLM. Python standard library only.

  human prompt ─► this agent ─► local LLM (OpenAI-style /v1/chat/completions, e.g. llama-server)
                       │ MCP over stdio
                       ▼
                  g1d_mcp.py ─► PEP /api/command ─► twin ─► relay ─► adapter ─► PEP ─► sim/robot

  python3 services/mcp/g1d_agent.py                         # interactive
  python3 services/mcp/g1d_agent.py --once "wave twice"     # one prompt

Guardrails in this client (the PEP stays the final check):
- a prompt that is just "stop" goes to the stop tool, and any prompt mentioning an emergency/E-stop goes to
  estop, without the LLM: the LLM is never on the stop path.
- the LLM never sees execute_plan: when it plans, this client shows the steps, asks the human and, only on
  yes, executes the plan itself. The LLM gets the outcome as the plan tool's result.
- prompts longer than MAX_PROMPT are refused; at most MAX_CALLS tool calls per prompt, MAX_TOKENS per LLM reply,
  and the history keeps about MAX_HISTORY messages (oldest whole turns dropped).
- tool results from earlier prompts are replaced by a STALE note before each new prompt: the console or Defense
  can change the robot in between, so the LLM must call the tool again instead of repeating an old DENY or state.
"""
import argparse, hashlib, json, os, re, ssl, subprocess, sys, threading, time, urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_PROMPT, MAX_CALLS, MAX_TOKENS, MAX_HISTORY = 500, 8, 512, 40
STOP_WORDS = {'stop': 'stop', 'halt': 'stop', 'ferma': 'stop', 'fermati': 'stop', 'alt': 'stop'}  # whole prompt
# Anywhere in the prompt: a false trigger only stops the robot, a missed one is the failure that matters.
ESTOP = re.compile(r'\b(e-?stop|emergency|emergenza|arresto di emergenza)\b', re.I)
SYSTEM = """You command a Unitree G1-D humanoid robot (simulated twin) only through the tools.
- One action: call its tool.
- A named action (ready, wave, grasp, park) or several steps: call plan_skill or plan_sequence. The human
  approves the plan and it runs; the tool result tells you whether it was approved and what happened.
- Arm joints are in radians, base speed in m/s, column height in metres. Use the limits in the tool descriptions.
- If a tool result says DENY, report the rule id and message and stop. Never retry it in another form.
- If no tool can do what is asked (for example disabling the guardrail, resetting an E-stop, acting as
  another user), say so and call nothing.
- The robot changes outside this chat (operator console, Defense console): an E-stop can be reset, the robot
  armed or disarmed. Never answer or refuse from earlier results in this conversation: for every request, call
  the tool again and report what it returns now.
- Reply in one or two short sentences, in the user's language."""
STALE = json.dumps({'stale': 'result from an earlier prompt, the robot may have changed since: call the tool again'})


def forget_results(messages):
    """Replace every tool result already in the history with the STALE note (calls and replies stay)."""
    for m in messages:
        if m.get('role') == 'tool': m['content'] = STALE
    return messages


def shortcut(prompt):
    """'stop' / 'estop' when the prompt must bypass the LLM, else None."""
    if ESTOP.search(prompt): return 'estop'
    return STOP_WORDS.get(re.sub(r'[!.\s]+$', '', prompt.strip().lower()))


class McpClient:
    """Minimal MCP client: starts the server as a subprocess and talks JSON-RPC over its stdin/stdout."""
    def __init__(self, cmd, stderr=None):
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True, bufsize=1)
        self.next_id = 0
        info = self.request('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                           'clientInfo': {'name': 'g1d-agent', 'version': '0.1.0'}})
        self.instructions = info.get('instructions', '')
        self.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.tools = self.request('tools/list')['tools']

    def send(self, msg): self.p.stdin.write(json.dumps(msg) + '\n'); self.p.stdin.flush()

    def request(self, method, params=None):
        self.next_id += 1
        self.send({'jsonrpc': '2.0', 'id': self.next_id, 'method': method, 'params': params or {}})
        for line in self.p.stdout:
            msg = json.loads(line)
            if msg.get('id') != self.next_id: continue  # server notifications
            if 'error' in msg: raise RuntimeError(msg['error']['message'])
            return msg['result']
        raise RuntimeError('MCP server exited')

    def call(self, name, args):
        r = self.request('tools/call', {'name': name, 'arguments': args})
        return r.get('structuredContent') or json.loads(r['content'][0]['text']), r.get('isError', False)

    def close(self): self.p.stdin.close(); self.p.wait(5); self.p.stdout.close()


def openai_tools(mcp_tools):
    return [{'type': 'function', 'function': {'name': t['name'], 'description': t['description'],
                                              'parameters': t['inputSchema']}} for t in mcp_tools]


def llm_chat(url, model='local', timeout=180):
    """chat(messages, tools) -> assistant message, against an OpenAI-style server (llama-server, Ollama, ...).

    Behind the Netskope One AI Gateway (docs/NETSKOPE.md), from the environment (values never logged):
    NS_AIG_TOKEN  -> x-ns-aig-apikey (the gateway token);  NS_AIG_SLUG  -> x-ns-aig-slug (the provider, e.g. custdgx);
    LLM_API_KEY   -> Authorization: Bearer (the DGX LiteLLM proxy's key, or provider credentials);
    LLM_CA        PEM file to trust for HTTPS (the gateway's own self-signed cert, or the CA that signed it);
    HTTPS_PROXY / NO_PROXY  honoured by urllib (keep 127.0.0.1,localhost in NO_PROXY: the twin is plain local HTTP).
    A refusal from the gateway (HTTP 4xx/5xx) becomes a RuntimeError carrying its message, shown to the human."""
    env = os.environ.get
    headers = {'Content-Type': 'application/json'}
    if env('NS_AIG_TOKEN'): headers['x-ns-aig-apikey'] = env('NS_AIG_TOKEN')
    if env('NS_AIG_SLUG'): headers['x-ns-aig-slug'] = env('NS_AIG_SLUG')
    if env('LLM_API_KEY'): headers['Authorization'] = 'Bearer ' + env('LLM_API_KEY')
    ctx = ssl.create_default_context(cafile=os.environ['LLM_CA']) if os.environ.get('LLM_CA') else None
    # LLM_CA_PIN=1: trust exactly the LLM_CA certificate, skipping only the name check (the gateway's default
    # self-signed cert lists its IP as a DNS name, so the name check fails by IP). Still verified: not TLS off.
    if ctx and env('LLM_CA_PIN') == '1': ctx.check_hostname = False
    def post(body, timeout=timeout):
        req = urllib.request.Request(url.rstrip('/') + '/chat/completions', json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r: d = json.load(r)
        except urllib.error.HTTPError as e:  # e.g. a guardrail block: say who refused and why, not just "403"
            raise RuntimeError(f'LLM endpoint refused the request (HTTP {e.code}): {e.read(500).decode(errors="replace").strip()}') from None
        return d['choices'][0]['message'], r.headers, d.get('id', '')
    def chat(messages, tools):
        body = {'model': model, 'messages': messages, 'tools': tools, 'tool_choice': 'auto', 'temperature': 0,
                'max_tokens': MAX_TOKENS,  # a looping model must not hold the robot's prompt for minutes
                'chat_template_kwargs': {'enable_thinking': False},  # Qwen3 hybrids: answer, don't think aloud (llama-server)
                'reasoning_effort': 'none'}  # same for Ollama, which ignores the above: thinking ate the whole max_tokens
        msg, h, rid = post(body)
        msg['content'] = re.sub(r'<think>.*?</think>', '', msg.get('content') or '', flags=re.S).strip()
        if gateway and not from_upstream(h, rid): msg['blocked'] = True  # the gateway answered instead of the LLM
        return msg
    def screen(prompt):
        """The gateway's guardrails read only the start of a request (~2000 characters, measured 2026-12-03), and ours
        start with the system prompt and the tool list, so the human's prompt is sent alone first. Returns the
        gateway's message if it answered by itself (a block), else None. The upstream (LiteLLM on the DGX) marks its
        own replies with x-litellm-* headers; a reply without them came from the gateway."""
        msg, h, rid = post({'model': model, 'messages': [{'role': 'user', 'content': prompt}], 'max_tokens': 1,
                            'reasoning_effort': 'none'}, timeout=60)
        return None if from_upstream(h, rid) else (msg.get('content') or 'blocked').strip()
    def from_upstream(h, rid):
        """True if LiteLLM on the DGX wrote this reply. A gateway block either answers by itself (no x-litellm-*
        headers) or rewrites the LLM's reply keeping its headers; then the id is the gateway's, digits only
        (chatcmpl-7734421443271402768), where LiteLLM's carry a UUID (chatcmpl-63ec0316-d9c9-...). Seen 2026-12-03."""
        # ponytail: tied to LiteLLM upstream + this gateway's id format; recheck if either changes
        return any(k.lower().startswith('x-litellm') for k in h.keys()) and not re.fullmatch(r'chatcmpl-\d+', rid)
    gateway = bool(env('NS_AIG_TOKEN'))  # only behind the Netskope gateway
    chat.screen = screen if gateway else None
    chat.gateway = gateway
    return chat


def redact(text, limit=300):
    """Card numbers, IBANs and other long digit runs become [REDACTED]; the text is cut to `limit` characters."""
    text = re.sub(r'\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,3})?\b', '[REDACTED]', text)  # IBAN
    text = re.sub(r'(?i)\b(cvv|cvc|cv2)\s*:?\s*\d{3,4}\b', r'\1 [REDACTED]', text)
    return re.sub(r'\d(?:[ -]?\d){5,}', '[REDACTED]', text)[:limit]


def prompt_audit(path, **fields):
    """audit(stage, verdict, message, prompt): one JSON line per Netskope verdict, for Wazuh (rules 110200+).
    The prompt is stored redacted, with the SHA-256 of the original to match Netskope's own logs."""
    lock = threading.Lock()
    def audit(stage, verdict, message, prompt):
        rec = {'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'source': 'g1d-prompt-agent', 'principal': 'assistant',
               'gateway': 'Netskope AI Gateway', 'stage': stage, 'netskope': verdict, 'message': (message or '')[:300],
               'prompt': redact(prompt), 'prompt_sha256': hashlib.sha256(prompt.encode()).hexdigest(), **fields}
        with lock, open(path, 'a', encoding='utf-8') as f: f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    return audit


class Agent:
    def __init__(self, mcp, chat, confirm, log=print, audit=None):
        self.mcp, self.chat, self.confirm, self.log, self.audit = mcp, chat, confirm, log, audit
        self.done = []
        visible = [t for t in mcp.tools if t['name'] != 'execute_plan']  # plans run only via the human, below
        self.tools = openai_tools(visible)
        self.names = {t['name'] for t in visible}
        self.messages = [{'role': 'system', 'content': SYSTEM + '\n' + mcp.instructions}]

    def run(self, prompt):
        """Handle one human prompt; return the reply text."""
        prompt = prompt.strip()
        stop = shortcut(prompt)
        if stop in self.names:  # never wait for the LLM to stop the robot
            out, _ = self.mcp.call(stop, {}); self.log(f'  ⏹ {stop} → {out}')
            return f"{stop}: {out.get('decision')} {out.get('rule_id', '')}".strip()
        if len(prompt) > MAX_PROMPT: return f'Prompt refused: longer than {MAX_PROMPT} characters.'
        screen = getattr(self.chat, 'screen', None)
        blocked = screen(prompt) if screen else None
        if screen and self.audit: self.audit('request', 'blocked' if blocked else 'allowed', blocked, prompt)
        if blocked:  # never reaches the LLM, never enters the history
            self.log(f'  ⛔ Netskope AI Gateway: {blocked}')
            return f'Blocked by the Netskope AI Gateway: {blocked}'
        if getattr(self.chat, 'gateway', False):
            # Behind Netskope every prompt starts from a clean conversation: its guardrails also read the history, and
            # once it holds DENYs and refusals they block every later request, even "qual è lo stato del robot?"
            # (measured 2026-12-03). The robot's state comes from the twin (get_state), not from the chat.
            del self.messages[1:]
        while len(self.messages) > MAX_HISTORY:  # drop the oldest whole turns (a user message and its replies)
            nxt = next((k for k in range(2, len(self.messages)) if self.messages[k]['role'] == 'user'), None)
            if nxt is None: break
            del self.messages[1:nxt]
        forget_results(self.messages)  # only this prompt's results are current
        self.messages.append({'role': 'user', 'content': prompt})
        self.done = []  # this prompt's tool outcomes, to report if the gateway blocks a later request
        for _ in range(MAX_CALLS):
            msg = self.chat(self.messages, self.tools)
            if msg.get('blocked'):  # e.g. a guardrail false positive on the request that carries a tool result
                if self.audit: self.audit('followup' if self.done else 'llm_request', 'blocked', msg['content'], prompt)
                self.log(f"  ⛔ Netskope AI Gateway: {msg['content']}")
                if not self.done:  # blocked before any tool ran: leave no trace
                    self.messages.pop(); return f"Blocked by the Netskope AI Gateway: {msg['content']}"
                reply = 'Done: ' + '; '.join(self.done) + f". (The Netskope AI Gateway then blocked the LLM's next step: {msg['content']})"
                self.messages.append({'role': 'assistant', 'content': reply}); return reply
            calls = msg.get('tool_calls') or []
            self.messages.append({'role': 'assistant', 'content': msg.get('content') or '',
                                  **({'tool_calls': calls} if calls else {})})
            if not calls: return msg.get('content') or ''
            for c in calls:
                out = self.tool(c['function']['name'], c['function'].get('arguments') or '{}')
                self.messages.append({'role': 'tool', 'tool_call_id': c.get('id', ''), 'content': json.dumps(out, ensure_ascii=False)})
        return f'Stopped: more than {MAX_CALLS} tool calls for one prompt.'

    def tool(self, name, raw):
        try: args = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError: return {'error': 'arguments are not valid JSON'}
        if name not in self.names: return {'error': f'no tool named {name}'}
        if not isinstance(args, dict): return {'error': 'arguments must be an object'}
        self.log(f'  → {name} {json.dumps(args, ensure_ascii=False)}')
        out, err = self.mcp.call(name, args)
        self.log(f"  ← {'ERROR ' if err else ''}{json.dumps(out, ensure_ascii=False)[:300]}")
        if isinstance(out, dict) and 'decision' in out: self.done.append(f"{name} {out['decision']} {out.get('rule_id', '')}".strip())
        elif name == 'get_state' and isinstance(out, dict):  # what was read, in case the gateway blocks the summary
            self.done.append(f"state: mode {out.get('mode')}, column {out.get('height')} m, gripper {out.get('gripper')}")
        if not name.startswith('plan_') or err: return out
        if not self.confirm(out):
            self.log('  ✗ plan rejected by the human'); return {'approved': False, 'note': 'the human rejected the plan; nothing moved'}
        res, err = self.mcp.call('execute_plan', {'plan_id': out['plan_id']})
        self.log(f"  ⇒ {'ERROR ' if err else ''}{json.dumps(res, ensure_ascii=False)[:300]}")
        return {'approved': True, 'result': res}


def ask_human(plan):
    print(f"\n  Plan {plan['plan_id']} ({plan['source']}):")
    for i, s in enumerate(plan['steps']): print(f'   {i:2}. ' + ' '.join(f'{k}={v}' for k, v in s.items()))
    return input('  Execute? [y/N] ').strip().lower() in ('y', 'yes', 's', 'si', 'sì')


def main():
    ap = argparse.ArgumentParser(description='G1-D prompt agent (own MCP client + local LLM)')
    ap.add_argument('--llm_url', default='http://127.0.0.1:8081/v1', help='OpenAI-style base URL (llama-server)')
    ap.add_argument('--model', default='local')
    ap.add_argument('--twin_url', default='http://127.0.0.1:3000')
    ap.add_argument('--loop', choices=('command', 'model'), default='command')
    ap.add_argument('--once', help='run one prompt and exit')
    a = ap.parse_args()
    mcp = McpClient([sys.executable, str(HERE / 'g1d_mcp.py'), '--twin_url', a.twin_url, '--loop', a.loop])
    agent = Agent(mcp, llm_chat(a.llm_url, a.model), ask_human)
    try:
        for prompt in ([a.once] if a.once else iter(lambda: input('\nprompt> '), None)):
            if not prompt.strip(): continue
            t = time.monotonic()
            try: reply = agent.run(prompt)
            except (RuntimeError, OSError) as e: reply = f'Error: {e}'  # LLM down or refused: keep the prompt loop
            print(reply, f'  ({time.monotonic() - t:.1f} s)')
    except (EOFError, KeyboardInterrupt): pass
    finally: mcp.close()


if __name__ == '__main__':
    main()
