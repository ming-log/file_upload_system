import { useEffect, useMemo, useRef, useState } from 'react';
import { archivesApi, isAuthExpiredError } from '../../api';
import { getCurrentTimeMs } from '../../datetime';
import type { AssignmentArchive } from '../../types';
import {
  mapWithConcurrency,
  mergeArchiveOutcomes,
  selectArchivePollTargets,
  type ArchiveFetchOutcome,
  type ArchivePollState,
  type AssignmentArchiveTarget,
} from './archivePolling';

export type { AssignmentArchiveTarget } from './archivePolling';

export interface AssignmentArchiveState {
  archives: Record<string, AssignmentArchive | null>;
  loading: boolean;
  errors: Record<string, string>;
  reload: () => void;
}

const INITIAL_REQUEST_CONCURRENCY = 4;

function errorText(error: unknown): string {
  return error instanceof Error && error.message
    ? error.message
    : '归档状态读取失败，请稍后重试';
}

/**
 * 首屏（含新增已截止作业）按最多 4 个并发补齐记录；之后只轮询动态归档及刚截止缺失项。
 * 每次结果与上一状态合并，因此稳定项和短暂请求失败前的快照不会被清空。
 */
export function useAssignmentArchives(
  targets: AssignmentArchiveTarget[],
  options: { enabled?: boolean; pollMs?: number } = {},
): AssignmentArchiveState {
  const enabled = options.enabled !== false;
  const pollMs = Math.max(1_000, options.pollMs ?? 6_000);
  const targetsKey = useMemo(
    () => targets.map(target => `${target.id}:${target.deadline}`).sort().join('|'),
    [targets],
  );
  const [archives, setArchives] = useState<Record<string, AssignmentArchive | null>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(enabled && targets.length > 0);
  const [reloadNonce, setReloadNonce] = useState(0);
  const archivesRef = useRef(archives);
  const errorsRef = useRef(errors);
  const appliedReloadNonceRef = useRef(0);

  useEffect(() => {
    if (!enabled || targets.length === 0) {
      archivesRef.current = {};
      errorsRef.current = {};
      setArchives({});
      setErrors({});
      setLoading(false);
      return;
    }

    const forceFullRefresh = appliedReloadNonceRef.current !== reloadNonce;
    appliedReloadNonceRef.current = reloadNonce;
    let disposed = false;
    let timer: number | null = null;
    let controller: AbortController | null = null;

    const commit = (next: ArchivePollState) => {
      archivesRef.current = next.archives;
      errorsRef.current = next.errors;
      setArchives(next.archives);
      setErrors(next.errors);
    };

    const scheduleNextPoll = () => {
      const nextPollTargets = selectArchivePollTargets(
        targets,
        archivesRef.current,
        getCurrentTimeMs(),
      );
      if (nextPollTargets.length > 0 && !disposed) {
        timer = window.setTimeout(() => {
          void load(false, false);
        }, pollMs);
      }
    };

    const load = async (initial: boolean, fullRefresh: boolean) => {
      controller?.abort();
      controller = new AbortController();
      const selected = initial
        ? targets.filter(target =>
            fullRefresh || !Object.prototype.hasOwnProperty.call(archivesRef.current, target.id))
        : selectArchivePollTargets(targets, archivesRef.current, getCurrentTimeMs());

      if (selected.length === 0) {
        setLoading(false);
        if (initial) scheduleNextPoll();
        return;
      }
      if (initial) setLoading(true);

      const settled = await mapWithConcurrency(
        selected,
        INITIAL_REQUEST_CONCURRENCY,
        async (target): Promise<ArchiveFetchOutcome> => {
          try {
            const response = await archivesApi.assignment(target.id, {
              signal: controller?.signal,
            });
            if (!response || !Object.prototype.hasOwnProperty.call(response, 'archive')) {
              return { id: target.id, error: '服务器未返回可识别的归档状态' };
            }
            return { id: target.id, archive: response.archive };
          } catch (error) {
            if (isAuthExpiredError(error) || controller?.signal.aborted) throw error;
            return { id: target.id, error: errorText(error) };
          }
        },
      );
      if (disposed || controller.signal.aborted) return;

      const outcomes: ArchiveFetchOutcome[] = settled.map((result, index) => (
        result.status === 'fulfilled'
          ? result.value
          : {
              id: selected[index].id,
              error: isAuthExpiredError(result.reason)
                ? '登录状态已过期，请重新登录'
                : '归档状态读取失败，请稍后重试',
            }
      ));
      const merged = mergeArchiveOutcomes(
        targets,
        { archives: archivesRef.current, errors: errorsRef.current },
        outcomes,
      );
      commit(merged);
      setLoading(false);

      scheduleNextPoll();
    };

    void load(true, forceFullRefresh);
    return () => {
      disposed = true;
      if (timer !== null) window.clearTimeout(timer);
      controller?.abort();
    };
    // targetsKey captures all identity/deadline changes without restarting on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, pollMs, reloadNonce, targetsKey]);

  return {
    archives,
    loading,
    errors,
    reload: () => setReloadNonce(value => value + 1),
  };
}
