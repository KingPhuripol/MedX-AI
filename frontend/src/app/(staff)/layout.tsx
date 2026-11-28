import type { ReactNode } from 'react';
import { StaffShell } from '@/components/staff-shell';

export default function Layout({ children }: { children: ReactNode }) {
  return <StaffShell>{children}</StaffShell>;
}
