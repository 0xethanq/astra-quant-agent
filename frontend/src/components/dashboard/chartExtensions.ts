import type { KLineData } from 'klinecharts'
import { fmtDate } from '../../utils/format'

type KLineChartsModule = typeof import('klinecharts')
let klineModulePromise: Promise<KLineChartsModule> | null = null

export const GHOST_CANDLES = [
  { wickTop: 54, wickH: 22, bodyTop: 58, bodyH: 11, up: false },
  { wickTop: 48, wickH: 24, bodyTop: 52, bodyH: 14, up: true },
  { wickTop: 44, wickH: 20, bodyTop: 48, bodyH: 10, up: true },
  { wickTop: 46, wickH: 26, bodyTop: 50, bodyH: 15, up: false },
  { wickTop: 51, wickH: 23, bodyTop: 55, bodyH: 12, up: false },
  { wickTop: 47, wickH: 25, bodyTop: 51, bodyH: 14, up: true },
  { wickTop: 40, wickH: 26, bodyTop: 44, bodyH: 16, up: true },
  { wickTop: 36, wickH: 22, bodyTop: 40, bodyH: 11, up: true },
  { wickTop: 38, wickH: 24, bodyTop: 42, bodyH: 13, up: false },
  { wickTop: 42, wickH: 21, bodyTop: 45, bodyH: 11, up: false },
  { wickTop: 37, wickH: 25, bodyTop: 41, bodyH: 14, up: true },
  { wickTop: 31, wickH: 27, bodyTop: 35, bodyH: 17, up: true },
  { wickTop: 28, wickH: 22, bodyTop: 32, bodyH: 12, up: true },
  { wickTop: 30, wickH: 24, bodyTop: 34, bodyH: 13, up: false },
  { wickTop: 26, wickH: 25, bodyTop: 30, bodyH: 15, up: true },
  { wickTop: 22, wickH: 24, bodyTop: 26, bodyH: 13, up: true },
]

let extensionsRegistered = false

export function loadKLineCharts(): Promise<KLineChartsModule> {
  if (!klineModulePromise) {
    klineModulePromise = import('klinecharts').then((mod) => {
      registerChartExtensions(mod)
      return mod
    })
  }
  return klineModulePromise
}

export function registerChartExtensions(mod: Pick<KLineChartsModule, 'registerIndicator' | 'registerOverlay'>): void {
  if (extensionsRegistered) return
  extensionsRegistered = true

  mod.registerOverlay({
    name: 'priceLine',
    totalStep: 2,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: true,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const y = coordinates[0]?.y ?? 0
      const lineStyle = overlay.styles?.line || {}
      const textStyle = overlay.styles?.text || {}
      const label = String(overlay.extendData || '')

      let strokeColor = lineStyle.color || '#10B981'
      let strokeStyle = lineStyle.style || 'solid'
      let strokeDashed = lineStyle.dashedValue || [6, 4]
      let badgeBg = textStyle.backgroundColor || strokeColor
      let displayBadge = label

      const isEntry = label.includes('入场') || label.includes('Entry')
      const isTp = label.includes('TP') || label.includes('止盈')
      const isTp2 = label.includes('TP2')
      const isSl =
        label.includes('SL') ||
        label.includes('止损') ||
        label.includes('锁利') ||
        label.includes('保本') ||
        label.includes('Lock') ||
        label.includes('Breakeven')
      const isLock =
        isSl &&
        (label.includes('锁利') ||
          label.includes('保本') ||
          label.includes('Lock') ||
          label.includes('Breakeven'))

      let textBaseline: 'top' | 'bottom' | 'middle' = 'middle'
      let textYOffset = 0
      const isLight =
        typeof document !== 'undefined' && document.documentElement.getAttribute('data-theme') === 'light'

      if (isEntry) {
        strokeColor = isLight ? '#0369a1' : '#0284C7'
        strokeStyle = 'solid'
        badgeBg = isLight ? '#0369a1' : '#0284C7'
        displayBadge = label.replace(/^[▲▼⚡🛑🔒🎯\s]+/, '')
        textBaseline = 'bottom'
        textYOffset = -3
      } else if (isTp) {
        strokeColor = isLight ? '#059669' : '#10B981'
        strokeStyle = 'dashed'
        strokeDashed = [6, 4]
        badgeBg = isLight ? '#047857' : '#059669'
        displayBadge = label.replace(/^[▲▼🎯\s]+/, '')
        textBaseline = 'bottom'
        textYOffset = -3
      } else if (isSl) {
        const lockColor = isLight ? '#059669' : '#10B981'
        const lossColor = isLight ? '#be123c' : '#F43F5E'
        strokeColor = isLock ? lockColor : lossColor
        strokeStyle = 'dashed'
        strokeDashed = isLock ? [6, 4] : [5, 3]
        badgeBg = isLock ? (isLight ? '#047857' : '#059669') : isLight ? '#9f1239' : '#BE123C'
        displayBadge = label.replace(/^[▲▼🛑🔒\s]+/, '')
        textBaseline = 'top'
        textYOffset = 3
      }

      if (y < 22) {
        textBaseline = 'top'
        textYOffset = 3
      } else if (bounding.height && y > bounding.height - 22) {
        textBaseline = 'bottom'
        textYOffset = -3
      }

      if (y < -20 || (bounding.height > 0 && y > bounding.height + 20)) {
        return []
      }

      const lineCoordinates = [
        { x: 0, y },
        { x: bounding.width, y },
      ]

      let badgeX = Math.max(10, bounding.width - 8)
      if (bounding.width >= 560) {
        if (isEntry) {
          badgeX = Math.max(260, bounding.width - 150)
        } else if (isTp2) {
          badgeX = Math.max(200, bounding.width - 105)
        }
      }

      return [
        {
          type: 'line',
          attrs: {
            coordinates: lineCoordinates,
          },
          styles: {
            style: strokeStyle,
            dashedValue: strokeDashed,
            size: lineStyle.size || 1.3,
            color: strokeColor,
          },
        },
        {
          type: 'text',
          ignoreEvent: true,
          attrs: {
            x: badgeX,
            y: y + textYOffset,
            text: displayBadge,
            align: 'right',
            baseline: textBaseline,
          },
          styles: {
            size: 11,
            family: 'JetBrains Mono, monospace',
            weight: 'bold',
            color: '#FFFFFF',
            backgroundColor: badgeBg,
            paddingLeft: 6,
            paddingRight: 6,
            paddingTop: 2.5,
            paddingBottom: 2.5,
            borderRadius: 4,
          },
        },
      ]
    },
  })

  mod.registerIndicator({
    name: 'VWAP',
    shortName: 'VWAP',
    series: 'price',
    precision: 2,
    figures: [{ key: 'vwap', title: '', type: 'line' }],
    styles: {
      lines: [{ style: 'solid', smooth: false, size: 1.5, color: '#06B6D4' }],
    },
    calc: (dataList: KLineData[]) => {
      let cumTypicalVol = 0
      let cumVol = 0
      let lastDay = ''

      return dataList.map((kLine) => {
        const day = fmtDate(kLine.timestamp, 'UTC')
        if (lastDay !== '' && day !== lastDay) {
          cumTypicalVol = 0
          cumVol = 0
        }
        lastDay = day

        const typicalPrice = (kLine.high + kLine.low + kLine.close) / 3
        const vol = Number(kLine.volume || 0)
        cumTypicalVol += typicalPrice * vol
        cumVol += vol

        return {
          vwap: cumVol > 0 ? cumTypicalVol / cumVol : typicalPrice,
        }
      })
    },
  })
}
