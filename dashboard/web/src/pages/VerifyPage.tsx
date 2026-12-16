import { useEffect, useState } from 'react';
import { apiGet, apiPost, getToken } from '../api/client';

const suites = ['core', 'render', 'memory', 'chat', 'commands', 'online', 'all'];

const suiteLabels: Record<string, string> = {
  core: '核心',
  render: '渲染',
  memory: '记忆',
  chat: '对话',
  commands: '指令',
  online: '在线',
  all: '全部'
};

type VerifyStart = { run_id: string; audit_status?: string; warning?: string };
type VerifyRunSummary = { run_id: string; status: string; created_at?: number };
type Report = Record<string, unknown> | null;

export function VerifyPage() {
  const [selectedSuites, setSelectedSuites] = useState<Set<string>>(new Set(['core']));
  const [caseName, setCaseName] = useState('');
  const [online, setOnline] = useState(false);
  const [allowSideEffects, setAllowSideEffects] = useState(false);
  const [lines, setLines] = useState<string[]>([]);
  const [report, setReport] = useState<Report>(null);
  const [reportError, setReportError] = useState('');
  const [running, setRunning] = useState(false);
  const [runId, setRunId] = useState('');
  const [runs, setRuns] = useState<VerifyRunSummary[]>([]);

  useEffect(() => { void loadReport(); }, []);

  async function loadReport(): Promise<boolean> {
    try {
      setReport(await apiGet<Report>('/api/verify/latest-report'));
      setReportError('');
      return true;
    } catch {
      setReportError('最新报告暂时不可用，请检查签名密钥和验证存储状态。');
      return false;
    }
  }

  function toggleSuite(name: string) {
    const next = new Set(selectedSuites);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    setSelectedSuites(next);
  }

  async function start() {
    setRunning(true);
    setLines([]);
    setRunId('');
    setRuns([]);
    const payload = {
      suites: Array.from(selectedSuites),
      cases: caseName.trim() ? [caseName.trim()] : [],
      online,
      allow_side_effects: allowSideEffects
    };
    let acceptedRunId = '';
    try {
      const data = await apiPost<VerifyStart>('/api/verify/runs', payload);
      acceptedRunId = data.run_id;
      setRunId(data.run_id);
      if (data.warning) setLines([data.warning]);
      await streamRun(data.run_id);
      await loadReportAfterStream();
    } catch (error) {
      if (acceptedRunId) {
        setLines(current => [...current, '输出连接中断；任务 ID 已保留，可重新连接。不要重放。']);
        return;
      }
      const status = typeof error === 'object' && error !== null && 'status' in error ? Number(error.status) : 0;
      if (status >= 400 && status < 500) {
        setLines(['验证提交被拒绝 (' + status + ')：' + (error instanceof Error ? error.message : '请求未获准')]);
        return;
      }
      setLines(['提交响应丢失；任务状态未知。列表中的任务不一定属于本次请求，请人工核对后选择，不要自动重放。']);
      await loadRuns();
    } finally {
      setRunning(false);
    }
  }

  async function loadRuns() {
    try {
      setRuns((await apiGet<VerifyRunSummary[]>('/api/verify/runs')) || []);
    } catch {
      setLines(current => [...current, '任务列表暂时不可用，请稍后检查。']);
    }
  }

  async function reconnect() {
    if (!runId || running) return;
    setRunning(true);
    try {
      await streamRun(runId, true);
      await loadReportAfterStream();
    } catch {
      setLines([...lines, '[dashboard] Reconnect failed; the run is still selected. Retry reconnect; do not start another run.']);
    } finally {
      setRunning(false);
    }
  }

  async function loadReportAfterStream() {
    if (!await loadReport()) {
      setLines(current => [...current, '[dashboard] Run output was received, but the latest report could not be loaded.']);
    }
  }

  async function streamRun(runId: string, replaceOutput = false) {
    const response = await fetch(`/api/verify/runs/${runId}/events`, {
      headers: { Authorization: `Bearer ${getToken()}` }
    });
    if (!response.ok || !response.body) {
      throw new Error('输出流不可用');
    }
    if (replaceOutput) setLines([]);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const events = buffer.split('\n\n');
      buffer = events.pop() || '';
      for (const event of events) {
        const line = event.replace(/^data: /, '').trim();
        if (line) setLines(current => [...current, line]);
      }
    }
  }

  return (
    <div className="stack">
      <section className="panel page-panel">
        <h2>功能验证中心</h2>
        <div className="checks">
          {suites.map(name => (
            <label key={name}><input type="checkbox" checked={selectedSuites.has(name)} onChange={() => toggleSuite(name)} /> {suiteLabels[name]}</label>
          ))}
        </div>
        <div className="toolbar">
          <input value={caseName} onChange={event => setCaseName(event.target.value)} placeholder="可选 case 名称" />
          <label><input type="checkbox" checked={online} onChange={event => setOnline(event.target.checked)} /> 在线检查</label>
          <label><input type="checkbox" checked={allowSideEffects} onChange={event => setAllowSideEffects(event.target.checked)} /> 允许副作用</label>
          <button disabled={running} onClick={start}>{running ? '运行中' : '开始验证'}</button>
          <button disabled={running || !runId} onClick={reconnect}>重新连接输出</button>
          <button disabled={running} onClick={loadRuns}>查看已有任务</button>
        </div>
        {runId && <p>任务：{runId}。连接结束或中断后可重新连接；这不会启动新任务。</p>}
        {runs.length > 0 && <ul>{runs.map(run => <li key={run.run_id}>
          {run.run_id}：{run.status} <button disabled={running} onClick={() => {
            if (run.run_id !== runId) setLines([]);
            setRunId(run.run_id);
          }}>选择此任务</button>
        </li>)}</ul>}
      </section>
      <section className="panel page-panel console"><pre>{lines.join('\n') || '暂无运行任务'}</pre></section>
      <section className="panel page-panel"><h2>最新报告</h2><pre>{reportError || (report ? JSON.stringify(report, null, 2) : '未找到报告')}</pre></section>
    </div>
  );
}
