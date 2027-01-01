/**
 * 导航元数据单一来源：前台 tab / 后台侧栏分组 / 命令面板共用。
 * path 与后端钉扎路由严格一致（/ /decisions /news /review /ledger /docs /admin/*）。
 */
import type { Component } from 'vue';
import {
  TradingDesk,
  SignalDecision,
  MarketWire,
  StrategyReplay,
  TradeLedger,
  Assistant,
  Strategy,
  LogStream,
  Account,
  Models,
  Alerts,
  System,
} from '../components/base/navigationIcons';

export interface NavItem {
  /** 内部 tab/路由标识（不随文案变化） */
  key: string;
  labelKey: string;
  path: string;
  icon: Component;
  /** 命令面板搜索别名（品牌词/旧称/英文） */
  alias?: string;
  /** 该导航项对应的页面组件文件名（不含 .vue），供 AdminLayout 预取与测试校验一致 */
  component?: string;
}

export const publicTabs: NavItem[] = [
  { key: 'home', labelKey: 'nav.tabs.home', path: '/', icon: TradingDesk, alias: 'matrix trading home 实盘' },
  { key: 'decisions', labelKey: 'nav.tabs.decisions', path: '/decisions', icon: SignalDecision, alias: 'radar factors decisions ai 推演' },
  { key: 'news', labelKey: 'nav.tabs.news', path: '/news', icon: MarketWire, alias: 'news sentiment 舆情' },
  { key: 'review', labelKey: 'nav.tabs.review', path: '/review', icon: StrategyReplay, alias: 'lab evolution review 进化 复盘' },
  { key: 'ledger', labelKey: 'nav.tabs.ledger', path: '/ledger', icon: TradeLedger, alias: 'ledger history 台账' },
];

/** 后台侧栏导航分组（项数需与顶级命名路由双向一致） */
export const adminGroups: { key: string; labelKey: string; items: NavItem[] }[] = [
  {
    key: 'command',
    labelKey: 'nav.groups.command',
    items: [
      {
        key: 'admin-agent',
        labelKey: 'nav.admin.agent',
        path: '/admin/agent',
        icon: Assistant,
        alias: 'agent copilot overview risk prompt council evolution gateway 指挥台 总览 风控 提示词 委员会 自进化 网关',
        component: 'AgentConsolePage',
      },
      {
        key: 'admin-strategy',
        labelKey: 'nav.admin.strategy',
        path: '/admin/strategy',
        icon: Strategy,
        alias: 'strategy suite run shadow primary replay backtest factors plaza risk council prompt evolution schedule pause jobs 策略 策略运行 影子 多策略 主跑 切换 套件 市场 回测 历史回测 因子库 套件广场 风控 投委会 提示词 自进化 时段 暂停 定时任务',
        component: 'StrategyCenterPage',
      },
      {
        key: 'admin-logs',
        labelKey: 'nav.admin.logs',
        path: '/admin/logs',
        icon: LogStream,
        alias: 'decisions logs errors audit 系统日志 运行日志 报错 异常 决策 审计 流水',
        component: 'DecisionsPage',
      },
    ],
  },
  {
    key: 'platform',
    labelKey: 'nav.groups.platform',
    items: [
      {
        key: 'admin-account',
        labelKey: 'nav.admin.account',
        path: '/admin/account',
        icon: Account,
        alias: 'account security okx symbols capital emergency 账户 应急 平仓 标的池 接入 本金',
        component: 'SecurityPage',
      },
      {
        key: 'admin-llm',
        labelKey: 'nav.admin.llm',
        path: '/admin/llm',
        icon: Models,
        alias: 'llm provider model 模型 供应商',
        component: 'LlmPage',
      },
      {
        key: 'admin-notify',
        labelKey: 'nav.admin.notify',
        path: '/admin/notify',
        icon: Alerts,
        alias: 'notify qq telegram 通知 channel plugin 渠道',
        component: 'NotifyPage',
      },
      {
        key: 'admin-system',
        labelKey: 'nav.admin.system',
        path: '/admin/system',
        icon: System,
        alias: 'system backup restore 备份 adminsys accounts 账号 改密 policy snapshot 回滚 version update 版本 更新 关于',
        component: 'BackupPage',
      },
    ],
  },
];

export const allAdminItems = adminGroups.flatMap((g) => g.items);
