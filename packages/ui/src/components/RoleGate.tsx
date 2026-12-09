'use client';

import { usePathname } from 'next/navigation';
import { useQuery } from '@tanstack/react-query';
import { api } from '@/lib/api';
import RequestAccess from '@/components/RequestAccess';

/**
 * ADR-0016: a signed-in Google account with no active AppUser may only ask for
 * access. The API enforces this with a 403; this gate keeps the UI from showing
 * a broken page full of 403s in the meantime.
 */
export default function RoleGate({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const { data: me, isLoading, isError } = useQuery({
    queryKey: ['auth-me'],
    queryFn: () => api.me(),
    retry: false,
    staleTime: 60 * 1000,
  });

  if (pathname.startsWith('/request-access')) {
    return <>{children}</>;
  }
  if (isLoading) {
    return <p className="text-gray-500">Loading…</p>;
  }
  // Local development without an identity, or an auth transport failure: let
  // the page render its own error state rather than hiding it here.
  if (isError || !me) {
    return <>{children}</>;
  }
  if (!me.authorised) {
    return <RequestAccess />;
  }
  return <>{children}</>;
}
