'use client';

import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useQuery } from '@tanstack/react-query';
import { api } from '@/lib/api';
import { canManageUsers } from '@/lib/user-management';
import {
  LayoutDashboard,
  FileQuestion,
  FileText,
  Upload,
  Network,
  Play,
  History,
  ClipboardCheck,
  FlaskConical,
  Users,
} from 'lucide-react';

const navItems = [
  { href: '/', label: 'Dashboard', icon: LayoutDashboard },
  { href: '/problems', label: 'Problems', icon: FileQuestion },
  { href: '/papers', label: 'Papers', icon: FileText },
  { href: '/extract', label: 'Extract', icon: Upload },
  { href: '/graph', label: 'Graph', icon: Network },
  { href: '/workflows', label: 'Workflows', icon: Play },
  { href: '/runs', label: 'Runs', icon: History },
  { href: '/review', label: 'Review', icon: ClipboardCheck },
  { href: '/research', label: 'Research Loop', icon: FlaskConical },
];

export default function Sidebar() {
  const pathname = usePathname();
  const { data: me } = useQuery({
    queryKey: ['auth-me'],
    queryFn: () => api.me(),
    retry: false,
    staleTime: 5 * 60 * 1000,
  });

  const isAdmin = canManageUsers(me);
  const isAuthorised = me?.authorised === true;

  const items = [
    ...(isAuthorised ? navItems : []),
    ...(isAdmin ? [{ href: '/admin/users', label: 'Users', icon: Users }] : []),
  ];

  return (
    <aside className="w-64 bg-white border-r border-gray-200 min-h-screen">
      <div className="p-4 border-b border-gray-200">
        <span className="block text-xl font-bold text-primary-600">Agentic KG</span>
        <p className="text-sm text-gray-500">Knowledge Graph Explorer</p>
      </div>
      <nav className="p-2">
        {items.map((item) => {
          const isActive = pathname === item.href ||
            (item.href !== '/' && pathname.startsWith(item.href));
          const Icon = item.icon;

          return (
            <Link
              key={item.href}
              href={item.href}
              className={`flex items-center gap-3 px-4 py-3 rounded-lg mb-1 transition-colors ${
                isActive
                  ? 'bg-primary-50 text-primary-700 font-medium'
                  : 'text-gray-600 hover:bg-gray-50 hover:text-gray-900'
              }`}
            >
              <Icon size={20} />
              {item.label}
            </Link>
          );
        })}
        {me && !isAuthorised ? (
          <Link
            href="/request-access"
            className={`flex items-center gap-3 px-4 py-3 rounded-lg mb-1 transition-colors ${
              pathname === '/request-access'
                ? 'bg-primary-50 text-primary-700 font-medium'
                : 'text-gray-600 hover:bg-gray-50 hover:text-gray-900'
            }`}
          >
            <ClipboardCheck size={20} />
            Request access
          </Link>
        ) : null}
      </nav>
      <div className="px-4 py-4 border-t border-gray-200">
        <p className="text-xs uppercase tracking-wider text-gray-400">Signed in</p>
        <p className="text-sm text-gray-700 break-all">
          {me?.email || 'Not signed in'}
        </p>
        {me?.authorised ? (
          <p className="text-xs text-gray-500 capitalize">{me.role}</p>
        ) : me ? (
          <p className="text-xs text-amber-600">Not authorised</p>
        ) : null}
      </div>
    </aside>
  );
}
