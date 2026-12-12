# Local reply-rendering dependencies

These upstream files are used only by the headless HTML renderer. Playwright
fulfills requests to `https://arteta-render.invalid/vendor/` from this directory;
no public service or CDN access is required at runtime.

Pinned upstream packages, retrieved from `https://cdn.jsdelivr.net/npm/`:

- `katex@0.16.10`: `dist/katex.min.js`, `dist/contrib/auto-render.min.js`,
  `dist/katex.min.css`, all WOFF2 files referenced by the CSS, and `LICENSE`.
- `@highlightjs/cdn-assets@11.9.0`: `highlight.min.js`,
  `styles/github-dark.min.css`, and `LICENSE`.
- `marked@15.0.12`: `lib/marked.umd.js` and `LICENSE.md`.

Upstream license files are kept with each package. Do not replace the highlight.js
browser bundle with the CommonJS library entry, which requires a module loader.
When upgrading, update the pinned template URLs and the corresponding package
files together, and re-run the rendering tests and offline browser checks.
