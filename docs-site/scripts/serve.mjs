#!/usr/bin/env node
// Tiny static server for the built site: serves dist/ under DOCS_BASE (default "/squad-core/",
// the GitHub Pages path). Usage: [DOCS_BASE=/squad-core/] node scripts/serve.mjs [port]
import { createServer } from 'node:http';
import { readFile, stat } from 'node:fs/promises';
import { join, extname, normalize } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../dist/', import.meta.url));
const base = (process.env.DOCS_BASE || '/squad-core/').replace(/\/?$/, '/');
const port = Number(process.argv[2] || 4321);
const types = { '.html': 'text/html; charset=utf-8', '.css': 'text/css', '.js': 'text/javascript', '.mjs': 'text/javascript',
	'.svg': 'image/svg+xml', '.png': 'image/png', '.webp': 'image/webp', '.json': 'application/json', '.woff2': 'font/woff2',
	'.xml': 'application/xml', '.pf_meta': 'application/octet-stream', '.wasm': 'application/wasm' };

createServer(async (req, res) => {
	let path = decodeURIComponent(new URL(req.url, 'http://x').pathname);
	if (!path.startsWith(base)) { res.writeHead(302, { location: base }); return res.end(); }
	path = normalize(path.slice(base.length)).replace(/^(\.\.[/\\])+/, '');
	let file = join(root, path);
	try {
		if ((await stat(file)).isDirectory()) file = join(file, 'index.html');
		const body = await readFile(file);
		res.writeHead(200, { 'content-type': types[extname(file)] || 'application/octet-stream' });
		res.end(body);
	} catch {
		res.writeHead(404, { 'content-type': 'text/html; charset=utf-8' });
		res.end(await readFile(join(root, '404.html')).catch(() => 'not found'));
	}
}).listen(port, '127.0.0.1', () => console.log('serving ' + root + ' at http://127.0.0.1:' + port + base));
