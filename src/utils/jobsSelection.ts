import type { Project, Task } from '../types';

const STORAGE_KEY = 'vasp.jobs.selection';

export interface JobsSelection {
  projectId: string | null;
  taskId: string | null;
  structureKey: string | null;
  nebGroupKey: string | null;
  activeTab: string;
  nebActiveTab: string;
  eleActiveTab: string;
}

export function selectionForTask(project: Project | undefined, task?: Task): JobsSelection {
  const selection: JobsSelection = {
    projectId: project?.id ?? null, taskId: task?.task_id ?? null,
    structureKey: null, nebGroupKey: null,
    activeTab: 'overview', nebActiveTab: 'is', eleActiveTab: 'main',
  };
  if (!project || !task) return selection;
  const parent = task.subtype === 'diff_charge'
    ? project.tasks.find(t => t.task_id === task.parent_task_id && t.task_type === 'ele')
    : undefined;
  if (parent) {
    selection.taskId = parent.task_id;
    selection.eleActiveTab = `block:${task.task_id}`;
  } else if (task.group?.group_type === 'neb') {
    selection.taskId = null;
    selection.nebGroupKey = `g:${project.id}:${task.group.group_id}`;
    selection.nebActiveTab = task.group.group_role === 'final_opt' ? 'fs'
      : task.group.group_role === 'neb_images' ? 'neb' : 'is';
  } else if (task.group?.group_type === 'free_energy') {
    selection.taskId = null;
    selection.structureKey = `s:${task.group.group_id}:${task.group.structure_label ?? task.model_name}`;
  }
  return selection;
}

export function restoreJobsSelection(projects: Project[]): JobsSelection {
  let saved: JobsSelection | null = null;
  try {
    const value = JSON.parse(sessionStorage.getItem(STORAGE_KEY) || 'null');
    if (value && ['projectId', 'taskId', 'structureKey', 'nebGroupKey'].every(key =>
      value[key] === null || typeof value[key] === 'string') &&
      ['activeTab', 'nebActiveTab', 'eleActiveTab'].every(key => typeof value[key] === 'string')) {
      saved = value;
    }
  } catch { /* 浏览器存储不可用时仍可正常选择任务。 */ }

  const project = projects.find(p => p.id === saved?.projectId);
  const fallback = project ?? projects.find(p => !p.closed) ?? projects[0];
  const task = project?.tasks.find(t => t.task_id === saved?.taskId);
  const selection = selectionForTask(fallback, task ?? fallback?.tasks[0]);
  if (!project || !saved) return selection;

  const structureExists = project.tasks.some(t => t.group?.group_type === 'free_energy' &&
    `s:${t.group.group_id}:${t.group.structure_label ?? t.model_name}` === saved.structureKey);
  const nebExists = project.tasks.some(t => t.group?.group_type === 'neb' &&
    `g:${project.id}:${t.group.group_id}` === saved.nebGroupKey);
  if (structureExists || nebExists) {
    selection.taskId = null;
    selection.structureKey = structureExists ? saved.structureKey : null;
    selection.nebGroupKey = nebExists ? saved.nebGroupKey : null;
  }
  if (task || structureExists || nebExists || !project.tasks.length) {
    if (['overview', 'poscar', 'incar', 'kpoints', 'submit'].includes(saved.activeTab)) {
      selection.activeTab = saved.activeTab;
    }
    if (['is', 'fs', 'neb'].includes(saved.nebActiveTab)) selection.nebActiveTab = saved.nebActiveTab;
    if (saved.eleActiveTab === 'main' || project.tasks.some(t =>
      t.parent_task_id === selection.taskId && `block:${t.task_id}` === saved.eleActiveTab)) {
      selection.eleActiveTab = saved.eleActiveTab;
    }
  }
  return selection;
}

export function saveJobsSelection(selection: JobsSelection) {
  try { sessionStorage.setItem(STORAGE_KEY, JSON.stringify(selection)); }
  catch { /* 本次选择仍然生效。 */ }
}
