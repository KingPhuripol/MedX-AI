'use client';

import { createContext, useContext, type ReactNode } from 'react';
import type { Schema, Timeline, Translate } from '@/lib/api';

export type EncounterContext = {
  user: Schema<'User'>;
  patient: Schema<'Patient'>;
  workflow: Schema<'EncounterWorkflow'>;
  timeline: Timeline;
  checkpoints: Schema<'Checkpoint'>[];
  t: Translate;
  saveItem: (values: { data_type: string; [key: string]: unknown }, options?: {
    expectedLatestItemId?: string | null;
    useServerLabReportTime?: boolean;
  }) => Promise<Schema<'ItemCreated'>>;
  runCommand: (kind: string, details?: Record<string, unknown>) => Promise<Schema<'EncounterActionView'>>;
  decide: (checkpoint: Schema<'Checkpoint'>, body: Schema<'DecisionRequest'>) => Promise<Schema<'ConfirmedResult'>>;
  refresh: () => Promise<unknown>;
};

const Context = createContext<EncounterContext | null>(null);
export function EncounterProvider({ value, children }: { value: EncounterContext; children: ReactNode }) {
  return <Context.Provider value={value}>{children}</Context.Provider>;
}
export function useEncounter() {
  const value = useContext(Context);
  if (!value) throw new Error('Encounter data is missing.');
  return value;
}
