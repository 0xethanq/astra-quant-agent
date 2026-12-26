import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const chart = readFileSync(new URL('../src/components/dashboard/ChartWorkstation.vue', import.meta.url), 'utf8');
const desk = readFileSync(new URL('../src/views/dashboard/MatrixView.vue', import.meta.url), 'utf8');

test('returning to overview lets the panel shrink independently of the K-line canvas', () => {
  const container = chart.match(/<div\s+ref="chartContainer"[^>]*>/)?.[0];
  assert.ok(container);
  assert.match(container, /contain:\s*size/);
  assert.match(desk, /\.focus-chart\s*\{\s*min-height:/);
});

test('snapshot keeps the chart instance while suspending its polling and scroll lock', () => {
  assert.match(desk, /<KeepAlive>\s*<ChartWorkstation\s+v-if="mode !== 'snapshot'"/);
  assert.match(chart, /onDeactivated\(pauseChart\)/);
  assert.match(chart, /onActivated\(resumeChart\)/);
  assert.match(chart, /function pauseChart\(\)[^}]*isFullscreen.value = false[^}]*cancelLoad\(\)[^}]*clearInterval\(timer\)/);
  assert.match(chart, /onBeforeUnmount\([\s\S]*disposeKLineChart\(chartContainer.value\)/);
});

test('only one fetch path owns candle updates and late responses cannot overwrite a new series', () => {
  assert.equal(chart.match(/await fetchCandles\(/g)?.length, 1);
  assert.match(chart, /await fetchCandles\([\s\S]*?if \(request.signal.aborted \|\| !klineChart\) return[\s\S]*?candles.value = raw/);
  assert.match(chart, /function clearSeries\(\) \{\s*cancelLoad\(\)/);
  assert.doesNotMatch(chart, /_chartStore|\._addData/);
});
