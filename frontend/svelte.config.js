import adapter from '@sveltejs/adapter-static';
import { vitePreprocess } from '@sveltejs/vite-plugin-svelte';

/** @type {import('@sveltejs/kit').Config} */
const config = {
	// Styles only: Svelte compiles TypeScript itself. Preprocessing scripts
	// adds pure annotations that Svelte can move onto an `onMount` call, which
	// the production bundler then deletes (#463).
	preprocess: vitePreprocess(),
	kit: {
		adapter: adapter({
			fallback: 'index.html'
		}),
		prerender: {
			entries: ['/', '/login']
		}
	}
};

export default config;
