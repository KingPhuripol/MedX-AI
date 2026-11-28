'use client';

import { useQuery } from '@tanstack/react-query';
import { useCallback, useMemo } from 'react';
import { api, type Schema } from '@/lib/api';
import { useLocale } from './providers';

/** Resolve a staff user ID to the name staff know them by. Service accounts and unknown IDs show as recorded. */
export function useStaffName() {
  const { t } = useLocale();
  const directory = useQuery({
    queryKey: ['staff'], queryFn: () => api.get<Schema<'User'>[]>('/staff'), staleTime: 5 * 60_000,
  });
  const names = useMemo(() => new Map((directory.data ?? []).map(user => [user.user_id, user.display_name])), [directory.data]);
  return useCallback((id: string | null | undefined, missing?: string) => id
    ? names.get(id) ?? id
    : missing ?? t('Not recorded', 'ไม่ได้บันทึก'), [names, t]);
}
