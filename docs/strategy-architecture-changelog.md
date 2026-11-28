# 策略与架构变更记录

## 2026-11-28 · QMT 隔离演练

新增可选执行分派、事务 outbox、Windows 演练执行器、SFTP 和回执对账。生产模拟路径沿用原配置。版本基线、历史来源、测试结果和待验项目见[开发记录](qmt-development-log.md)。

按日期从新到旧追踪策略版本、架构演进和验证进度。维护规则见 [CLAUDE.md](../CLAUDE.md#策略与架构变更记录)，此前的方案和验收记录见[历史档案](archive/README.md)。

## 2026-11-28 · 建立变更记录

- 项目原有专项说明和历史档案。此次补充了策略、架构说明与代码或配置同步交付的规则，并建立统一的进度记录入口。
- 现行策略从 [Hermes 研判到买卖](hermes-研判到买卖链路.md)、[ETF 代表性](etf-v3.2.md)和 [v2.2 模拟账户](hermes-simulation-v2_2.md)查阅。系统运行从[数据更新与补采](data-updates.md)、[OCTOP 自动化](octop-native-automation.md)和[发布手册](../deploy/README.md)查阅。
- 纳入[现行策略与系统架构](strategy-and-architecture.md)，并与 [v2.2 模拟账户](hermes-simulation-v2_2.md)、[研判到买卖](hermes-研判到买卖链路.md)同步。覆盖 `6abdfc6` 在执行机生效的 `v22-freeze-20261127`，补齐六格 ATR、入场与退出公式、NET 费用及旧周期的规则适用、数据流和测试入口。
- 11 月 28 日从执行机只读核实镜像版本、账户实际参数、五轮发布结果、旧持仓补刷和切换回执。现行修订上线后的真实盘中验收依后续交易日事件记录。[完整策略与验证口径](strategy-and-architecture.md)

### 2026-11-28 · QMT 内置模型交接试验

测试工作树引入 1.25 秒起点轮询、模拟提交边界复核、隔离模型接收凭据及心跳。历史纸面账户的委托语义沿用原配置。调测数据来自 11 月 25 日冻结报告；QMT 普通运行返回 Forbidden FileIO，缺模型凭据路径按过期结算。[当前阶段和执行机记录](hermes_qmt_sftp.md)
