import { useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { Button, Collapse, TreeSelect } from 'antd';
import './PathExclusions.css';

interface PathNode { title: ReactNode; label: string; value: string; children: PathNode[] }

export default function PathExclusions({ paths, value, onChange, scope, disabled = false }: {
  paths: string[]; value: string[]; onChange: (paths: string[]) => void; scope: 'check' | 'export'; disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const tree = useMemo(() => {
    const nodes = new Map<string, PathNode>();
    const roots: PathNode[] = [];
    for (const path of paths) {
      let siblings = roots;
      const parts = path.split('/');
      parts.forEach((part, index) => {
        const key = parts.slice(0, index + 1).join('/');
        let node = nodes.get(key);
        if (!node) {
          node = { title: <span title={key}>{part}</span>, label: key, value: key, children: [] };
          nodes.set(key, node);
          siblings.push(node);
        }
        siblings = node.children;
      });
    }
    return roots;
  }, [paths]);
  const label = scope === 'check' ? '排除检查目录' : '排除打包文件或目录';
  return <Collapse className="path-exclusions" items={[{
    key: 'exclude', label: `排除项 · ${value.length ? `已选择 ${value.length} 项` : '未设置'}`,
    children: <>
      <p>{scope === 'check' ? '选中的目录及其子目录不参与参数比较与逐项检查。修改后点击“重新检查”。' : '选中的文件或整层目录不打包，下面的预览会自动更新。'} 排除项仅用于本次窗口，不删除源文件。</p>
      <div className="path-exclusions__controls">
        <TreeSelect aria-label={label} placeholder={label} treeData={tree} value={value.map(path => ({ value: path, label: path }))} onChange={items => { onChange(items.map(item => item.value)); setOpen(false); }}
          open={open} onOpenChange={setOpen} labelInValue
          treeCheckable treeCheckStrictly treeNodeFilterProp="value" treeNodeLabelProp="label" showSearch allowClear
          maxTagCount={3} disabled={disabled} popupMatchSelectWidth={false} styles={{ popup: { root: { maxWidth: 'calc(100vw - 40px)' } } }} />
        <Button disabled={disabled || !value.length} onClick={() => onChange([])}>清空排除项</Button>
      </div>
    </>,
  }]} />;
}
