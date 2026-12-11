import test from 'node:test';
import assert from 'node:assert/strict';

import {
  MAX_NOTE,
  canManageUsers,
  canReview,
  nextStatus,
  normaliseNote,
  roleAtLeast,
  roleLabel,
  validateNewUser,
} from '../src/lib/user-management.ts';

test('role hierarchy is viewer < reviewer < admin', () => {
  assert.equal(roleAtLeast('viewer', 'viewer'), true);
  assert.equal(roleAtLeast('viewer', 'reviewer'), false);
  assert.equal(roleAtLeast('reviewer', 'reviewer'), true);
  assert.equal(roleAtLeast('reviewer', 'admin'), false);
  assert.equal(roleAtLeast('admin', 'reviewer'), true);
  assert.equal(roleAtLeast(null, 'viewer'), false);
});

test('an unauthorised identity can never review or manage users', () => {
  assert.equal(canReview({ authorised: false, role: 'admin' }), false);
  assert.equal(canManageUsers({ authorised: false, role: 'admin' }), false);
});

test('reviewers can review; only admins can manage users', () => {
  assert.equal(canReview({ authorised: true, role: 'reviewer' }), true);
  assert.equal(canManageUsers({ authorised: true, role: 'reviewer' }), false);
  assert.equal(canManageUsers({ authorised: true, role: 'admin' }), true);
  assert.equal(canReview({ authorised: true, role: 'viewer' }), false);
});

test('request-access note is bounded to 500 chars', () => {
  const long = 'x'.repeat(MAX_NOTE + 100);
  assert.equal(normaliseNote(long).length, MAX_NOTE);
  assert.equal(MAX_NOTE, 500);
});

test('enable/disable toggles status', () => {
  assert.equal(nextStatus('active'), 'disabled');
  assert.equal(nextStatus('disabled'), 'active');
});

test('role label and new-user validation', () => {
  assert.equal(roleLabel('admin'), 'Admin');
  assert.equal(roleLabel(null), 'not authorised');
  assert.equal(validateNewUser('person@example.com'), null);
  assert.equal(validateNewUser(''), 'Email is required');
  assert.equal(validateNewUser('not-an-email'), 'Enter a valid email address');
});
