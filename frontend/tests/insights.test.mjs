import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { compareFills } from '../src/views/admin/insights/fills.ts'
const order = {exchange_id:'123', symbol:'BTC', quantity:'0.3'}
const a = {orderId:'123', symbol:'BTC', tradeId:'a', price:'10', size:'0.1', fee:'-0.01', currency:'USD'}
const b = {...a, tradeId:'b', price:'13', size:'0.2', fee:'0.000000000000000001', currency:'BTC'}
test('重复、乱序成交仅计算一次，手续费保留原币种',()=>{
  assert.deepEqual(compareFills([b,a,b],order),{average:'12',quantity:'0.3',matches:true,duplicates:1,count:2,fees:'0.000000000000000001 BTC / -0.01 USD'})
  assert.equal(compareFills([a],order).matches,false)
})
test('拒绝错误订单、冲突成交、浮点金额和不完整数据',()=>{
  for(const diff of [{orderId:'234'}, {symbol:'ETH'}, {price:'11'}, {price:10}, {fee:null}, {size:'0'}])
    assert.throws(()=>compareFills([a,{...a,...diff}],order))
})
test('useInsights 取消过期 GET 请求并在卸载时清理，面板暴露删案例与拉取分笔入口', () => {
  const hookSrc = readFileSync(resolve(import.meta.dirname, '../src/views/admin/insights/useInsights.ts'), 'utf8')
  assert.match(hookSrc, /new AbortController\(\)/)
  assert.match(hookSrc, /onBeforeUnmount\(\(\) => \{\s*abortPendingGet\(\)/)
  assert.match(hookSrc, /reqSeq !== activeGetSeq/)
  const labSrc = readFileSync(resolve(import.meta.dirname, '../src/views/admin/insights/DecisionLab.vue'), 'utf8')
  assert.match(labSrc, /deleteCase/)
  assert.match(labSrc, /data\.available_models/)
  const reportSrc = readFileSync(resolve(import.meta.dirname, '../src/views/admin/insights/ReportPanel.vue'), 'utf8')
  assert.match(reportSrc, /fetchVenueFills/)
  assert.match(reportSrc, /data\.delivery\[0\]\.detail/)
})
