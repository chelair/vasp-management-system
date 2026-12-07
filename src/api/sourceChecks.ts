import { request } from './client';

export type CheckLevel = 'PASS' | 'WARN' | 'FAIL';
export type SourceStage = 'opt' | 'static' | 'dos' | 'frequency' | 'neb' | 'md' | 'unknown';
export interface SourceFinding {
  rule_id: string;
  family: string;
  level: CheckLevel;
  title: string;
  message: string;
  parameter?: string;
  directories: string[];
  evidence: { directory: string; stage: SourceStage; value: string; message?: string; file?: string; sha256?: string }[];
}
export interface SourceCheckResult {
  version: string;
  checked_at: string;
  project_name: string;
  status: CheckLevel;
  summary: { PASS: number; WARN: number; FAIL: number; directories: number; excluded_directories: number; readable_incar: number };
  directories: { directory: string; stage: SourceStage; stage_source: string; excluded: boolean }[];
  exclude_directories: string[];
  findings: SourceFinding[];
  warnings: string[];
  stages: { value: SourceStage; label: string }[];
  rules: { id: string; parameter: string; family: string; level: CheckLevel; scope: string }[];
}

export function checkSourceFiles(projectId: string, stages: Record<string, SourceStage> = {}, excludeDirectories: string[] = []): Promise<SourceCheckResult> {
  const path = `/projects/${encodeURIComponent(projectId)}/source-check`;
  return Object.keys(stages).length || excludeDirectories.length ? request(path, { method: 'POST', body: JSON.stringify({ stages, ...(excludeDirectories.length ? { exclude_directories: excludeDirectories } : {}) }) }) : request(path);
}
