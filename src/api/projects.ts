import { request, wait } from './client';
import type {
  CreateProjectPayload,
  CreateProjectResult,
  Project,
  ServerOption,
  TaskTypeOption,
} from '../types';

/** 获取项目列表（数据以真实后端为准；后端不可用时返回空列表） */
export async function fetchProjects(): Promise<Project[]> {
  try {
    const data = await request<{ projects: Project[] }>('/projects');
    return data.projects;
  } catch (err) {
    console.warn('[api] 后端不可用，项目列表为空：', err);
    return [];
  }
}

/** 服务器下拉选项 */
export async function fetchServers(): Promise<ServerOption[]> {
  try {
    const data = await request<{ servers: ServerOption[] }>('/servers');
    return data.servers;
  } catch {
    await wait(250);
    return [
      {
        name: 'server1',
        host: 'hpc.xmu.edu.cn',
        port: 22,
        user: 'mdye',
        queue_system: 'lsf',
        home: '/data/gpfs03/mdye',
        remote_base: '/data/gpfs03/mdye/projects/test',
      },
    ];
  }
}

/** 任务类型下拉选项 */
export async function fetchTaskTypes(): Promise<TaskTypeOption[]> {
  try {
    const data = await request<{ task_types: TaskTypeOption[] }>('/task-types');
    return data.task_types;
  } catch {
    await wait(250);
    return [
      { type: 'opt', description: '结构优化', workload_weight: 1, subtypes: [], subtype_labels: {} },
      {
        type: 'frac',
        description: '频率矫正（自由能）',
        workload_weight: 1,
        subtypes: [],
        subtype_labels: {},
      },
      {
        type: 'neb',
        description: 'NEB 过渡态',
        workload_weight: 5,
        subtypes: [],
        subtype_labels: {},
      },
      {
        type: 'ele',
        description: '电子结构/后处理',
        workload_weight: 0.4,
        subtypes: ['pdos', 'bader', 'diff_charge', 'work_function'],
        subtype_labels: {
          pdos: 'PDOS',
          bader: 'Bader 分析',
          diff_charge: '差分电荷',
          work_function: '功函数',
        },
      },
    ];
  }
}

/** 新增项目（需要后端；错误信息直接透出后端校验结果） */
export async function createProject(
  payload: CreateProjectPayload,
): Promise<CreateProjectResult> {
  return request<CreateProjectResult>('/projects', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'add_project', project: payload }),
  });
}

/** 删除项目（本地目录移入回收站，远端目录不删除） */
export interface ProjectUpdatePayload {
  description?: string;
  deadline?: string;
  calc_description?: string;
  expected_results?: string;
  ai_report_notes_enabled?: boolean;
  estimated_hours?: number | null;
}

/** 编辑项目基础信息 + 两个报告辅助字段（2026-10-12 新增） */
export async function updateProject(
  projectId: string,
  payload: ProjectUpdatePayload,
): Promise<{ project: Project }> {
  return request(`/projects/${encodeURIComponent(projectId)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export async function deleteProject(projectId: string): Promise<{
  project_id: string;
  project_name: string;
  local_trash: string | null;
}> {
  return request(`/projects/${encodeURIComponent(projectId)}`, { method: 'DELETE' });
}

/** 关闭项目：前提是项目下可见任务全部已关闭（归档） */
export async function closeProject(projectId: string): Promise<{
  project_id: string;
  project_name: string;
}> {
  return request(`/projects/${encodeURIComponent(projectId)}/close`, { method: 'POST' });
}

/** 重新打开项目（清除 closed 标记，任务状态不变） */
export async function reopenProject(projectId: string): Promise<{
  project_id: string;
  project_name: string;
}> {
  return request(`/projects/${encodeURIComponent(projectId)}/reopen`, { method: 'POST' });
}

export interface ProjectExportPreview {
  project_name: string;
  file_count: number;
  bytes: number;
  calculation_count: number;
  result_count: number;
  structure_count: number;
  paths: string[];
  available_paths: string[];
  exclude_paths: string[];
  excluded_count: number;
  warnings: string[];
}

function exportQuery(reportId?: string, excludePaths: string[] = []): string {
  const params = new URLSearchParams();
  if (reportId) params.set('report_id', reportId);
  excludePaths.forEach(path => params.append('exclude_paths', path));
  return params.size ? `?${params}` : '';
}

export function previewProjectFiles(projectId: string, reportId?: string, excludePaths: string[] = []): Promise<ProjectExportPreview> {
  return request(`/projects/${encodeURIComponent(projectId)}/files/preview${exportQuery(reportId, excludePaths)}`);
}

export function projectFilesDownloadUrl(projectId: string, reportId?: string, excludePaths: string[] = []): string {
  return `/api/projects/${encodeURIComponent(projectId)}/files.zip${exportQuery(reportId, excludePaths)}`;
}
