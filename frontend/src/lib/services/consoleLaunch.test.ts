// Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from 'vitest';
import { isWebConsole } from './consoleLaunch';

describe('isWebConsole', () => {
  it('is true for an http or https console of either role', () => {
    expect(isWebConsole({ console: 'http', secondConsole: 'vnc' }, 'primary')).toBe(true);
    expect(isWebConsole({ console: 'telnet', secondConsole: 'https' }, 'second')).toBe(true);
  });

  it('is false for a console the console workspace renders', () => {
    expect(isWebConsole({ console: 'ssh', secondConsole: 'vnc' }, 'primary')).toBe(false);
    expect(isWebConsole({ console: 'http', secondConsole: null }, 'second')).toBe(false);
  });
});
