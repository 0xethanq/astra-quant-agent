/** K 线样式生成函数（canvas 不解析 var()，颜色经由 tok() 读取 --chart-* 计算值） */

/** 图表网格/蜡烛/指标线的配色与形态，随明暗主题切换 */
export function chartStyles(
  mobile: boolean,
  tok: (name: string) => string,
): any {
  const mono = tok('--ds-font-mono')
  const sans = tok('--ds-font-body')
  const muted = tok('--ink-2')
  return {
    grid: {
      show: true,
      horizontal: {
        show: true,
        size: 1,
        color: tok('--chart-grid'),
        style: 'solid',
      },
      vertical: {
        show: false, // 隐藏垂直杂乱网格
      },
    },
    candle: {
      type: 'candle_solid',
      margin: {
        top: 72,
        bottom: 16,
      },
      bar: {
        upColor: tok('--up'),
        downColor: tok('--down'),
        noChangeColor: tok('--ink-3'),
        upBorderColor: tok('--up'),
        downBorderColor: tok('--down'),
        noChangeBorderColor: tok('--ink-3'),
        upWickColor: tok('--up'),
        downWickColor: tok('--down'),
        noChangeWickColor: tok('--ink-3'),
      },
      priceMark: {
        show: true,
        high: {
          show: false,
          color: tok('--ink-2'),
          textOffset: 4,
          textSize: 10,
        },
        low: {
          show: false,
          color: tok('--ink-2'),
          textOffset: 4,
          textSize: 10,
        },
        last: {
          show: true,
          upColor: tok('--up'),
          downColor: tok('--down'),
          noChangeColor: tok('--ink-3'),
          line: {
            show: true,
            style: 'dashed',
            dashedValue: [4, 4],
            size: 1,
          },
          text: {
            show: true,
            family: mono,
            size: 11,
            paddingLeft: 4,
            paddingTop: 2,
            paddingRight: 4,
            paddingBottom: 2,
            color: tok('--ink-1'),
          },
        },
      },
      tooltip: {
        showRule: mobile ? 'follow_cross' : 'always',
        showType: 'standard',
        title: { family: sans, color: muted, size: 13, weight: '500' },
        legend: { family: sans, color: muted, size: 12 },
      },
    },
    indicator: {
      tooltip: {
        showRule: 'always',
        showType: 'standard',
        title: { family: sans, color: muted },
        legend: { family: mono, color: muted },
      },
      ohlc: {
        upColor: tok('--up'),
        downColor: tok('--down'),
        noChangeColor: tok('--ink-3'),
      },
      lines: [
        { style: 'solid', smooth: false, size: 1.5, color: tok('--chart-ma') }, // MA5 / 黄
        { style: 'solid', smooth: false, size: 1.5, color: tok('--chart-ema') }, // MA10 / 蓝
        { style: 'solid', smooth: false, size: 1.5, color: tok('--chart-kdj') }, // MA20 / 紫
        { style: 'solid', smooth: false, size: 1.5, color: tok('--down') },
        { style: 'solid', smooth: false, size: 1.5, color: tok('--up') },
      ],
      lastValueMark: {
        show: true,
        text: {
          show: true,
          family: mono,
          size: 10,
          paddingLeft: 3,
          paddingTop: 1,
          paddingRight: 3,
          paddingBottom: 1,
          color: tok('--ink-1'),
        },
      },
    },
    xAxis: {
      show: true,
      size: 'auto',
      axisLine: {
        show: true,
        color: tok('--surface-3'),
        size: 1,
      },
      tickText: {
        show: true,
        color: tok('--ink-3'),
        family: mono,
        size: 10,
      },
      tickLine: {
        show: true,
        size: 1,
        length: 3,
        color: tok('--surface-3'),
      },
    },
    yAxis: {
      show: true,
      size: 'auto',
      position: 'right',
      type: 'normal',
      inside: false,
      gap: {
        top: 0.08,
        bottom: 0.08,
      },
      axisLine: {
        show: true,
        color: tok('--surface-3'),
        size: 1,
      },
      tickText: {
        show: true,
        color: tok('--ink-2'),
        family: mono,
        size: 11,
      },
      tickLine: {
        show: false,
      },
    },
    separator: {
      size: 1,
      color: tok('--surface-3'),
      fill: true,
      activeBackgroundColor: tok('--chart-grid-active'),
    },
    crosshair: {
      show: true,
      horizontal: {
        show: true,
        line: {
          style: 'dashed',
          dashedValue: [4, 4],
          size: 1,
          color: tok('--ink-3'),
        },
        text: {
          show: true,
          color: tok('--ink-1'),
          size: 11,
          family: mono,
          backgroundColor: tok('--chart-crosshair-h'),
        },
      },
      vertical: {
        show: true,
        line: {
          style: 'dashed',
          dashedValue: [4, 4],
          size: 1,
          color: tok('--ink-3'),
        },
        text: {
          show: true,
          color: tok('--ink-1'),
          size: 10,
          family: mono,
          backgroundColor: tok('--chart-crosshair-v'),
        },
      },
    },
  }
}
