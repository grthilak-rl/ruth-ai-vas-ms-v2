import { useCallback } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { queryKeys, type ViolationFilters } from '../queryKeys';
import { POLLING_INTERVALS } from '../pollingIntervals';
import {
  fetchViolations,
  fetchViolation,
  fetchViolationTypes,
  fetchIncidents,
  updateViolationStatus,
  bulkUpdateViolations,
  getConfidenceCategory as apiGetConfidenceCategory,
  getConfidenceLabel,
} from '../api';
import type {
  ViolationsListResponse,
  Violation,
  ConfidenceCategory,
  UpdateViolationRequest,
  ViolationBulkRequest,
  ViolationBulkResponse,
} from '../api';

/**
 * Violations List Query Hook
 *
 * Fetches violations with 10s polling (F6 §11.1).
 *
 * Uses the centralized API client - no direct fetch calls.
 *
 * F6 §7.1: MUST NOT assume violations are returned in timestamp order.
 * Always use sort_by parameter.
 */
export function useViolationsQuery(filters?: ViolationFilters) {
  return useQuery({
    queryKey: queryKeys.violations.list(filters),
    queryFn: () => fetchViolations(filters),
    refetchInterval: POLLING_INTERVALS.VIOLATIONS,
    staleTime: POLLING_INTERVALS.VIOLATIONS / 2,
    refetchIntervalInBackground: false,
  });
}

/**
 * Incidents Query Hook — the Violations page's list.
 *
 * Same polling as the violations list, so a repeat that arrives while the
 * page is open extends its incident's count in place.
 */
export function useIncidentsQuery(filters?: ViolationFilters, options: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: queryKeys.violations.incidents(filters),
    queryFn: () => fetchIncidents(filters),
    enabled: options.enabled ?? true,
    refetchInterval: POLLING_INTERVALS.VIOLATIONS,
    staleTime: POLLING_INTERVALS.VIOLATIONS / 2,
    refetchIntervalInBackground: false,
    placeholderData: (previous) => previous,
  });
}

/**
 * Bulk review / dismiss through POST /violations/bulk — used by bulk select,
 * incident group actions and single rows alike, so every path validates the
 * same way and false alarms always reach the labelling export.
 *
 * One request and one cache refresh. Throws only when the request itself
 * fails; per-violation outcomes come back in `updated` / `skipped`.
 */
export function useBulkViolationAction() {
  const queryClient = useQueryClient();

  return useCallback(
    async (request: ViolationBulkRequest): Promise<ViolationBulkResponse> => {
      try {
        return await bulkUpdateViolations(request);
      } finally {
        await queryClient.invalidateQueries({ queryKey: queryKeys.violations.all });
      }
    },
    [queryClient]
  );
}

/**
 * Violation Types Query Hook
 *
 * Families and specific types that occur, for the Alerts type filter. Types
 * change only when a model starts reporting something new, so this polls
 * far less often than the list.
 */
export function useViolationTypesQuery() {
  return useQuery({
    queryKey: queryKeys.violations.types,
    queryFn: fetchViolationTypes,
    staleTime: 60_000,
    refetchInterval: 5 * 60_000,
    refetchIntervalInBackground: false,
  });
}

/**
 * Navbar Alerts Badge Query Hook
 *
 * Variant of useViolationsQuery tuned for the always-mounted navbar badge:
 * polls at ALERTS_BADGE cadence (30s) instead of VIOLATIONS (10s).
 *
 * Same queryKey shape as useViolationsQuery for the same filters, so the
 * AlertsPage list and the badge dedupe in the React Query cache when their
 * filters happen to match. The slower refetchInterval applies whenever this
 * is the active subscriber for the key.
 */
export function useAlertsBadgeQuery(filters?: ViolationFilters) {
  return useQuery({
    queryKey: queryKeys.violations.list(filters),
    queryFn: () => fetchViolations(filters),
    refetchInterval: POLLING_INTERVALS.ALERTS_BADGE,
    staleTime: POLLING_INTERVALS.ALERTS_BADGE / 2,
    refetchIntervalInBackground: false,
  });
}

/**
 * Single Violation Detail Query Hook
 *
 * Fetches on-demand only (F6 §11.1: no polling for detail).
 *
 * Uses the centralized API client - no direct fetch calls.
 */
export function useViolationQuery(id: string) {
  return useQuery({
    queryKey: queryKeys.violations.detail(id),
    queryFn: () => fetchViolation(id),
    enabled: !!id,
    // No refetchInterval - on-demand only
  });
}

/**
 * The violation's confidence bucket, as the backend computed it (F6 §3.2).
 *
 * HARD RULE: Frontend MUST NOT display numeric confidence.
 */
export function getConfidenceCategory(
  violation: Pick<Violation, 'confidence_level'>
): ConfidenceCategory | null {
  return apiGetConfidenceCategory(violation);
}

/** Display text for the violation's confidence bucket (F6 §3.2). */
export function getConfidenceDisplay(violation: Pick<Violation, 'confidence_level'>): string {
  return getConfidenceLabel(violation);
}

// ============================================================================
// Violation Mutation Hooks (E5)
// ============================================================================

/**
 * Update Violation Status Mutation Hook
 *
 * Used for:
 * - Acknowledge (status: 'reviewed')
 * - Dismiss (status: 'dismissed')
 *
 * F6 §10.1: Uses optimistic update with rollback on failure.
 * F6 §11.2: Refetches list after action.
 *
 * HARD RULES:
 * - Action MUST rollback on failure
 * - Error MUST be shown inline or via toast
 * - No silent failures
 */
export function useUpdateViolationMutation() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, update }: { id: string; update: UpdateViolationRequest }) =>
      updateViolationStatus(id, update),

    // F6 §10.1: Optimistic update
    onMutate: async ({ id, update }) => {
      // Cancel outgoing refetches to avoid overwriting optimistic update
      await queryClient.cancelQueries({ queryKey: queryKeys.violations.all });

      // Snapshot previous value for rollback
      const previousData = queryClient.getQueryData<ViolationsListResponse>(
        queryKeys.violations.list({ status: 'open' })
      );

      // Optimistically update the cache
      if (previousData && update.status) {
        queryClient.setQueryData<ViolationsListResponse>(
          queryKeys.violations.list({ status: 'open' }),
          (old) => {
            if (!old) return old;

            // If status is 'dismissed' or 'resolved', remove from open list
            if (update.status === 'dismissed' || update.status === 'resolved') {
              return {
                ...old,
                items: old.items.filter((v) => v.id !== id),
                total: old.total - 1,
              };
            }

            // Otherwise update the status in place
            return {
              ...old,
              items: old.items.map((v) =>
                v.id === id ? { ...v, status: update.status as Violation['status'] } : v
              ),
            };
          }
        );
      }

      return { previousData };
    },

    // Rollback on error
    onError: (_err, _variables, context) => {
      if (context?.previousData) {
        queryClient.setQueryData(
          queryKeys.violations.list({ status: 'open' }),
          context.previousData
        );
      }
    },

    // F6 §11.2: Refetch after mutation settles
    onSettled: () => {
      // Invalidate to ensure fresh data
      queryClient.invalidateQueries({ queryKey: queryKeys.violations.all });
    },
  });
}

/**
 * Acknowledge violation (convenience hook)
 *
 * Per F3 Flow 3: Marks as 'reviewed' with immediate feedback.
 */
export function useAcknowledgeViolation() {
  const mutation = useUpdateViolationMutation();

  return {
    ...mutation,
    acknowledge: (id: string) =>
      mutation.mutateAsync({ id, update: { status: 'reviewed' } }),
  };
}

/**
 * Dismiss violation (convenience hook)
 *
 * Per F3 Flow 3: Marks as 'dismissed' (false positive).
 * REQUIRES confirmation dialog before calling.
 */
export function useDismissViolation() {
  const mutation = useUpdateViolationMutation();

  return {
    ...mutation,
    dismiss: (id: string, notes?: string) =>
      mutation.mutateAsync({
        id,
        update: { status: 'dismissed', resolution_notes: notes },
      }),
  };
}

// Re-export types for consumers
export type { ViolationsListResponse, Violation, ConfidenceCategory, UpdateViolationRequest };
