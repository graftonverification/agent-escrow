import assert from 'node:assert/strict'
import { test } from 'node:test'
import { canApprove, commandFor, stillSelected, type KeyPress } from './keys'

const press = (key: string, more: Partial<KeyPress> = {}): KeyPress => ({
  key, ctrlKey: false, metaKey: false, altKey: false, repeat: false, target: { tagName: 'BODY' }, ...more,
})
const calls = (...ids: string[]) => ids.map(id => ({ id }))
const waiting = calls('act_1', 'act_2', 'act_3')

test('J approves and K rejects the selected call', () => {
  assert.deepEqual(commandFor(press('j'), waiting, 'act_2'), { kind: 'approve', id: 'act_2' })
  assert.deepEqual(commandFor(press('J'), waiting, 'act_2'), { kind: 'approve', id: 'act_2' })
  assert.deepEqual(commandFor(press('k'), waiting, 'act_2'), { kind: 'reject', id: 'act_2' })
})

test('J and K do nothing while no call is selected', () => {
  assert.equal(commandFor(press('j'), waiting, null), null)
  assert.equal(commandFor(press('k'), waiting, null), null)
})

test('a call that disappears takes the selection with it', () => {
  // act_2 timed out: act_3 is in its place now, and nobody selected act_3.
  assert.equal(stillSelected('act_2', calls('act_1', 'act_3')), null)
  assert.equal(commandFor(press('j'), calls('act_1', 'act_3'), 'act_2'), null)
})

test('a call above the selected one disappears: the selection stays on its call', () => {
  assert.deepEqual(commandFor(press('j'), calls('act_2', 'act_3'), 'act_2'), { kind: 'approve', id: 'act_2' })
})

test('J does not approve a call whose button is off', () => {
  assert.equal(canApprove({ shown: { arguments: '{}' }, problem: null }), true)
  assert.equal(canApprove({ shown: { arguments: '{}' }, problem: 'the call was changed after it was held' }), false)
  assert.equal(canApprove({}), false)   // an older proxy does not say what would be sent
  assert.equal(canApprove({ shown: { arguments: '{}' }, own_call: false }), true)
  assert.equal(canApprove({ shown: { arguments: '{}' }, own_call: true }), false)   // nobody approves their own
  const marked = [{ id: 'act_1' }, { id: 'act_2', blocked: true }]
  assert.equal(commandFor(press('j'), marked, 'act_2'), null)
  assert.deepEqual(commandFor(press('k'), marked, 'act_2'), { kind: 'reject', id: 'act_2' })
  assert.deepEqual(commandFor(press('j'), marked, 'act_1'), { kind: 'approve', id: 'act_1' })
})

test('shortcuts of the browser are left alone', () => {
  for (const key of ['j', 'k', 'ArrowDown']) {
    for (const modifier of ['ctrlKey', 'metaKey', 'altKey']) {
      assert.equal(commandFor(press(key, { [modifier]: true }), waiting, 'act_1'), null)
    }
  }
})

test('a key that is held down decides nothing', () => {
  assert.equal(commandFor(press('j', { repeat: true }), waiting, 'act_1'), null)
  assert.equal(commandFor(press('k', { repeat: true }), waiting, 'act_1'), null)
})

test('typing and choosing from a list decide nothing', () => {
  for (const target of [
    { tagName: 'INPUT' }, { tagName: 'TEXTAREA' }, { tagName: 'SELECT' }, { tagName: 'DIV', isContentEditable: true },
  ]) {
    for (const key of ['j', 'k', 'ArrowDown', 'Escape']) {
      assert.equal(commandFor(press(key, { target }), waiting, 'act_1'), null)
    }
  }
})

test('the arrows move through the list and stop at its ends', () => {
  const select = (key: string, from: string | null) => commandFor(press(key), waiting, from)
  assert.deepEqual(select('ArrowDown', null), { kind: 'select', id: 'act_1' })
  assert.deepEqual(select('ArrowUp', null), { kind: 'select', id: 'act_3' })
  assert.deepEqual(select('ArrowDown', 'act_1'), { kind: 'select', id: 'act_2' })
  assert.deepEqual(select('ArrowDown', 'act_3'), { kind: 'select', id: 'act_3' })
  assert.deepEqual(select('ArrowUp', 'act_1'), { kind: 'select', id: 'act_1' })
  assert.equal(commandFor(press('ArrowDown'), [], null), null)
})

test('Escape closes the rejection form, and other keys do nothing', () => {
  assert.deepEqual(commandFor(press('Escape'), [], null), { kind: 'cancel' })
  assert.equal(commandFor(press('x'), waiting, 'act_1'), null)
})
