# OCTOP 专用测试

本目录覆盖专用专家在真实 LangChain、Deepagents 和 OCTOP 运行时中的行为。测试使用受控模型和工具回执，验证工具可见性、调用预算、成功与失败反馈、usage 和任务配置。股票后端测试在仓库根目录的 `tests/` 中。

在 Linux 的仓库根目录使用已审核的 OCTOP 镜像运行，源码只读挂载，容器网络关闭。

```bash
docker run --rm --network none --entrypoint python \
  -v "$PWD:/review:ro" -w /review \
  ghcr.io/tencentcloud/octop:1.0.2 \
  -B -m unittest discover -s tests_octop -v
```

| 核对对象 | 验证内容 |
| --- | --- |
| 研判 | 三个工具、当轮 slot 和落库报告编号。图节点预算 768，允许 20 次模型调用，第 21 次被拦截。 |
| ETF 维护 | 四个工具，分别为维护 prepare/status、官方核验 context/submit。第 25 次模型调用被拦截，`SUCCEEDED` 或 `PARTIAL` 须来自当前任务的终态回执。 |
| 集成边界 | 大结果保留、失败与用量回执、QQ 日常模板、原生 cron 配置及隔离。MCP 使用共享 Docker 网络的内网别名 `stock-v4-backend.internal`。 |

[兼容覆盖工具](../tools/prepare_octop_native_patch.py) 根据镜像 ID 和源文件摘要生成补丁、原件备份及 manifest。传入 manager 和 delivery 两份源文件可生成完整挂载，目标路径和摘要见 manifest。[本地配置工具](../tools/octop_native_local.py) 在原 OCTOP 已停止的一次性容器中，核对 5 分钟内的停机证明、挂载文件摘要、配置包和 MCP 工具集。配置过程暂停调度，默认建立禁用任务。模型配置和启用时序见 [OCTOP 原生研判](../docs/octop-native-automation.md)。
