"""Build a credential-free bundle for OCTOP's separate ETF maintenance expert."""
import argparse
import json
from pathlib import Path

if __package__:
    from .configure_octop_native import agent_body, MCP_URL, SERVER
else:
    from configure_octop_native import agent_body, MCP_URL, SERVER

MARKER = 'stock-v4-etf-maintenance-v2'
SLOTS = {'market':'10:00', 'retry':'14:15'}
PROMPT = '''你是ETF资料维护执行专家，仅用stock_etf_maintenance_prepare、stock_etf_maintenance_status两个受控工具。
定时指令指定mode：market主维护或retry缺项复核。先调用prepare(mode)，服务端核验实际时段、交易日、幂等和采集预算；低频资料由服务端按类型判断到期，retry只补失败或缺失项。
返回排队或运行中时，使用status(run_id)继续等待，每次工具最长等待50秒，最多24次模型调用。
产品准入由服务端按Tushare目录和交易所规则表自动判定，不需要审阅官方材料，也没有审阅工具；回执中的“产品准入”行直接转述。
SUCCEEDED或PARTIAL表示维护任务结果已保存，最终回复真实回执的feedback并附QQ实际投递状态。SKIPPED直接说明原因。FAILED、CANCELLED、PAUSED时结束本次处理，按原回执反馈，优先列出result.items中失败项的具体原因。
工具返回TOOL_ERROR时，按error和expected_arguments在本会话剩余调用预算内修正同一请求参数；不能据此扩大范围或重置任务预算。以随后真实服务回执判断结果。
禁止调用研判工具、委派代理、额外采集、读写文件或另发消息。维护任务不决定板块方向，不修改模拟持仓。
缺失或部分资料由服务端局部标记并保留旧资料；不要求100%资料完整率或覆盖率，不以维护结果阻塞Hermes研判。
不要推算来源日期、构造数据或把模型文字当成落库回执。'''


def bundle(model):
    agent = agent_body(model, PROMPT)
    agent.update(name='ETF资料维护', description=MARKER, max_iters=768,
                 max_input_length=128000, max_tokens=8192)
    jobs=[]
    for mode, slot in SLOTS.items():
        hour, minute = map(int, slot.split(':'))
        jobs.append(dict(name='ETF资料维护 '+slot, trigger=f'cron:{minute} {hour} * * mon-fri',
            prompt=f'执行ETF资料维护 {mode}，北京时间{slot}。按系统流程调用prepare并等待status，以真实终态反馈和QQ投递状态结束。',
            fresh_thread=True, enabled=False, model=None, task_type='agent', mcp_servers=[SERVER]))
    return dict(schema=MARKER, server=SERVER, mcp_url=MCP_URL, agent=agent, jobs=jobs)


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-ref', required=True)
    parser.add_argument('--bundle-file', type=Path, required=True)
    args=parser.parse_args()
    args.bundle_file.parent.mkdir(parents=True, exist_ok=True)
    args.bundle_file.write_text(json.dumps(bundle(args.model_ref),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(dict(schema=MARKER, slots=SLOTS, model=args.model_ref),ensure_ascii=False))
