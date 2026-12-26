import test from 'node:test'
import assert from 'node:assert/strict'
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
