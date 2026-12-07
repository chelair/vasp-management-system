import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, Collapse, Empty, Input, Modal, Select, Skeleton, Space, Switch, Table, Tag } from 'antd';
import { ReloadOutlined, SafetyCertificateOutlined } from '@ant-design/icons';
import { checkSourceFiles } from '../../api/sourceChecks';
import type { CheckLevel, SourceCheckResult, SourceStage } from '../../api/sourceChecks';
import type { Project } from '../../types';
import './SourceCheckDialog.css';
import PathExclusions from './PathExclusions';

const LEVELS = { PASS: { label: 'PASS · 通过', color: 'success' }, WARN: { label: 'WARN · 需核对', color: 'warning' }, FAIL: { label: 'FAIL · 不一致 / 无效', color: 'error' } };
const PRIORITY: Record<CheckLevel, number> = { FAIL: 0, WARN: 1, PASS: 2 };

export default function SourceCheckDialog({ project, onClose }: { project: Project; onClose: () => void }) {
  const [result, setResult] = useState<SourceCheckResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [keyword, setKeyword] = useState('');
  const [family, setFamily] = useState('all');
  const [attention, setAttention] = useState(true);
  const [page, setPage] = useState(1);
  const [stages, setStages] = useState<Record<string, SourceStage>>({});
  const [exclusions, setExclusions] = useState<string[]>([]);
  const [dirty, setDirty] = useState(false);
  const [stageOpen, setStageOpen] = useState<string[]>([]);
  const generation = useRef(0);

  const run = useCallback(async (declarations: Record<string, SourceStage>, excluded: string[] = []) => {
    const current = ++generation.current;
    setLoading(true);
    setError('');
    try {
      const value = await checkSourceFiles(project.id, declarations, excluded);
      if (current !== generation.current) return;
      setResult(value);
      setDirty(false);
      setPage(1);
    } catch (err) {
      if (current === generation.current) setError(err instanceof Error ? err.message : '源文件检查失败');
    } finally {
      if (current === generation.current) setLoading(false);
    }
  }, [project.id]);

  useEffect(() => {
    void run({});
    return () => { generation.current++; };
  }, [run]);

  const findings = useMemo(() => (result?.findings ?? [])
    .filter(item => (!attention || item.level !== 'PASS') && (family === 'all' || item.family === family) &&
      `${item.title} ${item.parameter ?? ''} ${item.message} ${item.directories.join(' ')} ${item.evidence.map(row => `${row.value} ${row.message ?? ''}`).join(' ')}`.toLowerCase().includes(keyword.toLowerCase()))
    .sort((a, b) => PRIORITY[a.level] - PRIORITY[b.level]), [result, attention, family, keyword]);
  const stageNames = Object.fromEntries((result?.stages ?? []).map(item => [item.value, item.label]));
  const familyOptions = [{ value: 'all', label: '全部规则族' }, ...[...new Set(result?.findings.map(item => item.family) ?? [])].map(value => ({ value, label: value }))];

  return (
    <Modal open title={<Space><SafetyCertificateOutlined />源文件检查 · {project.name}</Space>} width={1100} className="source-check-dialog" onCancel={onClose}
      footer={<Space wrap><Button onClick={onClose}>关闭</Button><Button icon={<ReloadOutlined />} type="primary" loading={loading} onClick={() => void run(stages, exclusions)}>重新检查</Button></Space>}
    >
      <p className="source-check-intro">只读核对本地 INCAR、POSCAR、POTCAR 与 NEB 映像。不修改文件、不连接远端；通过不代表计算已收敛或科学结论已验证。</p>
      {error && <Alert type="error" showIcon message={error} />}
      {result && <PathExclusions scope="check" paths={result.directories.map(row => row.directory)} value={exclusions} disabled={loading}
        onChange={value => { setExclusions(value); setDirty(true); }} />}
      {loading ? <Skeleton active paragraph={{ rows: 9 }} /> : result && (
        <>
          <div className="source-check-summary">
            <span>参与检查<strong>{result.summary.directories}</strong><small>INCAR 已读 {result.summary.readable_incar} · 排除 {result.summary.excluded_directories ?? 0}</small></span>
            {(['FAIL', 'WARN', 'PASS'] as const).map(level => <span key={level} data-level={level}>{LEVELS[level].label}<strong>{result.summary[level]}</strong></span>)}
          </div>
          <p className="source-check-time">检查时间 {result.checked_at.replace('T', ' ')} · {result.version}</p>
          {result.warnings.map(warning => <Alert key={warning} type="warning" showIcon message={warning} />)}
          <Collapse className="source-check-stages" activeKey={stageOpen} onChange={keys => setStageOpen(typeof keys === 'string' ? [keys] : keys)} items={[{ key: 'stages', label: '阶段声明与参数分类', children: <>
            <p>优先使用本次声明、项目/任务元数据，再识别目录名与任务类型。这里的修改只用于本次检查；修改后点击“重新检查”。</p>
            <p>ENCUT、EDIFF、EDIFFG 及可比性标签跨阶段核对；SIGMA 在非频率目录间比较，频率阶段按 0.05 独立校验。IBRION、NSW 等仅校验与阶段匹配。U/J/L 数组按元素种类映射，MAGMOM 按原子及自旋分量核对。</p>
            <Table size="small" rowKey="directory" dataSource={result.directories} pagination={{ pageSize: 6, showSizeChanger: false }} scroll={{ x: 600 }} columns={[
              { title: '目录', dataIndex: 'directory', render: (value, row) => <><code>{value}</code>{row.excluded && <Tag>已排除</Tag>}</> },
              { title: '阶段来源', dataIndex: 'stage_source', width: 120 },
              { title: '阶段', width: 180, render: (_, row) => <Select aria-label={`阶段声明 ${row.directory}`} value={stages[row.directory] ?? row.stage} options={result.stages} style={{ width: '100%' }} onChange={value => { setStages(previous => ({ ...previous, [row.directory]: value })); setDirty(true); }} /> },
            ]} />
          </> }]} />
          {dirty && <Alert type="info" showIcon message="检查范围或阶段声明已调整，重新检查后结果才会更新。" />}
          <div className="source-check-filters">
            <Input allowClear aria-label="搜索检查结果" placeholder="搜索参数、目录或原因" value={keyword} onChange={event => { setKeyword(event.target.value); setPage(1); }} />
            <Select aria-label="检查规则族" value={family} options={familyOptions} onChange={value => { setFamily(value); setPage(1); }} />
            <label><Switch size="small" checked={attention} onChange={value => { setAttention(value); setPage(1); }} aria-label="只看需关注项" />只看需关注项</label>
          </div>
          {!result.directories.length ? <Empty description="此项目还没有登记的计算目录" /> : !findings.length ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={attention ? '没有匹配的需关注项，可关闭筛选查看通过项' : '没有匹配的检查项'} /> : (
            <>
              <Collapse key={`${page}-${family}-${keyword}-${attention}`} className="source-check-findings" items={findings.slice((page - 1) * 10, page * 10).map((item, index) => ({
                key: `${page}-${index}`,
                label: <span className="source-check-finding-title"><Tag color={LEVELS[item.level].color}>{item.level}</Tag><strong>{item.title}</strong><small>{item.family} · {item.directories.length} 个目录</small></span>,
                children: <>
                  <p>{item.message}</p><small className="source-check-rule">规则 {item.rule_id}</small>
                  <Table rowKey={(_, rowIndex) => String(rowIndex)} size="small" dataSource={item.evidence} pagination={item.evidence.length > 6 ? { pageSize: 6, showSizeChanger: false } : false} scroll={{ x: 650 }} columns={[
                    { title: '目录 / 阶段', width: 260, render: (_, row) => <><code>{row.directory}</code><div>{stageNames[row.stage] ?? row.stage}</div></> },
                    { title: '参数值 / 证据', render: (_, row) => <><code className="source-check-value">{String(row.value)}</code>{row.message && row.message !== item.message && <div>{row.message}</div>}</> },
                    { title: '来源文件', width: 260, render: (_, row) => <><code>{row.file ?? '缺少源文件'}</code>{row.sha256 && <small className="source-check-hash" title={row.sha256}>sha256 {row.sha256.slice(0, 12)}…</small>}</> },
                  ]} />
                </>,
              }))} />
              <div className="source-check-pagination"><Button disabled={page === 1} onClick={() => setPage(value => value - 1)}>上一页</Button><span>{page} / {Math.ceil(findings.length / 10)} · 共 {findings.length} 项</span><Button disabled={page * 10 >= findings.length} onClick={() => setPage(value => value + 1)}>下一页</Button></div>
            </>
          )}
        </>
      )}
    </Modal>
  );
}
