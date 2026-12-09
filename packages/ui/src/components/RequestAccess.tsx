'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '@/lib/api';
import { MAX_NOTE, normaliseNote } from '@/lib/user-management';

function formatTime(value: string | null) {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

export default function RequestAccess() {
  const queryClient = useQueryClient();
  const [note, setNote] = useState('');
  const [error, setError] = useState<string | null>(null);

  const me = useQuery({
    queryKey: ['auth-me'],
    queryFn: () => api.me(),
    retry: false,
  });
  const request = useQuery({
    queryKey: ['my-access-request'],
    queryFn: () => api.myAccessRequest(),
    retry: false,
  });

  const submit = useMutation({
    mutationFn: () => api.requestAccess(note),
    onSuccess: () => {
      setError(null);
      setNote('');
      queryClient.invalidateQueries({ queryKey: ['my-access-request'] });
    },
    onError: (err: unknown) => {
      setError(err instanceof Error ? err.message : 'Request failed');
    },
  });

  if (me.isLoading) {
    return <p className="text-gray-500">Loading…</p>;
  }
  if (me.isError || !me.data) {
    return (
      <div className="max-w-xl">
        <h1 className="text-2xl font-bold mb-2">Request access</h1>
        <p className="text-gray-600">
          Sign in with a Google account first. If you are already signed in, the
          app could not read your identity.
        </p>
      </div>
    );
  }

  if (me.data.authorised) {
    return (
      <div className="max-w-xl">
        <h1 className="text-2xl font-bold mb-2">You have access</h1>
        <p className="text-gray-600 mb-4">
          {me.data.email} is signed in as {me.data.role}.{' '}
          <Link href="/" className="text-primary-600 underline">
            Go to the dashboard
          </Link>
          .
        </p>
      </div>
    );
  }

  const latest = request.data ?? null;

  return (
    <div className="max-w-xl">
      <h1 className="text-2xl font-bold mb-1">Request access</h1>
      <p className="text-gray-600 mb-4">
        You are signed in as <span className="font-medium">{me.data.email}</span>,
        but this account is not authorised yet. Ask an administrator for access
        by sending a short note.
      </p>

      {latest && latest.status === 'pending' ? (
        <div className="rounded-lg border border-yellow-200 bg-yellow-50 p-4 mb-4">
          <p className="font-medium text-yellow-900">Request pending</p>
          <p className="text-sm text-yellow-800">
            Sent {formatTime(latest.requested_at)}.
          </p>
          {latest.note ? (
            <p className="mt-2 text-sm text-yellow-900 whitespace-pre-wrap">
              {latest.note}
            </p>
          ) : null}
        </div>
      ) : null}

      {latest && latest.status === 'denied' ? (
        <div className="rounded-lg border border-red-200 bg-red-50 p-4 mb-4">
          <p className="font-medium text-red-900">Your last request was denied</p>
          <p className="text-sm text-red-800">
            Decided {formatTime(latest.decided_at)}
            {latest.decided_by ? ` by ${latest.decided_by}` : ''}. You may send a
            new request below.
          </p>
        </div>
      ) : null}

      <form
        className="space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          submit.mutate();
        }}
      >
        <label htmlFor="note" className="block text-sm font-medium text-gray-700">
          Why do you need access?
        </label>
        <textarea
          id="note"
          value={note}
          onChange={(event) => setNote(normaliseNote(event.target.value))}
          rows={4}
          maxLength={MAX_NOTE}
          className="w-full rounded-lg border border-gray-300 p-3 text-sm"
          placeholder="A short note for the administrator (optional)"
        />
        <div className="flex items-center justify-between text-xs text-gray-500">
          <span>
            {note.length}/{MAX_NOTE}
          </span>
          <button
            type="submit"
            disabled={submit.isPending}
            className="rounded-lg bg-primary-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
          >
            {latest?.status === 'denied' ? 'Send a new request' : 'Request access'}
          </button>
        </div>
        {error ? <p className="text-sm text-red-600">{error}</p> : null}
      </form>
    </div>
  );
}
