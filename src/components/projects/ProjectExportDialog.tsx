import { useEffect, useState } from 'react';
import { Alert, Button, Modal, Space, Spin } from 'antd';
import { DownloadOutlined } from '@ant-design/icons';

import { previewProjectFiles, projectFilesDownloadUrl } from '../../api/projects';
import type { ProjectExportPreview } from '../../api/projects';
import type { Project } from '../../types';

export default function ProjectExportDialog({ project, onClose }: { project: Project; onClose: () => void }) {
  const [preview, setPreview] = useState<ProjectExportPreview | null>(null);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let active = true;
    setPreview(null);
    setError('');
    previewProjectFiles(project.id).then(
      (value) => { if (active) setPreview(value); },
      (err: unknown) => { if (active) setError(err instanceof Error ? err.message : '文件预览失败'); },
    );
    return () => { active = false; };
  }, [project.id, refresh]);

  const size = preview ? `${(preview.bytes / 1024 / 1024).toFixed(1)} MB` : '';

  return (
    <Modal
      open title={`提取项目文件 · ${project.name}`} onCancel={onClose} width={760}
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
      <p>按项目原有路径分为“计算文件”和“结果文件”，去掉 files 等包装层，仅创建有文件的目录。</p>
      <Alert
        type="info" showIcon
        message="提取本地已保存的数据"
        description="保留 VASP 原始输入、输出及已有分析数据和图片。本地镜像可能缺少远端文件；续算仅提取本地最近镜像。下载时先压缩，完成后浏览器将开始保存。"
      />
      {!preview && !error && <div style={{ padding: 24, textAlign: 'center' }}><Spin tip="正在整理文件清单…"><div style={{ minHeight: 40 }} /></Spin></div>}
      {error && <Alert style={{ marginTop: 16 }} type="error" showIcon message={error} />}
      {preview && (
        <>
          <p>计算文件 {preview.calculation_count} 个 · 结果文件 {preview.result_count} 个 · 压缩前 {size}</p>
          {preview.warnings.map((warning) => <Alert key={warning} style={{ marginBottom: 8 }} type="warning" showIcon message={warning} />)}
          {preview.file_count ? (
            <pre aria-label="提取文件清单" style={{ maxHeight: 360, overflow: 'auto', padding: 12, background: 'var(--surface-bg, #f5f7f9)', fontSize: 12 }}>
              {preview.paths.join('\n')}
            </pre>
          ) : <Alert type="warning" message="此项目还没有可提取的本地计算或结果文件。" />}
        </>
      )}
    </Modal>
  );
}
