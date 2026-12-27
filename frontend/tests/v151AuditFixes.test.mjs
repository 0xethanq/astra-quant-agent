import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { renderSafeMarkdown } from '../src/utils/markdown.ts'
import { APP_VERSION_RAW, APP_VERSION } from '../src/config/version.ts'

test('release constants and index.html softwareVersion stay aligned', () => {
  assert.match(APP_VERSION_RAW, /^\d+\.\d+\.\d+$/)
  assert.equal(APP_VERSION, 'v' + APP_VERSION_RAW)
  const html = readFileSync(resolve(import.meta.dirname, '../index.html'), 'utf8')
  assert.equal(html.match(/"softwareVersion":\s*"([^"]+)"/)?.[1], APP_VERSION_RAW)
})

test('renderSafeMarkdown neutralizes XSS payloads and preserves URLs containing asterisks', () => {
  const xssPayloads = [
    '<script>alert(1)</script>',
    '<img src=x onerror=alert(1)>',
    '[click](javascript:alert(1))',
    '[click](//evil.example/x)',
    '[click](data:text/html,<script>alert(1)</script>)',
  ]
  for (const payload of xssPayloads) {
    const out = renderSafeMarkdown(payload)
    assert.ok(!out.includes('<script'), `unescaped script tag leaked for ${payload}: ${out}`)
    assert.ok(!out.includes('<img'), `unescaped img tag leaked for ${payload}: ${out}`)
    assert.ok(!out.includes('href="javascript:'), `javascript: href leaked for ${payload}: ${out}`)
    assert.ok(!out.includes('href="data:'), `data: href leaked for ${payload}: ${out}`)
    assert.ok(!out.includes('href="//'), `protocol-relative href leaked for ${payload}: ${out}`)
  }

  const boldUrl = renderSafeMarkdown('[docs](https://example.com/a**b**c) and **real bold**')
  assert.ok(boldUrl.includes('href="https://example.com/a**b**c"'), `URL corrupted: ${boldUrl}`)
  assert.ok(boldUrl.includes('<strong>real bold</strong>'), `bold failed: ${boldUrl}`)
})

test('AgentConsolePage and StrategyRiskTab clean up SSE streams and debounce timers on unmount', () => {
  const agentSrc = readFileSync(resolve(import.meta.dirname, '../src/views/admin/AgentConsolePage.vue'), 'utf8')
  assert.match(agentSrc, /onBeforeUnmount\(\(\)\s*=>\s*\{[\s\S]*?detachLocalStream\(\)/)
  const riskSrc = readFileSync(resolve(import.meta.dirname, '../src/views/admin/strategy/StrategyRiskTab.vue'), 'utf8')
  assert.match(riskSrc, /onBeforeUnmount\(\(\)\s*=>\s*\{[\s\S]*?clearTimeout\(previewTimer\)/)
})

test('LedgerView neutralizes CSV spreadsheet formula prefixes and AboutPage validates external hrefs', () => {
  const ledgerSrc = readFileSync(resolve(import.meta.dirname, '../src/views/dashboard/LedgerView.vue'), 'utf8')
  assert.match(ledgerSrc, /\^\[=\+@\\t\\r\]/)
  const aboutSrc = readFileSync(resolve(import.meta.dirname, '../src/views/admin/AboutPage.vue'), 'utf8')
  assert.match(aboutSrc, /function safeHttpUrl\(/)
  assert.match(aboutSrc, /:href="safeHttpUrl\(ch\.invite_url\)"/)
})
