import { useEffect, useState } from 'react';
import { apiGet, apiPost } from '../api/client';

type Provider = {
  id: string;
  label: string;
  description: string;
  model: string;
};

type TestResult = { provider: string; ok: boolean; duration_ms: number };

export function ConfigPage() {
  const [providers, setProviders] = useState<Provider[]>([]);
  const [results, setResults] = useState<Record<string, TestResult | null>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [loadError, setLoadError] = useState('');

  async function load() {
    setLoadError('');
    try {
      setProviders(await apiGet<Provider[]>('/api/config/providers'));
    } catch (error) {
      setProviders([]);
      setLoadError(error instanceof Error ? error.message : '无法加载连通性测试');
    }
  }

  useEffect(() => { void load(); }, []);

  async function test(provider: Provider) {
    setBusy(provider.id);
    setResults(current => ({ ...current, [provider.id]: null }));
    setErrors(current => ({ ...current, [provider.id]: '' }));
    try {
      const result = await apiPost<TestResult>(
        `/api/config/providers/${encodeURIComponent(provider.id)}/test`, {},
      );
      setResults(current => ({ ...current, [provider.id]: result }));
    } catch (error) {
      setErrors(current => ({
        ...current,
        [provider.id]: error instanceof Error ? error.message : '连通性测试失败',
      }));
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="stack">
      <section className="panel page-panel config-page">
        <div className="config-heading">
          <div>
            <h2>服务连通性</h2>
            <p>对话、算法、图片识别及摘要统一使用 Magpie 的 group/artetabot 路由组。</p>
            <p>模型、供应商密钥与回退顺序在 Magpie 管理。生图继续使用独立服务。</p>
          </div>
          <button disabled={busy !== null} onClick={() => { void load(); }}>刷新</button>
        </div>
        {loadError && <p role="alert" className="status-error">{loadError}</p>}
        <div className="provider-grid">
          {providers.map(provider => (
            <section className="provider-card" key={provider.id}>
              <h3>{provider.label}</h3>
              <p>{provider.description}</p>
              {provider.model && <code>{provider.model}</code>}
              <div className="provider-actions">
                <button disabled={busy !== null} onClick={() => { void test(provider); }}>
                  {busy === provider.id ? '测试中…' : '测试连通性'}
                </button>
              </div>
              <div aria-live="polite">
                {results[provider.id] && (
                  <p className="provider-note">连接成功 · {results[provider.id]?.duration_ms} ms</p>
                )}
                {errors[provider.id] && <p role="alert" className="status-error">{errors[provider.id]}</p>}
              </div>
            </section>
          ))}
        </div>
      </section>
    </div>
  );
}
