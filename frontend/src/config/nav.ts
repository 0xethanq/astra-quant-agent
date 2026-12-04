/**
 * 导航元数据单一来源：前台 tab / 后台侧栏分组 / 命令面板共用。
 * path 与后端钉扎路由严格一致（/ /trading /factors /news /lab /history /docs /admin/*）。
 */
import type { Component } from 'vue';
import {
  LayoutDashboard,
  BrainCircuit,
  Newspaper,
  Dna,
  ReceiptText,
  Bot,
  SlidersHorizontal,
  Terminal,
  KeyRound,
  Cpu,
  BellRing,
  DatabaseBackup,
} from 'lucide-vue-next';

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
  { key: 'trading', labelKey: 'nav.tabs.matrix', path: '/', icon: LayoutDashboard, alias: 'matrix trading 实盘' },
  { key: 'factors', labelKey: 'nav.tabs.radar', path: '/factors', icon: BrainCircuit, alias: 'radar factors ai 推演' },
  { key: 'news', labelKey: 'nav.tabs.news', path: '/news', icon: Newspaper, alias: 'news sentiment 舆情' },
  { key: 'lab', labelKey: 'nav.tabs.evolution', path: '/lab', icon: Dna, alias: 'lab evolution 进化' },
  { key: 'history', labelKey: 'nav.tabs.ledger', path: '/history', icon: ReceiptText, alias: 'ledger history 台账' },
];

/** 后台侧栏导航分组（项数需与命名路由双向一致） */
export const adminGroups: { key: string; labelKey: string; items: NavItem[] }[] = [
  {
    key: 'command',
    labelKey: 'nav.groups.command',
    items: [
      {
        key: 'admin-agent',
        labelKey: 'nav.admin.agent',
        path: '/admin/agent',
        icon: Bot,
        alias: 'agent copilot overview risk prompt council evolution gateway 指挥台 总览 风控 提示词 委员会 自进化 网关',
        component: 'AgentConsolePage',
      },
      {
        key: 'admin-strategy',
        labelKey: 'nav.admin.strategy',
        path: '/admin/strategy',
        icon: SlidersHorizontal,
        alias: 'strategy risk council prompt evolution schedule pause jobs 策略 风控 投委会 提示词 自进化 时段 暂停 定时任务',
        component: 'StrategyCenterPage',
      },
      {
        key: 'admin-decisions',
        labelKey: 'nav.admin.decisions',
        path: '/admin/decisions',
        icon: Terminal,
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
        key: 'admin-security',
        labelKey: 'nav.admin.security',
        path: '/admin/security',
        icon: KeyRound,
        alias: 'account okx symbols capital emergency 账户 应急 平仓 标的池 接入 本金',
        component: 'SecurityPage',
      },
      {
        key: 'admin-llm',
        labelKey: 'nav.admin.llm',
        path: '/admin/llm',
        icon: Cpu,
        alias: 'llm provider model 模型 供应商',
        component: 'LlmPage',
      },
      {
        key: 'admin-notify',
        labelKey: 'nav.admin.notify',
        path: '/admin/notify',
        icon: BellRing,
        alias: 'notify qq telegram 通知 channel plugin 渠道',
        component: 'NotifyPage',
      },
      {
        key: 'admin-backup',
        labelKey: 'nav.admin.backup',
        path: '/admin/backup',
        icon: DatabaseBackup,
        alias: 'backup restore 备份 adminsys accounts 账号 改密 policy snapshot 回滚 version update 版本 更新 关于',
        component: 'BackupPage',
      },
    ],
  },
];

export const allAdminItems = adminGroups.flatMap((g) => g.items);
