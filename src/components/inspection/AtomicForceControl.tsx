import { useCallback, useEffect, useRef, useState } from 'react';
import { App, Switch, Tooltip } from 'antd';
import { ThunderboltOutlined } from '@ant-design/icons';
import { fetchAtomicForces, type AtomicForces } from '../../api/inspections';

export interface AtomicForceHook {
  enabled: boolean;
  loading: boolean;
  data: AtomicForces | null;
  toggle: () => void;
  refresh: () => void;
}

/**
 * 「查看原子受力」状态（巡检详情页专用）。
 *
 * 按任务（NEB 再按映像）缓存已取过的结果：切换映像再切回来不会重复请求；
 * 结果本身在后端会落到任务本地镜像 `reports/atomic_forces*.json`，任务已结束时直接读本地。
 */
export function useAtomicForces(taskId: string, image: string | null): AtomicForceHook {
  const { message } = App.useApp();
  const [enabled, setEnabled] = useState(false);
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<AtomicForces | null>(null);
  const cacheRef = useRef<Map<string, AtomicForces>>(new Map());
  const genRef = useRef(0);
  const key = image ?? '_';

  const load = useCallback(
    async (force = false) => {
      const gen = ++genRef.current;
      const hit = cacheRef.current.get(key);
      if (!force && hit) {
        setData(hit);
        return;
      }
      setLoading(true);
      try {
        const res = await fetchAtomicForces(taskId, { image, refresh: force });
        if (gen !== genRef.current) return;
        cacheRef.current.set(key, res);
        setData(res);
      } catch (e) {
        if (gen !== genRef.current) return;
        setData(null);
        // 取不到受力（如该目录还没有 OUTCAR）→ 开关自动回到关闭，并弹一次提示（不常驻）
        setEnabled(false);
        message.error(e instanceof Error ? e.message : '读取原子受力失败');
      } finally {
        if (gen === genRef.current) setLoading(false);
      }
    },
    [taskId, image, key, message],
  );

  useEffect(() => {
    if (enabled) void load(false);
  }, [enabled, load]);

  useEffect(() => {
    if (!enabled) {
      setData(null);
    }
  }, [enabled]);

  return {
    enabled,
    loading,
    data,
    toggle: useCallback(() => setEnabled((v) => !v), []),
    refresh: useCallback(() => {
      void load(true);
    }, [load]),
  };
}

interface Props {
  state: AtomicForceHook;
  /** 传值时按钮禁用并显示原因（如「受力对应优化后的结构，请切到优化后」） */
  disabledReason?: string | null;
  /** 额外提示（如元素序列不一致） */
  note?: string | null;
}

/** 3D 工具栏里的「查看原子受力」按钮 + 图例（巡检详情页专用，作业管理不显示）。 */
export function AtomicForceControl({ state, disabledReason, note }: Props) {
  const { message } = App.useApp();
  const correctedNeb = state.data?.force_kind === 'neb' || state.data?.force_kind === 'neb_climbing';
  // 说明（如元素序列与当前结构对不上）用弹窗提示，不在工具栏常驻文字
  useEffect(() => {
    if (state.enabled && note) message.warning(note);
  }, [state.enabled, note, message]);
  return (
    <span className="atomic-force">
      <Tooltip title={disabledReason ?? `${correctedNeb ? '当前显示 NEB 修正后受力。' : ''}低于收敛阈值统一为浅绿，达到或超过阈值为黄→红，最大未达标受力为红色；固定原子为灰色`}>
        <span className="atomic-force__switch">
          <Switch
            size="small"
            checked={state.enabled}
            loading={state.loading}
            disabled={Boolean(disabledReason)}
            onChange={state.toggle}
          />
          <ThunderboltOutlined />
          {correctedNeb ? 'NEB 修正受力' : '查看原子受力'}
        </span>
      </Tooltip>
    </span>
  );
}
