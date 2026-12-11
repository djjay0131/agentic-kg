'use client';

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, type Role } from '@/lib/api';
import {
  ROLES,
  canManageUsers,
  nextStatus,
  validateNewUser,
} from '@/lib/user-management';

function formatTime(value: string | null) {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function StatusBadge({ status }: { status: string }) {
  return (
    <span
      className={`badge ${
        status === 'active'
          ? 'bg-green-100 text-green-800'
          : 'bg-gray-200 text-gray-700'
      }`}
    >
      {status}
    </span>
  );
}

export default function UsersPage() {
  const queryClient = useQueryClient();
  const [email, setEmail] = useState('');
  const [role, setRole] = useState<Role>('viewer');
  const [error, setError] = useState<string | null>(null);

  const me = useQuery({
    queryKey: ['auth-me'],
    queryFn: () => api.me(),
    retry: false,
  });
  const users = useQuery({
    queryKey: ['admin-users'],
    queryFn: () => api.listUsers(),
    enabled: me.data?.role === 'admin',
  });
  const requests = useQuery({
    queryKey: ['admin-access-requests'],
    queryFn: () => api.listAccessRequests('pending'),
    enabled: me.data?.role === 'admin',
  });

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['admin-users'] });
    queryClient.invalidateQueries({ queryKey: ['admin-access-requests'] });
  };

  const onError = (err: unknown) =>
    setError(err instanceof Error ? err.message : 'Request failed');

  const addUser = useMutation({
    mutationFn: () => api.addUser(email.trim(), role),
    onSuccess: () => {
      setEmail('');
      setError(null);
      refresh();
    },
    onError,
  });

  const updateUser = useMutation({
    mutationFn: (input: {
      email: string;
      role?: Role;
      status?: 'active' | 'disabled';
    }) => api.updateUser(input.email, { role: input.role, status: input.status }),
    onSuccess: () => {
      setError(null);
      refresh();
    },
    onError,
  });

  const approve = useMutation({
    mutationFn: (input: { id: string; role: Role }) =>
      api.approveAccessRequest(input.id, input.role),
    onSuccess: () => {
      setError(null);
      refresh();
    },
    onError,
  });

  const deny = useMutation({
    mutationFn: (id: string) => api.denyAccessRequest(id),
    onSuccess: () => {
      setError(null);
      refresh();
    },
    onError,
  });

  if (me.isLoading) {
    return <p className="text-gray-500">Loading…</p>;
  }
  if (!canManageUsers(me.data)) {
    return (
      <div className="max-w-xl">
        <h1 className="text-2xl font-bold mb-2">Users</h1>
        <p className="text-gray-600">
          This page is available to administrators only.
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold mb-1">Users</h1>
        <p className="text-gray-600">
          Adding, removing or re-roling a tester is an action here, not a
          Terraform change. Every change is recorded in the audit trail.
        </p>
      </div>

      {error ? (
        <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">
          {error}
        </div>
      ) : null}

      <section>
        <h2 className="text-lg font-semibold mb-3">Add a user</h2>
        <form
          className="flex flex-wrap items-end gap-3"
          onSubmit={(event) => {
            event.preventDefault();
            const problem = validateNewUser(email);
            if (problem) {
              setError(problem);
              return;
            }
            addUser.mutate();
          }}
        >
          <div>
            <label htmlFor="new-email" className="block text-sm text-gray-700">
              Email
            </label>
            <input
              id="new-email"
              type="email"
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              className="rounded-lg border border-gray-300 px-3 py-2 text-sm"
              placeholder="person@example.com"
              required
            />
          </div>
          <div>
            <label htmlFor="new-role" className="block text-sm text-gray-700">
              Role
            </label>
            <select
              id="new-role"
              value={role}
              onChange={(event) => setRole(event.target.value as Role)}
              className="rounded-lg border border-gray-300 px-3 py-2 text-sm"
            >
              {ROLES.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
          </div>
          <button
            type="submit"
            disabled={addUser.isPending || !email.trim()}
            className="rounded-lg bg-primary-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
          >
            Add user
          </button>
        </form>
      </section>

      <section>
        <h2 className="text-lg font-semibold mb-3">
          Pending access requests ({requests.data?.total ?? 0})
        </h2>
        {requests.isLoading ? (
          <p className="text-gray-500">Loading…</p>
        ) : (requests.data?.requests.length ?? 0) === 0 ? (
          <p className="text-gray-500">No pending requests.</p>
        ) : (
          <div className="table-container">
            <table>
              <thead>
                <tr>
                  <th>Email</th>
                  <th>Requested</th>
                  <th>Note</th>
                  <th>Grant role</th>
                  <th>Decision</th>
                </tr>
              </thead>
              <tbody>
                {requests.data?.requests.map((request) => (
                  <PendingRequestRow
                    key={request.id}
                    request={request}
                    onApprove={(grantRole) =>
                      approve.mutate({ id: request.id, role: grantRole })
                    }
                    onDeny={() => deny.mutate(request.id)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section>
        <h2 className="text-lg font-semibold mb-3">
          All users ({users.data?.total ?? 0})
        </h2>
        {users.isLoading ? (
          <p className="text-gray-500">Loading…</p>
        ) : (
          <div className="table-container">
            <table>
              <thead>
                <tr>
                  <th>Email</th>
                  <th>Role</th>
                  <th>Status</th>
                  <th>Last change</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {users.data?.users.map((user) => (
                  <tr key={user.email}>
                    <td className="font-medium text-gray-900">{user.email}</td>
                    <td>
                      <select
                        aria-label={`role for ${user.email}`}
                        value={user.role}
                        onChange={(event) =>
                          updateUser.mutate({
                            email: user.email,
                            role: event.target.value as Role,
                          })
                        }
                        className="rounded-lg border border-gray-300 px-2 py-1 text-sm"
                      >
                        {ROLES.map((item) => (
                          <option key={item} value={item}>
                            {item}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>
                      <StatusBadge status={user.status} />
                    </td>
                    <td className="text-gray-600">
                      {formatTime(user.updated_at)}
                      {user.updated_by ? ` by ${user.updated_by}` : ''}
                    </td>
                    <td>
                      <button
                        type="button"
                        onClick={() =>
                          updateUser.mutate({
                            email: user.email,
                            status: nextStatus(user.status),
                          })
                        }
                        className="rounded-lg border border-gray-300 px-3 py-1 text-sm hover:bg-gray-50"
                      >
                        {user.status === 'active' ? 'Disable' : 'Enable'}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

function PendingRequestRow({
  request,
  onApprove,
  onDeny,
}: {
  request: {
    id: string;
    email: string;
    requested_at: string;
    note: string;
  };
  onApprove: (role: Role) => void;
  onDeny: () => void;
}) {
  const [role, setRole] = useState<Role>('reviewer');
  return (
    <tr>
      <td className="font-medium text-gray-900">{request.email}</td>
      <td className="text-gray-600">{formatTime(request.requested_at)}</td>
      <td className="max-w-xs whitespace-normal text-gray-700">
        {request.note || '—'}
      </td>
      <td>
        <select
          aria-label={`grant role for ${request.email}`}
          value={role}
          onChange={(event) => setRole(event.target.value as Role)}
          className="rounded-lg border border-gray-300 px-2 py-1 text-sm"
        >
          {ROLES.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
      </td>
      <td className="space-x-2">
        <button
          type="button"
          onClick={() => onApprove(role)}
          className="rounded-lg bg-green-600 px-3 py-1 text-sm text-white hover:bg-green-700"
        >
          Approve
        </button>
        <button
          type="button"
          onClick={onDeny}
          className="rounded-lg border border-gray-300 px-3 py-1 text-sm hover:bg-gray-50"
        >
          Deny
        </button>
      </td>
    </tr>
  );
}
