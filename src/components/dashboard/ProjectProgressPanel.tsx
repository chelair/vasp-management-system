import { useMemo, useState } from 'react';
import { Button, Card, Popconfirm, Skeleton, Tooltip } from 'antd';
import { CalendarOutlined, DeleteOutlined, DownOutlined, InboxOutlined, ReloadOutlined, RightOutlined } from '@ant-design/icons';
import type { DashboardProjectProgress } from '../../types';
import useEcharts, { DASHBOARD_PALETTE } from './useEcharts';

interface Props {
  projects: DashboardProjectProgress[];
  loading?: boolean;
  onDelete?: (project: DashboardProjectProgress) => void;
  onClose?: (project: DashboardProjectProgress) => void;
  onReopen?: (project: DashboardProjectProgress) => void;
}

/** 四象限气泡图：横轴时间进度、纵轴完成度、气泡大小=任务数；对角线为“预期进度”基准 */
export default function ProjectProgressPanel({
  projects,
  loading,
  onDelete,
  onClose,
  onReopen,
}: Props) {
  const [showClosed, setShowClosed] = useState(false);
  const [showChart, setShowChart] = useState(false);
  const activeProjects = useMemo(() => projects.filter((p) => !p.closed), [projects]);
  const closedProjects = projects.filter((p) => p.closed);
  const option = useMemo(() => {
    const data = activeProjects.map((p, i) => {
      const behind = (p.timeRatio ?? 0) * 100 - p.progress;
      const color = p.overdue && p.progress < 100 ? '#E4572E' : behind > 20 ? '#E8963C' : DASHBOARD_PALETTE[i % DASHBOARD_PALETTE.length];
      return {
        name: p.project_name,
        value: [Math.round((p.timeRatio ?? 0) * 100), p.progress, p.visibleTasks],
        itemStyle: { color, opacity: 0.85 },
        label: {
          show: true,
          formatter: p.project_name,
          position: (p.timeRatio ?? 0) < 0.15 ? 'right' as const : (p.timeRatio ?? 0) > 0.85 ? 'left' as const : 'top' as const,
          width: 100,
          overflow: 'truncate' as const,
          fontSize: 11,
          color: '#5A6A80',
        },
      };
    });
    return {
      grid: { top: 30, right: 20, bottom: 46, left: 46 },
      tooltip: {
        formatter: (params: { data: { name: string; value: number[] } }) => {
          const [x, y, n] = params.data.value;
          return `${params.data.name}<br/>时间进度 ${x}% · 完成度 ${y}%<br/>任务数 ${n}`;
        },
      },
      xAxis: {
        type: 'value',
        min: 0,
        max: 100,
        name: '时间进度 %',
        nameLocation: 'middle',
        nameGap: 26,
        nameTextStyle: { fontSize: 11, color: '#8A98AC' },
        axisLabel: { fontSize: 11, color: '#8A98AC' },
        splitLine: { lineStyle: { color: '#EEF2F8' } },
      },
      yAxis: {
        type: 'value',
        min: 0,
        max: 100,
        name: '完成度 %',
        nameTextStyle: { fontSize: 11, color: '#8A98AC' },
        axisLabel: { fontSize: 11, color: '#8A98AC' },
        splitLine: { lineStyle: { color: '#EEF2F8' } },
      },
      series: [
        {
          type: 'scatter',
          labelLayout: { hideOverlap: true },
          symbolSize: (val: number[]) => Math.min(46, 18 + (val[2] ?? 0) * 0.5),
          data,
          markLine: {
            silent: true,
            symbol: 'none',
            lineStyle: { type: 'dashed', color: '#C4CEDC' },
            label: { show: false },
            data: [
              [{ coord: [0, 0] }, { coord: [100, 100] }],
            ],
          },
          animationDuration: 700,
        },
      ],
    };
  }, [activeProjects]);

  const chartRef = useEcharts(option, [option]);

  const renderProject = (p: DashboardProjectProgress) => {
    const timePercent = Math.round((p.timeRatio ?? 0) * 100);
    const behind = timePercent - p.progress;
    const remaining = Math.max(0, p.visibleTasks - p.archived);

    return (
      <details key={p.project_id} className={`project-row${p.closed ? ' project-row--closed' : ''}`}>
        <summary className="project-row__summary">
          <span className="project-row__name" title={p.project_name}>{p.project_name}</span>
          <span className="project-row__percent">{p.progress}<small>%</small></span>
          <RightOutlined className="project-row__chevron" />
          <div
            className="progress-track"
            role="progressbar"
            aria-label={`${p.project_name}任务完成度`}
            aria-valuenow={p.progress}
            aria-valuemin={0}
            aria-valuemax={100}
          >
            <div
              className={`progress-fill${!p.closed && p.overdue ? ' progress-fill--danger' : ''}`}
              style={{ width: `${Math.min(100, Math.max(0, p.progress))}%` }}
            />
          </div>
        </summary>
        <div className="project-row__details">
          {!p.closed && (
            <div className="project-row__schedule">
              <span><CalendarOutlined /> {p.deadline ? `截止 ${p.deadline}` : '未设置截止日期'}</span>
              {p.daysLeft != null && (
                <span className={p.overdue ? 'project-row__schedule--overdue' : ''}>
                  {p.overdue ? `已逾期 ${Math.abs(p.daysLeft)} 天` : p.daysLeft === 0 ? '今日截止' : `剩余 ${p.daysLeft} 天`}
                </span>
              )}
            </div>
          )}
          <div className="project-row__meta">
            <span>完成 <strong>{p.completed}</strong> / {p.visibleTasks}</span>
            {!p.closed && p.running > 0 && <span className="project-row__metric project-row__metric--running">运行 {p.running}</span>}
            {!p.closed && p.queued > 0 && <span className="project-row__metric">排队 {p.queued}</span>}
            {!p.closed && p.anomalies > 0 && <span className="project-row__metric project-row__metric--warn">异常 {p.anomalies}</span>}
            {!p.closed && behind > 15 && !p.overdue && <span className="project-row__meta--warn">落后计划 {behind}%</span>}
            {p.continuationTasks > 0 && (
              <Tooltip title="续算目录（conN）为同一任务的分支，不计入完成度分母">
                <span>另 {p.continuationTasks} 个续算目录</span>
              </Tooltip>
            )}
          </div>
          {((!p.closed && onClose) || (p.closed && onReopen) || onDelete) && (
            <div className="project-row__footer">
              <div className="project-row__close-hint">
                <span>已归档 {p.archived} / {p.visibleTasks} 个任务</span>
                {!p.closed && <span className={p.closable ? 'project-row__ready' : ''}>
                  {p.closable ? '全部已归档，可以关闭项目' : `还需归档 ${remaining} 个任务后可关闭`}
                </span>}
              </div>
              <div className="project-row__actions">
                {p.closed && onReopen ? (
                  <Popconfirm
                    title={`重新打开项目 ${p.project_name}？`}
                    description="任务状态不变，仅让项目重新出现在进行中列表"
                    okText="重新打开"
                    cancelText="取消"
                    onConfirm={() => onReopen?.(p)}
                  >
                    <Button size="small" icon={<ReloadOutlined />}>重新打开</Button>
                  </Popconfirm>
                ) : !p.closed && onClose && (p.closable ? (
                  <Popconfirm
                    title={`关闭项目 ${p.project_name}？`}
                    description="关闭后项目收起到「已关闭项目」，可随时重新打开，文件不受影响。"
                    okText="关闭项目"
                    cancelText="取消"
                    onConfirm={() => onClose?.(p)}
                  >
                    <Button size="small" className="project-row__close" icon={<InboxOutlined />}>关闭项目</Button>
                  </Popconfirm>
                ) : (
                  <Tooltip title={`请先在作业管理中将剩余 ${remaining} 个任务关闭（归档），再关闭项目。`}>
                    <span className="project-row__disabled-action">
                      <Button size="small" disabled icon={<InboxOutlined />}>关闭项目</Button>
                    </span>
                  </Tooltip>
                ))}
                {onDelete && (
                  <Popconfirm
                    title={`删除项目 ${p.project_name}？`}
                    description="本地目录将移入回收站，远端文件不受影响"
                    okText="删除"
                    okButtonProps={{ danger: true }}
                    cancelText="取消"
                    onConfirm={() => onDelete(p)}
                  >
                    <Button
                      className="project-row__delete"
                      size="small"
                      type="text"
                      danger
                      icon={<DeleteOutlined />}
                      aria-label={`删除项目 ${p.project_name}`}
                      title="删除项目"
                    />
                  </Popconfirm>
                )}
              </div>
            </div>
          )}
        </div>
      </details>
    );
  };

  return (
    <Card
      title="项目进度"
      className="dashboard-card project-progress-panel"
      extra={<span className="project-progress-count">进行中 <strong>{activeProjects.length}</strong></span>}
    >
      {loading && projects.length === 0 ? (
        <Skeleton active paragraph={{ rows: 4 }} />
      ) : (
        <>
          {activeProjects.length > 0 ? (
            <div className="project-progress-chart">
              <button
                type="button"
                className="project-progress-chart__head"
                aria-expanded={showChart}
                onClick={() => setShowChart((v) => !v)}
              >
                <span>进度分布</span>
                <span>{showChart ? '收起图表' : '展开图表'} {showChart ? <DownOutlined /> : <RightOutlined />}</span>
              </button>
              {showChart && <div ref={chartRef} className="progress-quadrant" />}
            </div>
          ) : (
            <div className="project-progress-empty">
              <InboxOutlined />
              <span>暂无进行中的项目</span>
              {closedProjects.length > 0 && <small>历史项目可在下方展开查看</small>}
            </div>
          )}
          <div className="project-progress-scroll" role="region" aria-label="项目列表" tabIndex={0}>
            <div className="project-progress-rows">{activeProjects.map(renderProject)}</div>
            {closedProjects.length > 0 && (
              <div className="project-closed-block">
                <button
                  type="button"
                  className="project-closed-toggle"
                  aria-expanded={showClosed}
                  onClick={() => setShowClosed((v) => !v)}
                >
                  <InboxOutlined />
                  <span>已关闭项目</span>
                  <span className="project-closed-toggle__count">{closedProjects.length}</span>
                  {showClosed ? <DownOutlined /> : <RightOutlined />}
                </button>
                {showClosed && <div className="project-closed-list">{closedProjects.map(renderProject)}</div>}
              </div>
            )}
          </div>
        </>
      )}
    </Card>
  );
}
