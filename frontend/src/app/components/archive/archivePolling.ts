import type { AssignmentArchive } from '../../types';
import { isArchiveChanging, shouldPollMissingArchive } from './archive';

export interface AssignmentArchiveTarget {
  id: string;
  deadline: string;
}

export interface ArchiveFetchSuccess {
  id: string;
  archive: AssignmentArchive | null;
}

export interface ArchiveFetchFailure {
  id: string;
  error: string;
}

export type ArchiveFetchOutcome = ArchiveFetchSuccess | ArchiveFetchFailure;

export interface ArchivePollState {
  archives: Record<string, AssignmentArchive | null>;
  errors: Record<string, string>;
}

/**
 * 轮询只选择仍在变化的归档或刚截止但尚无记录的作业；稳定状态仅保留，不重复请求。
 */
export function archiveNeedsPolling(
  target: AssignmentArchiveTarget,
  archive: AssignmentArchive | null | undefined,
  nowMs: number,
): boolean {
  if (archive === undefined || archive === null) {
    return shouldPollMissingArchive(target.deadline, nowMs);
  }
  return isArchiveChanging(archive);
}

export function selectArchivePollTargets(
  targets: AssignmentArchiveTarget[],
  archives: Record<string, AssignmentArchive | null>,
  nowMs: number,
): AssignmentArchiveTarget[] {
  return targets.filter(target => archiveNeedsPolling(target, archives[target.id], nowMs));
}

/** 合并新结果并裁剪已离场作业；失败时保留该作业上一次稳定快照。 */
export function mergeArchiveOutcomes(
  targets: AssignmentArchiveTarget[],
  previous: ArchivePollState,
  outcomes: ArchiveFetchOutcome[],
): ArchivePollState {
  const targetIds = new Set(targets.map(target => target.id));
  const archives: Record<string, AssignmentArchive | null> = {};
  const errors: Record<string, string> = {};

  for (const [id, archive] of Object.entries(previous.archives)) {
    if (targetIds.has(id)) archives[id] = archive;
  }
  for (const [id, error] of Object.entries(previous.errors)) {
    if (targetIds.has(id)) errors[id] = error;
  }

  for (const outcome of outcomes) {
    if (!targetIds.has(outcome.id)) continue;
    if ('archive' in outcome) {
      archives[outcome.id] = outcome.archive;
      delete errors[outcome.id];
    } else {
      errors[outcome.id] = outcome.error;
    }
  }
  return { archives, errors };
}

/** 按固定并发度执行请求，结果顺序与输入一致，任何单项失败不会中断其他项。 */
export async function mapWithConcurrency<T, R>(
  items: T[],
  limit: number,
  worker: (item: T, index: number) => Promise<R>,
): Promise<PromiseSettledResult<R>[]> {
  const results: PromiseSettledResult<R>[] = new Array(items.length);
  if (items.length === 0) return results;
  const concurrency = Math.max(1, Math.min(Math.floor(limit) || 1, items.length));
  let nextIndex = 0;

  const consume = async () => {
    while (true) {
      const index = nextIndex;
      nextIndex += 1;
      if (index >= items.length) return;
      try {
        results[index] = { status: 'fulfilled', value: await worker(items[index], index) };
      } catch (reason) {
        results[index] = { status: 'rejected', reason };
      }
    }
  };

  await Promise.all(Array.from({ length: concurrency }, () => consume()));
  return results;
}
