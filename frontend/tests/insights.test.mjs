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

test('数量一致但均价不符、未知费用和非终态均不能对平', async () => {
  const {compareLocalFills} = await import('../src/views/admin/insights/fills.ts')
  const local = {...order, filled:'10', fee:'-0.01', state:'canceled'}
  const trade = {...a, currency:'USDT', size:'0.3'}
  const result = compareLocalFills([trade,trade],local)
  assert.equal(result.status,'equal')
  assert.equal(result.details.length,1)
  const wrongPrice = compareLocalFills([trade],{...local,filled:'10.001'})
  assert.equal(wrongPrice.status,'different')
  assert.equal(wrongPrice.checks.average.delta,'-0.001')
  assert.equal(compareLocalFills([trade],{...local,fee:'0'}).status,'unknown')
  assert.equal(compareLocalFills([trade],{...local,state:'live'}).status,'unknown')
  assert.equal(compareLocalFills([a,b],{...local,filled:'12'}).checks.fee.status,'unknown')
})

test('审批状态与冲突提示使用独立的双语文案，批准需要针对当前方案输入密码', () => {
  for (const lang of ['zh', 'en']) {
    const locale = readFileSync(resolve(import.meta.dirname, '../src/locales', lang, 'admin/insights.ts'), 'utf8')
    for (const key of ['repair_state_pending', 'repair_pending', 'repair_state_applied', 'repair_state_expired', 'repair_state_rejected']) {
      assert.equal(locale.split(key + ':').length, 2)
    }
  }
  const src = readFileSync(resolve(import.meta.dirname, '../src/views/admin/insights/RepairQueue.vue'), 'utf8')
  assert.match(src, /selected.value !== row.id \|\| !password.value/)
  assert.match(src, /type="password"/)
  assert.match(src, /auth.isSuperadmin && row.state==='pending'/)
})

test('风险提示允许单人审批，限额修改和解除熔断均要求密码', () => {
  const base = resolve(import.meta.dirname, '../src/views/admin/insights')
  const queue = readFileSync(resolve(base, 'RepairQueue.vue'), 'utf8')
  assert.doesNotMatch(queue, /awaiting_other|repair_independent/)
  assert.match(queue, /v-if="row.policy".*selected=row.id/)
  const risk = readFileSync(resolve(base, 'RiskConsole.vue'), 'utf8')
  assert.match(risk, /revision:data.value.revision/)
  assert.match(risk, /admin_password:password.value/)
  assert.match(risk, /auth.isSuperadmin/)
})

test('风险预览区分手续费刚好用完、超额和保存后立即熔断', async () => {
  const {impact, changedLimits, maxima} = await import('../src/views/admin/insights/risk.ts')
  const data = {limits:maxima, streak:2, stopped:null, usage:{count:4, fee:'5.000000000000000001'}}
  const draft = {...maxima, daily_fee:5, failures:2, daily_count:4}
  assert.deepEqual(impact(data,draft), ['riskWillStop','riskCountFull','riskFeeOver'])
  assert.deepEqual(changedLimits(maxima,draft), ['daily_count','daily_fee','failures'])
  data.usage.fee = '5.000'
  assert.deepEqual(impact(data,draft), ['riskWillStop','riskCountFull','riskFeeZero'])
  data.usage.fee = '4.999999999999999999'
  assert.deepEqual(impact(data,maxima), [])
})
