// web/index.html, the review page that needs no build: its own script runs here, against answers
// of the server in which every text tries to break out of the page.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { runInNewContext } from 'node:vm'

const script = /<script>([\s\S]*)<\/script>/.exec(readFileSync('index.html', 'utf8'))![1]

const callWith = (text: string) => ({
  id: text, tool_name: text, category: text, risk_level: text, reason: text, submitted_by: text, hold_rule: text,
  problem: text, status: text, rejection_reason: text, created_at: text, resolved_at: text,
  raw_arguments: { [text]: text }, extra_inputs: { [text]: text },
  shown: { tool_name: text, reason: text, arguments: text, extra_inputs: text },
})

// What the page makes of these answers.
async function drawn(answers: Record<string, string>): Promise<string> {
  const elements = new Map<string, { innerHTML: string }>()
  const element = () => ({
    innerHTML: '',
    classList: { add() {}, remove() {}, toggle() {} },
    insertAdjacentHTML(_where: string, html: string) { this.innerHTML += html },
  })
  runInNewContext(script, {
    AbortSignal,
    setInterval() {},
    localStorage: { getItem: () => null },
    document: {
      getElementById(id: string) {
        if (id === 'empty-msg') return null
        if (!elements.has(id)) elements.set(id, element())
        return elements.get(id)
      },
    },
    fetch: async (path: string) => ({ ok: true, status: 200, json: async () => JSON.parse(answers[path.split('?')[0]]) }),
  })
  await new Promise(resolve => setTimeout(resolve, 20))
  return ['pending-list', 'history-body', 'identity-body'].map(id => elements.get(id)?.innerHTML ?? '').join('\n')
}

const everythingIs = (text: string) => drawn({
  '/api/pending': JSON.stringify([callWith(text)]),
  '/api/history': JSON.stringify([callWith(text)]),
  '/api/agent-identity': JSON.stringify({
    mode: 'warn', keys: [], failures: [{ at: text, agent: text, reason: text, keyid: text, refused: true }],
  }),
})

test('no text from an agent or from the database becomes part of the page or of its script', async () => {
  const harmless = await everythingIs('VALUE')
  assert.ok(harmless.split('VALUE').length > 20)
  // The browser turns &#39; back into a quote before it runs an onclick, so escaping is no help there.
  const handlers = [...harmless.matchAll(/\son\w+="([^"]*)"/g)].map(match => match[1])
  assert.equal(handlers.length, 5)
  assert.ok(!handlers.join().includes('VALUE'), 'a value is written into a script')

  const hostile = `');alert(1)//"><img src=x onerror=alert(1)>&#39;\${1}`
  const escaped = `&#39;);alert(1)//&quot;&gt;&lt;img src=x onerror=alert(1)&gt;&amp;#39;\${1}`
  assert.equal((await everythingIs(hostile)).replaceAll(escaped, 'VALUE'), harmless)
})

test('Approve is off for a call that was sent under your own name, and the page says why', async () => {
  const card = (own_call: boolean) => drawn({
    '/api/pending': JSON.stringify([{ ...callWith('x'), problem: null, own_call }]),
    '/api/history': '[]',
    '/api/agent-identity': '{"mode": "off", "keys": [], "failures": []}',
  })
  for (const own of [true, false]) {
    const page = await card(own)
    assert.equal(/<button onclick="approve\(idOf\(this\)\)" (disabled)?/.exec(page)![1] === 'disabled', own)
    assert.equal(page.includes('sent under your own name'), own)
  }
})

test('the numbers are the ones the server wrote, not the ones JavaScript reads', async () => {
  const call = JSON.stringify({ ...callWith('x'), shown: { ...callWith('x').shown, arguments: '{"to": 90071992547409931}' } })
  const page = await drawn({
    '/api/pending': `[${call.replace('"raw_arguments":{"x":"x"}', '"raw_arguments":{"to":90071992547409931}')}]`,
    '/api/history': '[]',
    '/api/agent-identity': '{"mode": "off", "keys": [], "failures": []}',
  })
  assert.ok(page.includes('90071992547409931') && !page.includes('90071992547409940'))
})
