import { describe, expect, it } from 'vitest';

import type { LabListItem } from '$lib/types';
import { canMoveLabTo, canWriteFolder } from './labsExplorer';

const user = { role: 'editor', username: 'alice', folder: '/personal' } as const;
const ownLab: LabListItem = { file: 'routing.json', path: '/other/routing.json', owner: 'alice', mtime: '' };
const sharedLab: LabListItem = { file: 'team.json', path: '/Shared/team.json', owner: 'bob', mtime: '' };

describe('Labs browser destinations', () => {
  it('keeps visible folders outside the configured root out of create and move actions', () => {
    expect(canWriteFolder('/other', user)).toBe(false);
    expect(canMoveLabTo('/other', ownLab, user)).toBe(false);
    expect(canWriteFolder('/personal-work', user)).toBe(false);
    expect(canWriteFolder('/personal/work', user)).toBe(true);
    expect(canMoveLabTo('/personal/work', ownLab, user)).toBe(true);
    expect(canWriteFolder('', user)).toBe(true);
  });

  it('allows Shared moves while keeping another owner’s lab out of a private destination', () => {
    expect(canWriteFolder('/Shared/team', user)).toBe(true);
    expect(canMoveLabTo('/Shared/team', sharedLab, user)).toBe(true);
    expect(canMoveLabTo('/personal', sharedLab, user)).toBe(false);
    expect(canMoveLabTo('/other', sharedLab, { ...user, role: 'admin' })).toBe(true);
    expect(canMoveLabTo('/Running', ownLab, user)).toBe(false);
  });
});
