/** 导航与页面标题文案（中文）—— 前台 5 tab + 后台 AI-First 2 组 6 项，与路由一一对应 */
export const zhNav = {
  tabs: {
    matrix: '实盘看板',
    radar: 'AI 决策',
    news: '市场快讯',
    evolution: '策略复盘',
    ledger: '交易台账',
  },
  actions: {
    console: '后台管理',
    docs: '系统文档',
    about: '关于',
    theme: '主题',
    language: '语言',
    settings: '设置',
    backToScreen: '返回大屏',
    logout: '退出登录',
    promptPeek: '当前提示词',
  },
  groups: {
    command: '策略控制',
    platform: '系统管理',
  },
  admin: {
    agent: 'AI 助手',
    strategy: '策略配置',
    decisions: '系统日志',
    security: '账户与应急',
    llm: '模型连接',
    notify: '通知渠道',
    adminsys: '系统账号',
    audit: '操作审计',
    backup: '系统管理',
  },
  seo: {
    home: {
      title: 'AstraQuant | {venue} 永续合约 AI 量化交易终端',
      description: 'AstraQuant 是自托管的 {venue} 永续合约 AI 量化交易终端。查看行情、持仓和模型决策，在后台管理模拟盘与实盘共用的风控参数。',
    },
    factors: {
      title: 'AI 决策 | AstraQuant',
      description: 'AstraQuant 多智能体 AI 投委会决策面板：趋势、动能与量化模型协同裁决与 28+ 量化因子雷达。',
    },
    news: {
      title: '市场快讯 | AstraQuant',
      description: 'AstraQuant 7x24 加密市场快讯与宏观日历：BTC/ETH 突发催化、宏观快讯与多空持仓情绪实时聚合。',
    },
    lab: {
      title: '策略复盘 | AstraQuant',
      description: 'AstraQuant 量化策略复盘实验室：多周期回放、滑点与手续费归因分析、胜率统计与 AI 参数自演化提案。',
    },
    history: {
      title: '交易台账 | AstraQuant',
      description: 'AstraQuant 历史交易台账：逐笔成交明细、资金费率与手续费拆解、日度净值曲线与分币种绩效归因。',
    },
    docs: {
      title: 'AstraQuant 部署与使用文档 | {venue} 量化交易',
      description: '了解如何部署 AstraQuant、连接 {venue} 模拟盘或实盘、配置风控参数，并通过后台 AI 助手预览、审批和回滚策略变更。',
    },
  },
};
