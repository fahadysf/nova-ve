/** @type {import('tailwindcss').Config} */
import tailwindColors from 'tailwindcss/colors.js';

/**
 * #421 (saved appearance themes): every default Tailwind palette we use is
 * re-bound to per-shade "channel" CSS variables defined in src/app.css.
 * `bg-gray-800/70` compiles to `rgb(var(--gray-800-rgb) / 0.7)`, so alpha
 * utilities keep working while `:root` (Dark, the default) and
 * `[data-theme='light']` retune each channel without touching markup.
 */
const CHANNEL_PALETTES = [
  'gray',
  'slate',
  'blue',
  'amber',
  'emerald',
  'red',
  'sky',
  'green',
  'violet',
  'yellow',
  'orange',
  'rose',
  'purple',
  'teal',
  'indigo'
];

function channelColors() {
  const bound = {};
  for (const palette of CHANNEL_PALETTES) {
    const shades = tailwindColors[palette];
    if (!shades) continue;
    bound[palette] = {};
    for (const shade of Object.keys(shades)) {
      if (shade === 'DEFAULT') continue;
      bound[palette][shade] = `rgb(var(--${palette}-${shade}-rgb) / <alpha-value>)`;
    }
  }
  return bound;
}

export default {
  content: ['./src/**/*.{html,js,svelte,ts}'],
  theme: {
    extend: {
      colors: channelColors()
    },
  },
  plugins: [],
};
