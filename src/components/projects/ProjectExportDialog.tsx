import { useEffect, useMemo, useState } from 'react';
import { Alert, Button, Empty, Input, Modal, Space, Spin, Tree } from 'antd';
import type { TreeDataNode } from 'antd';
import { DownloadOutlined, SearchOutlined } from '@ant-design/icons';

import { previewProjectFiles, projectFilesDownloadUrl } from '../../api/projects';
import type { ProjectExportPreview } from '../../api/projects';
import type { Project } from '../../types';
import './ProjectDelivery.css';

interface ExportNode extends TreeDataNode {
  key: string;
  name: string;
  count: number;
  children: ExportNode[];
}

export default function ProjectExportDialog({ project, onClose }: { project: Project; onClose: () => void }) {
  const [preview, setPreview] = useState<ProjectExportPreview | null>(null);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [keyword, setKeyword] = useState('');
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
  const [selectedPath, setSelectedPath] = useState('');

  useEffect(() => {
    let active = true;
    setPreview(null);
    setError('');
    setKeyword('');
    setSelectedPath('');
    previewProjectFiles(project.id).then(
      (value) => { if (active) setPreview(value); },
      (err: unknown) => { if (active) setError(err instanceof Error ? err.message : '文件预览失败'); },
    );
    return () => { active = false; };
  }, [project.id, refresh]);

  const tree = useMemo(() => {
    const nodes = new Map<string, ExportNode>();
    const roots: ExportNode[] = [];
    const query = keyword.trim().toLocaleLowerCase();
    const paths = (preview?.paths ?? []).filter(path => path.toLocaleLowerCase().includes(query));
    for (const path of paths) {
      const parts = path.split('/');
      let siblings = roots;
      for (let index = 0; index < parts.length; index++) {
        const key = parts.slice(0, index + 1).join('/');
        let node = nodes.get(key);
        if (!node) {
          node = { key, title: parts[index], name: parts[index], count: 0, isLeaf: index === parts.length - 1, children: [] };
          siblings.push(node);
          nodes.set(key, node);
        }
        node.count++;
        siblings = node.children;
      }
    }
    const categoryOrder = ['计算文件', '结果文件', '结构文件'];
    roots.sort((a, b) => categoryOrder.indexOf(a.key) - categoryOrder.indexOf(b.key));
    return { roots, folders: [...nodes.values()].filter(node => !node.isLeaf).map(node => node.key), count: paths.length };
  }, [preview, keyword]);

  useEffect(() => {
    setExpandedKeys(keyword.trim() ? tree.folders : tree.roots.map(node => node.key));
  }, [tree, keyword]);

  const size = preview ? (preview.bytes < 1024 * 1024 ? `${(preview.bytes / 1024).toFixed(1)} KB` : `${(preview.bytes / 1024 / 1024).toFixed(1)} MB`) : '';

  return (
    <Modal
      open title={`文件交付 · ${project.name}`} onCancel={onClose} width={880} className="project-export-dialog"
      footer={(
        <Space wrap>
          <Button onClick={onClose}>关闭</Button>
          <Button onClick={() => setRefresh((value) => value + 1)} disabled={!preview && !error}>刷新预览</Button>
          <Button
            type="primary" icon={<DownloadOutlined />} disabled={!preview?.file_count}
            href={preview?.file_count ? projectFilesDownloadUrl(project.id) : undefined}
            target="_blank" rel="noopener noreferrer"
          >下载 ZIP</Button>
        </Space>
      )}
    >
      <p className="project-export-note">计算、结果与 CIF 结构文件分开整理。展开文件夹查看内容，目录与下载后的 ZIP 一致。</p>
      {!preview && !error && <div style={{ padding: 24, textAlign: 'center' }}><Spin tip="正在整理文件清单…"><div style={{ minHeight: 40 }} /></Spin></div>}
      {error && <Alert style={{ marginTop: 16 }} type="error" showIcon message={error} />}
      {preview && (
        <>
          <div className="project-export-stats">
            <span>计算文件<strong>{preview.calculation_count}</strong></span>
            <span>结果文件<strong>{preview.result_count}</strong></span>
            <span>结构文件<strong>{preview.structure_count ?? 0}</strong></span>
            <span>共 {preview.file_count} 个文件 · 压缩前 {size}</span>
          </div>
          {preview.warnings.map((warning) => <Alert key={warning} className="project-export-warning" type="warning" showIcon message={warning} />)}
          {preview.file_count ? (
            <div className="project-export-browser">
              <div className="project-export-toolbar">
                <Input prefix={<SearchOutlined />} aria-label="搜索交付文件" placeholder="搜索文件或目录" allowClear value={keyword} onChange={event => setKeyword(event.target.value)} />
                <Space size={4}>
                  <Button type="text" size="small" onClick={() => setExpandedKeys(tree.folders)}>全部展开</Button>
                  <Button type="text" size="small" onClick={() => setExpandedKeys([])}>全部收起</Button>
                </Space>
              </div>
              <div className="project-export-tree" aria-label="提取文件清单">
                {tree.count ? (
                  <Tree.DirectoryTree<ExportNode>
                    blockNode height={340} treeData={tree.roots} expandedKeys={expandedKeys} autoExpandParent={false}
                    onExpand={keys => setExpandedKeys(keys.map(String))}
                    selectedKeys={selectedPath ? [selectedPath] : []}
                    onSelect={keys => setSelectedPath(keys[0] ? String(keys[0]) : '')}
                    titleRender={node => (
                      <span className="project-export-node" title={node.key}>
                        <span className="project-export-node__name">{node.name}</span>
                        {!node.isLeaf && <small>{node.count} 个文件</small>}
                      </span>
                    )}
                  />
                ) : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的文件或目录" />}
              </div>
              <div className="project-export-selection">
                {selectedPath ? <>导出路径<code>{selectedPath}</code></> : '点击文件夹展开，选中文件可查看完整导出路径。'}
              </div>
            </div>
          ) : <Alert type="warning" message="此项目还没有可提取的本地计算、结果或 CIF 结构文件。" />}
        </>
      )}
      <p className="project-export-hint">提取本地最近镜像，可能缺少远端文件，不包含历次续算版本。下载时先压缩，完成后浏览器开始保存。</p>
    </Modal>
  );
}
