import { h, type FunctionalComponent } from 'vue';

// The solid detail stays legible at 16px and inherits the current navigation state.
function glyph(line: string, detail: string): FunctionalComponent<{ size?: number }> {
  const icon: FunctionalComponent<{ size?: number }> = ({ size = 20 }) =>
    h('svg', {
      width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
      stroke: 'currentColor', 'stroke-width': 1.8, 'stroke-linejoin': 'round',
      'stroke-linecap': 'round', 'aria-hidden': 'true',
    }, [
      h('path', { d: line }),
      h('path', { d: detail, fill: 'currentColor', stroke: 'none' }),
    ]);
  icon.props = ['size'];
  return icon;
}

export const TradingDesk = glyph(
  'M3 4v16h18M7 14l4-5 4 3 6-8',
  'M6 16h2v2H6zm4-4h2v6h-2zm4 2h2v4h-2zm4-5h2v9h-2z',
);
export const SignalDecision = glyph(
  'M3 12h5l5-6h7m-3-3 3 3-3 3M8 12l5 6h4',
  'M16 15.5h5v5h-5zM2 10h4v4H2z',
);
export const MarketWire = glyph(
  'M3 5h14v13a2 2 0 0 0 4 0V9h-1M19 20H6a3 3 0 0 1-3-3V5M7 16h6',
  'M6 8h8v5H6z',
);
export const StrategyReplay = glyph(
  'M4 10a8.5 8.5 0 1 1 1 7M3 5v6h6',
  'M10 8l7 4-7 4z',
);
export const TradeLedger = glyph(
  'M5 3h14v18l-3.5-2-3.5 2-3.5-2L5 21zM8.5 8h3m-3 4h3',
  'M14 7h2v2h-2zm0 4h2v2h-2zm-6 4h8v1.6H8z',
);
export const Manual = glyph('M6 18V5q0-2 2-2h11v14H8a2 2 0 0 0 0 4h11', 'M10 3h5v8l-2.5-2-2.5 2z');
export const ConsoleWindow = glyph('M3 5h18v14H3zM3 10h18', 'M6 12h4v5H6zM12 12h6v2h-6z');
export const Assistant = glyph('M4 17V7q0-3 3-3h11q3 0 3 3v7q0 3-3 3h-8l-6 4z', 'M7 9h2v4H7zm4-2h2v8h-2zm4 2h2v4h-2z');
export const Strategy = glyph('M4 17h4V7h7m-7 5h6v5h3', 'M2 14h5v6H2zM15 4h6v6h-6zm2 11h5v5h-5z');
export const LogStream = glyph('M9 6h12M9 12h8M9 18h10', 'M3 4h3v4H3zm0 6h3v4H3zm0 6h3v4H3z');
export const Account = glyph('M4 8V6l13-3v5M4 8h16v12H4z', 'M14 12h7v4h-7z');
export const Models = glyph('M3 8l9-5 9 5-9 5zM3 13l9 5 9-5', 'M3 16l9 5 9-5v2l-9 5-9-5z');
export const Alerts = glyph('M3 10h5l12-6v15L8 14H3zM8 10v4', 'M5 15h4l2 6H7z');
export const System = glyph('M3 4h18v6H3zM3 14h18v6H3z', 'M6 6h4v2H6zm0 10h4v2H6z');
