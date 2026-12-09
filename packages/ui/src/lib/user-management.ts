/**
 * Pure role/access logic shared by the sidebar, request-access and Users pages.
 *
 * Kept free of React so it can be unit-tested with Node's built-in test runner.
 * The server always enforces the same rules; this only decides what to show.
 */

export type Role = 'viewer' | 'reviewer' | 'admin';
export type UserStatus = 'active' | 'disabled';

export interface RoleHolder {
  authorised: boolean;
  role: Role | null;
}

export const ROLES: Role[] = ['viewer', 'reviewer', 'admin'];
export const MAX_NOTE = 500;

const RANK: Record<Role, number> = { viewer: 1, reviewer: 2, admin: 3 };

export function roleAtLeast(role: Role | null, minimum: Role): boolean {
  if (!role) return false;
  return RANK[role] >= RANK[minimum];
}

export function canReview(me: RoleHolder | null | undefined): boolean {
  return Boolean(me?.authorised) && roleAtLeast(me?.role ?? null, 'reviewer');
}

export function canManageUsers(me: RoleHolder | null | undefined): boolean {
  return Boolean(me?.authorised) && roleAtLeast(me?.role ?? null, 'admin');
}

export function normaliseNote(note: string | null | undefined, max = MAX_NOTE): string {
  return (note ?? '').slice(0, max);
}

export function nextStatus(status: UserStatus): UserStatus {
  return status === 'active' ? 'disabled' : 'active';
}

export function roleLabel(role: Role | null | undefined): string {
  if (!role) return 'not authorised';
  return role.charAt(0).toUpperCase() + role.slice(1);
}

export function validateNewUser(email: string): string | null {
  const value = email.trim();
  if (!value) return 'Email is required';
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value)) return 'Enter a valid email address';
  return null;
}
